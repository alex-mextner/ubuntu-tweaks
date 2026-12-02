"""The `capture` report: one document model, rendered as plain text (stdout) or markdown (``--report``).

Accessed via: ``commands/capture.py``.

Assumptions: values of captured dconf keys are shown (they are about to enter the profile);
values of skipped keys, secret findings and file contents are never shown. A finding appears as
its kind (``email``, ``pem-block``, ...), nothing of the matched text.

Section order follows the contract: Settings, Files, Packages and System, Skipped (with the
``unmapped`` bucket), Totals. ``verbose`` also lists entries already equal to the profile (``=``),
already-linked files and every cache-state candidate.

Every sentence comes from ``capture/wording.py``; ``build_document(..., lang=...)`` picks the language. The default
(English) is what piped output and the markdown file use, so those stay byte-stable whatever ``--lang`` says.

Public API: ``build_document(plan, *, machine, commit, verbose, lang="en") -> Document``,
``render_text(document)``, ``render_markdown(document)``, ``totals_line(plan, wording)``.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from ubuntu_tweaks.capture.files_scan import AdoptedFile
from ubuntu_tweaks.capture.plan import CapturePlan, refusals
from ubuntu_tweaks.capture.rules import SKIP_CLASSES
from ubuntu_tweaks.capture.settings_scan import KeyEntry
from ubuntu_tweaks.capture.wording import Wording
from ubuntu_tweaks.settings import path_to_section
from ubuntu_tweaks.ui import REASON_LIMIT, clip

_TEXT_CELL_WIDTH = 80
_CLASS_ORDER = ("portable-config", "mixed", "secret-bearing", "cache-state")


class Code(str):
    """A cell the markdown renderer puts in a code span."""


@dataclass(frozen=True)
class Heading:
    level: int
    text: str


@dataclass(frozen=True)
class Lines:
    lines: tuple[str, ...]


@dataclass(frozen=True)
class Table:
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


type Block = Heading | Lines | Table


@dataclass
class Document:
    blocks: list[Block] = field(default_factory=list)

    def heading(self, level: int, text: str) -> None:
        self.blocks.append(Heading(level, text))

    def lines(self, *lines: str) -> None:
        self.blocks.append(Lines(lines))

    def table(self, headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> None:
        self.blocks.append(Table(headers, tuple(rows)))


_EN = Wording("en")


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _destination(target: str, bundle: str, machine: str) -> str:
    return f"settings/{bundle}.ini" if target == "shared" else f"machines/{machine}/settings/{bundle}.ini"


_ROUTE_NOTE = {"rule": "[capture.bundles]"}


def _settings_section(doc: Document, plan: CapturePlan, machine: str, verbose: bool, w: Wording) -> None:
    result = plan.settings
    assert result is not None
    doc.heading(2, w("settings.title"))
    groups: dict[tuple[str, str], list[KeyEntry]] = {}
    for entry in result.entries:
        groups.setdefault((entry.target, entry.bundle), []).append(entry)
    if not groups:
        doc.lines(w("nothing"))
    for (target, bundle), entries in sorted(groups.items(), key=lambda item: (item[0][0] != "shared", item[0][1])):
        destination = _destination(target, bundle, machine)
        shown = [e for e in entries if verbose or e.mark != "="]
        hidden = len(entries) - len(shown)
        if not shown:
            doc.lines(w("settings.hidden_group", hidden=hidden, destination=destination))
            continue
        doc.heading(3, w("settings.group", destination=destination, target=w(f"target.{target}")))
        rows = []
        for entry in sorted(shown, key=lambda e: (e.directory, e.key)):
            notes = [w("settings.was", value=_cell_text(entry.previous)) if entry.previous is not None else ""]
            notes.append(w("settings.why", reason=clip(_cell_text(entry.reason), REASON_LIMIT)) if entry.reason else "")
            notes.append(
                _ROUTE_NOTE.get(entry.route, "")
                or (w("settings.stays") if entry.route == "profile" and bundle != entry.panel else "")
            )
            notes += [w(f"flag.{f}") for f in entry.flags]
            rows.append(
                (
                    entry.mark,
                    Code(path_to_section(entry.directory)),
                    Code(entry.key),
                    Code(_cell_text(entry.value)),
                    entry.panel,
                    "; ".join(n for n in notes if n),
                )
            )
        doc.table(w.cols("settings"), rows)
        if hidden:
            doc.lines(w("settings.hidden", hidden=hidden))
    if result.overrides:
        # The keyfile is the GKeyfile backend's store: only keyfile-backend processes (Homebrew's gsettings) honour it, the
        # dconf session does not. The table reports what such a process would see, so these keys are never frozen.
        doc.heading(3, w("overrides.title"))
        doc.lines(w("overrides.intro"))
        rows = []
        for override in sorted(result.overrides, key=lambda o: (o.panel or "~", o.full)):
            rows.append(
                (
                    override.panel or "-",
                    Code(override.full),
                    Code("[masked]" if override.masked else _cell_text(override.override_value)),
                    Code("[masked]" if override.masked else _cell_text(override.dconf_value)),
                    w("overrides.active") if override.active else w("overrides.inactive"),
                )
            )
        doc.table(w.cols("overrides"), rows)


def _file_status(adopted: AdoptedFile, w: Wording) -> str:
    return w.file_status(adopted.status, adopted.lines_added, adopted.lines_removed)


def _files_section(doc: Document, plan: CapturePlan, machine: str, verbose: bool, w: Wording) -> None:
    result = plan.files
    assert result is not None
    profile_root = plan.profile.root
    doc.heading(2, w("files.title"))
    rows = []
    for adopted in result.adopted:
        if adopted.status == "linked" and not verbose:
            continue
        destination = (
            adopted.dest.relative_to(profile_root).as_posix()
            if adopted.dest.is_relative_to(profile_root)
            else str(adopted.dest)
        )
        action = w("files.linked") if adopted.status == "linked" else w("files.action")
        note = (
            w("files.refuses", kinds=", ".join(sorted({f.kind for f in adopted.findings}))) if adopted.findings else ""
        )
        rows.append(
            (
                Code(f"~/{adopted.rel}"),
                f"{adopted.size} {w('unit.bytes')}",
                Code(destination),
                action,
                _file_status(adopted, w),
                note,
            )
        )
    if rows:
        doc.heading(3, w("files.adopted"))
        doc.table(w.cols("files"), rows)
    else:
        doc.lines(w("files.none"))
    if result.skipped:
        doc.heading(3, w("files.skipped"))
        doc.table(w.cols("files_skipped"), [(Code(f"~/{s.rel}"), w.reason(s.reason)) for s in result.skipped])
    doc.heading(3, w("files.candidates"))
    counts = Counter(c.cls for c in result.candidates)
    doc.lines(
        ", ".join(f"{counts.get(cls, 0)} {cls}" for cls in _CLASS_ORDER)
        + (
            w(
                "files.counts_symlinks",
                symlinks=result.symlinks_ignored,
                symlink_count=_plural(result.symlinks_ignored, "symlink"),
            )
            if result.symlinks_ignored
            else ""
        )
    )
    for cls in _CLASS_ORDER:
        entries = sorted((c for c in result.candidates if c.cls == cls), key=lambda c: c.rel)
        if not entries:
            continue
        if cls == "cache-state" and not verbose:
            names = [c.rel + ("/" if c.kind == "dir" else "") for c in entries]
            doc.lines(w("files.cache_state", count=len(entries), names=", ".join(names)))
            continue
        doc.heading(4, cls)
        doc.table(
            w.cols("candidates"),
            [
                (
                    Code(c.rel + ("/" if c.kind == "dir" else "")),
                    f"{c.size} {w('unit.bytes')}"
                    if c.size is not None
                    else w("files.entries", count=c.entries)
                    if c.entries is not None
                    else "",
                    w.reason(c.reason),
                )
                for c in entries
            ],
        )


def _packages_section(doc: Document, plan: CapturePlan, verbose: bool, w: Wording) -> None:
    doc.heading(2, w("packages.title"))
    if plan.packages is not None:
        doc.heading(3, w("packages.proposal"))
        doc.lines(w.note(plan.packages_note))
        for manager in ("apt", "snap", "flatpak"):
            items = [i for i in plan.packages if i.manager == manager]
            new = [i.name for i in items if i.mark == "+"]
            doc.lines(
                w(
                    "packages.line",
                    manager=manager,
                    new=len(new),
                    known=len(items) - len(new),
                    names=", ".join(new) or "-",
                )
            )
            if verbose and len(items) != len(new):
                doc.lines(
                    w(
                        "packages.known",
                        manager=manager,
                        names=", ".join(_with_reason(i.name, i.reason) for i in items if i.mark == "="),
                    )
                )
    if plan.system is not None:
        doc.heading(3, w("system.proposal"))
        if not plan.system:
            doc.lines(w("system.none"))
        else:
            doc.table(
                w.cols("system"),
                [
                    (
                        i.mark,
                        Code(i.key),
                        Code(i.value),
                        f"machines/{plan.profile.machine}/system.toml" if i.machine else "system.toml",
                        w("settings.was", value=i.previous)
                        if i.previous
                        else w("settings.why", reason=clip(_cell_text(i.reason), REASON_LIMIT))
                        if i.reason
                        else "",
                    )
                    for i in plan.system
                    if verbose or i.mark != "="
                ],
            )


def _units_section(doc: Document, plan: CapturePlan, w: Wording) -> None:
    items = plan.units or []
    doc.heading(2, w("units.title"))
    doc.heading(3, w("units.proposal"))
    new = [i for i in items if i.mark == "+"]
    doc.lines(w("units.line", new=len(new), known=len(items) - len(new), names=", ".join(i.name for i in new) or "-"))
    if new:
        doc.table(w.cols("units"), [(i.mark, Code(i.name), i.reason) for i in new])


def _skipped_section(doc: Document, plan: CapturePlan, w: Wording) -> None:
    result = plan.settings
    if result is None:
        return
    doc.heading(2, w("skipped.title"))
    counts = Counter(s.cls for s in result.skipped)
    doc.lines(
        w("skipped.classes", counts=", ".join(f"{cls} {counts.get(cls, 0)}" for cls in SKIP_CLASSES)),
        w("skipped.unmapped", count=len(result.unmapped)),
        w("skipped.default", count=result.at_default),
    )
    for cls in SKIP_CLASSES:
        entries = sorted((s for s in result.skipped if s.cls == cls), key=lambda s: s.full)
        if entries:
            doc.heading(3, f"{cls} ({len(entries)})")
            if cls == "auto":
                doc.lines(w("skipped.auto"))
            doc.table(w.cols("skipped"), [(Code(s.full), s.panel or "-", w.reason(s.reason)) for s in entries])
    if result.unmapped:
        doc.heading(3, w("skipped.unmapped_title", count=len(result.unmapped)))
        doc.table(w.cols("unmapped"), [(Code(u.full), u.schema) for u in sorted(result.unmapped, key=lambda u: u.full)])


def totals_line(plan: CapturePlan, w: Wording = _EN) -> str:
    parts: list[str] = []
    if plan.settings is not None:
        s = plan.settings
        bundles = {(e.target, e.bundle) for e in s.entries}
        machine = sum(1 for e in s.entries if e.target == "machine")
        marks = Counter(e.mark for e in s.entries)
        parts.append(
            w(
                "totals.settings",
                keys=len(s.entries),
                bundles=len(bundles),
                bundle_count=_plural(len(bundles), "bundle"),
                shared=len(s.entries) - machine,
                machine=machine,
                new=marks["+"],
                differ=marks["~"],
                same=marks["="],
                unmapped=len(s.unmapped),
                skipped=len(s.skipped),
                overrides=len(s.overrides),
                at_default=s.at_default,
                user_keys=s.user_keys,
            )
        )
    if plan.files is not None:
        f = plan.files
        todo = sum(1 for a in f.adopted if a.status != "linked")
        parts.append(w("totals.files", todo=todo, skipped=len(f.skipped), candidates=len(f.candidates)))
    if plan.packages is not None:
        parts.append(w("totals.packages", new=sum(1 for i in plan.packages if i.mark == "+")))
    if plan.system is not None:
        parts.append(w("totals.system", count=sum(1 for i in plan.system if i.mark != "=")))
    parts.append(w("totals.secrets", count=len(refusals(plan))))
    return w("totals.line", parts="; ".join(parts))


def _summary_section(doc: Document, plan: CapturePlan, machine: str, w: Wording) -> None:
    """The block that opens the report: every count the user needs before reading a detail table."""
    doc.heading(2, w("summary.title"))
    result = plan.settings
    if result is not None:
        counts = Counter(s.cls for s in result.skipped)
        doc.lines(
            w(
                "summary.scope",
                user_keys=result.user_keys,
                captured=len(result.entries),
                skipped=len(result.skipped),
                unmapped=len(result.unmapped),
                at_default=result.at_default,
            )
        )
        destinations: dict[tuple[str, str], list[KeyEntry]] = {}
        for entry in result.entries:
            destinations.setdefault((entry.target, entry.bundle), []).append(entry)
        doc.heading(3, w("summary.destinations"))
        if destinations:
            rows = []
            for (target, bundle), entries in sorted(destinations.items(), key=lambda i: (i[0][0] != "shared", i[0][1])):
                marks = Counter(e.mark for e in entries)
                rows.append(
                    (
                        Code(_destination(target, bundle, machine)),
                        str(len(entries)),
                        str(marks["+"]),
                        str(marks["~"]),
                        str(marks["="]),
                        ", ".join(sorted({e.panel for e in entries})),
                    )
                )
            doc.table(w.cols("destinations"), rows)
        else:
            doc.lines(w("nothing"))
        doc.heading(3, w("summary.panels"))
        panels = sorted(
            {e.panel for e in result.entries}
            | {s.panel for s in result.skipped if s.panel}
            | {o.panel for o in result.overrides if o.panel}
        )
        doc.table(
            w.cols("panels"),
            [
                (
                    panel,
                    str(sum(1 for e in result.entries if e.panel == panel)),
                    str(sum(1 for s in result.skipped if s.panel == panel)),
                    str(sum(1 for o in result.overrides if o.panel == panel)),
                )
                for panel in panels
            ],
        )
        doc.heading(3, w("summary.classes"))
        doc.table(
            w.cols("classes"),
            [
                *((cls, str(counts.get(cls, 0))) for cls in SKIP_CLASSES),
                (w("summary.unmapped_row"), str(len(result.unmapped))),
                (w("summary.default_row"), str(result.at_default)),
            ],
        )
        if result.overrides:
            captured_too = sum(1 for e in result.entries if "override" in e.flags)
            doc.lines(w("summary.overrides", overrides=len(result.overrides), captured_too=captured_too))
    if plan.files is not None:
        f = plan.files
        todo = sum(1 for a in f.adopted if a.status != "linked")
        doc.lines(w("summary.files", todo=todo, skipped=len(f.skipped), candidates=len(f.candidates)))
    if plan.packages is not None:
        new = Counter(i.manager for i in plan.packages if i.mark == "+")
        doc.lines(
            w(
                "summary.packages",
                new=sum(new.values()),
                apt=new["apt"],
                snap=new["snap"],
                flatpak=new["flatpak"],
                known=sum(1 for i in plan.packages if i.mark != "+"),
            )
        )
    if plan.system is not None:
        todo_keys = [i.key for i in plan.system if i.mark != "="]
        doc.lines(
            w(
                "summary.system",
                count=len(todo_keys),
                keys=w("summary.system_keys", keys=", ".join(todo_keys)) if todo_keys else "",
            )
        )
    if plan.units or (plan.units is not None and "units" in plan.only):
        doc.lines(w("summary.units", count=sum(1 for i in plan.units if i.mark == "+")))
    doc.lines(w("summary.secrets", count=len(refusals(plan))))
    if result is not None:
        schemas = ", ".join(sorted({u.schema for u in result.unmapped}))
        doc.lines(
            w(
                "summary.unmapped",
                count=len(result.unmapped),
                schemas=w("summary.unmapped_schemas", schemas=schemas) if result.unmapped else "",
            )
        )


def build_document(
    plan: CapturePlan,
    *,
    machine: str,
    commit: bool,
    verbose: bool,
    dry_run: bool = False,
    summary_only: bool = False,
    lang: str = "en",
) -> Document:
    """``lang`` is the language of the interactive output; the markdown file and piped text use the default."""
    w = Wording(lang)
    doc = Document()
    doc.heading(1, w("title"))
    if commit:
        mode = w("mode.commit")
    elif dry_run:
        mode = w("mode.dry_run")
    else:
        mode = w("mode.preview")
    doc.lines(
        w("header.mode", mode=mode),
        w("header.profile", path=plan.profile.root),
        w("header.machine_overlay" if plan.profile.has_overlay else "header.machine_no_overlay", machine=machine),
        w("header.only", only=", ".join(sorted(plan.only)) or w("header.everything")),
    )
    _summary_section(doc, plan, machine, w)
    if not summary_only:
        if plan.settings is not None:
            _settings_section(doc, plan, machine, verbose, w)
        if plan.files is not None:
            _files_section(doc, plan, machine, verbose, w)
        if plan.packages is not None or plan.system is not None:
            _packages_section(doc, plan, verbose, w)
        if plan.units or (plan.units is not None and "units" in plan.only):
            _units_section(doc, plan, w)
        _skipped_section(doc, plan, w)
    doc.heading(2, w("totals.title"))
    doc.lines(totals_line(plan, w))
    found = refusals(plan)
    if found:
        doc.lines(
            w("refused.head"),
            *(w("refused.item", where=where, kind=kind, cls=cls, line=line) for where, kind, cls, line in found),
        )
    return doc


def _with_reason(name: str, reason: str) -> str:
    return f"{name} ({clip(_cell_text(reason), REASON_LIMIT)})" if reason else name


def _cell_text(cell: str) -> str:
    return " ".join(str(cell).split())


def render_text(doc: Document) -> str:
    out: list[str] = []
    for block in doc.blocks:
        if isinstance(block, Heading):
            out += ["", ("=" if block.level <= 2 else "-") + f" {block.text}"]
        elif isinstance(block, Lines):
            out += list(block.lines)
        else:
            cells = [
                tuple(
                    clipped
                    if len(clipped := _cell_text(c)) <= _TEXT_CELL_WIDTH
                    else clipped[: _TEXT_CELL_WIDTH - 1] + "…"
                    for c in row
                )
                for row in (block.headers, *block.rows)
            ]
            widths = [max(len(row[i]) for row in cells) for i in range(len(block.headers))]
            for index, row in enumerate(cells):
                if index == 0 and not any(block.headers):
                    continue
                out.append("  " + "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip())
    return "\n".join(out).lstrip("\n") + "\n"


def _md(cell: str) -> str:
    text = _cell_text(cell).replace("|", "\\|")
    if isinstance(cell, Code) and text and "`" not in text:
        return f"`{text}`"
    return text.replace("<", "&lt;")


def render_markdown(doc: Document) -> str:
    out: list[str] = []
    for block in doc.blocks:
        if isinstance(block, Heading):
            out += ["", "#" * block.level + f" {block.text}", ""]
        elif isinstance(block, Lines):
            for line in block.lines:
                out += [line.replace("<", "&lt;") if line.strip() else line, ""]
        else:
            out.append("| " + " | ".join(block.headers) + " |")
            out.append("|" + "|".join("---" for _ in block.headers) + "|")
            out += ["| " + " | ".join(_md(c) for c in row) + " |" for row in block.rows]
            out.append("")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip("\n") + "\n"
