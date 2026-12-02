"""A ``Runner`` that runs read-only probe commands on another machine over ``ssh``.

Accessed via: ``commands/show.py --ssh HOST``. Nothing is installed or copied to the remote machine: the
command line of each probe (``dconf dump /``, ``cat``, ``timedatectl show``, ...) is sent as one ssh
command and its stdout comes back. Authentication is whatever ``ssh`` does non-interactively
(``BatchMode=yes``: keys and agent only, never a password prompt).

Public API: ``ssh_runner(target, options=()) -> SshRunner`` (a ``Runner`` that also keeps ``last_error``, the stderr
of its most recent failed probe); ``target_host(target)`` (the host part, used as
the report label); ``validate_target``. ``options`` are ``-o KEY=VALUE`` pairs given as ``KEY=VALUE``.
"""

from __future__ import annotations

import shlex
import subprocess
from collections.abc import Sequence

from ubuntu_tweaks.errors import ConfigError
from ubuntu_tweaks.show.values import visible

_TIMEOUT = 60
_MAX_ERROR = 300


def validate_target(target: str) -> str:
    if not target or target.startswith("-") or any(char.isspace() for char in target):
        raise ConfigError(f"invalid --ssh target {target!r}: expected [user@]host")
    return target


def target_host(target: str) -> str:
    return validate_target(target).rsplit("@", 1)[-1]


class SshRunner:
    """Callable ``Runner``; after a failed probe ``last_error`` says why (ssh's own stderr, one line)."""

    def __init__(self, target: str, base: Sequence[str]) -> None:
        self._target = target
        self._base = list(base)
        self.last_error = ""

    def __call__(self, argv: Sequence[str]) -> str | None:
        self.last_error = ""
        try:
            done = subprocess.run(
                [*self._base, self._target, shlex.join(argv)],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                errors="replace",
                timeout=_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            self.last_error = f"{type(error).__name__}: {error}"
            return None
        if done.returncode == 0:
            return done.stdout
        # the remote end controls this text (login banners, error messages): it is escaped and kept short
        self.last_error = (
            visible(" ".join((done.stderr or "").split()))[:_MAX_ERROR] or f"exit status {done.returncode}"
        )
        return None


def ssh_runner(target: str, options: Sequence[str] = ()) -> SshRunner:
    validate_target(target)
    for option in options:
        if "=" not in option or option.startswith("-"):
            raise ConfigError(f"invalid --ssh-option {option!r}: expected KEY=VALUE")
    base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    for option in options:
        base += ["-o", option]
    return SshRunner(target, base)
