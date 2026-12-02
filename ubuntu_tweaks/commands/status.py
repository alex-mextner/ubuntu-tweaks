"""``ubuntu-tweak status``: drift both ways, grouped as Missing / Modified / Extra / Manual.

Accessed via: ``bin/ubuntu-tweak status [--only a,b] [--explain|-v] [--json]``.

Uses the same plan as ``apply`` (so the same ``check()``s): a pending action of kind ``set-key`` or
``link-replace`` is **Modified**, every other pending kind is **Missing**. **Extra** lines come from
the planners' optional ``extras()`` and are printed only when ``--only`` is not given. **Manual** holds
the planners' warnings (things only the user can decide, e.g. a missing git identity); it never
changes the exit code. Exit 3 when anything is Missing or Modified; extras and manual alone exit 0.
Read-only. The last line is the one-line coverage summary (``ubuntu-tweak coverage`` has the table; JSON key
``coverage``, ``null`` with ``--only``): a count per class (``N untracked (M ticketed)`` when some have a ticket; the
JSON object also has ``ticketed``), and untracked items never change status's exit code.

Two layouts, same facts and same exit codes. The *plain* layout (pipes, ``--plain``) is the compact
``Missing (n):`` / ``Modified (n):`` / ``Extra (n):`` text with ``[kind]`` labels. The *interactive* layout
(a terminal, ``--color always``, or ``--explain``) is the explained one: a header, a one-line verdict
with the next command, then one section per class with a plain-language definition and what fixes it,
items grouped by module as ``badge + what`` with a dim ``why`` line, counts, a legend, and with
``--explain`` / ``-v`` the exit-code table. ``--json`` prints the same data machine-readably.

Public API: ``register(subparsers)``, ``run(ctx, args)``, ``classify(plan)``.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence

from ubuntu_tweaks import journal, ui
from ubuntu_tweaks.actions import Action, Plan
from ubuntu_tweaks.commands import coverage as coverage_command
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.coverage import Totals
from ubuntu_tweaks.errors import ExitCode

MODIFIED_KINDS = frozenset({"set-key", "link-replace", "dotfiles-link-replace"})


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser("status", help="show drift: missing, modified and extra items (exit 3 on drift)")
    parser.add_argument(
        "--explain",
        "--verbose",
        "-v",
        dest="explain",
        action="store_true",
        help="always use the explained layout and print what the exit codes mean",
    )
    parser.add_argument("--json", action="store_true", help="print the drift as JSON (same exit codes)")
    parser.set_defaults(handler=run)


def classify(plan: Plan) -> tuple[list[Action], list[Action]]:
    """``(missing, modified)`` in plan order."""
    modified = [action for action in plan.actions if action.kind in MODIFIED_KINDS]
    missing = [action for action in plan.actions if action.kind not in MODIFIED_KINDS]
    return missing, modified


def _section(title: str, lines: list[str]) -> None:
    print(f"{title} ({len(lines)}):")
    print("\n".join(f"  {line}" for line in lines) if lines else "  none")


def verdict(missing: int, modified: int, extra: int, manual: int) -> list[str]:
    """The one-line summary and the next command."""
    if missing or modified:
        parts = [ui.t("count.missing", n=missing)] if missing else []
        parts += [ui.t("count.modified", n=modified)] if modified else []
        parts += [ui.t("count.extra", n=extra)] if extra else []
        parts += [ui.t("count.manual", n=manual)] if manual else []
        head = ui.wrap(", ".join(parts), first=f"{ui.symbol('error')} ", names=("red", "bold"))
        return [*head, *ui.wrap(ui.t("verdict.next"), indent=2, names=("cyan",))]
    if manual:
        text = ui.t("verdict.sync_manual", n=manual) + (f" ({ui.t('count.extra', n=extra)})" if extra else "")
        return ui.wrap(text, first=f"{ui.symbol('manual')} ", names=("yellow", "bold"))
    text = ui.t("verdict.sync_extra", extra=extra) if extra else ui.t("verdict.sync")
    return ui.wrap(text, first=f"{ui.symbol('ok')} ", names=("green", "bold"))


def _group(actions: list[Action]) -> dict[str, list[Action]]:
    groups: dict[str, list[Action]] = {}
    for action in actions:
        groups.setdefault(action.scope or ui.t("group.general"), []).append(action)
    return groups


def _item_lines(action: Action, *, show_why: bool) -> list[str]:
    tag = "[sudo] " if action.needs_root else ""
    lines = ui.wrap(action.display(full=False), first=f"    {ui.symbol('need')} ", names=(), accent=tag)
    if show_why and action.why():
        lines += ui.wrap(f"{ui.t('why')} {action.why()}", indent=6)
    return lines


def _section_lines(key: str, kind: str, count: int, *, explain: bool) -> list[str]:
    lines = ["", ui.section(ui.t(f"section.{key}"), count, kind)]
    if count or explain:
        lines += ui.wrap(ui.t(f"section.{key}.what"), indent=2)
        lines += ui.wrap(ui.t(f"section.{key}.fix"), indent=2, names=("cyan",))
    if not count:
        lines.append("  " + ui.style(ui.t("none"), "dim"))
    return lines


def render_rich(
    header: list[str],
    missing: list[Action],
    modified: list[Action],
    extras: list[str] | None,
    warnings: list[str],
    *,
    explain: bool,
    coverage: Totals | None = None,
    outlook: Sequence[tuple[str, str]] = (),
) -> str:
    lines = [*header, ""]
    lines += verdict(len(missing), len(modified), len(extras or ()), len(warnings))
    for key, actions in (("missing", missing), ("modified", modified)):
        lines += _section_lines(key, "error" if actions else "ok", len(actions), explain=explain)
        for group, members in _group(actions).items():
            lines.append("  " + ui.style(group, "bold"))
            seen: set[str] = set()
            for action in members:
                lines += _item_lines(action, show_why=action.kind not in seen)
                seen.add(action.kind)
    if extras is None:  # --only: extras are not looked for, which is not the same as none
        lines += [
            "",
            ui.section(ui.t("section.extra"), None, "extra"),
            *ui.wrap(ui.t("section.extra.not_checked"), indent=2),
        ]
    else:
        lines += _section_lines("extra", "extra", len(extras), explain=explain)
    for extra in extras or ():
        lines += ui.wrap(extra, first=f"    {ui.symbol('extra')} ", names=())
    lines += _section_lines("manual", "manual", len(warnings), explain=explain)
    for warning in warnings:
        lines += ui.wrap(warning, first=f"    {ui.symbol('manual')} ", names=("yellow",))
    if outlook:
        lines += ["", ui.section(ui.t("section.outlook"), len(outlook), "ok")]
        for module, line in outlook:
            lines += ui.wrap(f"{module}: {line}", first=f"    {ui.symbol('ok')} ", names=())
    if coverage is not None:
        lines += ["", *coverage_command.summary_rich(coverage)]
    lines += ["", *ui.legend()]
    if missing or modified:
        lines += ["", ui.heading(ui.t("next"))]
        for command, key in (("ubuntu-tweak apply", "next.apply"), ("ubuntu-tweak apply --commit", "next.commit")):
            lines += [f"  {ui.command(command)}", *ui.wrap(ui.t(key), indent=6)]
    if explain:
        lines += ["", ui.heading(ui.t("exit.title"))]
        for code in ("0", "3", "other"):
            lines += ui.wrap(ui.t(f"exit.{code}"), indent=2)
    return "\n".join(lines)


def _json(
    ctx: Context,
    missing: list[Action],
    modified: list[Action],
    extras: list[str] | None,
    warnings: list[str],
    coverage: Totals | None = None,
    outlook: Sequence[tuple[str, str]] = (),
) -> str:
    def entry(action: Action) -> dict[str, object]:
        return {
            "kind": action.kind,
            "module": action.scope,
            "description": action.describe(),
            "why": ui.kind_why(action.kind, "en"),  # always English: a script must not depend on the language
            "needs_root": action.needs_root,
        }

    drift = bool(missing or modified)
    document = {
        "machine": ctx.profile.machine,
        "profile": str(ctx.profile.root),
        "in_sync": not drift,
        "missing": [entry(action) for action in missing],
        "modified": [entry(action) for action in modified],
        "extra": extras,  # None with --only: null, not an empty list
        "manual": warnings,
        "outlook": dict(outlook),  # module -> the line it reports about what comes next
        "coverage": None
        if coverage is None
        else {**{kind.value: coverage[kind] for kind in coverage_command.ORDER}, "ticketed": coverage.ticketed},
        "exit_code": int(ExitCode.DRIFT if drift else ExitCode.OK),
    }
    return json.dumps(document, ensure_ascii=False, indent=2)


def last_run_lines() -> list[str]:
    """The failed / blocked / deferred items of the last ``apply --commit`` (the run journal), one line each."""
    last = journal.previous(journal.journal_path())
    if last is None:
        return []
    problems = last.problems()
    if not last.finished:
        lines = [ui.local("lastrun.interrupted")]
        for entry in last.running():
            lines.append(
                f"  {ui.local('lastrun.stood_at')} [{entry.kind}] {entry.text}"
                + (f" ({entry.detail})" if entry.detail else "")
            )
        return lines
    if not problems:
        return []
    lines = [ui.local("lastrun.header", command=last.command, code=last.exit_code, n=len(problems))]
    lines += [
        f"  {_status_word(entry.status)}: [{entry.kind}] {entry.text}" + (f": {entry.detail}" if entry.detail else "")
        for entry in problems
    ]
    return lines


def _status_word(status: str) -> str:
    """A journal status in the language of the interactive layout; one without wording stays as the journal wrote it."""
    return ui.local(f"lastrun.status.{status}") if status in ("failed", "blocked", "deferred") else status


def _print_last_run() -> None:
    lines = last_run_lines()
    if lines:
        print("\n".join(lines))


def run(ctx: Context, args: argparse.Namespace) -> int:
    from ubuntu_tweaks.commands._support import require_gi

    require_gi()
    from ubuntu_tweaks import reconcile
    from ubuntu_tweaks.planners import collect_extras, collect_warnings, system_modules

    backend = reconcile.open_backend(ctx)
    plan = reconcile.build_plan(ctx, backend)
    missing, modified = classify(plan)
    extras = None if ctx.only else collect_extras(ctx, backend)  # not looked for with --only: None, not "none"
    warnings = collect_warnings(ctx, backend)
    coverage = None if ctx.only else coverage_command.counts(coverage_command.scan(ctx))
    outlook = system_modules.outlooks(ctx)
    code = int(ExitCode.DRIFT if missing or modified else ExitCode.OK)
    explain = getattr(args, "explain", False)  # direct callers (tests) pass a bare Namespace
    if getattr(args, "json", False):
        print(_json(ctx, missing, modified, extras, warnings, coverage, outlook))
        return code
    if ui.rich() or (explain and not ui.plain()):
        header = reconcile.header_lines(ctx, "status")
        print(
            render_rich(
                header, missing, modified, extras, warnings, explain=explain, coverage=coverage, outlook=outlook
            )
        )
        _print_last_run()
        return code
    print("\n".join(reconcile.profile_lines(ctx)))
    _section("Missing", [f"[{a.kind}] {a.line()}" for a in missing])
    _section("Modified", [f"[{a.kind}] {a.line()}" for a in modified])
    if extras is None:
        print(f"Extra: {ui.local('section.extra.not_checked')}")
    else:
        _section("Extra", extras)
    if warnings:
        print("Warnings:")
        print("\n".join(f"  {line}" for line in warnings))
    if outlook:
        print("Outlook:")
        print("\n".join(f"  {module}: {line}" for module, line in outlook))
    if coverage is not None:
        print(coverage_command.summary_plain(coverage))
    _print_last_run()
    return code
