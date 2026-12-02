"""The directories of the user's own tools, put on ``PATH`` when the process that started ``ubuntu-tweak`` lacks them.

Accessed via: ``cli._run`` calls ``add_user_tool_dirs(os.environ, Path.home())`` before anything is planned, so the
planners' probes (``uv --version``) and every module script and step command the run starts inherit the result.

Why: the ``autoheal`` unit runs at login and as a missed timer run, i.e. within a second of the user's systemd manager
starting after a boot, before the desktop session has handed its ``PATH`` to the manager. The manager then still has
systemd's default ``PATH`` (``/usr/local/sbin`` ... ``/bin``), without ``~/.local/bin``, Homebrew or ``~/.bun/bin``:
``uv``, ``npm`` and ``bun`` look not installed, their package actions are blocked and the run ends with exit code 7.
The same holds for a cron job or a non-interactive ssh command.

Assumptions: only a directory that exists is added (a machine without Homebrew gets no Homebrew entries), only one
that is not on ``PATH`` already (a directory the caller placed keeps its position), and the added ones go in front in
the order a login shell puts them (``~/.local/bin`` first), which is what ``shell-rc`` writes for a user shell.
Nothing else of the environment is read or changed.

Public API: ``user_tool_dirs(home) -> list[Path]``, ``add_user_tool_dirs(environ, home) -> None``.
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from pathlib import Path

from ubuntu_tweaks.steps import DEFAULT_BREW_PREFIX


def user_tool_dirs(home: Path) -> list[Path]:
    """Where a user-level package manager or the tools it installs live, first match first."""
    brew = Path(DEFAULT_BREW_PREFIX)
    return [home / ".local/bin", home / ".cargo/bin", brew / "bin", brew / "sbin", home / ".bun/bin"]


def add_user_tool_dirs(environ: MutableMapping[str, str], home: Path) -> None:
    """Put every existing directory of ``user_tool_dirs`` that ``environ['PATH']`` lacks in front of it."""
    current = [entry for entry in environ.get("PATH", "").split(os.pathsep) if entry]
    present = {os.path.normpath(entry) for entry in current}
    missing = [str(path) for path in user_tool_dirs(home) if path.is_dir() and os.path.normpath(path) not in present]
    if missing:
        environ["PATH"] = os.pathsep.join([*missing, *current])
