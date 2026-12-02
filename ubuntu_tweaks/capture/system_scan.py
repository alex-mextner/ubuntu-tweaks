"""Section 3 of `capture`: the ``packages.toml`` and ``system.toml`` proposals.

Accessed via: ``plan.build_plan``. Read-only: ``apt-mark showmanual``, ``apt-cache depends``,
``snap list``, ``flatpak list``, ``timedatectl show``, ``localectl status`` and two files
(``/etc/default/keyboard``, the installer baseline) read through an injectable ``Runner`` so tests
need no system tools. A missing tool is an empty answer, never an error.

Packages: apt = manually installed packages minus the installer baseline
(``/var/log/installer/initial-status.gz`` when present, else the direct dependencies of the
Ubuntu metapackages) minus the ``[packages] ignore`` globs (kernels, language packs, runtime
libraries; ``keep`` globs win). snap = installed snaps minus base/plumbing snaps and the seeded
ones. flatpak = installed applications. Marks: ``+`` not yet in the profile's ``packages.toml``,
``=`` already there.

System: timezone (a machine-overlay value), locale and console keyboard (shared unless the overlay
already sets the key), marked ``+`` / ``~`` / ``=`` against the layer the value is written to.

Public API: ``Runner``, ``default_runner``, ``scan_packages``, ``scan_apt`` / ``scan_snaps`` (what is proposed and
what is refused with the reason: the coverage adapter reuses them), ``Scan``, ``scan_system``, ``PackageItem``,
``SystemItem``.
"""

from __future__ import annotations

import gzip
import os
import re
import subprocess
import tempfile
import zlib
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ubuntu_tweaks.capture.rules import Mark, PackageRules
from ubuntu_tweaks.profile import Packages

type Runner = Callable[[Sequence[str]], str | None]

INSTALLER_BASELINE = Path("/var/log/installer/initial-status.gz")
SNAP_SEED = Path("/var/lib/snapd/seed/seed.yaml")
KEYBOARD_FILE = Path("/etc/default/keyboard")
_DEPENDS = re.compile(r"^[ |]*(?:Pre)?Depends: ([^<\s]\S*)$")


@dataclass(frozen=True)
class PackageItem:
    manager: Literal["apt", "snap", "flatpak"]
    name: str
    mark: Mark
    reason: str = ""  # the profile's comment on an entry already there; "" otherwise


@dataclass(frozen=True)
class SystemItem:
    key: str  # "timezone", "locale", "keyboard.layout", ...
    value: str
    machine: bool
    mark: Mark
    previous: str | None
    reason: str = ""


def default_runner(argv: Sequence[str]) -> str | None:
    try:
        done = subprocess.run(list(argv), capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def _lines(output: str | None) -> list[str]:
    return [line.strip() for line in (output or "").splitlines() if line.strip()]


def _installer_baseline(path: Path) -> set[str] | None:
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as handle:
            return {match.group(1) for line in handle if (match := re.match(r"Package: (\S+)", line))}
    except (OSError, EOFError, zlib.error):
        return None


def _metapackage_baseline(run: Runner, metapackages: Sequence[str]) -> set[str]:
    names: set[str] = set(metapackages)
    for meta in metapackages:
        output = run(
            [
                "apt-cache", "depends", "--no-recommends", "--no-suggests", "--no-conflicts",
                "--no-breaks", "--no-replaces", "--no-enhances", meta,
            ]
        )  # fmt: skip
        names.update(match.group(1) for line in (output or "").splitlines() if (match := _DEPENDS.match(line)))
    return names


def _flatpak_apps(run: Runner, user_dir: Path | None) -> set[str]:
    """Installed flatpak applications without creating state: a plain ``flatpak list`` creates the
    user installation (``~/.local/share/flatpak``), so the user scope is asked only when that
    directory exists, the system scope otherwise, and the cache flatpak writes goes to a temporary
    directory."""
    if user_dir is None:
        data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        user_dir = Path(data_home) / "flatpak"
    scopes = ["--system", *(["--user"] if user_dir.is_dir() else [])]
    names: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="ubuntu-tweak-flatpak-cache.") as cache:
        for scope in scopes:
            argv = ["env", f"XDG_CACHE_HOME={cache}", "flatpak", "list", scope, "--app", "--columns=application"]
            names.update(_lines(run(argv)))
    return names


@dataclass(frozen=True)
class Scan:
    """What capture proposes (``kept``, sorted) and what it refuses with the reason (``refused``)."""

    kept: list[str]
    refused: dict[str, str]
    note: str = ""


def scan_apt(run: Runner, rules: PackageRules, *, installer_baseline: Path = INSTALLER_BASELINE) -> Scan:
    """The manually installed packages split into the ones capture proposes and the ones it refuses; the
    coverage adapter asks the same question, so the two always agree."""
    baseline = _installer_baseline(installer_baseline)
    note = f"apt baseline: {installer_baseline}"
    baseline_reason = "installer baseline"
    if baseline is None:
        baseline = _metapackage_baseline(run, rules.metapackages)
        note = "apt baseline: dependencies of " + ", ".join(rules.metapackages) + " (no installer baseline file)"
        baseline_reason = "distribution base (capture rule: dependency of " + ", ".join(rules.metapackages) + ")"
    manual = sorted(_lines(run(["apt-mark", "showmanual"])))
    priorities = (
        dict(
            line.split("\t", 1)
            for line in (run(["dpkg-query", "-W", "-f=${Package}\t${Priority}\n", *manual]) or "").splitlines()
            if "\t" in line
        )
        if manual
        else {}
    )
    kept: list[str] = []
    refused: dict[str, str] = {}
    for name in manual:
        if priorities.get(name) in ("required", "important"):
            refused[name] = "distribution base (capture rule: priority required or important)"
        elif name in baseline:
            refused[name] = baseline_reason
        elif name in rules.metapackages:
            refused[name] = "distribution base (capture rule: Ubuntu metapackage)"
        elif rules.ignore.matches(name) and not rules.keep.matches(name):
            refused[name] = "distribution base (capture rule: [packages] ignore)"
        else:
            kept.append(name)
    return Scan(kept, refused, note)


def scan_snaps(run: Runner, rules: PackageRules, *, snap_seed: Path = SNAP_SEED) -> Scan:
    seeded: set[str] = set()
    try:
        seeded = set(re.findall(r"^\s*-?\s*name:\s*(\S+)", snap_seed.read_text(encoding="utf-8"), re.MULTILINE))
    except (OSError, ValueError):
        pass
    kept: list[str] = []
    refused: dict[str, str] = {}
    for line in sorted(_lines(run(["snap", "list"]))[1:]):
        columns = line.split()
        name, notes = columns[0], columns[-1]
        if "base" in notes or "snapd" in notes:
            refused[name] = "distribution base (capture rule: snap base or snapd)"
        elif rules.ignore_snaps.matches(name):
            refused[name] = "distribution base (capture rule: [packages] ignore_snaps)"
        elif name in seeded:
            refused[name] = "installer baseline"
        else:
            kept.append(name)
    return Scan(kept, refused)


def scan_packages(
    run: Runner,
    rules: PackageRules,
    existing: Packages,
    *,
    installer_baseline: Path = INSTALLER_BASELINE,
    snap_seed: Path = SNAP_SEED,
    flatpak_user_dir: Path | None = None,
    reasons: Mapping[tuple[str, str], str] | None = None,
) -> tuple[list[PackageItem], str]:
    """Package proposals plus a one-line note on which apt baseline was used."""
    reasons = reasons or {}
    apt = scan_apt(run, rules, installer_baseline=installer_baseline)

    def item(manager: Literal["apt", "snap", "flatpak"], name: str, known: Collection[str]) -> PackageItem:
        if name not in known:
            return PackageItem(manager, name, "+")
        return PackageItem(manager, name, "=", reasons.get((manager, name), ""))

    items = [item("apt", name, existing.apt) for name in apt.kept]
    items += [item("snap", name, existing.snap) for name in scan_snaps(run, rules, snap_seed=snap_seed).kept]
    items += [item("flatpak", name, existing.flatpak) for name in sorted(_flatpak_apps(run, flatpak_user_dir))]
    return items, apt.note


def _mark(current: str, recorded: str | None) -> tuple[Mark, str | None]:
    if recorded is None:
        return "+", None
    return ("=", None) if recorded == current else ("~", recorded)


def _keyboard_values(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    found = {
        m.group(1): m.group(2) for m in re.finditer(r'^(XKB[A-Z]+)=["\']?([^"\'\n]*)["\']?\s*$', text, re.MULTILINE)
    }
    names = {"XKBMODEL": "model", "XKBLAYOUT": "layout", "XKBVARIANT": "variant", "XKBOPTIONS": "options"}
    return {names[key]: value for key, value in found.items() if key in names and value.strip(", ")}


def _layer_value(table: Mapping[str, object], key: str) -> str | None:
    """``timezone`` or ``keyboard.layout`` from a raw ``system.toml`` table."""
    node: object = table
    for part in key.split("."):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, str) else None


def scan_system(
    run: Runner,
    shared: Mapping[str, object],
    overlay: Mapping[str, object],
    keyboard_file: Path = KEYBOARD_FILE,
    reasons: Mapping[str, str] | None = None,
) -> list[SystemItem]:
    """``shared`` and ``overlay`` are the raw ``system.toml`` tables of the two layers. An item goes
    to the overlay when it is the timezone or the overlay already sets it (a shared write would
    never take effect: the overlay wins); it is compared with the layer it will be written to."""
    reasons = reasons or {}
    wanted: list[tuple[str, str]] = []
    timezone = (run(["timedatectl", "show", "-p", "Timezone", "--value"]) or "").strip()
    if timezone:
        wanted.append(("timezone", timezone))
    locale_match = re.search(r"System Locale:\s*LANG=(\S+)", run(["localectl", "status"]) or "")
    if locale_match:
        wanted.append(("locale", locale_match.group(1)))
    wanted += [(f"keyboard.{name}", value) for name, value in _keyboard_values(keyboard_file).items()]
    items: list[SystemItem] = []
    for key, value in wanted:
        machine = key == "timezone" or _layer_value(overlay, key) is not None
        mark, previous = _mark(value, _layer_value(overlay if machine else shared, key))
        items.append(SystemItem(key, value, machine, mark, previous, reasons.get(key, "") if mark == "=" else ""))
    return items
