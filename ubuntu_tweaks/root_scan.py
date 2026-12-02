"""The root-only part of the ``etc`` coverage scan, read once where root is already held and kept for the user scans
(spec, *Coverage*, *Root scan*).

Accessed via: ``reconcile`` (``apply --commit`` with root saves a scan after the run: ``save``) and
``adapters/etc.py`` (every ``coverage`` / ``status`` scan loads it: ``load``). ``adapters/etc.py`` also builds it
(``take_root_scan``).

The ``etc`` adapter runs as the user, so a directory that is root-only (``/etc/polkit-1/rules.d``, often
``/etc/sudoers.d``) used to be one opaque item and a conffile the user cannot read could not be hashed. ``apply
--commit`` holds root already, so it reads those paths then and writes the result next to the other state files of
the engine: ``<$XDG_STATE_HOME or ~/.local/state>/ubuntu-tweaks/etc-root-scan.json``. The user-level scans classify
each recorded file like any other ``etc:`` item, and never ask for root themselves.

Assumptions:

- The file holds NAMES only: for each root-only area the names (and ``file`` / ``dir``) of its entries, and for each
  conffile that differs from its package a ``changed`` / ``deleted`` marker. No file content, no hash, ever.
- A scan is trusted only when it is whole, of this host (``socket.gethostname()``) and younger than
  ``MAX_AGE_SECONDS`` (seven days: the next ``apply --commit`` with root replaces it); a missing, unreadable, malformed,
  foreign, future-dated or stale file is ``None`` and the adapter falls back to the one ``needs root to read`` item.
- It is rewritten on every ``apply --commit`` that holds root; a run without root (``--no-sudo``, root unavailable,
  nothing to do as root) leaves the previous file alone.

Public API: ``RootScan(host, taken, dirs, conffiles)``, ``RootScanError``, ``MAX_AGE_SECONDS``, ``FILE_NAME``,
``scan_path(home, environ=None)``, ``save(scan, home, environ=None)``, ``load(home, environ=None) -> RootScan | None``,
``current_host()`` and ``current_time()`` (the clock and host name, the test seams).
"""

from __future__ import annotations

import json
import os
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ubuntu_tweaks.atomic_write import atomic_write
from ubuntu_tweaks.errors import UbuntuTweakError

FILE_NAME = "etc-root-scan.json"
MAX_AGE_SECONDS = 7 * 24 * 3600
CLOCK_SKEW_SECONDS = 300.0  # a scan dated this far ahead of the clock is not believed
SCHEMA = 1
CHANGED = "changed"
DELETED = "deleted"
_MARKERS = (CHANGED, DELETED)
_KINDS = ("file", "dir")

type Entries = tuple[tuple[str, str], ...]


class RootScanError(UbuntuTweakError):
    """The scan could not be read as root (the command failed); nothing is saved and the previous file stays."""


@dataclass(frozen=True)
class RootScan:
    host: str
    taken: float  # seconds since the epoch
    dirs: Mapping[str, Entries]  # root-only directory -> (entry name, "file" | "dir"), sorted
    conffiles: Mapping[str, str]  # path of a conffile that differs from its package -> "changed" | "deleted"


def current_host() -> str:
    return socket.gethostname()


def current_time() -> float:
    return time.time()


def scan_path(home: Path, environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    configured = env.get("XDG_STATE_HOME")
    state = Path(configured) if configured else home / ".local/state"
    return state / "ubuntu-tweaks" / FILE_NAME


def save(scan: RootScan, home: Path, environ: Mapping[str, str] | None = None) -> Path:
    path = scan_path(home, environ)
    document = {
        "schema": SCHEMA,
        "host": scan.host,
        "taken": scan.taken,
        "dirs": {
            directory: [[name, kind] for name, kind in entries] for directory, entries in sorted(scan.dirs.items())
        },
        "conffiles": dict(sorted(scan.conffiles.items())),
    }
    atomic_write(path, (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return path


def _entries(value: object) -> Entries | None:
    if not isinstance(value, list):
        return None
    found: list[tuple[str, str]] = []
    for pair in value:
        if not (isinstance(pair, list) and len(pair) == 2):
            return None
        name, kind = pair
        if not (isinstance(name, str) and name and "/" not in name and "\0" not in name and kind in _KINDS):
            return None
        found.append((name, str(kind)))
    return tuple(found)


def _parse(document: object) -> RootScan | None:
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        return None
    host, taken, dirs, conffiles = (document.get(key) for key in ("host", "taken", "dirs", "conffiles"))
    if not isinstance(host, str) or isinstance(taken, bool) or not isinstance(taken, int | float):
        return None
    if not isinstance(dirs, dict) or not isinstance(conffiles, dict):
        return None
    parsed: dict[str, Entries] = {}
    for directory, value in dirs.items():
        entries = _entries(value)
        if not (isinstance(directory, str) and directory.startswith("/etc/")) or entries is None:
            return None
        parsed[directory] = entries
    markers: dict[str, str] = {}
    for path, marker in conffiles.items():
        if not (isinstance(path, str) and path.startswith("/etc/") and marker in _MARKERS):
            return None
        markers[path] = str(marker)
    return RootScan(host, float(taken), parsed, markers)


def load(home: Path, environ: Mapping[str, str] | None = None) -> RootScan | None:
    """The saved scan when it is whole, of this host and fresh; else ``None`` (never raises)."""
    try:
        document = json.loads(scan_path(home, environ).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    scan = _parse(document)
    if scan is None or scan.host != current_host():
        return None
    age = current_time() - scan.taken
    if age > MAX_AGE_SECONDS or age < -CLOCK_SKEW_SECONDS:
        return None
    return scan
