"""Make shell-extension changes take effect in the running GNOME Shell, without a logout.

Accessed via: ``reconcile.apply`` (so ``apply``, ``init``, ``update`` and the ``autoheal`` timer, which all end in
``apply --commit``) calls ``sync`` once the plan ran and ``pending_shell_restart`` for the closing notes.

Why: on Wayland the Shell cannot restart, scans the extension directories once at login and imports every
extension module once per process. The permanent host extension ``shell-hot-reload@ubuntu-tweaks``
(``gnome-extensions/shell-hot-reload@ubuntu-tweaks``) drives the Shell's own ExtensionManager and exports a
private session-bus interface; this module is its client and the one place that decides what is told to the user.

Assumptions:

- The host owns ``org.ubuntu_tweaks.ShellHotReload`` on the session bus and exports ``Scan()``, ``Reload(uuid)`` and
  ``State(uuid)``, each answering one JSON string (the extension's header comment is the contract). It is loaded by the
  Shell at login: the first install of the host is the one login this feature costs, and the run says so.
- Which extensions are managed comes from the modules: the ``submodule`` / ``local`` modules' ``metadata.json``
  uuids and a ``builtin`` module's ``[extension] enable`` uuids, enabled ones only.
- With no host the engine still knows what needs a login: an extension directory with a file changed (ctime or
  mtime, as the host does) after the Shell started, and ``code_changed`` (a link was created or replaced).
- ``sync`` never raises for a host that is absent, old, or refuses: that becomes a ``LOGIN`` outcome with the exact
  reason. An extension the Shell holds in ``ERROR`` or ``OUT_OF_DATE``, or one the Shell skipped for a reason a login
  would not change, is a ``FAILED`` outcome with the Shell's message, reported by every ``sync`` until the Shell runs
  it; ``reconcile`` turns each into a ``Failure`` of the run (journal, summary, exit 7). An ``ERROR`` extension is
  reloaded when the host says ``retry`` (enabled, in ERROR, and the host's last load of it did not end in ERROR: it
  failed at login, or the Shell's own disable/enable broke a good one), then only when its files change (each reload
  keeps a copy of the code in memory). A locked screen postpones every load (``LATER``: not a failure, not a login). A host that was installed before the session started and is still not on the bus is one failure,
  named with ``gnome-extensions info`` as its fix; the other extensions wait for the login.
- The host's protocol is read first (a read-only property); ``Scan`` runs only when a managed extension is unknown to
  the Shell, and loads what is in the user's extensions directory and in the system ones the Shell itself reads.
- A host that does not answer in ``CALL_TIMEOUT_MS`` counts as gone for the rest of the run: what is known to be
  current stays so, a known failure stays a failure, the rest is reported as needing a login, instead of waiting behind
  a stuck reload.
- Package upgrades of the Shell, mutter or GJS are different: the running process keeps the replaced files and only a
  new session replaces them. ``pending_shell_restart`` reports it (from ``/proc/<pid>/maps``), nothing restarts it.

Public API:

- ``HOST_UUID``, ``BUS_NAME``, ``OBJECT_PATH``, ``INTERFACE``, ``PROTOCOL``.
- ``ExtensionInfo``, ``ScanReport``, ``ReloadReport``: the host's answers, parsed.
- ``HostUnavailable(reason)`` (``HostAbsent``: nobody owns the bus name), ``HostError``.
- ``BusHost(address=None)``: the real client (``protocol() / scan() / state(uuid) / reload(uuid)``).
- ``open_host() -> Host``: ``BusHost`` on the session bus (raises ``HostUnavailable``).
- ``managed(ctx) -> Managed(uuids, modules, host_enabled)``: what ``--only`` selects, and whether the host's own module
  is enabled whatever it selects.
- ``Status``, ``Outcome(uuid, status, detail)`` (``uuid`` ``None``: the code this run installed, no extension named),
  ``SyncResult(outcomes)``, ``sync(...)``, ``render(result)``, ``ShellExtensionFailure`` (the ``Action`` a failed outcome
  becomes in the run's ``Failure`` list).
- ``newest_change(directory)``, ``shell_process(proc, uid)``, ``pending_shell_restart(proc, uid) -> str | None``.
"""

from __future__ import annotations

import enum
import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ubuntu_tweaks import ui
from ubuntu_tweaks.actions import Action, Failure, Phase
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.errors import ConfigError
from ubuntu_tweaks.extension import extension_modules, user_extensions_dir
from ubuntu_tweaks.manifest import SourceKind, module_defaults

HOST_UUID = "shell-hot-reload@ubuntu-tweaks"
HOST_MODULE = "shell-hot-reload"
HOST_PATIENCE_SECONDS = 10  # how long a host that ran at login may take to own its bus name (a Shell still starting)
BUS_NAME = "org.ubuntu_tweaks.ShellHotReload"
OBJECT_PATH = "/org/ubuntu_tweaks/ShellHotReload"
INTERFACE = "org.ubuntu_tweaks.ShellHotReload1"
LOCKED_NAME = "org.ubuntu_tweaks.ShellHotReload.Locked"
PROTOCOL = 1
PROC = Path("/proc")  # a test points it elsewhere: nothing of the developer's machine is read
CALL_TIMEOUT_MS = 90_000  # a reload of a large extension (the dock) takes seconds on a loaded machine
CLOCK_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
UUID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]*$")  # the host's own rule (extension.js UUID_PATTERN)
IGNORED_DIRS = frozenset({"docs", "tests", "tools", "ci", "agents", "node_modules"})  # as in the host extension
MAX_DEPTH = 8
# the mapped files of a Shell process that mean "a package upgrade replaced what this process runs"
# (a file NAME: a deleted schema file inside a gnome-shell extension directory is not a Shell upgrade)
SHELL_LIBRARIES = re.compile(r"^(libmutter|libshell|libst-|libgvc|libgjs|libmozjs|libgnome-shell|gnome-shell)")


class HostUnavailable(Exception):
    """The host cannot be asked: no session bus, nobody owns its name, it is older than this checkout, or it did not
    answer in time. ``reason`` is what to tell the user."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class HostAbsent(HostUnavailable):
    """The session bus is there and nobody owns the host's name: the host is not loaded in this session."""


class HostError(Exception):
    """The host answered with an error (a reload it refused, or a Shell it cannot drive)."""


class HostLocked(HostError):
    """The host refused because the screen is locked: nothing is wrong, the call is made again after unlocking."""


@dataclass(frozen=True)
class ExtensionInfo:
    uuid: str
    known: bool
    state: str = ""
    enabled: bool = False
    version: int | str | None = None
    kind: str = ""
    path: str = ""
    error: str = ""
    errors: tuple[str, ...] = ()
    generation: int = 0
    stale: bool = False
    degraded: str | None = None  # why the host cannot reload (a Shell that renamed what it drives), else None
    locked: bool = False  # the screen is locked: the host loads nothing until it is unlocked
    retry: bool = False  # in ERROR, enabled, and the host's last load of it did not end in ERROR: one more try is due

    @classmethod
    def parse(cls, data: dict[str, object]) -> ExtensionInfo:
        errors = data.get("errors")
        degraded = data.get("degraded")
        return cls(
            uuid=str(data.get("uuid", "")),
            known=bool(data.get("known")),
            state=str(data.get("state", "")),
            enabled=bool(data.get("enabled")),
            version=data.get("version") if isinstance(data.get("version"), (int, str)) else None,
            kind=str(data.get("type", "")),
            path=str(data.get("path", "")),
            error=str(data.get("error", "")),
            errors=tuple(str(item) for item in errors) if isinstance(errors, list) else (),
            generation=int(data["generation"]) if isinstance(data.get("generation"), int) else 0,
            stale=bool(data.get("stale")),
            degraded=degraded if isinstance(degraded, str) else None,
            locked=data.get("locked") is True,
            retry=data.get("retry") is True,
        )

    @property
    def failure(self) -> str:
        return self.errors[-1] if self.errors else self.error or f"the Shell reports state {self.state or 'unknown'}"


@dataclass(frozen=True)
class ScanReport:
    added: tuple[ExtensionInfo, ...]
    skipped: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ReloadReport:
    action: str  # "reloaded" or "loaded"
    after: ExtensionInfo


class Host(Protocol):
    def protocol(self) -> int: ...

    def scan(self) -> ScanReport: ...

    def state(self, uuid: str) -> ExtensionInfo: ...

    def reload(self, uuid: str) -> ReloadReport: ...


def _object(text: str) -> dict[str, object]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise HostError(f"the host answered something that is not JSON: {error}") from error
    if not isinstance(data, dict):
        raise HostError("the host answered a JSON value that is not an object")
    return data


def _remote_text(message: str) -> str:
    """The text a remote error carries: ``GDBus.Error:<name>: <text>`` without its prefix."""
    if message.startswith("GDBus.Error:"):
        return message.partition(": ")[2] or message
    return message


class BusHost:
    """The host over the session bus. ``address`` defaults to ``$DBUS_SESSION_BUS_ADDRESS`` / the user bus."""

    def __init__(self, address: str | None = None) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        self._gio = Gio
        self._glib = GLib
        try:
            if address is None:
                self._connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            else:
                self._connection = Gio.DBusConnection.new_for_address_sync(
                    address,
                    Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                    None,
                    None,
                )
        except GLib.Error as error:
            raise HostUnavailable(f"no session bus to reach the running Shell ({error.message})") from error

    def _invoke(self, what: str, interface: str, method: str, parameters: object, reply_type: str) -> object:
        """``what`` names the call in a message (the property for ``Properties.Get``, else the method)."""
        Gio, GLib = self._gio, self._glib
        try:
            return self._connection.call_sync(
                BUS_NAME,
                OBJECT_PATH,
                interface,
                method,
                parameters,
                GLib.VariantType(reply_type),
                Gio.DBusCallFlags.NO_AUTO_START,
                CALL_TIMEOUT_MS,
                None,
            )
        except GLib.Error as error:
            dbus = Gio.dbus_error_quark()
            if error.matches(dbus, Gio.DBusError.SERVICE_UNKNOWN) or error.matches(
                dbus, Gio.DBusError.NAME_HAS_NO_OWNER
            ):
                raise HostAbsent(
                    f"{BUS_NAME} is not on the session bus: the host is not loaded in this session"
                ) from error
            if error.matches(dbus, Gio.DBusError.UNKNOWN_METHOD) or error.matches(dbus, Gio.DBusError.UNKNOWN_PROPERTY):
                raise HostUnavailable(
                    f"the running host does not answer {what}: an older host than this checkout, or one the Shell is just turning off"
                ) from error
            if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.TIMED_OUT) or error.matches(
                dbus, Gio.DBusError.NO_REPLY
            ):
                raise HostUnavailable(
                    f"the hot-reload host did not answer {what} within {CALL_TIMEOUT_MS // 1000} s"
                ) from error
            text = _remote_text(error.message)
            if error.message.startswith(f"GDBus.Error:{LOCKED_NAME}:"):
                raise HostLocked(text) from error
            raise HostError(text) from error

    def _call(self, method: str, *arguments: str) -> dict[str, object]:
        parameters = self._glib.Variant("(" + "s" * len(arguments) + ")", arguments) if arguments else None
        reply = self._invoke(method, INTERFACE, method, parameters, "(s)")
        return _object(reply.unpack()[0])  # type: ignore[attr-defined]

    def protocol(self) -> int:
        parameters = self._glib.Variant("(ss)", (INTERFACE, "Protocol"))
        reply = self._invoke("Protocol", "org.freedesktop.DBus.Properties", "Get", parameters, "(v)")
        value = reply.unpack()[0]  # type: ignore[attr-defined]
        return value if isinstance(value, int) else 0

    def scan(self) -> ScanReport:
        data = self._call("Scan")
        added = data.get("added")
        skipped = data.get("skipped")
        return ScanReport(
            added=tuple(ExtensionInfo.parse(item) for item in added if isinstance(item, dict))
            if isinstance(added, list)
            else (),
            skipped=tuple(
                (str(item.get("uuid", "")), str(item.get("reason", ""))) for item in skipped if isinstance(item, dict)
            )
            if isinstance(skipped, list)
            else (),
        )

    def state(self, uuid: str) -> ExtensionInfo:
        return ExtensionInfo.parse(self._call("State", uuid))

    def reload(self, uuid: str) -> ReloadReport:
        data = self._call("Reload", uuid)
        after = data.get("after")
        if not isinstance(after, dict):
            raise HostError(f"the host's Reload answer for {uuid} has no state")
        return ReloadReport(str(data.get("action", "reloaded")), ExtensionInfo.parse(after))


def open_host() -> Host:
    return BusHost()


@dataclass(frozen=True)
class Managed:
    """What the enabled modules put in the Shell: the extension uuids (the host first), the modules they come from and
    whether the host's own module is enabled."""

    uuids: tuple[str, ...]
    modules: frozenset[str]
    host_enabled: bool
    by_module: dict[str, tuple[str, ...]]  # the uuids each module puts in the Shell


def managed(ctx: Context) -> Managed:
    """Every enabled extension module, whatever ``--only`` selects: what is reloaded is decided by the files' times, not
    by what this run planned, so ``update --only X`` still brings in the code the pull changed elsewhere. Another
    module's unreadable ``metadata.json`` is not this run's business (a selected module's is, and the planners already
    refused it)."""
    manifests = ctx.manifests()
    config = ctx.profile.load_config(module_defaults(manifests))
    uuids: list[str] = []
    modules: set[str] = set()
    by_module: dict[str, tuple[str, ...]] = {}
    host_enabled = False
    for module in extension_modules(ctx):
        host_enabled = host_enabled or module.name == HOST_MODULE
        try:
            metadata = module.metadata()
        except ConfigError:
            if ctx.selects(module.name):
                raise
            continue
        if metadata is not None:
            modules.add(module.name)
            by_module[module.name] = (metadata.uuid,)
            if metadata.uuid not in uuids:
                uuids.append(metadata.uuid)
    for manifest in manifests:
        if (
            manifest.source.kind is SourceKind.BUILTIN
            and manifest.extension
            and manifest.extension.enable
            and config.module_enabled(manifest.name)
        ):
            modules.add(manifest.name)
            by_module[manifest.name] = tuple(manifest.extension.enable)
            uuids.extend(uuid for uuid in manifest.extension.enable if uuid not in uuids)
    uuids.sort(key=lambda uuid: uuid != HOST_UUID)
    return Managed(tuple(uuids), frozenset(modules), host_enabled, by_module)


class Status(enum.Enum):
    LOADED = "loaded"  # a directory the Shell had not seen is now loaded
    RELOADED = "reloaded"  # the new code, schemas and stylesheet are in the running Shell
    CURRENT = "current"
    LATER = "later"  # not done now and nothing is wrong: the screen is locked, run apply again after unlocking
    FAILED = "failed"  # the Shell holds it in ERROR / OUT_OF_DATE, or skipped it for a reason a login does not change
    LOGIN = "login"  # cannot be hot-loaded: needs the next login; ``detail`` is the exact reason


@dataclass(frozen=True)
class Outcome:
    uuid: str | None  # None: the extension code this run installed, no extension named
    status: Status
    detail: str = ""
    fix: str | None = None  # the command that can change a FAILED outcome (default: apply again)


@dataclass(frozen=True)
class SyncResult:
    outcomes: tuple[Outcome, ...] = ()

    def with_status(self, status: Status) -> list[Outcome]:
        return [outcome for outcome in self.outcomes if outcome.status is status]

    @property
    def failed(self) -> bool:
        return bool(self.with_status(Status.FAILED))


class ShellExtensionFailure(Action):
    """A failed extension as a member of the run's failures (it never runs: the Shell already refused it)."""

    phase = Phase.TOGGLE
    kind = "shell-extension"

    def __init__(self, uuid: str | None, detail: str) -> None:
        self.uuid = uuid
        self.detail = detail
        self.key = uuid

    def describe(self) -> str:
        return f"load {self.uuid or 'the extension code'} into the running Shell"

    def check(self) -> bool:
        return False

    def run(self) -> None:
        raise AssertionError("a ShellExtensionFailure only reports")


def running(result: SyncResult, uuids: Sequence[str]) -> bool:
    """Every one of ``uuids`` was loaded or reloaded by this sync and is ACTIVE: the replacement of something that was
    waiting for it really runs (an extension the Shell holds in ERROR is known to ``gnome-extensions`` all the same)."""
    by_uuid = {outcome.uuid: outcome for outcome in result.outcomes}
    return bool(uuids) and all(
        (found := by_uuid.get(uuid)) is not None
        and found.status in (Status.LOADED, Status.RELOADED)
        and found.detail.startswith("active")
        for uuid in uuids
    )


def failures(result: SyncResult) -> list[Failure]:
    return [
        Failure(
            ShellExtensionFailure(outcome.uuid, outcome.detail),
            outcome.detail,
            transient=False,
            attempts=1,
            fix=outcome.fix or "ubuntu-tweak apply --commit",
        )
        for outcome in result.with_status(Status.FAILED)
    ]


def newest_change(directory: Path) -> float:
    """The latest ctime/mtime (seconds) of ``directory`` itself (a relinked extension is a new link), and of any file
    or directory the Shell can load from it; the same rules as the host extension (hidden entries, ``*.md`` and
    docs/tests/tools/ci/agents/node_modules are not code). Known limit, shared with the host: a directory's own time
    counts (a deleted file is only seen that way), so a pull that replaces a top-level README also counts."""
    newest = 0.0
    try:
        link = directory.lstat()
        newest = max(link.st_ctime, link.st_mtime)
    except OSError:
        return newest

    def walk(path: Path, depth: int) -> None:
        nonlocal newest
        try:
            stat = path.stat()
            newest = max(newest, stat.st_ctime, stat.st_mtime)
            entries = list(path.iterdir())
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith(".") or entry.name.endswith(".md"):
                continue
            try:
                if entry.is_dir():
                    if entry.name not in IGNORED_DIRS and depth < MAX_DEPTH:
                        walk(entry, depth + 1)
                    continue
                stat = entry.stat()
            except OSError:
                continue
            newest = max(newest, stat.st_ctime, stat.st_mtime)

    walk(directory, 0)
    return newest


def system_extension_dirs(env: dict[str, str] | None = None) -> list[Path]:
    """The system directories the Shell loads extensions from (``$XDG_DATA_DIRS``), as the Shell reads them."""
    data_dirs = (os.environ if env is None else env).get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    return [Path(item) / "gnome-shell/extensions" for item in data_dirs.split(":") if item]


def shell_process(proc: Path, uid: int) -> int | None:
    """The pid of this user's ``gnome-shell`` (the compositor), from ``proc``; ``None`` outside a session."""
    try:
        entries = [entry for entry in proc.iterdir() if entry.name.isdigit()]
    except OSError:
        return None
    for entry in sorted(entries, key=lambda item: int(item.name)):
        try:
            # bytes: the kernel cuts comm at 15 bytes, which can split a multi-byte character of another process
            if (entry / "comm").read_bytes().strip() != b"gnome-shell":
                continue
            if entry.stat().st_uid != uid:
                continue
            cmdline = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"--headless" in cmdline or b"--nested" in cmdline:
            continue  # a nested test shell is not the session
        return int(entry.name)
    return None


def shell_started(proc: Path, pid: int) -> float | None:
    """Epoch seconds at which process ``pid`` started."""
    try:
        stat = (proc / str(pid) / "stat").read_text(encoding="utf-8")
        boot = next(
            int(line.split()[1])
            for line in (proc / "stat").read_text(encoding="utf-8").splitlines()
            if line.startswith("btime ")
        )
        ticks = int(stat[stat.rindex(")") + 2 :].split()[19])
    except (OSError, ValueError, StopIteration, IndexError):
        return None
    return boot + ticks / CLOCK_TICKS


def pending_shell_restart(proc: Path | None = None, uid: int | None = None) -> str | None:
    """A message when the running Shell still maps files a package upgrade replaced, else ``None``."""
    proc = proc or PROC
    pid = shell_process(proc, os.getuid() if uid is None else uid)
    if pid is None:
        return None
    try:
        lines = (proc / str(pid) / "maps").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    replaced: set[str] = set()
    for line in lines:
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and fields[5].endswith(" (deleted)"):
            name = Path(fields[5].removesuffix(" (deleted)")).name
            if SHELL_LIBRARIES.match(name):
                replaced.add(name)
    if not replaced:
        return None
    names = sorted(replaced)
    shown = ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
    return (
        f"A GNOME Shell / mutter package upgrade is installed but the running Shell (pid {pid}) still runs the old "
        f"files ({shown}). On Wayland the Shell is the compositor: it cannot be restarted in place without ending "
        "the session, so the upgrade takes effect at your next logout/login. ubuntu-tweak never restarts it for you."
    )


LOGIN_HEADING = "Log out and back in to load the code of:"
INSTALLED_CODE = "the extension code this run installed"
HOST_ABSENT = (
    "the hot-reload host ({host}) is not loaded in this session yet: GNOME Shell on Wayland reads new extension code "
    "only at login, so this one login also loads the host, and later updates need no logout"
)
LOCKED = "the screen is locked: the host loads nothing while it is, so this waits for the next apply after unlocking"
HOST_NOT_INSTALLED = (
    "the hot-reload host ({host}) is not installed yet (its module was not applied in full: a run with --only that "
    "leaves it out, or its link failed): run `ubuntu-tweak apply --commit` without --only, then log in once"
)
HOST_BROKEN_FOLLOWUP = (
    "the hot-reload host is not running in this session (see the failure above), so this code loads at the next login"
)
HOST_BROKEN = (
    "the hot-reload host ({host}) was installed before this session started and is still not running: it is turned off "
    "(disable-user-extensions), out of date for this Shell or in ERROR, and another login does not change that; see "
    "`gnome-extensions info {host}`"
)
HOST_OFF = (
    "the hot-reload host ({host}) is not in this session and this profile has its module switched off: enable the "
    "shell-hot-reload module, apply, and log in once; or log in now to load this code"
)


def sync(
    uuids: Sequence[str],
    *,
    code_changed: bool,
    opener: Callable[[], Host] | None = None,
    proc: Path | None = None,
    extensions_dir: Path | None = None,
    system_dirs: Sequence[Path] | None = None,
    host_enabled: bool = True,
    patience: float = HOST_PATIENCE_SECONDS,
    pause: Callable[[float], None] = time.sleep,
) -> SyncResult:
    """Bring ``uuids`` up to date in the running Shell, and report each one that changed or cannot.

    ``code_changed``: this run created or replaced the link of an extension module (without the host, that alone asks
    for a login even where no file is stale yet). ``host_enabled``: the profile has the host's module on. ``patience``:
    seconds a host that was installed before the session started may take to appear on the bus (a Shell still
    starting, or one that just turned the host on); ``pause`` sleeps one second of it."""
    login = _Login(uuids, code_changed, proc or PROC, _roots(extensions_dir, system_dirs))
    try:
        host, protocol = _connect(opener or open_host, login, host_enabled, patience, pause)
    except HostUnavailable as unavailable:
        return login.without_host(unavailable, host_enabled)
    except HostError as error:
        return login.without_host(HostUnavailable(f"the host did not answer: {error}"), host_enabled)
    if protocol != PROTOCOL:
        return login.without_host(
            HostUnavailable(
                f"the running host speaks protocol {protocol}, this checkout needs {PROTOCOL}; the host is loaded at login"
            ),
            host_enabled,
        )
    return _with_host(host, uuids, login)


def _connect(
    opener: Callable[[], Host], login: _Login, host_enabled: bool, patience: float, pause: Callable[[float], None]
) -> tuple[Host, int]:
    """The host and its protocol. A host that ran at login and is not on the bus yet is waited for: the Shell takes its
    bus name asynchronously after ``enable()``, and a run that starts with the session (autoheal) or that has just
    switched the host back on asks within milliseconds of it."""
    waited = 0.0
    while True:
        try:
            host = opener()
            return host, host.protocol()
        except HostAbsent:
            if waited >= patience or not (host_enabled and login.host_ran_at_login()):
                raise
            pause(1.0)
            waited += 1.0


def _roots(extensions_dir: Path | None, system_dirs: Sequence[Path] | None) -> list[Path]:
    system = system_dirs if system_dirs is not None else system_extension_dirs()
    return [extensions_dir or user_extensions_dir(), *system]


def _find(uuid: str, roots: Sequence[Path]) -> Path | None:
    return next((root / uuid for root in roots if (root / uuid).exists()), None)


@dataclass(frozen=True)
class _Login:
    """What a login would change, judged from the files alone: the rule that holds whenever the host cannot answer."""

    uuids: Sequence[str]
    code_changed: bool
    proc: Path
    roots: Sequence[Path]

    def started(self) -> float | None:
        pid = shell_process(self.proc, os.getuid())
        return shell_started(self.proc, pid) if pid is not None else None

    def stale(self, uuids: Sequence[str]) -> list[str]:
        """The ``uuids`` whose directory changed after the Shell started."""
        started = self.started()
        if started is None:
            return []
        found = {uuid: _find(uuid, self.roots) for uuid in uuids}
        return [uuid for uuid, path in found.items() if path is not None and newest_change(path) > started]

    def host_ran_at_login(self) -> bool:
        """The host's directory is older than the Shell: it was there when the session started."""
        started = self.started()
        on_disk = _find(HOST_UUID, self.roots)
        return started is not None and on_disk is not None and newest_change(on_disk) <= started

    def outcomes(self, uuids: Sequence[str], reason: str, *, installed: bool = True) -> SyncResult:
        """A login for each of ``uuids`` that changed, else (``installed``) for the code this run installed."""
        stale = self.stale(uuids)
        if stale:
            return SyncResult(tuple(Outcome(uuid, Status.LOGIN, reason) for uuid in stale))
        if installed and self.code_changed:
            return SyncResult((Outcome(None, Status.LOGIN, reason),))
        return SyncResult()

    def without_host(self, gone: HostUnavailable, host_enabled: bool) -> SyncResult:
        if not isinstance(gone, HostAbsent):
            return self.outcomes(self.uuids, gone.reason)
        if not host_enabled:
            return self.outcomes(self.uuids, HOST_OFF.format(host=HOST_UUID))
        on_disk = _find(HOST_UUID, self.roots)
        if on_disk is None:
            return self.outcomes(self.uuids, HOST_NOT_INSTALLED.format(host=HOST_UUID))
        if self.host_ran_at_login():
            # the host was there when this session started and still is not on the bus: another login does not change
            # that. One failure names it; the other extensions wait for the login like any code the Shell has not read.
            rest = [uuid for uuid in self.uuids if uuid != HOST_UUID]
            broken = Outcome(
                HOST_UUID if HOST_UUID in self.uuids else None,
                Status.FAILED,
                HOST_BROKEN.format(host=HOST_UUID),
                fix=f"gnome-extensions info {HOST_UUID}",
            )
            return SyncResult((broken, *self.outcomes(rest, HOST_BROKEN_FOLLOWUP).outcomes))
        return self.outcomes(self.uuids, HOST_ABSENT.format(host=HOST_UUID))


def _with_host(host: Host, uuids: Sequence[str], login: _Login) -> SyncResult:
    """The states are read first (it is cheap and says what is up to date), then each extension is settled in turn. A
    reload can make the Shell disable and enable the extensions loaded after it, so once anything was loaded or reloaded
    the remaining states are read again before they are judged."""
    outcomes: dict[str, Outcome] = {}
    refused = [uuid for uuid in uuids if not UUID_PATTERN.fullmatch(uuid)]
    scan = _Scan(host)
    known: dict[str, ExtensionInfo] = {}
    try:
        for uuid in uuids:
            if uuid in refused:
                continue
            try:
                known[uuid] = host.state(uuid)
            except HostError as error:
                outcomes[uuid] = Outcome(uuid, Status.FAILED, str(error))
        acted = False
        for uuid in uuids:
            if uuid in outcomes or uuid in refused:
                continue
            info = known[uuid]
            if acted:
                try:
                    info = known[uuid] = host.state(uuid)
                except HostError as error:
                    outcomes[uuid] = Outcome(uuid, Status.FAILED, str(error))
                    continue
            outcomes[uuid] = _settle(host, uuid, info, login.roots, scan, known)
            acted = acted or outcomes[uuid].status in (Status.LOADED, Status.RELOADED, Status.FAILED, Status.LATER)
    except HostUnavailable as gone:
        # it stopped answering: nothing queues behind a stuck call; what is known to be settled stays so, the rest
        # waits for the login
        for uuid in uuids:
            if uuid not in outcomes and uuid not in refused:
                outcomes[uuid] = _after_silence(uuid, known.get(uuid), login.roots, gone)
    settled = tuple(outcomes[uuid] for uuid in uuids if uuid in outcomes)
    if not refused:
        return SyncResult(settled)
    # a uuid the host would refuse cannot be hot-loaded: it waits for a login like code the Shell has not read, and
    # is named only when its files changed after the Shell started
    reason = "its uuid has characters the hot-reload host refuses, so it loads at the next login"
    return SyncResult((*settled, *login.outcomes(refused, reason, installed=False).outcomes))


def _after_silence(uuid: str, last: ExtensionInfo | None, roots: Sequence[Path], gone: HostUnavailable) -> Outcome:
    if last is None:
        return Outcome(uuid, Status.LOGIN, gone.reason)
    if not last.known:
        if _find(uuid, roots) is None:
            return Outcome(uuid, Status.CURRENT, "no extension directory")
        return Outcome(uuid, Status.LOGIN, gone.reason)
    if _failing(last):
        return Outcome(uuid, Status.FAILED, last.failure)
    if _due(last):
        return Outcome(uuid, Status.LOGIN, gone.reason)
    return Outcome(uuid, Status.CURRENT)


class _Scan:
    """``Scan`` runs at most once per sync, the first time an extension the Shell has not seen has a directory."""

    def __init__(self, host: Host) -> None:
        self._host = host
        self.report: ScanReport | None = None
        self.refused: HostError | None = None

    def run(self) -> ScanReport | None:
        if self.report is None and self.refused is None:
            try:
                self.report = self._host.scan()
            except HostError as error:  # HostUnavailable is not caught: the caller treats the host as gone
                self.refused = error
        return self.report


def _settle(
    host: Host, uuid: str, info: ExtensionInfo, roots: Sequence[Path], scan: _Scan, known: dict[str, ExtensionInfo]
) -> Outcome:
    if not info.known and _find(uuid, roots) is not None:
        return _load_unknown(host, uuid, info, scan, known)
    return _one(host, uuid, info, roots)


def _load_unknown(host: Host, uuid: str, info: ExtensionInfo, scan: _Scan, known: dict[str, ExtensionInfo]) -> Outcome:
    """The Shell has not seen the directory: ``Scan`` loads it, then its state says how that went."""
    if info.locked:
        return Outcome(uuid, Status.LATER, LOCKED)
    report = scan.run()
    if report is None:
        refused = scan.refused
        if isinstance(refused, HostLocked):
            return Outcome(uuid, Status.LATER, LOCKED)
        return Outcome(uuid, Status.LOGIN, str(refused))
    skipped = dict(report.skipped)
    try:
        after = host.state(uuid)
    except HostError as error:
        return Outcome(uuid, Status.FAILED, str(error))
    known[uuid] = after
    if not after.known:
        why = skipped.get(uuid) or skipped.get("*") or "the Shell did not pick it up"
        return Outcome(uuid, Status.FAILED, f"the host could not load it: {why}")
    if _failing(after):
        return Outcome(uuid, Status.FAILED, after.failure)
    return Outcome(uuid, Status.LOADED, after.state.lower())


def _failing(info: ExtensionInfo) -> bool:
    """The Shell holds it in a state where it does not run, whatever was tried."""
    return info.state in {"ERROR", "OUT_OF_DATE"}


def _due(info: ExtensionInfo) -> bool:
    """A reload is due: the Shell runs old code, or the host judges one more try worthwhile (``retry``)."""
    return info.stale or info.retry


def _one(host: Host, uuid: str, info: ExtensionInfo, roots: Sequence[Path]) -> Outcome:
    if not info.known:
        return Outcome(uuid, Status.CURRENT, "no extension directory")
    if info.kind == "system" and (roots[0] / uuid).exists():
        return Outcome(
            uuid,
            Status.LOGIN,
            "a copy in the user extensions directory shadows the system extension; the Shell takes it at the next login",
        )
    if not _due(info):
        # not reloaded again (nothing changed since the last try), but reported every run until the Shell runs it
        return Outcome(uuid, Status.FAILED, info.failure) if _failing(info) else Outcome(uuid, Status.CURRENT)
    if uuid == HOST_UUID:
        return Outcome(
            uuid,
            Status.LOGIN,
            "the hot-reload host itself changed: an extension cannot reload itself, so the new host loads at the next login",
        )
    if info.locked:
        return Outcome(uuid, Status.LATER, LOCKED)
    if info.degraded:
        return Outcome(uuid, Status.LOGIN, f"hot reload is unavailable: {info.degraded}")
    try:
        done = host.reload(uuid)
    except HostLocked:
        return Outcome(uuid, Status.LATER, LOCKED)
    except HostError as error:
        return Outcome(uuid, Status.FAILED, str(error))
    if _failing(done.after):
        return Outcome(uuid, Status.FAILED, done.after.failure)
    state = done.after.state.lower()
    detail = f"{state}, load {done.after.generation}" if done.after.generation else state
    return Outcome(uuid, Status.LOADED if done.action == "loaded" else Status.RELOADED, detail)


def render(result: SyncResult) -> list[str]:
    """The lines to print for ``result``: what was loaded and what needs a login (a failed extension is not here: it is
    a ``Failure`` of the run and ``reconcile`` prints it in the Failed block); nothing when all were current."""
    lines: list[str] = []
    changed = [o for o in result.outcomes if o.status in (Status.LOADED, Status.RELOADED)]
    if changed:
        lines.append(ui.say("ok", "Shell extensions updated in the running session, no logout needed:"))
        lines += [f"    {outcome.status.value:<8} {outcome.uuid} ({outcome.detail})" for outcome in changed]
    later = result.with_status(Status.LATER)
    if later:
        lines.append(ui.say("info", "Shell extensions not reloaded now (nothing is wrong):"))
        lines += ui.wrap(f"{', '.join(o.uuid or '' for o in later)}: {LOCKED}", indent=4)
    login = result.with_status(Status.LOGIN)
    if login:
        reasons: dict[str, list[str]] = {}
        for outcome in login:
            reasons.setdefault(outcome.detail, []).append(outcome.uuid or "")
        lines.append(ui.say("need", LOGIN_HEADING))
        for reason, names in reasons.items():
            named = ", ".join(name for name in names if name) or INSTALLED_CODE
            lines += ui.wrap(f"{named}: {reason}", indent=4)
    return lines
