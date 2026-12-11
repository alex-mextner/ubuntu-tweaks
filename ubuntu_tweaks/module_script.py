"""Scaffolding for system modules whose installer and checker are one Python script.

Accessed via: ``modules/ssh-server/ssh-server``, ``modules/passwords-app/passwords-app``,
``modules/passwords-app-polkit/passwords-app-polkit``, ``modules/firefox/firefox``,
``modules/firefox-policy/firefox-policy``, ``modules/firefox-autologin/firefox-autologin`` and
``modules/firefox-passkey-qr/firefox-passkey-qr``. Their manifests name ``<script> install`` and
``<script> check`` (spec, *Source kinds*, ``system``); ``status`` is the human view of the same findings.

Assumptions: a script never reads the profile; per-module options come from the engine in
``UBUNTU_TWEAK_MODULE_CONFIG`` (JSON of the merged ``[modules.<name>]`` table, unset means no options).
The one place a secret enters a script is ``keyring_secret`` (the desktop user's Secret Service, at run
time, in memory only). Root scripts run through sudo/pkexec, so the desktop user is found through
``SUDO_USER`` / ``PKEXEC_UID``, never through ``$HOME``. ``check`` and ``status`` only read; an
``apply`` that cannot finish without a human reports it by raising ``NeedsManual``.

Public API:

- ``EXIT_OK`` 0, ``EXIT_FAILED`` 1, ``EXIT_USAGE`` 2, ``EXIT_DRIFT`` 3 (the checker protocol),
  ``EXIT_NEEDS_MANUAL`` 10 (the install could not finish without a human step).
- ``module_config(env) -> dict``: the options table; ``ModuleError`` (exit 1) when it is not a JSON object.
- ``Account(name, home, uid)`` and ``invoking_account(env, *, lookup_name, lookup_uid, euid) -> Account``.
- ``Finding(ok, subject, detail="", manual=False)``: one verified fact; ``manual`` marks an unmet fact
  that no installer run can fix (a missing signing key).
- ``Module`` (ABC): ``findings()`` (read-only) and ``apply()``; a module that declares a retirement (``[source]
  retire`` / ``retire_check`` / ``retire_preview``) also implements ``retired_findings()`` (what is left, read-only),
  ``retire()`` and ``retire_plan()``; any other module answers those commands with ``ModuleError`` (exit 1).
- ``NeedsManual(message)``, ``ModuleError(message)``.
- ``write_file(path, data, mode)``: atomic write (``str`` or ``bytes``) whose final mode is set before the rename.
- ``read_text_or_none(path)`` and ``unified_diff_lines(shown, old, new)``: the read and the diff every ``plan`` uses.
- ``state_dir(home, env) -> Path``: ``<XDG_STATE_HOME or ~/.local/state>/ubuntu-tweaks``. The service modules
  pass an empty ``env``: their state must be found by a root script too, which never sees the user's variables.
- ``environment(**overrides)``: context manager that sets variables for the child processes started inside
  it and restores the previous values on exit (also on failure).
- ``apt_get(process, *arguments, cwd=None)``: the one way a module script runs ``apt-get``: stdin at EOF (never the
  terminal: under sudo-rs a grandchild that touches the pty is stopped for ever, ticket #126) and
  ``APT_ENVIRONMENT`` (``apt_command``: ``DEBIAN_FRONTEND=noninteractive``, ``NEEDRESTART_MODE=a``,
  ``NEEDRESTART_SUSPEND=1``, ``APT_LISTCHANGES_FRONTEND=none``) for the child, restored afterwards; an install or
  upgrade also carries dpkg's ``--force-confdef --force-confold``.
- ``read_owned_file(path, uid, limit)``: what a root script may read from the desktop user's tree: a regular
  file (no symlink at the end), owned by ``uid``, at most ``limit`` bytes; anything else is ``ModuleError``.
- ``keyring_secret(process, purpose) -> str | None``: ``secret-tool lookup application ubuntu-tweaks
  purpose <purpose>``; None when absent, empty or ``secret-tool`` is missing. Never printed or logged.
- ``main(module, argv, *, out, err) -> int``: the ``check`` / ``status`` / ``plan`` / ``install`` dispatcher
  (``--check`` and ``--dry-run`` are accepted as ``check`` and ``plan``) and the retirement's ``retire-check`` /
  ``retire-plan`` / ``retire``, answered like ``check`` / ``plan`` / ``install``;
  ``Module.plan()`` (default: nothing) is the read-only preview of what ``install`` will do.
- ``RootedModule(root, *, backup_dir, is_root, clock=None)``: ``Module`` subclass for a module that writes under a
  root that tests stage in a directory: ``_p(relative)``, ``_shown(path)`` (the ``/``-rooted display form),
  ``_backup(path)`` (copy to ``<backup_dir>/<UTC stamp>/``, silently nothing for a missing file) and
  ``_require_root()`` (``ModuleError`` unless root; call first in ``apply``). Attributes ``_root``, ``_stamp``.
- ``staged_root(env, variable) -> (Path, bool)``: the root directory and the is-root rule (a staged root needs no
  root, the real ``/`` needs ``euid 0``).
- ``run_cli(name, build, argv) -> int``: the ``cli`` entry point (``build(os.environ)`` failing with ``ModuleError``
  prints ``<name>: ...`` and exits 1, else ``main`` on stdout/stderr).
- ``TempFail(message)``: raised by ``apply()`` when it failed only for a network, lock or busy cause; ``main``
  exits ``EXIT_TEMPFAIL`` (75), which the engine retries with backoff.
"""

from __future__ import annotations

import difflib
import json
import os
import pwd
import shutil
import stat
import sys
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from ubuntu_tweaks.apt_command import APT_ENVIRONMENT, noninteractive_arguments
from ubuntu_tweaks.errors import UbuntuTweakError
from ubuntu_tweaks.process import Process

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_DRIFT = 3
EXIT_NEEDS_MANUAL = 10
# sysexits.h EX_TEMPFAIL: the engine retries the installer with backoff (spec, *Reconcile and failover*)
EXIT_TEMPFAIL = 75

CONFIG_ENV = "UBUNTU_TWEAK_MODULE_CONFIG"
ALIASES = {"--check": "check", "--dry-run": "plan"}
USAGE = "usage: {name} check|status|plan|install|retire-check|retire-plan|retire"
NO_RETIREMENT = "this module declares no retirement"
KEYRING_APPLICATION = "ubuntu-tweaks"


class ModuleError(Exception):
    """The installer cannot do its job (exit 1); the message is shown as is."""


class NeedsManual(Exception):
    """The install is blocked on a human step (exit 10); the message names it."""


class TempFail(Exception):
    """The install failed only for a network, lock or busy cause (exit 75); the message is shown as is."""


@dataclass(frozen=True)
class Account:
    name: str
    home: Path
    uid: int


@dataclass(frozen=True)
class Finding:
    ok: bool
    subject: str
    detail: str = ""
    manual: bool = False

    def line(self) -> str:
        mark = "ok     " if self.ok else ("manual " if self.manual else "missing")
        return f"{mark} {self.subject}" + (f": {self.detail}" if self.detail else "")


class Module(ABC):
    name: str

    @abstractmethod
    def findings(self) -> list[Finding]:
        """Every fact the module declares, verified read-only."""

    @abstractmethod
    def apply(self) -> None:
        """Make ``findings()`` all ``ok``; raise ``NeedsManual`` for a step only a human can do."""

    def plan(self) -> list[str]:
        """What ``install`` is going to do, one line each; read-only. Default: nothing to add to the action line."""
        return []

    def retired_findings(self) -> list[Finding]:
        """What of the install is left while the module is disabled, one unmet ``Finding`` each; read-only."""
        raise ModuleError(NO_RETIREMENT)

    def retire(self) -> None:
        """Remove what ``apply()`` put in place so that ``retired_findings()`` is all ``ok``."""
        raise ModuleError(NO_RETIREMENT)

    def retire_plan(self) -> list[str]:
        """What ``retire()`` is going to do, one line each; read-only."""
        raise ModuleError(NO_RETIREMENT)


class RootedModule(Module):
    """A module whose files live under ``root`` (``/`` for real, a temp directory in tests)."""

    def __init__(self, root: Path, *, backup_dir: str, is_root: bool, clock: datetime | None = None) -> None:
        self._root = root
        self._backup_dir = backup_dir
        self._is_root = is_root
        self._stamp = (clock or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")

    def _p(self, relative: str) -> Path:
        return self._root / relative

    def _shown(self, path: Path) -> str:
        try:
            return "/" + str(path.relative_to(self._root))
        except ValueError:
            return str(path)

    def _backup(self, path: Path) -> None:
        if not path.exists():
            return
        target = self._p(f"{self._backup_dir}/{self._stamp}")
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target / path.name)

    def _require_root(self) -> None:
        if not self._is_root:
            raise ModuleError("must run as root (ubuntu-tweak runs it through sudo)")


def staged_root(env: Mapping[str, str], variable: str) -> tuple[Path, bool]:
    staged = env.get(variable)
    return (Path(staged), True) if staged else (Path("/"), os.geteuid() == 0)


def run_cli(name: str, build: Callable[[Mapping[str, str]], Module], argv: Sequence[str]) -> int:
    try:
        module = build(os.environ)
    except ModuleError as error:
        sys.stderr.write(f"{name}: {error}\n")
        return EXIT_FAILED
    return main(module, argv, out=sys.stdout, err=sys.stderr)


def module_config(env: Mapping[str, str]) -> dict[str, object]:
    text = env.get(CONFIG_ENV, "")
    if not text.strip():
        return {}
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        raise ModuleError(f"{CONFIG_ENV} is not valid JSON: {error}") from error
    if not isinstance(value, dict):
        raise ModuleError(f"{CONFIG_ENV} must be a JSON object, got {type(value).__name__}")
    return value


def invoking_account(
    env: Mapping[str, str],
    *,
    lookup_name: Callable[[str], pwd.struct_passwd] = pwd.getpwnam,
    lookup_uid: Callable[[int], pwd.struct_passwd] = pwd.getpwuid,
    euid: int | None = None,
) -> Account:
    """The desktop user a root script acts for: ``SUDO_USER``, else ``PKEXEC_UID``, else the caller itself."""
    current = os.geteuid() if euid is None else euid
    try:
        if current == 0 and env.get("SUDO_USER") and env["SUDO_USER"] != "root":
            entry = lookup_name(env["SUDO_USER"])
        elif current == 0 and env.get("PKEXEC_UID", "").isdigit() and int(env["PKEXEC_UID"]) != 0:
            entry = lookup_uid(int(env["PKEXEC_UID"]))
        else:
            entry = lookup_uid(current)
    except KeyError as error:
        raise ModuleError(f"cannot find the invoking user: {error}") from error
    return Account(entry.pw_name, Path(entry.pw_dir), entry.pw_uid)


def write_file(path: Path, data: str | bytes, mode: int = 0o644) -> None:
    """Atomic write whose final mode is set before the rename, so no reader ever sees the temporary mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data.encode("utf-8") if isinstance(data, str) else data)
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def read_text_or_none(path: Path) -> str | None:
    """Text of a file, ``None`` when it does not exist (any other read error still raises)."""
    try:
        return path.read_text()
    except FileNotFoundError:
        return None


def unified_diff_lines(shown: str, old: str | None, new: str, *, indent: str = "    ") -> list[str]:
    """The ``plan`` view of one text file: a unified diff (``/dev/null`` as the old side of a new file), indented."""
    lines = difflib.unified_diff(
        (old or "").splitlines(),
        new.splitlines(),
        fromfile=shown if old is not None else "/dev/null",
        tofile=shown,
        lineterm="",
    )
    return [f"{indent}{line}" for line in lines]


def state_dir(home: Path, env: Mapping[str, str]) -> Path:
    configured = env.get("XDG_STATE_HOME")
    return (Path(configured) if configured else home / ".local/state") / "ubuntu-tweaks"


@contextmanager
def environment(**overrides: str) -> Iterator[None]:
    """Set variables for the child processes started inside the block; restore the old values afterwards."""
    previous = {name: os.environ.get(name) for name in overrides}
    os.environ.update(overrides)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def apt_get(process: Process, *arguments: str, cwd: Path | None = None) -> None:
    """Run ``apt-get <arguments>`` so that it never reads or reconfigures a terminal and never asks a question.

    Empty ``input_text`` makes stdin a pipe that is at EOF at once: apt's pty handling (``tcsetattr`` on stdin at
    the end of an install) is skipped, and nothing it starts can wait for an answer. An install or upgrade also gets
    dpkg's ``--force-confdef --force-confold`` (``apt_command.noninteractive_arguments``): a conffile conflict keeps
    the file on disk. Streaming output and the ``CommandError`` of a failure are the process seam's, unchanged."""
    argv = ["apt-get", *noninteractive_arguments(arguments)]
    with environment(**APT_ENVIRONMENT):
        process.execute(argv, input_text="", cwd=cwd)


def read_owned_file(path: Path, uid: int, limit: int) -> bytes:
    """Read a regular owned file; reject symlinks and FIFOs without waiting for them."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise ModuleError(f"cannot read {path}: {error.strerror}") from error
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_size > limit:
        os.close(descriptor)
        raise ModuleError(f"refusing {path}: not a regular file owned by uid {uid} of at most {limit} bytes")
    with os.fdopen(descriptor, "rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:  # the file grew after fstat: the size check above is not the last word
        raise ModuleError(f"refusing {path}: more than {limit} bytes")
    return data


def keyring_secret(process: Process, purpose: str) -> str | None:
    """A secret of the desktop user's keyring, looked up at run time and kept in memory only."""
    result = process.query(
        ["secret-tool", "lookup", "application", KEYRING_APPLICATION, "purpose", purpose], timeout=20
    )
    value = (result.stdout or "").strip()
    return value if result.returncode == 0 and value else None


def main(module: Module, argv: Sequence[str], *, out: TextIO, err: TextIO) -> int:
    script = module.name
    words = [ALIASES.get(word, word) for word in argv]
    if len(words) != 1 or words[0] not in (
        "check",
        "status",
        "plan",
        "install",
        "retire-check",
        "retire-plan",
        "retire",
    ):
        err.write(USAGE.format(name=script) + "\n")
        return EXIT_USAGE
    command = words[0]
    try:
        if command == "install":
            module.apply()
            return EXIT_OK
        if command == "retire":
            module.retire()
            return EXIT_OK
        if command in ("plan", "retire-plan"):
            for line in module.plan() if command == "plan" else module.retire_plan():
                out.write(line + "\n")
            return EXIT_OK
        findings = module.retired_findings() if command == "retire-check" else module.findings()
    except NeedsManual as blocked:
        out.write(f"needs manual: {blocked}\n")
        return EXIT_NEEDS_MANUAL
    except TempFail as error:
        err.write(f"{script}: {error}\n")
        return EXIT_TEMPFAIL
    except (ModuleError, UbuntuTweakError, OSError) as error:
        err.write(f"{script}: {error}\n")
        return EXIT_FAILED
    unmet = [finding for finding in findings if not finding.ok]
    for finding in findings if command == "status" else unmet:
        out.write(finding.line() + "\n")
    return EXIT_DRIFT if unmet else EXIT_OK
