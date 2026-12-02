"""The environment sanity gate: a command that changes the machine must run in the account's own environment.

Accessed via: ``cli._run`` (every command with a commit word, before anything is planned), ``commands.env_check``
(the ``ExecStartPre`` of the autoheal unit), ``settings.GioBackend.write`` / ``reset`` (``dconf_write_problem``).

Why: on 2026-11-02 the daily autoheal ran with ``HOME`` and ``XDG_*`` pointing into the deleted temporary directory
of a nested test shell (the systemd user manager had inherited them). ``Gio.Settings`` read the empty dconf database
under that ``XDG_CONFIG_HOME`` but wrote through the real session bus to the real dconf service, so each "single-item
edit" of ``enabled-extensions`` replaced the whole real list. A process whose home, XDG directories, dconf database
or session bus are not the account's cannot know what the real settings hold, so it must not write any.

Rules (``problems``; the account home is the passwd database's ``pw_dir``, never ``$HOME``):

- ``HOME`` resolves to the passwd home.
- ``XDG_CONFIG_HOME`` / ``XDG_DATA_HOME`` / ``XDG_CACHE_HOME`` / ``XDG_STATE_HOME``, when set, are absolute, inside the
  passwd home, and exist (a temporary directory is named as such).
- ``XDG_RUNTIME_DIR``, when set, is ``/run/user/<uid>`` and exists.
- ``DBUS_SESSION_BUS_ADDRESS``, when set, is ``unix:path=`` under ``/run/user/<uid>`` or ``unix:runtime=yes``: an abstract
  socket, another transport or a path elsewhere is a bus whose dconf service is not the session's.
- (``dconf_write_problem``, also part of ``enforce``) the user dconf database the environment resolves to
  (``DCONF_PROFILE``, then ``XDG_CONFIG_HOME``) is ``<passwd home>/.config/dconf/user``: the one the session's dconf
  service writes. This assumes the default layout (no session-wide ``XDG_CONFIG_HOME`` elsewhere): an account that moves
  it gets exit 8 from every commit command rather than a write into the wrong database. Skipped for
  ``GSETTINGS_BACKEND=memory``, the scratch backend of tests, except for commands that write with the ``dconf`` tool
  (``via_cli=True``: ``env-check``, ``restore-keys``), which ignores ``GSETTINGS_BACKEND``.
- A symlinked ``~/.cache`` or ``~/.config`` is fine: an XDG directory counts as inside the home when either its
  literal path or its resolved path is.

An unset variable is not a problem: its default is derived from the passwd home.

Override: ``UBUNTU_TWEAK_ALLOW_FOREIGN_ENV=1`` lets a test or a scratch session (``scripts/integration.sh``) run
against its own temporary environment. It never reaches the real settings: ``require_dconf_write_target`` still refuses
unless ``override_covers_write``: the memory backend, or a private bus together with a scratch dconf profile whose ``user-db`` is not named ``user``
(whatever environment the service the bus starts has, it can never write the account's own ``user`` file then).
``key_backup`` keeps the backups of an overridden run under ``UBUNTU_TWEAK_KEY_BACKUP_DIR`` or that environment's own
state directory, and refuses the account's real store. It is
never honored when ``UBUNTU_TWEAK_UNATTENDED=1``, which the autoheal unit sets: an unattended run cannot be talked
past the gate by a polluted manager environment.

Public API: ``manager_problems(listing, *, home=None, uid=None)`` (the same rules for ``systemctl --user show-environment``),
``steering_problems(env=None, *, home=None)`` (``UBUNTU_TWEAK_PROFILE`` / ``UBUNTU_TWEAKS_DIR`` name a directory in the home),
``ALLOW_ENV``, ``UNATTENDED_ENV``, ``EnvironmentUnsafe`` (exit 8), ``account_home() -> Path``,
``problems(env=None, *, home=None, uid=None) -> list[str]``, ``override_honored(env=None) -> bool``,
``enforce(*, mutating, env=None, stream=None) -> None`` (raise for a mutating command, print the warning for a
read-only one), ``dconf_user_db(env=None, home=None) -> Path``, ``dconf_write_problem(env=None, home=None) -> str | None``
and ``require_dconf_write_target(env=None) -> None``.
"""

from __future__ import annotations

import os
import pwd
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TextIO

from ubuntu_tweaks.errors import ExitCode, UbuntuTweakError
from ubuntu_tweaks.systemd_env import parse_show_environment

ALLOW_ENV = "UBUNTU_TWEAK_ALLOW_FOREIGN_ENV"
UNATTENDED_ENV = "UBUNTU_TWEAK_UNATTENDED"

_XDG_DIRS = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")
_TEMP_ROOTS = ("/tmp", "/var/tmp", "/dev/shm")
_PROFILE_DIR = Path("/etc/dconf/profile")
_FIX = "run it from your normal desktop session (or the autoheal unit), not from a shell with a temporary HOME/XDG_*"


class EnvironmentUnsafe(UbuntuTweakError):
    """The process environment is not the account's own: nothing may be written."""

    exit_code = ExitCode.ENVIRONMENT
    fix = _FIX


def account_home() -> Path:
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError as error:
        raise EnvironmentUnsafe(
            f"uid {os.getuid()} has no entry in the passwd database, so its home is unknown"
        ) from error


def _real(path: str | Path) -> str:
    return os.path.realpath(path)


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _is_temporary(path: str) -> bool:
    return any(_inside(path, root) for root in _TEMP_ROOTS)


_XDG_DEFAULTS = {
    "XDG_CONFIG_HOME": ".config",
    "XDG_DATA_HOME": ".local/share",
    "XDG_CACHE_HOME": ".cache",
    "XDG_STATE_HOME": ".local/state",
}


def _dir_problem(name: str, value: str, allowed: str, *, exact: bool, literal_home: str | None = None) -> str | None:
    if not os.path.isabs(value):
        return f"{name}={value!r} is not an absolute path"
    resolved = _real(value)
    inside = resolved == allowed if exact else _inside(resolved, allowed)
    if not inside and literal_home is not None:  # ~/.cache -> elsewhere: the variable still names a path of the home
        inside = _inside(os.path.normpath(value), literal_home)
    if not inside:
        kind = "a temporary directory" if _is_temporary(resolved) else "outside the account"
        want = allowed if exact else f"inside {allowed}"
        return f"{name}={value} is {kind} (expected {want})"
    if not os.path.isdir(resolved):
        default = _XDG_DEFAULTS.get(name)
        if (
            default is not None
            and literal_home is not None
            and os.path.normpath(value) == os.path.join(literal_home, default)
        ):
            return None  # the standard directory, not created yet (the unit pins it; a fresh account has no ~/.cache)
        return f"{name}={value} does not exist"
    return None


def problems(env: Mapping[str, str] | None = None, *, home: Path | None = None, uid: int | None = None) -> list[str]:
    environment = os.environ if env is None else env
    account_literal = home if home is not None else account_home()
    account = _real(account_literal)
    user = os.getuid() if uid is None else uid
    runtime = f"/run/user/{user}"
    found: list[str] = []
    value = environment.get("HOME")
    if value is not None and (not value or _real(value) != account):
        found.append(f"HOME={value!r} is not the account's home {account} (the passwd database)")
    checks = [(name, account, False) for name in _XDG_DIRS] + [("XDG_RUNTIME_DIR", runtime, True)]
    for name, allowed, exact in checks:
        value = environment.get(name)
        literal = None if exact else os.path.normpath(account_literal)
        problem = _dir_problem(name, value, allowed, exact=exact, literal_home=literal) if value else None
        if problem is not None:
            found.append(problem)
    found.extend(_bus_problems(environment.get("DBUS_SESSION_BUS_ADDRESS", ""), runtime))
    return found


def _bus_problems(bus: str, runtime: str) -> list[str]:
    """Only the session's own socket is accepted: ``unix:path=`` under the runtime directory or ``unix:runtime=yes``.
    An abstract socket, another transport or a path elsewhere is a bus whose dconf service is not the session's."""
    found: list[str] = []
    for part in filter(None, bus.split(";")):
        fields = part.split(":", 1)[1].split(",") if part.startswith("unix:") else []
        paths = [field.removeprefix("path=") for field in fields if field.startswith("path=")]
        if "runtime=yes" in fields and not paths:
            continue
        if paths and all(_inside(_real(path), runtime) for path in paths):
            continue
        found.append(f"DBUS_SESSION_BUS_ADDRESS={part} is not the session bus socket under {runtime}")
    return found


def reaches_real_dconf(env: Mapping[str, str] | None = None, *, via_cli: bool = False) -> bool:
    """Whether a write from this environment goes to the session's own dconf service: not on Gio's in-memory backend
    (the ``dconf`` tool ignores it: ``via_cli``), and over the session bus (unset: the default one) rather than a
    private one."""
    environment = os.environ if env is None else env
    if environment.get("GSETTINGS_BACKEND") == "memory" and not via_cli:
        return False
    runtime = f"/run/user/{os.getuid()}"
    bus = environment.get("DBUS_SESSION_BUS_ADDRESS", "")
    if not bus:  # GDBus then falls back to $XDG_RUNTIME_DIR/bus
        return environment.get("XDG_RUNTIME_DIR", runtime) == runtime
    return not _bus_problems(bus, runtime)


_STEERING_DIRS = ("UBUNTU_TWEAK_PROFILE", "UBUNTU_TWEAKS_DIR")


def steering_problems(env: Mapping[str, str] | None = None, *, home: Path | None = None) -> list[str]:
    """``UBUNTU_TWEAK_PROFILE`` / ``UBUNTU_TWEAKS_DIR`` choose what an unattended run applies and from where: set, they
    must name an existing directory inside the account's home (a leaked scratch profile or a deleted worktree must not
    steer the autoheal unit; a profile in a custom place under ``~`` keeps working)."""
    environment = os.environ if env is None else env
    account = os.path.realpath(home if home is not None else account_home())
    found: list[str] = []
    for name in _STEERING_DIRS:
        value = environment.get(name)
        if not value:
            continue
        expanded = os.path.expanduser(value)
        resolved = os.path.realpath(expanded)
        literal = os.path.normpath(expanded)
        inside = _inside(resolved, account) or _inside(
            literal, os.path.normpath(home if home is not None else account_home())
        )
        if not inside or not os.path.isdir(resolved):
            found.append(f"{name}={value} is not an existing directory inside {account}")
    return found


def manager_problems(listing: str, *, home: Path | None = None, uid: int | None = None) -> list[str]:
    """Problems in ``systemctl --user show-environment`` (the environment the session's dconf service and every unit
    inherit): a ``HOME`` / runtime directory that is not the account's, or an ``XDG_CONFIG_HOME`` other than
    ``~/.config``, which moves the database the service writes away from the one this engine reads and checks."""
    environment = parse_show_environment(listing)
    account = home if home is not None else account_home()
    found = [
        f"the systemd user manager's {item}"
        for item in [*problems(environment, home=account, uid=uid), *steering_problems(environment, home=account)]
    ]
    config = environment.get("XDG_CONFIG_HOME")
    if config and os.path.realpath(config) != os.path.realpath(account / ".config"):
        found.append(
            f"the systemd user manager's XDG_CONFIG_HOME={config}: the session's dconf service writes its database "
            f"there, not {account / '.config'}, which is where this engine reads and checks it"
        )
    for name in ("XDG_DATA_HOME", "XDG_STATE_HOME"):  # the unit pins these two to their defaults
        value = environment.get(name)
        default = account / _XDG_DEFAULTS[name]
        if value and os.path.realpath(value) != os.path.realpath(default):
            found.append(
                f"the systemd user manager's {name}={value}: the shell and interactive runs use it, the unit pins {default}"
            )
    return found


def override_honored(env: Mapping[str, str] | None = None) -> bool:
    environment = os.environ if env is None else env
    return environment.get(ALLOW_ENV) == "1" and environment.get(UNATTENDED_ENV) != "1"


def _profile_user_db_name(environment: Mapping[str, str]) -> str | None:
    """The ``user-db:`` name of the dconf profile the environment selects, or ``None`` when it cannot be read."""
    profile = environment.get("DCONF_PROFILE")
    if profile:
        source = Path(profile) if os.path.isabs(profile) else _PROFILE_DIR / profile
    else:
        source = _PROFILE_DIR / "user"
    try:
        lines = source.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        return None
    except OSError:
        # no profile file: dconf's built-in "user-db:user", also for a profile that is explicitly named "user"
        return None if profile and profile != "user" else "user"
    for line in lines:
        text = line.partition("#")[0].strip()  # dconf cuts a line at its first '#'
        if text:
            return text.removeprefix("user-db:") if text.startswith("user-db:") else None
    return None


def dconf_user_db(env: Mapping[str, str] | None = None, home: Path | None = None) -> Path | None:
    """The user dconf database a reader in ``env`` would open; ``None`` when the profile has no user database."""
    environment = os.environ if env is None else env
    name = _profile_user_db_name(environment)
    if name is None:
        return None
    base = environment.get("HOME") or str(home if home is not None else account_home())  # GLib prefers $HOME
    user_dir = environment.get("DCONF_USER_CONFIG_DIR")  # dconf: a directory relative to the home, instead of the above
    if user_dir:
        return Path(base) / user_dir / name
    config = environment.get("XDG_CONFIG_HOME") or str(Path(base) / ".config")
    return Path(config) / "dconf" / name


def dconf_write_problem(
    env: Mapping[str, str] | None = None, home: Path | None = None, *, via_cli: bool = False
) -> str | None:
    environment = os.environ if env is None else env
    if environment.get("GSETTINGS_BACKEND") == "memory" and not via_cli:
        return None
    account = home if home is not None else account_home()
    expected = account / ".config/dconf/user"
    actual = dconf_user_db(environment, account)
    if actual is None:
        return f"the dconf profile ({environment.get('DCONF_PROFILE') or 'user'}) selects no readable user database"
    if _real(actual) != _real(expected):
        return (
            f"this process would read the dconf database {actual} but the session's dconf service writes {expected}: "
            "a read-modify-write of a list setting would replace the real list from a stale or empty copy"
        )
    return None


def override_covers_write(env: Mapping[str, str] | None = None, *, via_cli: bool = False) -> bool:
    """Whether the scratch override lets a write through: Gio's memory backend writes nowhere; a private bus only when
    the scratch dconf profile names a user database other than ``user`` (a private bus next to ``user-db:user`` is the
    incident again whenever the service the bus starts has the real HOME: it writes the real file)."""
    if not override_honored(env) or reaches_real_dconf(env, via_cli=via_cli):
        return False
    environment = os.environ if env is None else env
    if environment.get("GSETTINGS_BACKEND") == "memory" and not via_cli:
        return True
    # the client writes through /ca/desrt/dconf/Writer/<name>: whatever environment the service the private bus starts
    # has, a writer not named "user" can never be the account's own ~/.config/dconf/user
    return _profile_user_db_name(environment) not in (None, "user")


def scratch_session(env: Mapping[str, str] | None = None) -> bool:
    """The override is on AND this environment is not the account's own: a declared scratch session. An exported
    override in a clean environment is no scratch session (it changes nothing: the ordinary rules apply)."""
    if not override_honored(env):
        return False
    try:
        return bool(problems(env)) or dconf_write_problem(env, via_cli=True) is not None
    except EnvironmentUnsafe:
        return True


def require_dconf_write_target(env: Mapping[str, str] | None = None, *, via_cli: bool = False) -> None:
    """Raise unless a write goes to the database the session reads. The override (tests, scratch sessions) only
    counts when ``override_covers_write``: nothing it covers can reach the session's own dconf database. A scratch
    session whose write is not covered never writes (it would be the incident again, with a warning)."""
    if override_covers_write(env, via_cli=via_cli):
        return
    if scratch_session(env):
        raise EnvironmentUnsafe(
            "refusing to write settings: the scratch override is on and this is not the account's own environment, "
            "but the write is not confined to a scratch dconf (Gio's memory backend, or a private bus with a "
            "user-db that is not named user): it could reach the session's own dconf database"
        )
    problem = dconf_write_problem(env, via_cli=via_cli)
    if problem is not None:
        raise EnvironmentUnsafe(f"refusing to write settings: {problem}")


def _loud(found: list[str]) -> str:
    lines = ["WARNING: this is not the account's own environment; settings read here are NOT the real ones:"]
    lines += [f"  - {item}" for item in found]
    lines.append("A command with --commit would refuse to run (exit 8).")
    return "\n".join(lines)


def enforce(*, mutating: bool, env: Mapping[str, str] | None = None, stream: TextIO | None = None) -> None:
    try:
        found = problems(env)
        database = dconf_write_problem(env)
    except EnvironmentUnsafe as error:  # no passwd entry for this uid
        if mutating and not override_honored(env):
            raise
        found, database = [str(error)], None
    if database is not None:
        found.append(database)
    if not found:
        return
    out = stream if stream is not None else sys.stderr
    if not mutating:
        if not override_honored(env):  # a declared scratch session already knows its settings are not the real ones
            print(_loud(found), file=out)
        return
    if override_honored(env):
        # no settings write could succeed otherwise: stop before anything is planned. Any writer counts, not only Gio:
        # a migration's `dconf load` ignores GSETTINGS_BACKEND
        require_dconf_write_target(env, via_cli=True)
        print(f"WARNING: {ALLOW_ENV}=1 overrides the environment check:\n  - " + "\n  - ".join(found), file=out)
        return
    detail = "\n  - ".join(found)
    raise EnvironmentUnsafe(
        f"refusing to change anything: this process is not running in the account's own environment:\n  - {detail}"
    )
