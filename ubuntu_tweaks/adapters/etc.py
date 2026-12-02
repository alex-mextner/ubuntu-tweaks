"""etc adapter: the machine-wide configuration that can be read without root (spec, *Coverage*).

Accessed via: adapter discovery (``adapters/__init__.py``): ``discover``, ``owned``.

Assumptions:

- Items are ``etc:/etc/...``: conffiles of installed packages whose content no longer matches the md5 dpkg recorded
  (``dpkg-query -W -f='${Conffiles}'``, each file only hashed; ``dpkg --verify`` says the same but checks every file
  of every package and takes about half a minute), and the local entries of ``/etc/default``, ``/etc/systemd/system`` (``*.service``,
  ``*.timer``, ``*.socket``, ``*.d``), ``/etc/polkit-1/rules.d``, ``/etc/sudoers.d`` (names only, a file is never
  read) and ``/etc/apt/sources.list.d``. A file that is an unmodified package conffile is stock, not configuration, so
  it is skipped (a modified one is listed as a conffile); so is a systemd unit that only symlinks into the
  distribution's unit directories.
- A directory the user cannot list (``/etc/polkit-1/rules.d`` is root-only on Ubuntu) yields one item for the directory
  whose ``detail`` is ``needs root to read: sudo ls -l <dir>`` (the command that would read it; for conffiles this user
  cannot hash the note names ``sudo dpkg --verify``): the area is reported, not silently skipped. A missing directory
  or tool yields nothing. Everything is read through ``Process.query`` (``dpkg-query``) and the filesystem under
  ``System.root``; nothing is written. Never asks for root.
- ``apply --commit`` with root saves a root scan (``take_root_scan``, ``root_scan.py``): the names of the entries of
  the areas this user cannot list and a ``changed`` / ``deleted`` marker for the conffiles it cannot hash. While that
  scan is fresh and of this host, each such entry is its own item (and a conffile it settles is no longer counted in
  the ``needs root to read`` item); a missing, stale or foreign scan gives the opaque items above.
- ``owned``: ``/etc/default/locale`` and ``/etc/default/keyboard`` when the profile's ``system.toml`` sets a locale or
  a keyboard. Other system modules claim what they own with ``[[coverage]]`` ``class = "tracked"`` rules.

Public API: ``NAME``, ``discover(ctx)``, ``owned(ctx)``, ``take_root_scan(process) -> RootScan``.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path

from ubuntu_tweaks import root_scan
from ubuntu_tweaks.adapters._system import system
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.coverage import Item
from ubuntu_tweaks.process import Process
from ubuntu_tweaks.root_scan import RootScan

NAME = "etc"
_MD5 = re.compile(r"[0-9a-f]{32}")
_UNREADABLE = "needs root to read"
_CONFFILES_COMMAND = "sudo dpkg --verify"
_UNREADABLE_STATE = "unreadable"
_CHUNK = 200  # conffile paths per elevated command
_MISSING = "MISSING  "
_HASH_LINE = re.compile(r"([0-9a-f]{32})  (.+)")
_ROOT_HASH = (
    'for f; do if [ -e "$f" ] || [ -L "$f" ]; then md5sum -- "$f" || printf "UNREADABLE  %s\\n" "$f"; '
    'else printf "MISSING  %s\\n" "$f"; fi; done'
)
_DISTRIBUTION_UNITS = ("/usr/lib/systemd", "/lib/systemd")

type Areas = tuple[tuple[str, tuple[str, ...]], ...]
_AREAS: Areas = (
    ("/etc/default", ()),
    ("/etc/systemd/system", (".service", ".timer", ".socket", ".d")),
    ("/etc/polkit-1/rules.d", ()),
    ("/etc/sudoers.d", ()),
    ("/etc/apt/sources.list.d", ()),
)


def _conffile_sums() -> dict[str, str]:
    """``path -> md5`` of the conffiles dpkg knows under ``/etc`` (obsolete ones and ones with no recorded sum left out)."""
    result = system().process.query(["dpkg-query", "-W", "-f=${Conffiles}\\n"], timeout=60.0)
    if not result.ok:
        return {}
    sums: dict[str, str] = {}
    for line in result.stdout.splitlines():
        words = line.split()
        if len(words) == 2 and words[0].startswith("/etc/") and _MD5.fullmatch(words[1]):
            sums[words[0]] = words[1]
    return sums


def _md5(path: Path) -> str | None:
    try:
        return hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()
    except OSError:
        return None


def _probe(location: Path, expected: str) -> str:
    """``same`` / ``changed`` / ``deleted``, or ``unreadable`` when this user cannot tell (the file or a directory above
    it is root-only). A path whose directory is simply not there is ``deleted``."""
    try:
        os.lstat(location)
    except (FileNotFoundError, NotADirectoryError):
        return "deleted"
    except OSError:
        return _UNREADABLE_STATE
    actual = _md5(location)
    if actual is None:
        return _UNREADABLE_STATE
    return "same" if actual == expected else "changed"


def _modified_conffiles(sums: Mapping[str, str], scan: RootScan | None) -> list[Item]:
    """Conffiles whose content no longer matches the package, read from ``System.root`` and only hashed. Computed
    here and not with ``dpkg --verify``, which checks every file of every package (about half a minute). A conffile
    this user cannot hash is answered by a fresh root scan when there is one (``changed`` / ``deleted``, else it is
    stock), otherwise counted in one ``needs root to read`` item."""
    root = system().root
    items: list[Item] = []
    unreadable = 0
    for path, expected in sums.items():
        state = _probe(root / path.lstrip("/"), expected)
        if state == _UNREADABLE_STATE and scan is not None:
            state = scan.conffiles.get(path, "same")
        if state == "deleted":
            items.append(Item(NAME, f"etc:{path}", "conffile", "conffile deleted: differs from the package"))
        elif state == "changed":
            items.append(Item(NAME, f"etc:{path}", "conffile", "conffile modified: differs from the package"))
        elif state == _UNREADABLE_STATE:
            unreadable += 1
    if unreadable:
        items.append(
            Item(NAME, "etc:/etc/<conffiles>", "dir", f"{unreadable} conffile(s): {_UNREADABLE}: {_CONFFILES_COMMAND}")
        )
    return items


def _stock_unit_link(path: Path) -> bool:
    return path.is_symlink() and os.readlink(path).startswith(_DISTRIBUTION_UNITS)


def _listed(
    directory: str, suffixes: tuple[str, ...], conffiles: Collection[str], scan: RootScan | None
) -> Iterable[Item]:
    location = system().root / directory.lstrip("/")
    seen = ""
    try:
        names = [(name, None) for name in sorted(os.listdir(location))]
    except FileNotFoundError:
        return
    except OSError:
        if scan is None or directory not in scan.dirs:
            yield Item(NAME, f"etc:{directory}", "dir", f"{_UNREADABLE}: sudo ls -l {directory}")
            return
        names = [(name, kind) for name, kind in scan.dirs[directory]]
        seen = f" (root scan of {time.strftime('%Y-%m-%d', time.localtime(scan.taken))})"
    for name, recorded in names:
        path = location / name
        identifier = f"{directory}/{name}"
        if identifier in conffiles or (suffixes and not name.endswith(suffixes)) or _stock_unit_link(path):
            continue
        is_directory = recorded == "dir" if recorded is not None else path.is_dir() and not path.is_symlink()
        yield Item(
            NAME,
            f"etc:{identifier}",
            "dir" if is_directory else "file",
            ("local directory" if is_directory else "local file") + seen,
        )


def discover(ctx: Context) -> Iterable[Item]:
    sums = _conffile_sums()
    scan = root_scan.load(system().home)
    found = {item.id: item for item in _modified_conffiles(sums, scan)}
    for directory, suffixes in _AREAS:
        for item in _listed(directory, suffixes, sums, scan):
            found.setdefault(item.id, item)
    return [found[key] for key in sorted(found)]


def _unreadable_conffiles(sums: Mapping[str, str]) -> list[str]:
    """The conffiles this user cannot hash (no read permission, or a directory above is root-only)."""
    root = system().root
    return [path for path, expected in sums.items() if _probe(root / path.lstrip("/"), expected) == _UNREADABLE_STATE]


def _root_listing(process: Process, directory: str) -> root_scan.Entries:
    """``(name, "file" | "dir")`` of the entries of ``directory``, listed as root: names, never a file's content."""
    argv = [
        "find",
        str(system().root / directory.lstrip("/")),
        "-mindepth",
        "1",
        "-maxdepth",
        "1",
        "-printf",
        "%y %f\\0",
    ]
    result = process.query(process.elevate(argv), timeout=60.0)
    if not result.ok:
        raise root_scan.RootScanError(
            f"cannot list {directory} as root: {(result.stderr or result.stdout).strip()[:200]}"
        )
    found: list[tuple[str, str]] = []
    for record in result.stdout.split("\0"):
        kind, _, name = record.partition(" ")
        if name:
            found.append((name, "dir" if kind == "d" else "file"))
    return tuple(sorted(found))


def _root_conffile_markers(process: Process, sums: Mapping[str, str], unreadable: Collection[str]) -> dict[str, str]:
    """``path -> "changed" | "deleted"`` for the unreadable conffiles that differ from the package, hashed as root
    (one ``sh`` loop, so the commands this user may run as root stay ``sh`` and nothing is passed through a shell
    string)."""
    root = system().root
    where = {str(root / path.lstrip("/")): path for path in sorted(unreadable)}
    markers: dict[str, str] = {}
    answered: set[str] = set()
    paths = list(where)
    for start in range(0, len(paths), _CHUNK):
        chunk = paths[start : start + _CHUNK]
        result = process.query(process.elevate(["sh", "-c", _ROOT_HASH, "sh", *chunk]), timeout=120.0)
        if not result.ok:
            raise root_scan.RootScanError(
                f"cannot hash conffiles as root: {(result.stderr or result.stdout).strip()[:200]}"
            )
        for line in result.stdout.splitlines():
            if line.startswith(_MISSING) and line[len(_MISSING) :] in where:
                answered.add(line[len(_MISSING) :])
                markers[where[line[len(_MISSING) :]]] = root_scan.DELETED
            elif (found := _HASH_LINE.fullmatch(line)) and found.group(2) in where:
                answered.add(found.group(2))
                path = where[found.group(2)]
                if found.group(1) != sums[path]:
                    markers[path] = root_scan.CHANGED
    unanswered = sorted(set(where) - answered)
    if unanswered:
        raise root_scan.RootScanError(
            f"{len(unanswered)} conffile(s) could not be hashed even as root, e.g. {unanswered[0]}"
        )
    return markers


def take_root_scan(process: Process) -> root_scan.RootScan:
    """Read what the user scan cannot, with ``process`` already elevated by the open ``RootSession``: the entries of
    every area this user cannot list and the state of every conffile this user cannot hash. ``RootScanError`` when
    a command fails (the caller keeps the previous scan)."""
    machine = system()
    sums = _conffile_sums()
    dirs: dict[str, root_scan.Entries] = {}
    for directory, _suffixes in _AREAS:
        try:
            os.listdir(machine.root / directory.lstrip("/"))
        except FileNotFoundError:
            continue
        except OSError:
            dirs[directory] = _root_listing(process, directory)
    markers = _root_conffile_markers(process, sums, _unreadable_conffiles(sums))
    return root_scan.RootScan(root_scan.current_host(), root_scan.current_time(), dirs, markers)


def owned(ctx: Context) -> Mapping[str, str]:
    system_config = ctx.profile.load_system()
    found: dict[str, str] = {}
    if system_config.locale:
        found["etc:/etc/default/locale"] = "system.toml"
    if any(
        (
            system_config.keyboard.model,
            system_config.keyboard.layout,
            system_config.keyboard.variant,
            system_config.keyboard.options,
        )
    ):
        found["etc:/etc/default/keyboard"] = "system.toml"
    return found
