"""The graphical-session variables a ``finish`` step needs to open a window, taken from the user's systemd manager.

Accessed via: ``commands/finish.py`` (``run`` puts the result into its own environment, which every step command and the
child ``apply`` inherit).

Why: a shell that was started before the graphical login (a tmux server started at boot, an SSH session, a cron job)
has no ``DISPLAY`` / ``WAYLAND_DISPLAY``, so a step that opens a browser or a login window fails there, often without
a word (``xdg-open`` with its output discarded, a script that exits "no graphical session"). The user's systemd
manager knows the session: ``systemctl --user show-environment`` lists them.

Assumptions: the listing is parsed by ``systemd_env`` (quoted values decoded).
Nothing is overridden: a variable the caller already has stays as it is, and when the caller already has
a display nothing is read at all. When ``systemctl`` is missing, fails, or its answer holds no display, the
environment is returned unchanged (never an exception: a headless machine is a valid place to run ``finish``).

Public API: ``GRAPHICAL_VARIABLES``, ``with_graphical_session(environ, process) -> dict[str, str]``.
"""

from __future__ import annotations

from collections.abc import Mapping

from ubuntu_tweaks.process import Process
from ubuntu_tweaks.systemd_env import parse_show_environment

DISPLAY_VARIABLES = ("WAYLAND_DISPLAY", "DISPLAY")
GRAPHICAL_VARIABLES = (*DISPLAY_VARIABLES, "XAUTHORITY", "XDG_SESSION_TYPE", "XDG_RUNTIME_DIR")  # wayland-0 lives in it
SHOW_ENVIRONMENT = ("systemctl", "--user", "show-environment")
SYSTEMCTL_TIMEOUT_SECONDS = 10.0


def _manager_environment(process: Process) -> dict[str, str]:
    """``NAME=value`` lines of ``systemctl --user show-environment`` (a value that systemd quotes is decoded)."""
    result = process.query(SHOW_ENVIRONMENT, timeout=SYSTEMCTL_TIMEOUT_SECONDS)
    if not result.ok:
        return {}
    return parse_show_environment(result.stdout)


def with_graphical_session(environ: Mapping[str, str], process: Process) -> dict[str, str]:
    """``environ`` plus the graphical-session variables of the user's systemd manager, when ``environ`` has no display
    of its own and the manager has one. A variable already in ``environ`` is never replaced."""
    result = dict(environ)
    if any(result.get(name) for name in DISPLAY_VARIABLES):
        return result
    manager = _manager_environment(process)
    if not any(name in manager for name in DISPLAY_VARIABLES):
        return result
    for name in GRAPHICAL_VARIABLES:
        if name in manager and not result.get(name):
            result[name] = manager[name]
    return result
