"""``ubuntu-tweak coverage --check-profile``: the static gate of a profile's coverage rules (spec, *Coverage*).

Accessed via: ``commands/coverage.py`` (``run`` hands over to ``run_check`` before it needs PyGObject).

What it checks, over every rule source (the engine's ``coverage_defaults.toml``, every module's ``[[coverage]]``
enabled or not, the profile's ``coverage.toml`` and the machine overlay's):

- every file and manifest parses, with ``coverage.parse_rules``'s own errors: an ``untracked`` rule has a valid
  ``ticket`` and a ``reason``, an ``excluded`` / ``secret`` rule has a ``reason``, no other class has a ``ticket``;
- every ``match`` glob can match some item id: its literal head must lead into a known scheme prefix
  (``coverage.ITEM_PREFIXES``: ``dconf:/``, ``file:~/``, ``etc:/``, ``apt:``...), so ``~/.config/x`` or
  ``file:/home/me/x`` are caught;
- no pattern is listed twice in one layer (the first match of a layer wins, so the second never applies), and no layer
  restates a lower layer's identical pattern with the same class, reason and ticket (redundant; another class, or the
  same class with its own reason or ticket, is a real override);
- with ``online``, every ticket exists and is open, asked of ``gh issue view`` in the checkout the rule came from (a
  bare ``#N`` of the engine's or an engine module's rule in the tool's checkout, of any other rule in the profile's;
  ``owner/repo#N`` with ``--repo``; skipped with a note when ``gh`` is not installed);
- a manifest that does not parse is one problem and the other modules' rules are still read.

Assumptions: reads TOML files and the module manifests, optionally runs ``gh``; it never scans the machine, never
needs PyGObject and never writes.

Public API: ``Report``, ``check(ctx, *, online, process) -> Report`` and ``run_check(ctx, *, online, as_json,
process=None) -> int`` (0 clean, 2 invalid config).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ubuntu_tweaks.context import Context
from ubuntu_tweaks.coverage import ITEM_PREFIXES, Coverage, Layer, Rule, parse_rules
from ubuntu_tweaks.coverage_claims import patterns
from ubuntu_tweaks.coverage_rules import COVERAGE_TOML, DEFAULTS_TOML, drop_ins, profile_layer_files, rule_entries
from ubuntu_tweaks.errors import ConfigError, ExitCode
from ubuntu_tweaks.manifest import MANIFEST_FILE, Manifest, Origin, load_manifest, module_defaults
from ubuntu_tweaks.process import Process

_WILDCARDS = "*?["
_NOT_FOUND = ("could not resolve", "not found", "404", "no issue")


@dataclass(frozen=True)
class Report:
    problems: tuple[str, ...]
    notes: tuple[str, ...]
    rules: int
    tickets: tuple[str, ...]


@dataclass(frozen=True)
class _Located:
    """One rule and where it was written, as the message names it: ``<source> [[coverage]] #<n>``. ``home`` is the
    checkout the rule lives in, which a bare ``#N`` ticket of that rule belongs to."""

    rule: Rule
    where: str
    home: Path


type Sources = list[tuple[Layer, list[_Located]]]


def _parse_file(layer: Layer, label: str, path: Path, problems: list[str], home: Path) -> list[_Located]:
    """The rules of one file; an entry that does not parse is a problem and is left out."""
    try:
        entries = rule_entries(path)
    except ConfigError as error:
        problems.append(str(error))
        return []
    located: list[_Located] = []
    for number, entry in enumerate(entries, 1):
        try:
            (rule,) = parse_rules([entry], layer, label, first=number)
        except ConfigError as error:
            problems.append(str(error))
            continue
        located.append(_Located(rule, f"{label} [[coverage]] #{number}", home))
    return located


def _modules(ctx: Context, problems: list[str]) -> list[Manifest]:
    """Every module that parses, the engine's and the profile's own (a profile module replaces an engine module of the
    same name, as ``discover_modules`` does). Each broken manifest is one problem; the others are still read."""
    found: dict[str, Manifest] = {}
    places: tuple[tuple[Origin, Path], ...] = (("engine", ctx.modules_dir), ("profile", ctx.profile.modules_dir))
    for origin, directory in places:
        if not directory.is_dir() or (origin == "profile" and not ctx.profile.exists):
            continue
        for module_dir in sorted(directory.iterdir()):
            if not (module_dir / MANIFEST_FILE).is_file():
                continue
            found.pop(module_dir.name, None)  # a broken profile module still replaces the engine's
            try:
                found[module_dir.name] = load_manifest(module_dir, origin)
            except ConfigError as error:
                problems.append(str(error))
    return [found[name] for name in sorted(found)]


def _sources(ctx: Context, problems: list[str]) -> tuple[Sources, Sources]:
    """``(live, other)``: the rule sources that apply on this machine (the engine's, the enabled modules', the
    profile's, this machine's overlay) and the ones that do not (disabled modules, the overlays of other machines).
    Both are checked for syntax and patterns; only the live ones can duplicate or override each other."""
    live: Sources = []
    other: Sources = []
    files = [(Layer.ENGINE, "engine coverage_defaults.toml", DEFAULTS_TOML), *profile_layer_files(ctx)]
    for layer, label, path in files:
        home = ctx.repo_root if layer is Layer.ENGINE else ctx.profile.root
        live.append((layer, _parse_file(layer, label, path, problems, home)))
    machines = ctx.profile.root / "machines"
    for directory in sorted(machines.iterdir()) if machines.is_dir() else []:
        if directory.name != ctx.profile.machine and directory.is_dir():
            for path in [directory / COVERAGE_TOML, *drop_ins(directory)]:
                label = f"machines/{directory.name}/{path.relative_to(directory).as_posix()}"
                other.append((Layer.MACHINE, _parse_file(Layer.MACHINE, label, path, problems, ctx.profile.root)))
    manifests = _modules(ctx, problems)
    try:
        config = ctx.profile.load_config(module_defaults(manifests))
    except ConfigError as error:
        problems.append(str(error))
        config = None  # which modules are enabled is unknown: their rules are still checked, as the other kind
    for manifest in manifests:
        label = f"module {manifest.name}"
        home = ctx.repo_root if manifest.origin == "engine" else ctx.profile.root
        rules = [_Located(rule, f"{label} [[coverage]] #{n}", home) for n, rule in enumerate(manifest.coverage, 1)]
        rules += [
            _Located(
                Rule(patterns(claim), Coverage.TRACKED, "", Layer.MODULE, manifest.name),
                f"{label} [[coverage_claim]] #{n}",
                home,
            )
            for n, claim in enumerate(manifest.coverage_claims, 1)
        ]
        (live if config is not None and config.module_enabled(manifest.name) else other).append((Layer.MODULE, rules))
    return live, other


def unmatchable(pattern: str) -> bool:
    """True when no item id can ever match ``pattern``: its literal head cannot start any known id."""
    head = pattern
    for position, char in enumerate(pattern):
        if char in _WILDCARDS:
            head = pattern[:position]
            break
    if head == pattern:
        return not any(pattern.startswith(prefix) for prefix in ITEM_PREFIXES)
    return not any(prefix.startswith(head) or head.startswith(prefix) for prefix in ITEM_PREFIXES)


def _pattern_problems(located: Sequence[_Located]) -> list[str]:
    forms = ", ".join(ITEM_PREFIXES)
    return [
        f"{item.where}: match {pattern!r} can never match any item (ids start with one of {forms})"
        for item in located
        for pattern in item.rule.match
        if unmatchable(pattern)
    ]


def _same_statement(lower: Rule, upper: Rule) -> bool:
    """True when the two rules agree on class, reason and ticket. A rule that keeps the class
    but gives the real reason (a restore pointer for a ``secret``) or its own ticket is an override."""
    return (lower.coverage, lower.reason, lower.ticket) == (upper.coverage, upper.reason, upper.ticket)


def _duplicate_problems(sources: Sequence[tuple[Layer, list[_Located]]]) -> list[str]:
    by_layer: dict[Layer, list[_Located]] = {layer: [] for layer in Layer}
    for layer, located in sources:
        by_layer[layer] += located
    problems: list[str] = []
    for layer in Layer:
        first: dict[str, _Located] = {}
        for item in by_layer[layer]:
            for position, pattern in enumerate(item.rule.match):
                earlier = first.setdefault(pattern, item)
                if earlier is not item:
                    problems.append(
                        f"{item.where}: match {pattern!r} repeats {earlier.where}; the first matching rule of a layer "
                        "wins, so this one never applies"
                    )
                elif pattern in item.rule.match[:position]:
                    problems.append(
                        f"{item.where}: match {pattern!r} is listed twice in the same rule; the second never applies"
                    )
    for layer in Layer:
        for item in by_layer[layer]:
            for pattern in dict.fromkeys(item.rule.match):
                nearest = next(
                    (
                        lower
                        for lower_layer in reversed(Layer)
                        if lower_layer < layer
                        for lower in by_layer[lower_layer]
                        if pattern in lower.rule.match
                    ),
                    None,
                )
                if nearest is not None and _same_statement(nearest.rule, item.rule):
                    problems.append(
                        f"{item.where}: match {pattern!r} is redundant: {nearest.where} already says "
                        f"{item.rule.coverage.value}"
                    )
    return problems


def _verify_tickets(
    asked: Mapping[tuple[str, Path | None], str], process: Process, problems: list[str], notes: list[str]
) -> None:
    for (ticket, home), where in sorted(asked.items(), key=lambda pair: (pair[0][0], str(pair[0][1]))):
        repo, _, number = ticket.rpartition("#")
        argv = ["gh", "issue", "view", number, *(["--repo", repo] if repo else []), "--json", "state"]
        result = process.query(argv, timeout=30.0, cwd=home if home is not None and home.is_dir() else None)
        if result.returncode == 127:
            notes.append("online check skipped: gh is not installed, so no ticket was verified")
            return
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip().splitlines()
            said = detail[0] if detail else f"exit {result.returncode}"
            if any(text in (result.stderr + result.stdout).lower() for text in _NOT_FOUND):
                problems.append(f"ticket {ticket} ({where}) does not exist ({said})")
            else:
                problems.append(f"cannot verify {ticket} ({where}): gh said: {said}")
            continue
        try:
            state = str(json.loads(result.stdout)["state"])
        except (ValueError, KeyError, TypeError):
            problems.append(f"cannot verify {ticket} ({where}): gh printed no state")
            continue
        if state.upper() != "OPEN":
            problems.append(
                f"ticket {ticket} ({where}) is {state.lower()}: close the rule with it, or point it at an open ticket"
            )


def _asked_of(sources: Sequence[tuple[Layer, list[_Located]]]) -> dict[tuple[str, Path | None], str]:
    """``(ticket, checkout) -> the first rule that names it``: a bare ``#N`` is asked in the checkout the rule came
    from (the tool's for an engine or engine-module rule, the profile's for the rest), ``owner/repo#N`` anywhere."""
    asked: dict[tuple[str, Path | None], str] = {}
    for _layer, located in sources:
        for item in located:
            ticket = item.rule.ticket
            if ticket:
                asked.setdefault((ticket, None if ticket.rpartition("#")[0] else item.home), item.where)
    return asked


def check(ctx: Context, *, online: bool, process: Process) -> Report:
    problems: list[str] = []
    notes: list[str] = []
    live, other = _sources(ctx, problems)
    everything = [*live, *other]
    for _layer, located in everything:
        problems += _pattern_problems(located)
    problems += _duplicate_problems(live)
    asked = _asked_of(everything)
    tickets = sorted({ticket for ticket, _home in asked})
    if online:
        _verify_tickets(asked, process, problems, notes)
    elif tickets:
        notes.append(f"{len(tickets)} ticket(s) not verified: add --online to check that they exist and are open")
    rules = sum(len(located) for _layer, located in everything)
    return Report(tuple(problems), tuple(notes), rules, tuple(tickets))


def _text(ctx: Context, report: Report) -> str:
    lines = [
        f"profile check: {ctx.profile.root}",
        f"  {report.rules} coverage rule(s) read, {len(report.tickets)} ticket(s)",
    ]
    lines += [f"  note: {note}" for note in report.notes]
    if report.problems:
        lines += [f"{len(report.problems)} problem(s):", *(f"  - {problem}" for problem in report.problems)]
    else:
        lines.append("no problems")
    return "\n".join(lines)


def run_check(ctx: Context, *, online: bool, as_json: bool, process: Process | None = None) -> int:
    report = check(ctx, online=online, process=process or Process())
    code = int(ExitCode.INVALID_CONFIG if report.problems else ExitCode.OK)
    if as_json:
        document = {
            "profile": str(ctx.profile.root),
            "rules": report.rules,
            "tickets": list(report.tickets),
            "problems": list(report.problems),
            "notes": list(report.notes),
            "exit_code": code,
        }
        print(json.dumps(document, ensure_ascii=False, indent=2))
    else:
        print(_text(ctx, report))
    return code
