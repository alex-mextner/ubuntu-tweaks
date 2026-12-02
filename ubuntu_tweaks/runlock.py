"""The one lock that keeps two ``apply --commit`` runs, or an apply and an update of the checkout, apart.

Accessed via: ``reconcile.apply`` (every ``--commit``: ``apply``, ``init``, and the child ``apply`` that ``update``,
``finish`` and ``autoupdate`` start) and the ``autoupdate`` module's updater, which holds it while it moves the
checkout and while its child ``apply`` runs.

Why: two applies write dconf and ``run-journal.json`` at once, a ``git merge`` replaces the code under a running
apply, and a run that reads the journal to decide what an update broke must not read another run's.

Assumptions:

- ``flock`` on ``<state>/ubuntu-tweaks/apply.lock`` (the file is never deleted: removing a lock file races). The kernel
  drops the lock when the process ends, however it ends, so a killed run never leaves it behind.
- A process that holds the lock starts children (``autoupdate`` runs ``apply --commit``). The child cannot take a lock
  its parent holds, so ``held`` exports ``HELD_ENV`` (the lock's path) while it is held: a child that finds the
  lock busy *and* that variable naming the same file (compared by identity, not by spelling: a child that
  mis-spells the path would fail every unattended update) goes on without taking it. A stale variable (the parent is
  gone) does no harm: the lock is then free and the child takes it itself.

Public API:

- ``LOCK_NAME``: the file name, next to the run journal.
- ``Busy``: another process holds the lock (an ``UbuntuTweakError``: exit 1 with the message).
- ``held(path, blocking=False)``: context manager. ``blocking`` waits for the holder, otherwise ``Busy`` is raised at
  once.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ubuntu_tweaks.errors import UbuntuTweakError

LOCK_NAME = "apply.lock"
HELD_ENV = "UBUNTU_TWEAK_APPLY_LOCK"


class Busy(UbuntuTweakError):
    """Another ``ubuntu-tweak apply`` (or the updater) holds the lock."""


def _covered(path: Path) -> bool:
    """An ancestor that holds this very lock says so in ``HELD_ENV``."""
    claimed = os.environ.get(HELD_ENV)
    if not claimed:
        return False
    try:
        return os.path.samefile(claimed, path)
    except OSError:
        return False


def _take(fd: int, path: Path, *, blocking: bool) -> bool:
    """``True``: this process holds the lock now. ``False``: the lock is busy and an ancestor that holds it says so
    (``HELD_ENV``), so this process is covered by it."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if _covered(path):
            return False
        if not blocking:
            raise Busy(
                f"another ubuntu-tweak apply is running (lock {path}); run this again when it has finished"
            ) from None
        fcntl.flock(fd, fcntl.LOCK_EX)
    return True


@contextmanager
def held(path: Path, blocking: bool = False) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        if not _take(fd, path, blocking=blocking):
            yield
            return
        earlier = os.environ.get(HELD_ENV)
        os.environ[HELD_ENV] = str(path)
        try:
            yield
        finally:
            if earlier is None:
                os.environ.pop(HELD_ENV, None)
            else:
                os.environ[HELD_ENV] = earlier
    finally:
        os.close(fd)  # closing the descriptor releases the flock
