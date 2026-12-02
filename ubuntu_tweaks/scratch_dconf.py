"""Scratch dconf database: write keys to a throwaway database without a session bus and prove nothing live moved.

Accessed via: ``scripts/scratch-dconf`` (agents and humans), ``tests/scratch_guard.py`` (its live-database refusal)
and ``tests/test_scratch_dconf.py``.

Why: a helper agent set ``DCONF_PROFILE`` and ``XDG_CONFIG_HOME`` for a scratch profile and still changed the live
desktop, because ``dconf write`` goes through the bus-activated ``dconf-service``, which keeps the environment of the
bus daemon, not of the caller. This helper never talks to a bus: it keeps the keys as a keyfile under the scratch
root, compiles them with ``dconf compile`` into ``<root>/config/dconf/user`` and reads them back through a profile
that names only that database. ``DBUS_SESSION_BUS_ADDRESS`` is removed from every child, so even a mistake cannot
reach the live service.

Public API:

- ``live_database() -> Path``: ``~/.config/dconf/user`` of the account (from the password database, so a
  ``HOME`` override does not hide it).
- ``ScratchDconf(root, live=None)``: raises ``LiveDatabaseError`` (exit 5) when the scratch database, after resolving
  symlinks, is the live one (``live`` defaults to ``live_database()``; tests pass a temp file standing in for it).
  ``.database`` (``<root>/config/dconf/user``), ``.environment()`` (``XDG_CONFIG_HOME``, ``DCONF_PROFILE``,
  ``GSETTINGS_BACKEND=dconf``, no bus), ``.write(path, value)`` (value in GVariant text; verified by reading it back,
  else ``ScratchWriteError``), ``.read(path) -> str``, ``.dump() -> str``.
- ``refuse_live(database, live=None)``: the check itself, for other helpers.

Assumptions: ``/usr/bin/dconf`` is installed (``gsettings_tools.trusted_tool``); values are one-line GVariant text.
"""

from __future__ import annotations

import os
import pwd
import subprocess
from pathlib import Path

from ubuntu_tweaks.errors import ExitCode, UbuntuTweakError
from ubuntu_tweaks.gsettings_tools import trusted_tool


class LiveDatabaseError(UbuntuTweakError):
    """The scratch write would reach the user's real dconf database."""

    exit_code = ExitCode.REFUSED


class ScratchWriteError(UbuntuTweakError):
    """dconf failed, or the value read back differs from the one written."""


def live_database() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".config" / "dconf" / "user"


def refuse_live(database: Path, live: Path | None = None) -> None:
    target = (live if live is not None else live_database()).resolve()
    if database.resolve() == target:
        raise LiveDatabaseError(f"refusing: {database} is the live dconf database ({target}); use a scratch root")


def _split(path: str) -> tuple[str, str]:
    directory, _, key = path.rpartition("/")
    if not path.startswith("/") or not directory or not key:
        raise ScratchWriteError(f"not a dconf key path: {path!r} (want /org/example/schema/key)")
    return directory.lstrip("/"), key


class ScratchDconf:
    def __init__(self, root: Path, live: Path | None = None) -> None:
        self.root = root
        self.database = root / "config" / "dconf" / "user"
        refuse_live(self.database, live)
        self._keyfiles = root / "keyfiles"
        self._profile = root / "dconf-profile"

    def environment(self) -> dict[str, str]:
        env = {name: value for name, value in os.environ.items() if name != "DBUS_SESSION_BUS_ADDRESS"}
        env.update(
            XDG_CONFIG_HOME=str(self.root / "config"), DCONF_PROFILE=str(self._profile), GSETTINGS_BACKEND="dconf"
        )
        return env

    def _dconf(self, *args: str) -> str:
        tool = trusted_tool("dconf")
        if tool is None:
            raise ScratchWriteError("/usr/bin/dconf is not installed (package dconf-cli)")
        done = subprocess.run(
            [tool, *args], env=self.environment(), capture_output=True, text=True, check=False, timeout=60
        )
        if done.returncode != 0:
            raise ScratchWriteError(f"dconf {' '.join(args)} failed: {done.stderr.strip() or done.returncode}")
        return done.stdout

    def _prepare(self) -> None:
        self._keyfiles.mkdir(parents=True, exist_ok=True)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._profile.write_text("user-db:user\n", encoding="utf-8")

    def _load(self) -> dict[str, dict[str, str]]:
        sections: dict[str, dict[str, str]] = {}
        store = self._keyfiles / "scratch"
        if not store.is_file():
            return sections
        current = ""
        for line in store.read_text(encoding="utf-8").splitlines():
            if line.startswith("[") and line.endswith("]"):
                current = line[1:-1]
                sections.setdefault(current, {})
            elif "=" in line and current:
                key, _, value = line.partition("=")
                sections[current][key] = value
        return sections

    def write(self, path: str, value: str) -> None:
        if "\n" in value:
            raise ScratchWriteError("the value must be one line of GVariant text")
        directory, key = _split(path)
        self._prepare()
        sections = self._load()
        sections.setdefault(directory, {})[key] = value
        text = "".join(
            f"[{name}]\n" + "".join(f"{k}={v}\n" for k, v in sorted(keys.items())) + "\n"
            for name, keys in sorted(sections.items())
        )
        (self._keyfiles / "scratch").write_text(text, encoding="utf-8")
        self._dconf("compile", str(self.database), str(self._keyfiles))
        readback = self.read(path)
        if readback != value:
            raise ScratchWriteError(f"readback of {path} is {readback!r}, wrote {value!r}")

    def read(self, path: str) -> str:
        self._prepare()
        return self._dconf("read", path).strip()

    def dump(self) -> str:
        self._prepare()
        return self._dconf("dump", "/")
