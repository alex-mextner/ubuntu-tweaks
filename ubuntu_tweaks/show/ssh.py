"""A ``Runner`` that runs read-only probe commands on another machine over ``ssh``.

Accessed via: ``commands/show.py --ssh HOST``. Nothing is installed or copied to the remote machine: the
command line of each probe (``dconf dump /``, ``cat``, ``timedatectl show``, ...) is sent as one ssh
command and its stdout comes back. Authentication is whatever ``ssh`` does non-interactively
(``BatchMode=yes``: keys and agent only, never a password prompt).

Public API: ``ssh_runner(target, options=()) -> SshRunner`` (a ``Runner``; after a failed probe ``last_error``
holds why, e.g. ssh's ``Permission denied``); ``target_host(target)`` (the host part, used as the report label);
``validate_target``. ``options`` are ``-o KEY=VALUE`` pairs given as ``KEY=VALUE``.
"""

from __future__ import annotations

import shlex
import subprocess
from collections.abc import Sequence

from ubuntu_tweaks.errors import ConfigError
from ubuntu_tweaks.show.values import escape_controls

_TIMEOUT = 60
_MAX_ERROR = 300


def validate_target(target: str) -> str:
    if not target or target.startswith("-") or any(char.isspace() for char in target):
        raise ConfigError(f"invalid --ssh target {target!r}: expected [user@]host")
    return target


def target_host(target: str) -> str:
    return validate_target(target).rsplit("@", 1)[-1]


class SshRunner:
    """Runs argv on ``target`` over ssh; ``None`` when it fails, with the reason left in ``last_error``."""

    def __init__(self, target: str, options: Sequence[str]) -> None:
        self.target = target
        self.base = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        for option in options:
            self.base += ["-o", option]
        self.last_error = ""

    def __call__(self, argv: Sequence[str]) -> str | None:
        self.last_error = ""
        try:
            done = subprocess.run(
                [*self.base, self.target, shlex.join(argv)],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                errors="replace",
                timeout=_TIMEOUT,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self.last_error = f"no answer within {_TIMEOUT} s"
            return None
        except OSError as error:
            self.last_error = error.strerror or str(error)
            return None
        if done.returncode == 0:
            return done.stdout
        # the remote machine's stderr is untrusted text that ends up in our error message
        self.last_error = (
            escape_controls(" ".join((done.stderr or "").split()))[:_MAX_ERROR] or f"ssh exit {done.returncode}"
        )
        return None


def ssh_runner(target: str, options: Sequence[str] = ()) -> SshRunner:
    validate_target(target)
    for option in options:
        if "=" not in option or option.startswith("-"):
            raise ConfigError(f"invalid --ssh-option {option!r}: expected KEY=VALUE")
    return SshRunner(target, options)
