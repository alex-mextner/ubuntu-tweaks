"""``ubuntu-tweak capture``: inventory of the live system as the exact diff the profile would receive.

Accessed via: ``cli.py`` discovers this module and calls ``register``.

Preview is the default and is read-only (the global ``--dry-run`` is the same, spelled out; ``cli`` refuses it
with ``--commit``, and ``--report`` writes a file so a dry run refuses that too). The report opens with a SUMMARY block; ``--summary`` prints only that block. ``--commit``
writes the same plan into the profile working tree (settings bundles edited in place, allow-listed files
with backup + symlink, packages.toml and system.toml edited in place) and never runs ``git commit``.
``--report FILE.md`` writes the report as markdown (full values; the terminal clips long cells); ``-v``
also lists entries already equal to the profile and every cache-state candidate; ``--only`` (global flag)
takes panel ids and the section names ``files``, ``packages``, ``system``, ``units``. Exit 0; 2 invalid config
(``--dry-run`` with ``--report``); 5 refused (secret finding or unsafe path, nothing written).

Heavy imports (``gi`` through the settings backend) happen inside the functions so ``--help``
stays fast. ``execute`` is the body with every system input injected (tests); ``run`` wires the
real ones.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from ubuntu_tweaks import ui
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.errors import ConfigError

if TYPE_CHECKING:
    from ubuntu_tweaks.capture.report import Document
    from ubuntu_tweaks.capture.system_scan import Runner
    from ubuntu_tweaks.settings import SettingsBackend


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "capture",
        help="preview (or with --commit write) what the live system would add to the profile",
        description=(
            "Read-only inventory of the live system, printed as the exact diff the profile would receive: a SUMMARY "
            "block first, then the detail tables. --commit writes it into the profile working tree (no git commit); "
            "the global --dry-run is the explicit no-write mode (the default preview, so it excludes --commit)."
        ),
    )
    parser.add_argument("--commit", action="store_true", help="write the plan into the profile (default: preview only)")
    parser.add_argument("--summary", action="store_true", help="print only the SUMMARY block, not the detail tables")
    parser.add_argument("--report", metavar="FILE.md", help="also write the report as markdown")
    parser.add_argument("-v", "--verbose", action="store_true", help="also list entries equal to the profile")
    parser.set_defaults(handler=run)


def _capture_table(ctx: Context) -> dict[str, object]:
    table = ctx.profile.load_config().get("capture")
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise ConfigError("profile [capture] must be a table")
    return dict(table)


def execute(
    ctx: Context,
    args: argparse.Namespace,
    backend: SettingsBackend,
    *,
    home: Path,
    now: datetime,
    run: Runner,
    state_home: Path | None = None,
    **sources: Path,
) -> int:
    """``state_home`` is where backups go (default ``<home>/.local/state``); ``sources`` may carry
    ``installer_baseline``, ``snap_seed`` and ``keyboard_file``."""
    from ubuntu_tweaks.bundles import module_gate
    from ubuntu_tweaks.capture.commit import commit
    from ubuntu_tweaks.capture.plan import build_plan
    from ubuntu_tweaks.capture.report import build_document, render_markdown, render_text
    from ubuntu_tweaks.capture.rules import load_rules
    from ubuntu_tweaks.capture.wording import Wording, class_help

    if args.dry_run and args.report:
        raise ConfigError("--report writes a file; a --dry-run writes nothing (drop one of them)")
    if args.commit and args.summary:
        raise ConfigError("--summary prints only the summary; use --dry-run, or drop --summary to commit")
    rules = load_rules(_capture_table(ctx))
    plan = build_plan(
        ctx.profile,
        rules,
        backend,
        home=home,
        only=ctx.only,
        run=run,
        module_enabled=module_gate(ctx.modules_dir, ctx.profile),
        **sources,
    )

    def document_in(lang: str) -> Document:
        return build_document(
            plan,
            machine=ctx.profile.machine,
            commit=args.commit,
            verbose=args.verbose,
            dry_run=args.dry_run,
            summary_only=args.summary,
            lang=lang,
        )

    # Only the interactive output speaks the chosen language: a pipe, --plain and the markdown file stay English.
    shown_lang = ui.lang() if ui.rich() else "en"
    words = Wording(shown_lang)
    document = document_in(shown_lang)
    print(ui.decorate(render_text(document), "capture"), end="")
    if ui.rich() and not args.summary:
        print()
        print("\n".join(class_help()))
    if args.report:
        report = Path(args.report)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(render_markdown(document if shown_lang == "en" else document_in("en")), encoding="utf-8")
        print(ui.say("info", words("report.written", path=report)))
    if args.commit:
        for line in commit(plan, email_exempt_keys=rules.email_exempt_keys, home=home, now=now, state_home=state_home):
            print(ui.say("ok", words.commit_line(line)))
        print(ui.say("info", words("commit.nothing_committed", root=ctx.profile.root)))
    return 0


def run(ctx: Context, args: argparse.Namespace) -> int:
    from ubuntu_tweaks.backup import default_state_home
    from ubuntu_tweaks.capture.system_scan import default_runner
    from ubuntu_tweaks.settings import GioBackend

    home = Path.home()
    backend = GioBackend.with_extensions(home)
    return execute(
        ctx,
        args,
        backend,
        home=home,
        now=datetime.now(UTC),
        run=default_runner,
        state_home=default_state_home(),
    )
