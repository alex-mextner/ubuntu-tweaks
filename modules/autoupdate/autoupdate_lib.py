"""Shared code of the ``autoupdate`` module: the umbrella follows its releases by itself, and undoes a bad one.

Accessed via: ``modules/autoupdate/autoupdate`` (``check`` / ``status`` / ``plan`` / ``install`` as the desktop user,
and ``run``, which the user timer starts). Spec: docs/specs/autoupdate.md.

What ``run`` does, once per timer tick:

0. An update that an earlier run began and did not end (killed by a logout, by ``TimeoutStartSec``, by a power cut) is
   finished or undone first: the state file holds ``pending`` (the commit it started from, the release, what the last
   apply had failed) from before the checkout moves until the update ends. A tick with ``--interval`` that finds
   origin was asked less than that interval ago does nothing (``OnStartupSec`` fires at every login, the interval
   must hold across logins); a run by hand always looks.
1. Ask ``origin`` (``git ls-remote``, nothing is downloaded yet) for the newest release tag ``vX.Y.Z`` (channel
   ``release``) or for the tip of ``main`` (channel ``main``). Offline is not an error: the next tick tries again.
2. Nothing newer than the checkout's ``HEAD``: done. Newer and the mode is ``notify``: one desktop notification per
   release, nothing else. Newer and the mode is ``auto-apply``: take the apply lock (``ubuntu_tweaks.runlock``; busy:
   skip this run), fetch, fast-forward the checkout to it (a checkout with local changes, or with commits the release
   lacks, is never touched), ``git submodule update --init --recursive``, then ``ubuntu-tweak apply --commit
   --no-sudo --plain`` in a fresh interpreter (the code that just arrived runs, not the code that started this tick).
   The lock is held to the end, the child apply goes on under it. The session is not restarted.
3. The apply failed *because of the release*, that is it failed something the run before it (the journal
   ``run-journal.json`` as it was before the update) had not failed: ``git reset --keep`` to the commit it started
   from (a local edit it would overwrite stops it), the submodules back to its pins, the previous version applied
   again, the release remembered as failed (it is not tried again; a newer one is) once that version is good again
   (it exits 0, or 7 with failures it had before the update too) and a notification. The service ends with exit 1, so
   ``systemctl --user status autoupdate`` shows it. An apply that exits 7 only with failures the machine already had
   stays applied (a module that fails here on every version must not block every release).
   A release that could not be merged (the network, a stray file) is not blamed and applies nothing: when the merge
   left ``HEAD`` where it was the run only says so (exit 0); when the submodule update failed after the merge, the
   checkout is put back (``reset --keep`` and the submodules) without an apply, with one notification per release, and
   the next run tries again.
4. The apply worked and the release changed extension code (``gnome-extensions/``, hyperdock included): the
   notification says it takes effect after the next login, because GNOME Shell on Wayland loads extension code only
   at login.

Module releases (hyperdock) arrive with the umbrella's release: the umbrella pins each submodule to a commit, so a
release is the tested set. Options (``[modules.autoupdate]``): ``channel`` ``"release"`` (default), ``"main"``
or ``"off"``; ``mode`` ``"auto-apply"`` (default) or ``"notify"``; ``interval`` how often (``"hourly"``,
``"daily"`` (default), ``"weekly"``, or a number with ``min``, ``h``, ``d`` or ``w``, at least 30 min).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ubuntu_tweaks import journal, runlock
from ubuntu_tweaks.errors import ExitCode
from ubuntu_tweaks.module_script import Finding, Module, ModuleError, read_text_or_none, state_dir, write_file
from ubuntu_tweaks.process import CommandError, Process
from ubuntu_tweaks.user_units import TimerUnits, UserTimer

STATE_FILE = "autoupdate.json"
CHANNELS = ("release", "main", "off")
MODES = ("auto-apply", "notify")
KNOWN_OPTIONS = ("channel", "mode", "interval")
KEYWORD_INTERVALS = {"hourly": "1h", "daily": "1d", "weekly": "1w"}
INTERVAL = re.compile(r"(\d+)(min|h|d|w)")
UNIT_SECONDS = {"min": 60, "h": 3600, "d": 86400, "w": 604800}
MIN_INTERVAL_SECONDS = 1800
MAX_JITTER_SECONDS = 900
RELEASE_TAG = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
EXTENSIONS_DIR = "gnome-extensions"
GIT_TIMEOUT_SECONDS = 120

type Json = str | list[str] | dict[str, Json]


@dataclass(frozen=True)
class Settings:
    channel: str = "release"
    mode: str = "auto-apply"
    interval: str = "1d"


def interval_seconds(interval: str) -> int:
    found = INTERVAL.fullmatch(interval)
    if found is None:
        raise ModuleError(f"[modules.autoupdate] interval {interval!r} is not a number with min, h, d or w")
    return int(found[1]) * UNIT_SECONDS[found[2]]


def jitter_seconds(interval: str) -> int:
    """The timer's ``RandomizedDelaySec``, and the slack a tick allows itself: the timer fires one interval after
    the last start, but the last look was recorded a little after that start."""
    return min(interval_seconds(interval) // 10, MAX_JITTER_SECONDS)


def parse_interval(value: object) -> str:
    text = KEYWORD_INTERVALS.get(value, value) if isinstance(value, str) else value
    found = INTERVAL.fullmatch(text) if isinstance(text, str) else None
    if found is None or interval_seconds(text) < MIN_INTERVAL_SECONDS:
        raise ModuleError(
            f"[modules.autoupdate] interval must be hourly, daily, weekly or a number with min, h, d or w "
            f"(at least 30min), got {value!r}"
        )
    return str(text)


def parse_settings(options: Mapping[str, object]) -> Settings:
    unknown = sorted(set(options) - set(KNOWN_OPTIONS))
    if unknown:
        raise ModuleError(
            f"[modules.autoupdate] unknown option(s) {', '.join(unknown)}; known: {', '.join(KNOWN_OPTIONS)}"
        )
    channel = options.get("channel", "release")
    if channel not in CHANNELS:
        raise ModuleError(f"[modules.autoupdate] channel must be one of {', '.join(CHANNELS)}, got {channel!r}")
    mode = options.get("mode", "auto-apply")
    if mode not in MODES:
        raise ModuleError(f"[modules.autoupdate] mode must be one of {', '.join(MODES)}, got {mode!r}")
    return Settings(str(channel), str(mode), parse_interval(options.get("interval", "daily")))


def release_key(tag: str) -> tuple[int, int, int] | None:
    found = RELEASE_TAG.fullmatch(tag)
    return (int(found[1]), int(found[2]), int(found[3])) if found else None


@dataclass(frozen=True)
class Target:
    name: str  # "v1.4.0" or "main@1a2b3c4"
    commit: str


@dataclass(frozen=True)
class Failures:
    """What one finished apply failed or could not run, from its journal."""

    run: str
    keys: frozenset[str]


@dataclass(frozen=True)
class Pending:
    """An update that has begun and not ended. It is written before the checkout moves: a run that is killed after the
    merge would otherwise find ``HEAD`` containing the release and call it up to date, and a half-updated submodule
    would keep the checkout 'dirty' for good."""

    start: str  # HEAD it started from: where an undo goes back to
    target: Target
    before: Failures | None  # the journal before the update; the apply overwrites it, so it is kept here

    def as_json(self) -> dict[str, Json]:
        document: dict[str, Json] = {"from": self.start, "target": self.target.name, "commit": self.target.commit}
        if self.before is not None:
            document["before"] = {"run": self.before.run, "failed": sorted(self.before.keys)}
        return document

    @classmethod
    def parse(cls, raw: object) -> Pending | None:
        if not isinstance(raw, dict):
            return None
        start, name, commit = raw.get("from"), raw.get("target"), raw.get("commit")
        if not (isinstance(start, str) and isinstance(name, str) and isinstance(commit, str)):
            return None
        before = None
        recorded = raw.get("before")
        if isinstance(recorded, dict):
            run, failed = recorded.get("run"), recorded.get("failed")
            if isinstance(run, str) and isinstance(failed, list) and all(isinstance(key, str) for key in failed):
                before = Failures(run, frozenset(failed))
        return cls(start, Target(name, commit), before)


class Updater:
    """One ``run``: look, decide, maybe apply, maybe undo. ``process`` runs git, notify-send and the apply."""

    def __init__(self, checkout: Path, process: Process, home: Path, env: Mapping[str, str]) -> None:
        self._checkout = checkout
        self._process = process
        self._state_path = state_dir(home, env) / STATE_FILE
        self._journal_path = journal.journal_path(env, home)
        self._lock_path = self._journal_path.with_name(runlock.LOCK_NAME)

    # ---- helpers ----

    def _git(self, *arguments: str) -> tuple[int, str]:
        result = self._process.query(["git", *arguments], timeout=GIT_TIMEOUT_SECONDS, cwd=self._checkout)
        return result.returncode, result.stdout.strip()

    def _git_run(self, *arguments: str) -> None:
        self._process.execute(["git", *arguments], cwd=self._checkout)

    def _head(self) -> str:
        code, head = self._git("rev-parse", "HEAD")
        if code != 0:
            raise ModuleError(f"{self._checkout}: git rev-parse HEAD failed")
        return head

    def _apply(self) -> None:
        self._process.execute(
            [str(self._checkout / "bin/ubuntu-tweak"), "apply", "--commit", "--no-sudo", "--plain"], cwd=self._checkout
        )

    def _failures(self, since: float = 0.0) -> Failures | None:
        """What the last finished apply failed or could not run (``None``: no such journal, or the last run started
        before ``since``: it is not the apply that was just started)."""
        run = journal.previous(self._journal_path)
        if run is None or not run.finished or run.started < since:
            return None
        return Failures(run.id, frozenset(entry.key for entry in run.entries if entry.status in ("failed", "blocked")))

    def _only_known_failures(self, before: Failures | None, error: CommandError, since: float) -> bool:
        """The apply started at ``since`` exited 7 and what it failed is a subset of what the machine failed before
        this update."""
        if before is None or error.returncode != int(ExitCode.PARTIAL):
            return False
        after = self._failures(since)
        return after is not None and after.run != before.run and after.keys <= before.keys

    @staticmethod
    def _say(text: str) -> None:
        print(f"autoupdate: {text}", flush=True)

    @staticmethod
    def _now() -> str:
        return datetime.now().astimezone().isoformat()

    @contextmanager
    def _exclusive(self) -> Iterator[bool]:
        """The apply lock, held for the block (``False``: another apply or update has it, and the run goes no further).
        The child apply the block starts goes on under it (``runlock.HELD_ENV``)."""
        stack = ExitStack()
        try:
            stack.enter_context(runlock.held(self._lock_path))
        except runlock.Busy:
            self._say("another ubuntu-tweak apply or update is running: trying again at the next run")
            yield False
            return
        with stack:
            yield True

    # ---- the state file ----

    def _load(self) -> tuple[dict[str, str], Pending | None]:
        text = read_text_or_none(self._state_path)
        try:
            loaded = json.loads(text) if text else {}
        except ValueError:
            return {}, None
        if not isinstance(loaded, dict):
            return {}, None
        entries = {key: value for key, value in loaded.items() if isinstance(value, str)}
        return entries, Pending.parse(loaded.get("pending"))

    def _state(self) -> dict[str, str]:
        return self._load()[0]

    def _pending(self) -> Pending | None:
        return self._load()[1]

    def _save(self, state: Mapping[str, str], pending: Pending | None) -> None:
        document: dict[str, Json] = {**state}
        if pending is not None:
            document["pending"] = pending.as_json()
        write_file(self._state_path, json.dumps(document, sort_keys=True) + "\n", 0o600)

    @staticmethod
    def _changed(state: Mapping[str, str], entries: Mapping[str, str | None]) -> dict[str, str]:
        """``state`` with ``entries`` applied (``None`` drops a key)."""
        changed = {key: value for key, value in state.items() if key not in entries}
        changed.update({key: value for key, value in entries.items() if value is not None})
        return changed

    def _remember(self, **entries: str | None) -> None:
        """Merge into the state file; an update's marker stays. The file is written as a whole, so it is only
        written under the lock: when another run holds it (an update, with its marker in the file) the note is not
        made, and the next run makes it again."""
        try:
            with runlock.held(self._lock_path):
                state, pending = self._load()
                self._save(self._changed(state, entries), pending)
        except runlock.Busy:
            pass

    def _looked(self) -> None:
        """Origin was asked and the run reached a conclusion: what ``interval`` counts from. A run that ends with "try
        again at the next run" (offline, a failed download, a busy lock) has not looked."""
        self._remember(checked_at=self._now())

    def _begin(self, pending: Pending) -> None:
        self._save(self._state(), pending)

    def _settle(self, **entries: str | None) -> None:
        """The update ended, whichever way: its outcome and the end of its marker in one write."""
        self._save(self._changed(self._state(), entries), None)

    def _notify(self, title: str, body: str) -> None:
        sent = self._process.query(
            ["notify-send", "--app-name=ubuntu-tweak", "--icon=software-update-available", "--", title, body]
        )
        if not sent.ok:
            self._say(f"no desktop notification ({sent.stderr.strip() or 'notify-send failed'}): {title}: {body}")

    # ---- what the remote has ----

    def newest(self, channel: str) -> Target | None:
        """The newest release tag or the tip of ``main`` on ``origin``; ``None`` when there is none or it is
        unreachable (the caller says which)."""
        if channel == "main":
            code, out = self._git("ls-remote", "origin", "refs/heads/main")
            commit = out.split()[0] if code == 0 and out else ""
            return Target(f"main@{commit[:7]}", commit) if commit else None
        code, out = self._git("ls-remote", "--tags", "origin")
        if code != 0:
            return None
        commits: dict[str, str] = {}
        keys: dict[str, tuple[int, int, int]] = {}
        for line in out.splitlines():
            commit, _, ref = line.partition("\t")
            if not ref.startswith("refs/tags/"):
                continue
            name = ref[len("refs/tags/") :]
            peeled = name.endswith("^{}")
            name = name.removesuffix("^{}")
            key = release_key(name)
            if key is not None and (peeled or name not in commits):
                commits[name] = commit  # the peeled line is the commit an annotated tag points at
                keys[name] = key
        if not commits:
            return None
        best = max(commits, key=keys.__getitem__)
        return Target(best, commits[best])

    def version(self) -> str | None:
        code, described = self._git("describe", "--tags", "--always")
        return described if code == 0 and described else None

    def _reachable(self) -> bool:
        return self._git("ls-remote", "--exit-code", "origin", "HEAD")[0] == 0

    def _has_object(self, commit: str) -> bool:
        return self._git("cat-file", "-e", f"{commit}^{{commit}}")[0] == 0

    def fetch_if_missing(self, commit: str) -> bool:
        """The commit is in the repository, downloaded now when it was not (``False``: the download failed)."""
        if self._has_object(commit):
            return True
        try:
            self._git_run("fetch", "--tags", "--quiet", "origin")
        except CommandError as error:
            self._say(f"fetching {commit[:7]} failed ({error}): trying again at the next run")
            return False
        return self._has_object(commit)

    def contains(self, commit: str) -> bool:
        """``HEAD`` has ``commit`` in its history (a commit that is not downloaded yet cannot be in it)."""
        return self._has_object(commit) and self._git("merge-base", "--is-ancestor", commit, "HEAD")[0] == 0

    # ---- the run ----

    def run(self, channel: str, mode: str, *, dry_run: bool = False, interval: str | None = None) -> int:
        """``interval``: the timer's own, so a tick that finds origin was asked less than that ago does nothing."""
        if channel == "off":
            self._say("channel is off: nothing to do")
            return 0
        if not (self._checkout / ".git").exists():
            self._say(f"{self._checkout} is not a git checkout: nothing to update")
            return 0
        pending = self._pending()
        if pending is not None:
            if dry_run:
                self._say(f"would finish the update to {pending.target.name} that an earlier run did not end")
                return 0
            finished = self._finish_interrupted()
            if finished is not None:
                return finished
        if interval is not None and not dry_run and self._asked_recently(interval):
            return 0
        head = self._head()
        target = self.newest(channel)
        if target is None:
            reason = (
                "origin is unreachable (offline?): trying again at the next run"
                if not self._reachable()
                else ("no release tag vX.Y.Z on origin yet" if channel == "release" else "origin has no main branch")
            )
            self._say(reason)
            return 0
        if target.commit != head and not dry_run and not self.fetch_if_missing(target.commit):
            return 0  # a download that failed is not a look: the next tick tries again
        if target.commit == head or self.contains(target.commit):
            if not dry_run:
                self._looked()
            self._say(f"up to date ({target.name} is in this checkout)")
            return 0
        state = self._state()
        if dry_run:
            self._say(f"would update to {target.name} ({mode})")
            return 0
        if mode == "notify":
            self._looked()
            if state.get("notified") != target.name:
                self._notify(
                    f"ubuntu-tweaks {target.name} is available",
                    f"Install it with {self._checkout}/modules/autoupdate/autoupdate run --channel {channel} --mode auto-apply",
                )
                self._remember(notified=target.name)
                self._say(f"{target.name} is available: notified once")
            else:
                self._say(f"{target.name} is available (already notified)")
            return 0
        if state.get("failed") == target.name:
            self._looked()
            self._say(f"{target.name} failed to apply here earlier and was rolled back; waiting for a newer one")
            return 0
        return self._update(target)

    def _asked_recently(self, interval: str) -> bool:
        """Origin was asked less than ``interval`` ago (a little less is enough: see ``jitter_seconds``)."""
        recorded = self._state().get("checked_at")
        try:
            age = (datetime.now().astimezone() - datetime.fromisoformat(recorded)).total_seconds() if recorded else None
        except (ValueError, TypeError):
            age = None
        if age is None or not 0 <= age < interval_seconds(interval) - jitter_seconds(interval):
            return False
        self._say(f"origin was asked {int(age // 60)} min ago and the interval is {interval}: nothing to do now")
        return True

    def _finish_interrupted(self) -> int | None:
        """An earlier run ended without ending its update: finish it before anything else looks at the checkout (the
        release is merged or about to be: the same steps, the same judgement). ``None``: nothing is left to end, the
        run goes on and decides afresh."""
        with self._exclusive() as held:
            if not held:
                return 0
            pending = self._pending()  # read again under the lock: the run that wrote it may have ended it by now
            if pending is None:
                return None
            name = pending.target.name
            head = self._head()
            if head == pending.target.commit:
                self._say(f"finishing the update to {name} that an earlier run did not end")
                return self._carry_out(pending)
            if head == pending.start:
                # the merge never happened, or an undo got as far as the reset: only the submodules may be off their pins
                try:
                    self._git_run("submodule", "update", "--init", "--recursive")
                except CommandError as error:
                    self._say(
                        f"the submodules of {head[:7]} could not be put back ({error}): trying again at the next run"
                    )
                    return 1
                self._say(f"the update to {name} that an earlier run began did not get past {head[:7]}: looking again")
            else:
                self._say(
                    f"the update to {name} that an earlier run began left the checkout on {head[:7]}, "
                    f"not on {pending.start[:7]} or {pending.target.commit[:7]}: leaving it alone"
                )
            self._settle(checked_at=None)  # the run that looked never finished: its look does not count
            return None

    def _update(self, target: Target) -> int:
        with self._exclusive() as held:
            if not held:
                return 0
            self._looked()
            head = self._head()  # read again under the lock: what is decided on is what is changed
            if self.contains(target.commit):
                self._say(f"up to date ({target.name} is in this checkout)")
                return 0
            if self._git("status", "--porcelain", "--untracked-files=no")[1]:
                self._say(f"the checkout {self._checkout} has local changes: not touching it ({target.name} waits)")
                return 0
            if self._git("merge-base", "--is-ancestor", head, target.commit)[0] != 0:
                self._say(f"this checkout has commits {target.name} lacks: not moving it (a fast-forward only)")
                return 0
            pending = Pending(head, target, self._failures())
            self._begin(pending)
            self._say(f"updating {head[:7]} -> {target.name}")
            return self._carry_out(pending)

    def _carry_out(self, pending: Pending) -> int:
        """Merge, submodules, apply, judge. Every way out but a kill ends the marker; a kill leaves it."""
        target = pending.target
        extensions = self._changed_extensions(pending.start, target.commit)
        try:
            self._git_run("merge", "--ff-only", "--quiet", target.commit)
        except CommandError as error:
            if self._git("rev-parse", "HEAD")[1] == pending.start:
                self._say(
                    f"merging {target.name} failed ({error}): the checkout is untouched, trying again at the next run"
                )
                self._settle()
                return 0
            return self._put_back(pending, error)
        try:
            self._git_run("submodule", "update", "--init", "--recursive")
        except CommandError as error:
            return self._put_back(pending, error)
        launched = time.time()
        try:
            self._apply()
        except CommandError as error:
            if not self._only_known_failures(pending.before, error, launched):
                return self._roll_back(pending, error)
            self._say(f"{target.name} applied; the actions that still fail are the ones that failed before it")
        self._settle(applied=target.name, at=self._now(), failed=None, notified=None, stalled=None)
        if extensions:
            self._notify(
                f"ubuntu-tweaks updated to {target.name}",
                f"Extension code changed ({', '.join(extensions)}): it takes effect after you log out and back in "
                f"(GNOME Shell on Wayland loads extension code only at login). "
                f"Расширение вступит в силу после перелогина.",
            )
            self._say(f"updated to {target.name}; extensions {', '.join(extensions)} take effect after the next login")
        else:
            self._notify(f"ubuntu-tweaks updated to {target.name}", "Applied; no re-login needed.")
            self._say(f"updated to {target.name}; no re-login needed")
        return 0

    def _changed_extensions(self, before: str, after: str) -> list[str]:
        code, out = self._git("diff", "--name-only", before, after, "--", EXTENSIONS_DIR)
        if code != 0:
            return []
        names = {line.split("/")[1] for line in out.splitlines() if line.count("/") >= 1}
        return sorted(names)

    def _restore(self, start: str) -> CommandError | None:
        """The checkout back on ``start``, the submodules on its pins (``None``), or what stopped it. ``--keep``: a
        reset that would overwrite a local edit refuses instead of losing it."""
        try:
            self._git_run("reset", "--keep", "--quiet", start)
            self._git_run("submodule", "update", "--init", "--recursive")
        except CommandError as broken:
            return broken
        return None

    def _put_back(self, pending: Pending, error: CommandError) -> int:
        """The merge or the submodule update failed after the checkout moved: nothing was applied, so nothing is
        applied now. Not the release's fault: it is tried again, and notified about once."""
        target = pending.target
        broken = self._restore(pending.start)
        if broken is not None:
            # the marker stays: the next run finishes the update (the submodule fetch may work then) or tries again
            self._say(f"ROLLBACK FAILED ({broken}): the checkout {self._checkout} needs a look by hand")
            return 1
        self._say(f"{target.name} could not be put in place ({error}); back on {pending.start[:7]}, nothing applied")
        if self._state().get("stalled") != target.name:
            self._notify(
                f"ubuntu-tweaks {target.name} could not be installed",
                "It could not be put in place; nothing was applied. It will be tried again at the next run. "
                "See the autoupdate log.",
            )
        self._settle(stalled=target.name)
        return 1

    def _roll_back(self, pending: Pending, error: CommandError) -> int:
        """The release's own apply failed: undo it. The release is remembered as failed once the previous version
        proved good again; when that one fails too, the machine is the problem and the next run tries again."""
        target = pending.target
        self._say(f"{target.name} did not apply ({error}); going back to {pending.start[:7]}")
        broken = self._restore(pending.start)
        if broken is not None:
            self._say(f"ROLLBACK FAILED ({broken}): the checkout {self._checkout} needs a look by hand")
            self._settle(failed=target.name)
            return 1
        launched = time.time()
        try:
            self._apply()
            again = "the previous version is applied again"
            previous_ok = True
        except CommandError as stuck:
            previous_ok = self._only_known_failures(pending.before, stuck, launched)
            again = (
                f"the previous version is applied again; it only fails what failed before the update ({stuck})"
                if previous_ok
                else f"applying the previous version again also failed ({stuck})"
            )
        if previous_ok:
            self._settle(failed=target.name)
        else:
            self._settle()
        retry = "" if previous_ok else " It will be tried again at the next run."
        self._say(f"rolled back to {pending.start[:7]}: {again}")
        self._notify(
            f"ubuntu-tweaks {target.name} was rolled back",
            f"It did not apply; {again}.{retry} See the autoupdate log.",
        )
        return 1


class AutoUpdate(Module):
    name = "autoupdate"

    def __init__(
        self,
        home: Path,
        process: Process,
        options: Mapping[str, object],
        *,
        checkout: Path,
        env: Mapping[str, str],
    ) -> None:
        self._process = process
        self._settings = parse_settings(options)
        self._checkout = checkout
        self._timer = UserTimer(home, process, "autoupdate")
        self._updater = Updater(checkout, process, home, env)

    def units(self) -> TimerUnits | None:
        settings = self._settings
        if settings.channel == "off":
            return None
        script = self._checkout / "modules/autoupdate/autoupdate"
        return TimerUnits(
            name="autoupdate",
            description="ubuntu-tweak autoupdate: follow the umbrella's releases",
            # the interval is on the command line because the service sees no profile: a login starts the timer
            # (OnStartupSec) however long ago the last look was, and the run itself keeps the interval
            command=(
                str(script),
                "run",
                "--channel",
                settings.channel,
                "--mode",
                settings.mode,
                "--interval",
                settings.interval,
            ),
            # a oneshot has no start timeout by default: a stalled fetch would keep the unit "activating" for good
            # and the timer would never fire again
            service=("TimeoutStartSec=1h",),
            schedule=(
                "OnStartupSec=10min",  # not in the middle of logging in
                f"OnUnitActiveSec={settings.interval}",
                f"RandomizedDelaySec={jitter_seconds(settings.interval)}s",
            ),
        )

    def findings(self) -> list[Finding]:
        found = self._timer.findings(self.units())
        settings = self._settings
        described = (
            "off: the timer is removed"
            if settings.channel == "off"
            else (f"channel {settings.channel}, mode {settings.mode}, every {settings.interval}")
        )
        version = self._updater.version()
        found.append(Finding(True, "updates", described + (f"; this checkout is {version}" if version else "")))
        return found

    def plan(self) -> list[str]:
        return self._timer.plan(self.units())

    def apply(self) -> None:
        self._timer.apply(self.units())

    def run(self, channel: str, mode: str, *, dry_run: bool, interval: str | None = None) -> int:
        return self._updater.run(channel, mode, dry_run=dry_run, interval=interval)
