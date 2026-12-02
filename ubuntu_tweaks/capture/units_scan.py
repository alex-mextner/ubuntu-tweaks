"""Section 3b of `capture`: the ``units.toml`` proposal, from the systemd user units that are enabled on this machine.

Accessed via: ``plan.build_plan``. Read-only: it lists the entries of ``~/.config/systemd/user/*.wants`` and
``*.requires`` (what ``systemctl --user enable`` creates) and keeps the units whose file lives in
``~/.config/systemd/user`` (an instance counts through its template). Units the system or the desktop ships are not
proposed: they are not the user's to declare. The reason comment of a proposed name is the unit's ``Description=``.
Marks: ``+`` not yet in the profile's ``units.toml`` ``enable`` list, ``=`` already there; a unit the profile
``disable``s is left out, and so is a unit whose file the files section did not adopt or that holds a secret (in the
file or a drop-in, of the template or of the instance, with the same email exemption as the files section). The reason
comment is read from the ``[Unit]`` section only, without control characters (TOML refuses them in a comment).

Public API: ``UnitItem``, ``scan_units(home, profile, not_adopted=(), email_exempt_keys=())``.
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from collections.abc import Collection, Iterable
from pathlib import Path

from ubuntu_tweaks.capture.rules import Mark
from ubuntu_tweaks.capture.secrets import scan_text
from ubuntu_tweaks.profile import UNIT_SUFFIXES, USER_UNIT_DIR, Profile, unit_template

_DESCRIPTION = re.compile(r"^Description=(.*)$")
_SECTION = re.compile(r"^\[([^\]]*)\]\s*$")
_READ_LIMIT = 65536
_REASON_LIMIT = 80


@dataclass(frozen=True)
class UnitItem:
    name: str
    mark: Mark
    reason: str


def _description(source: Path) -> str:
    try:
        with source.open("rb") as handle:
            text = handle.read(_READ_LIMIT).decode("utf-8", errors="replace")
    except OSError:
        return ""
    reason = ""
    in_unit = False
    for line in text.splitlines():
        stripped = line.strip()
        if header := _SECTION.match(stripped):
            in_unit = header.group(1) == "Unit"
        elif in_unit and (match := _DESCRIPTION.match(stripped)):
            reason = match.group(1)  # the last one wins, as in systemd
    reason = " ".join("".join(c for c in reason if unicodedata.category(c) != "Cc" or c.isspace()).split())
    if scan_text(reason):  # a token in a description never becomes a comment of units.toml
        return ""
    return reason if len(reason) <= _REASON_LIMIT else reason[: _REASON_LIMIT - 1] + "…"


def _has_secret(path: Path, email_exempt_keys: Iterable[str]) -> bool:
    try:
        return bool(scan_text(path.read_text(encoding="utf-8", errors="replace"), exempt_email_keys=email_exempt_keys))
    except OSError:
        return False


def _tainted(directory: Path, name: str, source: Path, email_exempt_keys: Iterable[str]) -> bool:
    """A secret in the unit file or in a drop-in of the unit (the template's ``<template>.d`` and, for an instance, its
    own ``<instance>.d``): the files section skips that file, and a unit without its file (or without the environment
    of its drop-in) is no use on another machine. Checked here too, so ``--only units`` does not propose it either."""
    drop_in_dirs = dict.fromkeys((f"{source.name}.d", f"{name}.d"))
    paths = [source]
    for dirname in drop_in_dirs:
        paths += sorted((directory / dirname).glob("*.conf"))
    return any(_has_secret(path, email_exempt_keys) for path in paths)


def scan_units(
    home: Path,
    profile: Profile,
    not_adopted: Collection[str] = (),
    email_exempt_keys: Iterable[str] = (),
) -> list[UnitItem]:
    """``not_adopted``: ``$HOME``-relative unit files the files section skipped (a secret in them): a unit whose file
    the profile will not get is not proposed, ``apply`` could not enable it. ``email_exempt_keys``: the keys whose
    value may hold an email, the same list the files section scans with."""
    declared = profile.load_units()  # validates both layers before anything is proposed
    directory = home / USER_UNIT_DIR
    found: dict[str, str] = {}
    for suffix in (".wants", ".requires"):
        for group in sorted(directory.glob(f"*{suffix}")):
            if not group.is_dir():
                continue
            for entry in sorted(group.iterdir()):
                name = entry.name
                if name in found or name in declared.disable or not name.endswith(UNIT_SUFFIXES):
                    continue
                source = directory / name
                if not os.path.lexists(source):
                    source = directory / unit_template(name)
                if (
                    os.path.lexists(source)
                    and source.relative_to(home).as_posix() not in not_adopted
                    and not _tainted(directory, name, source, email_exempt_keys)
                ):
                    found[name] = _description(source)
    return [UnitItem(name, "=" if name in declared.enable else "+", reason) for name, reason in sorted(found.items())]
