"""``ubuntu-tweak env-check``: exit 0 when this process runs in the account's own environment, else 8. Read-only.

Accessed via: ``bin/ubuntu-tweak env-check``; the autoheal unit runs it as ``ExecStartPre`` so a polluted systemd user
environment fails the unit before any planning.

The check is the one every commit command already runs (``env_guard``: ``cli._run`` calls it for any command that
declares ``mutating``); this command only gives it a name of its own. The dconf database check of
``env_guard.dconf_write_problem`` is part of it, because the unit will write settings.
Public API: ``register``, ``run``.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex

from ubuntu_tweaks import env_guard
from ubuntu_tweaks.commands._support import say
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.errors import ExitCode
from ubuntu_tweaks.process import CommandError
from ubuntu_tweaks.process import run as run_command


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "env-check", help="exit 8 unless HOME, XDG_* and the dconf database are the account's own (read-only)"
    )
    parser.set_defaults(handler=run, mutating=True, standalone=True)


def _manager_listing() -> str | None:
    """``systemctl --user show-environment``, or ``None`` when there is no user manager to ask (scratch, CI)."""
    try:
        return run_command(["systemctl", "--user", "show-environment"], capture=True, timeout=20)
    except (CommandError, OSError):
        return None


def _repair_advice(found: list[str]) -> str:
    """The command that puts the user manager right: the variables with one correct value are set to it (never left
    unset: a service started without ``XDG_RUNTIME_DIR`` loses its Wayland socket and its bus), the others unset."""
    names = sorted({match.group(1) for item in found if (match := re.search(r"\b([A-Z][A-Z0-9_]+)=", item))})
    uid, home = os.getuid(), env_guard.account_home()
    correct = {
        "HOME": str(home),
        "XDG_RUNTIME_DIR": f"/run/user/{uid}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus",
    }
    setting = [f"{name}={correct[name]}" for name in names if name in correct]
    unsetting = [name for name in names if name not in correct]
    commands = []
    if setting:
        commands.append(shlex.join(["systemctl", "--user", "set-environment", *setting]))
    if unsetting:
        commands.append(shlex.join(["systemctl", "--user", "unset-environment", *unsetting]))
    return "; ".join(commands)


def run(ctx: Context | None, args: argparse.Namespace) -> int:
    env_guard.require_dconf_write_target(via_cli=True)
    scratch = env_guard.scratch_session()
    listing = None if scratch else _manager_listing()
    if listing is None and not scratch and os.environ.get(env_guard.UNATTENDED_ENV) == "1":
        # inside the unit HOME / XDG_* are pinned: the manager's own environment is the only place pollution shows
        raise env_guard.EnvironmentUnsafe("cannot read `systemctl --user show-environment`: the manager is unchecked")
    manager = env_guard.manager_problems(listing) if listing is not None else []
    steering = [] if scratch else env_guard.steering_problems()
    if manager or steering:
        detail = "\n  - ".join([*manager, *steering])
        # in the message, not `fix`: the plain output the unit's journal gets has no fix line
        raise env_guard.EnvironmentUnsafe(
            f"this unit's or the systemd user manager's environment is not the account's own:\n  - {detail}\n"
            f"put it right with: {_repair_advice([*manager, *steering])}"
        )
    if env_guard.problems():  # only the declared scratch override gets here
        say(
            "manual",
            f"{env_guard.ALLOW_ENV}=1: this is NOT the account's own environment; writes stay out of the real settings",
        )
        return int(ExitCode.OK)
    say("ok", f"environment is the account's own (home {env_guard.account_home()})")
    return int(ExitCode.OK)
