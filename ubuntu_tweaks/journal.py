"""The run journal: what ``apply --commit`` planned, did and could not do (spec, *Reconcile and failover*).

Accessed via: ``reconcile._commit`` (writes it), ``commands/status.py`` (prints the last run) and ``finish`` (judges
whether ``apply`` is settled).

Assumptions: one file, ``<state>/ubuntu-tweaks/run-journal.json``, replaced atomically after every action so a
crash, Ctrl-C or power loss leaves a readable record. The journal is information, not a replay log: convergence
needs no replay because every action is re-observed (``check()``) by the next run. It holds action kinds and
descriptions, never secrets (descriptions are what the plan already prints).

A run with ``--only`` lists only its modules' items, so it cannot stand for the whole machine: the journal records the
filter (``Run.only``), and ``run-journal-full.json`` next to it keeps the last unfiltered run, with the items of every
later filtered run folded into it (an item the retry fixed reads as ``done`` there). The file is copied from the last
journal when a filtered run starts and updated when it finishes; an interrupted filtered run changes nothing in it.

Public API:

- ``journal_path(environ=None, home=None) -> Path``; ``full_path(path) -> Path`` (the unfiltered run's file).
- ``RunJournal(path, command, clock=time.time, only=frozenset())``: ``begin(actions)``, ``add(actions)`` (a rebuilt
  plan), ``record(action, status, detail="")`` with status ``pending`` / ``running`` / ``done`` / ``failed`` /
  ``blocked`` / ``deferred`` / ``manual``, ``finish(exit_code)``. ``running`` is written when an action starts and
  again, with the detail ``stalled: ...``, when the stall watchdog reports it: a run that dies leaves the step it
  stood at.
- ``previous(path) -> Run | None``: the journal on disk; ``Run.finished`` False means that run was interrupted.
  ``previous_full(path) -> Run | None``: the last unfiltered run as described above (the journal itself when that is
  unfiltered; ``None`` when no unfiltered run is known).
- ``Run`` (``id``, ``command``, ``started``, ``finished``, ``exit_code``, ``entries``, ``only``: the sorted module
  names of ``--only``, empty for a full run) and ``Entry`` (``key``, ``kind``, ``text``, ``status``, ``detail``);
  ``Run.counts() -> dict[str, int]``, ``Run.problems() -> list[Entry]`` (failed, blocked, deferred),
  ``Run.running() -> list[Entry]`` (the step an interrupted run stood at).
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ubuntu_tweaks.actions import Action
from ubuntu_tweaks.atomic_write import atomic_write
from ubuntu_tweaks.capture.secrets import mask_secrets

MAX_TEXT = 500  # one journal line is a pointer to the session log, not the log

PENDING = "pending"
RUNNING = "running"
PROBLEM_STATUSES = ("failed", "blocked", "deferred")


def _safe(text: str) -> str:
    """What is stored: secrets masked the way the session log masks them, and clipped (error text can carry a
    child tool's stderr)."""
    masked = mask_secrets(text)
    return masked if len(masked) <= MAX_TEXT else masked[: MAX_TEXT - 1] + "…"


def journal_path(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    env = os.environ if environ is None else environ
    configured = env.get("XDG_STATE_HOME")
    state = Path(configured) if configured else (home if home is not None else Path.home()) / ".local/state"
    return state / "ubuntu-tweaks" / "run-journal.json"


def full_path(path: Path) -> Path:
    return path.with_name("run-journal-full.json")


def action_key(action: Action) -> str:
    return f"{action.kind}|{action.scope or ''}|{action.key or action.describe()}"


@dataclass
class Entry:
    key: str
    kind: str
    text: str
    status: str = PENDING
    detail: str = ""


@dataclass
class Run:
    id: str
    command: str
    started: float
    finished: bool = False
    exit_code: int | None = None
    entries: list[Entry] = field(default_factory=list)
    only: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for entry in self.entries:
            counts[entry.status] = counts.get(entry.status, 0) + 1
        return counts

    def problems(self) -> list[Entry]:
        return [entry for entry in self.entries if entry.status in PROBLEM_STATUSES]

    def running(self) -> list[Entry]:
        return [entry for entry in self.entries if entry.status == RUNNING]


def previous(path: Path) -> Run | None:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        entries = [Entry(**entry) for entry in document["entries"]]
        return Run(
            document["id"],
            document["command"],
            document["started"],
            document["finished"],
            document["exit_code"],
            entries,
            [str(name) for name in document.get("only", [])],
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def previous_full(path: Path) -> Run | None:
    """The last run that was not limited by ``--only``: the journal itself when its run was one, else the kept copy
    with the filtered runs since folded in."""
    last = previous(path)
    if last is not None and not last.only:
        return last
    return previous(full_path(path))


def _encode(run: Run) -> bytes:
    document = {
        "id": run.id,
        "command": run.command,
        "started": run.started,
        "finished": run.finished,
        "exit_code": run.exit_code,
        "only": run.only,
        "entries": [vars(entry) for entry in run.entries],
    }
    return json.dumps(document, ensure_ascii=False, indent=1).encode("utf-8")


def _store(path: Path, run: Run) -> None:
    try:
        atomic_write(path, _encode(run))
    except OSError:
        pass  # the journal is a record, never a reason to stop a run


class RunJournal:
    def __init__(
        self, path: Path, command: str, clock: Callable[[], float] = time.time, only: Collection[str] = ()
    ) -> None:
        self._path = path
        self._run = Run(f"{int(clock())}-{os.getpid()}", command, clock(), only=sorted(only))
        self._index: dict[str, Entry] = {}

    @property
    def run(self) -> Run:
        return self._run

    def begin(self, actions: Iterable[Action]) -> None:
        if self._run.only:
            earlier = previous(self._path)
            if earlier is not None and not earlier.only:  # about to be replaced by a run that lists a few modules only
                _store(full_path(self._path), earlier)
        self.add(actions)

    def add(self, actions: Iterable[Action]) -> None:
        """Entries for actions the journal does not hold yet (a plan rebuilt mid-run adds some)."""
        for action in actions:
            key = action_key(action)
            if key not in self._index:
                entry = Entry(_safe(key), action.kind, _safe(action.describe()))
                self._index[key] = entry
                self._run.entries.append(entry)
        self._write()

    def record(self, action: Action, status: str, detail: str = "") -> None:
        key = action_key(action)
        entry = self._index.get(key)
        if entry is None:
            entry = Entry(_safe(key), action.kind, _safe(action.describe()))
            self._index[key] = entry
            self._run.entries.append(entry)
        entry.status = status
        entry.detail = _safe(detail)
        self._write()

    def finish(self, exit_code: int) -> None:
        self._run.finished = True
        self._run.exit_code = exit_code
        self._write()
        if self._run.only:
            self._fold_into_full_run()

    def _fold_into_full_run(self) -> None:
        """What this filtered run settled (done, failed, blocked, ...) replaces the full run's word on the same item;
        items it did not reach (``pending``) keep the full run's."""
        kept = previous(full_path(self._path))
        if kept is None:
            return
        known = {entry.key: entry for entry in kept.entries}
        listed = {entry.key for entry in self._run.entries}
        for key, old in known.items():  # the plan drops an item whose check passes: the retry found it already fixed
            scope = key.split("|", 2)[1] if key.count("|") >= 2 else ""
            if scope in self._run.only and key not in listed and old.status in ("failed", "blocked", "deferred"):
                old.status, old.detail = "done", ""
        for entry in self._run.entries:
            if entry.status in (PENDING, RUNNING):
                continue
            if entry.key in known:
                known[entry.key].status, known[entry.key].detail = entry.status, entry.detail
            else:
                kept.entries.append(Entry(**vars(entry)))
        _store(full_path(self._path), kept)

    def _write(self) -> None:
        _store(self._path, self._run)
