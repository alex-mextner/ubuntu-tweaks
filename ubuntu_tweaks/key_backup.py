"""Backups of list-valued dconf keys, taken before the engine replaces them, and the plan to put them back.

Accessed via: ``settings.GioBackend.write`` / ``reset`` (``record``, before any array-typed key changes) and
``commands.restore_keys`` (``last_run``, ``run_entries``, ``find_run``, ``mark_restore``).

Why: a list setting such as ``enabled-extensions`` is replaced as a whole, so a wrong write loses every other item
(the 2026-11-02 autoheal incident). The value before the write is the only thing that can undo it, and dconf keeps no
history.

Layout: ``<account home>/.local/state/ubuntu-tweaks/key-backups/<UTC time>-<pid>/<NNN>-<key>.dconf``, one directory per
process run and one file per write in order. The location comes from the passwd database, never from ``$HOME`` or
``$XDG_STATE_HOME`` (a polluted environment must not redirect the safety net); ``UBUNTU_TWEAK_KEY_BACKUP_DIR`` is the
test seam and counts only when ``env_guard.override_honored``, which also moves the default into that environment's
own state directory. A file reads like ``dconf dump`` output under header
comments::

    # ubuntu-tweak key backup: the value before a write
    # key: /org/gnome/shell/enabled-extensions
    # state: set
    [org/gnome/shell]
    enabled-extensions=['a@b', 'c@d']

``# state: unset`` (no section) records that the key had no user value. A backup that cannot be written is an error:
the caller must not change the key.

A run made by ``restore-keys`` carries a ``.restore`` marker file: ``--last`` skips such runs, so repeating a restore
(or retrying one that failed half way) always works from the run that was actually wrong, never from the values the
restore itself replaced; ``--run <name>`` picks any run, which is how a restore is undone.

Public API: ``BACKUP_DIR_ENV``, ``Entry(key, state, value, file)``, ``backup_root(env=None) -> Path``,
``record(key, value, *, root=None, now=None) -> Path`` (``value`` is GVariant text, ``None`` for unset),
``hold(run)`` (never prune that run in this process), ``new_run()`` (the next record starts a new run directory; at most ``KEEP_RUNS`` runs are kept, the oldest pruned when a run starts),
``mark_restore(*, root=None, now=None)`` (mark the current run as made by ``restore-keys``),
``is_restore(run) -> bool``, ``find_run(name, root=None) -> Path | None``,
``run_entries(run) -> list[Entry]`` (per key of one run, the file written first: the value from before that run),
``last_run(root=None) -> Path | None`` (newest run that is not a restore), ``entries_of(run) -> list[Entry]`` (every
readable backup of one run directory, in order), ``runs(root=None) -> list[Path]`` (newest first).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ubuntu_tweaks import env_guard, sessionlog
from ubuntu_tweaks.errors import UbuntuTweakError

BACKUP_DIR_ENV = "UBUNTU_TWEAK_KEY_BACKUP_DIR"
_RELATIVE = Path(".local/state/ubuntu-tweaks/key-backups")
RESTORE_MARKER = ".restore"
KEEP_RUNS = 50
_RUN_NAME = re.compile(r"\d{8}T\d{12}Z-\d+(\.\d+)?")
_run_dir: Path | None = None
_held: set[Path] = set()


class BackupError(UbuntuTweakError):
    """The previous value of a key could not be saved, so the key must not be changed."""


@dataclass(frozen=True)
class Entry:
    key: str
    state: str  # "set" or "unset"
    value: str | None
    file: Path


def _refuse_real_store(path: Path) -> Path:
    real = os.path.realpath(env_guard.account_home() / _RELATIVE)
    resolved = os.path.realpath(path)
    if resolved == real or resolved.startswith(real + os.sep):
        raise BackupError(
            f"a scratch session ({env_guard.ALLOW_ENV}=1) would back up into the account's real key backups "
            f"({real}): point {BACKUP_DIR_ENV} somewhere else"
        )
    return path


def backup_root(env: Mapping[str, str] | None = None) -> Path:
    environment = os.environ if env is None else env
    if env_guard.scratch_session(environment):
        override = environment.get(BACKUP_DIR_ENV)
        if override:
            return _refuse_real_store(Path(override))
        # a declared scratch session: its backups hold ITS database's values, never to be offered for the real keys
        state = environment.get("XDG_STATE_HOME") or str(
            Path(environment.get("HOME") or env_guard.account_home()) / ".local/state"
        )
        return _refuse_real_store(Path(state) / "ubuntu-tweaks/key-backups")
    return env_guard.account_home() / _RELATIVE


def runs(root: Path | None = None) -> list[Path]:
    base = root if root is not None else backup_root()
    if not base.is_dir():
        return []
    return sorted((path for path in base.glob("*") if path.is_dir() and _RUN_NAME.fullmatch(path.name)), reverse=True)


def new_run() -> None:
    """The next ``record`` starts a new run directory (a process makes one; tests and ``restore-keys`` start another)."""
    global _run_dir
    _run_dir = None
    _held.clear()


def _prune(root: Path) -> None:
    """Keep the newest ``KEEP_RUNS`` runs (room for the run about to start) plus the newest run that is not a restore
    (what ``--last`` needs); a run being restored is held by ``hold``."""
    found = runs(root)
    keep = set(found[: KEEP_RUNS - 1])
    newest_original = next((run for run in found if not is_restore(run) and entries_of(run)), None)
    if newest_original is not None:
        keep.add(newest_original)
    for old in found:
        if old not in keep and old not in _held:
            shutil.rmtree(old, ignore_errors=True)


def hold(run: Path) -> None:
    """Never prune ``run`` in this process (the run ``restore-keys`` is restoring, until it has finished)."""
    _held.add(run)


def _slug(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", key.strip("/"))


def _current_run(root: Path, now: datetime) -> Path:
    global _run_dir
    if _run_dir is None or _run_dir.parent != root:
        base = f"{now.astimezone(UTC).strftime('%Y%m%dT%H%M%S%fZ')}-{os.getpid()}"
        candidate, counter = root / base, 0
        while candidate.exists():  # a reused pid within the same second, or a second run of one process (tests)
            counter += 1
            candidate = root / f"{base}.{counter}"
        _run_dir = candidate
        _prune(root)
    return _run_dir


def record(key: str, value: str | None, *, root: Path | None = None, now: datetime | None = None) -> Path:
    """Save ``value`` (GVariant text; ``None`` = the key had no user value) as the state of ``key`` before a write."""
    moment = now if now is not None else datetime.now(UTC)
    directory = _current_run(root if root is not None else backup_root(), moment)
    section, _, name = key.rpartition("/")
    lines = ["# ubuntu-tweak key backup: the value before a write", f"# key: {key}"]
    lines.append("# state: unset" if value is None else "# state: set")
    if value is not None:
        lines += [f"[{section.strip('/')}]", f"{name}={value}"]
    try:
        directory.mkdir(parents=True, exist_ok=True)
        sequence = sum(1 for _ in directory.glob("*.dconf")) + 1
        target = directory / f"{sequence:03d}-{_slug(key)}.dconf"
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as error:
        raise BackupError(f"cannot back up {key} before changing it: {error}") from error
    sessionlog.note("key-backup", f"{key} -> {target}")
    print(f"ubuntu-tweak: backed up {key} to {target}", file=sys.stderr)
    return target


def mark_restore(*, root: Path | None = None, now: datetime | None = None) -> None:
    moment = now if now is not None else datetime.now(UTC)
    directory = _current_run(root if root is not None else backup_root(), moment)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / RESTORE_MARKER).write_text("made by restore-keys\n", encoding="utf-8")
    except OSError as error:
        raise BackupError(f"cannot mark {directory} as a restore run: {error}") from error


def is_restore(run: Path) -> bool:
    return (run / RESTORE_MARKER).exists()


def find_run(name: str, root: Path | None = None) -> Path | None:
    return next((run for run in runs(root) if run.name == name), None)


def _parse(file: Path) -> Entry | None:
    key = state = None
    value = None
    try:
        lines = file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    for line in lines:
        if line.startswith("# key: "):
            key = line.removeprefix("# key: ")
        elif line.startswith("# state: "):
            state = line.removeprefix("# state: ")
        elif key is not None and not line.startswith(("#", "[")) and line.startswith(key.rpartition("/")[2] + "="):
            value = line.partition("=")[2]
    if key is None or state not in {"set", "unset"} or (state == "set" and value is None):
        return None
    return Entry(key, state, value, file)


def entries_of(run: Path) -> list[Entry]:
    """Every readable backup of one run directory, in the order they were taken."""
    parsed = (_parse(file) for file in sorted(run.glob("*.dconf")))
    return [entry for entry in parsed if entry is not None]


def run_entries(run: Path) -> list[Entry]:
    first: dict[str, Entry] = {}
    for entry in entries_of(run):
        first.setdefault(entry.key, entry)
    return list(first.values())


def last_run(root: Path | None = None) -> Path | None:
    """The newest run that is not a restore and holds a readable backup (an empty directory is what a failed write
    leaves behind and must not hide an older run)."""
    return next((run for run in runs(root) if not is_restore(run) and entries_of(run)), None)
