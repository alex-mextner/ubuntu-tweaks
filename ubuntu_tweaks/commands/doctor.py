"""``ubuntu-tweak doctor [--yes]``: check the tools the CLI and the modules need.

Accessed via: ``bin/ubuntu-tweak doctor``; ``commands/apply.py`` and ``commands/init.py`` run
``ensure_requirements`` (and reuse ``requirements`` / ``missing`` / ``install``) so one ``--commit`` repairs everything.

Checks ``python3-gi`` (importable ``gi``), ``dconf-cli`` (``dconf``), ``git``, ``glib-compile-schemas``
(package ``libglib2.0-bin``) and every enabled module's ``[deps] apt`` (``dpkg-query``). A requirement
that an enabled module installs itself (``[install] apt``: ``git`` by ``base-tools`` / ``git-gh``, a
module's dependency) is reported ``planned``, not ``MISSING``: ``init`` / ``apply`` install it, so
``doctor`` does not fail on tools the pipeline is about to install. Read-only unless ``--yes``, which
first obtains root once (``elevation.RootSession``: exit 6 with the command to run when it cannot) and
installs the missing apt packages with ``sudo apt-get install -y`` (without sudo when already root).
Exit 0 when nothing is missing, 3 when something is (still missing after ``--yes`` counts too). Does
not import PyGObject: it must work without it.

Public API: ``Requirement(label, apt, needed_by, present, planned_by=None, needed_by_key=None, module=None)``,
``requirements(ctx)``,
``planned_installs(ctx)``, ``missing(requirements)``, ``install(missing)``, ``ensure_requirements(ctx, args, root,
*, command, ...)`` (the requirements step that ``apply`` and ``init`` run with ``--commit``: install, no question),
``register(subparsers)``, ``run(ctx, args)``.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ubuntu_tweaks import ui
from ubuntu_tweaks.actions import Phase
from ubuntu_tweaks.commands._support import has_gi, root_session, say
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.elevation import RootSession
from ubuntu_tweaks.errors import ExitCode
from ubuntu_tweaks.manifest import module_defaults
from ubuntu_tweaks.process import elevate
from ubuntu_tweaks.process import run as run_command


@dataclass(frozen=True)
class Requirement:
    label: str
    apt: str
    needed_by: str
    present: Callable[[], bool]
    planned_by: str | None = None
    needed_by_key: str | None = None  # wording key of ``needed_by`` for the interactive layout
    module: str | None = None  # the ``{name}`` of a ``doctor.by.module`` key


def apt_installed(package: str) -> bool:
    try:
        result = subprocess.run(
            ["dpkg-query", "-W", "-f=${Status}", package], capture_output=True, text=True, check=False, timeout=30
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and "install ok installed" in result.stdout


def _binary(name: str) -> Callable[[], bool]:
    return lambda: shutil.which(name) is not None


def planned_installs(ctx: Context) -> dict[str, str]:
    """apt package -> the enabled module whose ``[install] apt`` installs it (the first, by order)."""
    manifests = ctx.manifests()
    config = ctx.profile.load_config(module_defaults(manifests))
    planned: dict[str, str] = {}
    for manifest in sorted(manifests, key=lambda item: (item.order, item.name)):
        # only `phase = "base"` installs run before the submodule init that needs git
        if manifest.phase is Phase.BASE and ctx.selects(manifest.name) and config.module_enabled(manifest.name):
            for package in manifest.install.apt:
                planned.setdefault(package, manifest.name)
    return planned


def requirements(ctx: Context, *, honor_planned: bool = True) -> list[Requirement]:
    """What the CLI and the modules need. ``python3-gi``, ``dconf-cli`` and ``libglib2.0-bin`` are needed to
    build the plan at all, so they stay hard; ``git`` and the modules' ``[deps] apt`` that an enabled module
    installs itself (``[install] apt``) are ``planned``, not missing (``honor_planned=False``, used by
    ``init --no-sudo`` whose root actions are skipped, keeps them hard)."""
    planned = planned_installs(ctx) if honor_planned else {}
    found = [
        Requirement("python3-gi (PyGObject)", "python3-gi", "the CLI", has_gi, needed_by_key="doctor.by.cli"),
        Requirement("dconf", "dconf-cli", "settings", _binary("dconf"), needed_by_key="doctor.by.settings"),
        Requirement(
            "git", "git", "submodules, update", _binary("git"), planned.get("git"), needed_by_key="doctor.by.git"
        ),
        Requirement(
            "glib-compile-schemas",
            "libglib2.0-bin",
            "extension schemas",
            _binary("glib-compile-schemas"),
            needed_by_key="doctor.by.schemas",
        ),
    ]
    manifests = ctx.manifests()
    config = ctx.profile.load_config(module_defaults(manifests))
    for manifest in manifests:
        if not ctx.selects(manifest.name) or not config.module_enabled(manifest.name):
            continue
        for package in manifest.deps.apt:
            found.append(
                Requirement(
                    package,
                    package,
                    f"module {manifest.name}",
                    lambda package=package: apt_installed(package),
                    planned.get(package),
                    "doctor.by.module",
                    manifest.name,
                )
            )
    return found


def missing(needed: Sequence[Requirement]) -> list[Requirement]:
    """What is absent and that no enabled module will install: ``init`` / ``apply`` install the planned ones."""
    return [item for item in needed if item.planned_by is None and not item.present()]


def install(absent: Sequence[Requirement]) -> None:
    packages = sorted({item.apt for item in absent})
    if not packages:
        return
    run_command(elevate(["apt-get", "install", "-y", *packages]))


def _state(item: Requirement, absent_labels: set[str]) -> str:
    if item.label in absent_labels:
        return "MISSING"
    return "planned" if item.planned_by is not None and not item.present() else "ok"


def _needed_by(item: Requirement) -> str:
    """``needed_by`` in the language of the interactive layout; the stored text stays the English of plain output."""
    if item.needed_by_key is None:
        return item.needed_by
    return ui.t(item.needed_by_key, name=item.module) if item.module else ui.t(item.needed_by_key)


def _report_rich(needed: Sequence[Requirement], absent_labels: set[str]) -> None:
    kinds = {"MISSING": "error", "planned": "manual", "ok": "ok"}
    rows = []
    for item in needed:
        state = _state(item, absent_labels)
        note = f"{_needed_by(item)}; {ui.t('doctor.apt', apt=item.apt)}"
        if state == "planned":
            note += f"; {ui.t('doctor.planned', module=item.planned_by)}"
        rows.append(
            (ui.badge(kinds[state], label=ui.t(f"doctor.state.{state.lower()}")), item.label, ui.style(note, "dim"))
        )
    print("\n".join(ui.table((ui.t("doctor.col.state"), ui.t("doctor.col.tool"), ui.t("doctor.col.why")), rows)))


def report(needed: Sequence[Requirement]) -> list[Requirement]:
    absent = missing(needed)
    absent_labels = {item.label for item in absent}
    if ui.rich():
        _report_rich(needed, absent_labels)
        return absent
    for item in needed:
        state = _state(item, absent_labels)
        note = f" -> `init`/`apply` installs it (module {item.planned_by})" if state == "planned" else ""
        print(f"  {state:<7} {item.label} [apt: {item.apt}] ({item.needed_by}){note}")
    return absent


def ensure_requirements(
    ctx: Context,
    args: argparse.Namespace,
    root: RootSession,
    *,
    command: str,
    show_report: bool = False,
    skipped: str = "apply",
) -> int | None:
    """The requirements step of ``apply`` / ``init``: with ``--commit`` the missing apt packages are installed
    (root is obtained once, through ``root``; no question: ``--commit`` is the consent), without it the packages
    are only named. Returns the exit code that ends the run (3: still missing after the install, or
    ``python3-gi`` missing so that ``skipped`` cannot be computed), ``None`` when the plan can be built."""
    needed = requirements(ctx, honor_planned=not args.no_sudo)  # no sudo: the module's apt batch cannot run
    absent = report(needed) if show_report else missing(needed)
    if absent:
        packages = " ".join(sorted({item.apt for item in absent}))
        if not args.commit:
            say("info", ui.local("doctor.would_install", command=command, packages=packages))
        elif args.no_sudo:
            say("manual", ui.local("doctor.no_sudo", packages=packages))
        else:
            root.require(1, f"apt-get install {packages}")
            install(absent)
            absent = missing(needed)
            if absent:
                say("error", ui.local("doctor.still_missing", labels=", ".join(item.label for item in absent)))
                return int(ExitCode.DRIFT)
    if missing([item for item in needed if item.apt == "python3-gi"]):
        say("error", ui.local("doctor.gi_missing", skipped=skipped))
        return int(ExitCode.DRIFT)
    return None


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("doctor", help="check required packages and binaries (--yes installs them)")
    parser.add_argument("--yes", action="store_true", help="install the missing apt packages with sudo")
    parser.set_defaults(handler=run)


def run(ctx: Context, args: argparse.Namespace) -> int:
    needed = requirements(ctx)
    if ui.rich():
        print(ui.heading("ubuntu-tweak doctor"))
        print("\n".join(ui.wrap(ui.t("doctor.intro"), indent=2)))
        print()
    absent = report(needed)
    if not absent:
        if ui.rich():
            print(f"\n{ui.symbol('ok')} {ui.style(ui.t('doctor.all_present'), 'green', 'bold')}")
        else:
            print("All requirements are present.")
        return int(ExitCode.OK)
    packages = " ".join(sorted({item.apt for item in absent}))
    if not args.yes:
        if ui.rich():
            print(f"\n{ui.symbol('error')} {ui.style(ui.t('doctor.n_missing', n=len(absent)), 'red', 'bold')}")
            print("  " + ui.style(ui.t("doctor.install_with"), "dim") + " " + ui.command("ubuntu-tweak doctor --yes"))
            print("  " + ui.style(ui.t("doctor.this_runs", packages=packages), "dim"))
        else:
            print(
                f"{len(absent)} missing. Install with: ubuntu-tweak doctor --yes   (sudo apt-get install -y {packages})"
            )
        return int(ExitCode.DRIFT)
    with root_session(args, "doctor --yes") as root:
        root.require(1, f"apt-get install {packages}")
        install(absent)
    print(ui.local("doctor.after"))
    absent = report(needed)
    return int(ExitCode.DRIFT if absent else ExitCode.OK)
