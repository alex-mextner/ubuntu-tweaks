"""The directories of the user's own tools, put on ``PATH`` when the process that started ``ubuntu-tweak`` lacks them.

Accessed via: ``cli._run`` calls ``add_user_tool_dirs(os.environ, Path.home())`` before anything is planned, so the
planners' probes (``uv --version``) and every module script and step command the run starts inherit the result.

Why: the ``autoheal`` unit runs at login and as a missed timer run, i.e. within a second of the user's systemd manager
starting after a boot, before the desktop session has handed its ``PATH`` to the manager. The manager then still has
systemd's default ``PATH`` (``/usr/local/sbin`` ... ``/bin``), without ``~/.local/bin``, Homebrew or ``~/.bun/bin``:
``uv``, ``npm`` and ``bun`` look not installed, their package actions are blocked and the run ends with exit code 7.
The same holds for a cron job or a non-interactive ssh command.

Assumptions: only a directory that exists and belongs to the user is added (a machine without Homebrew gets no
Homebrew entries; a prefix owned by another account is not trusted), only one
that is not on ``PATH`` already (a directory the caller placed keeps its position), and the added ones go in front in
the order a login shell puts them (``~/.local/bin`` first), which is what ``shell-rc`` writes for a user shell.
Nothing else of the environment is read or changed. A process running as root is left alone (see ``add_user_tool_dirs``).

Public API: ``user_tool_dirs(home) -> list[Path]``, ``add_user_tool_dirs(environ, home) -> None``.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import MutableMapping
from pathlib import Path

from ubuntu_tweaks.steps import DEFAULT_BREW_PREFIX


def user_tool_dirs(home: Path) -> list[Path]:
    """Where a user-level package manager or the tools it installs live, first match first."""
    brew = Path(DEFAULT_BREW_PREFIX)
    return [home / ".local/bin", home / ".cargo/bin", brew / "bin", brew / "sbin", home / ".bun/bin"]


def _spelled(entry: str) -> str:
    """``entry`` without repeated or trailing slashes, and nothing else: ``a/../b`` is not ``b`` when ``a`` is missing
    or a symlink, so two spellings are the same directory only when they differ in slashes alone."""
    return re.sub("/+", "/", entry).rstrip("/") or "/"


def _usable(path: Path, euid: int) -> bool:
    """Whether ``path`` is a directory this user owns and nobody else can write: one owned by another account (a
    Homebrew prefix of a second user) or open to every account could hold a ``git`` that another account planted. Group
    write is allowed: with a private group per user (Ubuntu's default umask 002) every home directory has it. A directory
    that cannot be examined is not usable.
    ``os.stat``, not ``Path.is_dir``: before Python 3.14 the latter raises on a parent the user cannot search."""
    try:
        found = os.stat(path)
    except OSError:
        return False
    return stat.S_ISDIR(found.st_mode) and found.st_uid == euid and not found.st_mode & stat.S_IWOTH


def add_user_tool_dirs(environ: MutableMapping[str, str], home: Path) -> None:
    """Put every existing directory of ``user_tool_dirs`` that ``environ['PATH']`` lacks in front of it.

    Nothing is done as root: these directories belong to the user (Homebrew's prefix is chowned to them), so in front of
    root's trusted ``PATH`` they would let any user-level process plant a ``git`` that root then runs. Only directories
    the user owns are added, for the same reason. An absent ``PATH``
    starts from ``os.defpath``, the lookup the process had without it; entries already there are kept as they are."""
    euid = os.geteuid()
    if euid == 0:
        return
    current = environ.get("PATH", os.defpath).split(os.pathsep)
    present = {_spelled(entry) for entry in current if entry}
    missing = [str(path) for path in user_tool_dirs(home) if _usable(path, euid) and _spelled(str(path)) not in present]
    if missing:
        environ["PATH"] = os.pathsep.join([*missing, *current])
