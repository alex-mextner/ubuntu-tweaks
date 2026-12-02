"""Plain-text and Markdown renderers of a ``show`` report. Pure: ``Report`` in, ``str`` out.

Accessed via: ``commands/show.py``. Public API: ``render_text(report)``, ``render_markdown(report)``,
``summary_line(report)``. The HTML renderer lives in ``show.html_page``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace

from ubuntu_tweaks.show.model import STATUS_LABELS, Entry, ExtraSection, PanelSection, Report, Row
from ubuntu_tweaks.show.values import visible


def _safe_lines(lines: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(visible(line) for line in lines)


def _safe_row(row: Row) -> Row:
    return replace(
        row,
        path=visible(row.path),
        key=visible(row.key),
        explanation=visible(row.explanation),
        value=_safe_lines(row.value),
        default=_safe_lines(row.default),
    )


def _safe_extra(section: ExtraSection) -> ExtraSection:
    entries = tuple(
        replace(entry, label=visible(entry.label), lines=_safe_lines(entry.lines)) for entry in section.entries
    )
    return replace(section, title=visible(section.title), about=visible(section.about), entries=entries)


def printable(report: Report) -> Report:
    """The report with control characters in every text escaped. Values come from a dump that may belong to
    another machine, so every renderer goes through this before it prints a character of it. Markup is the
    renderer's business: ``render_markdown`` escapes it (``_md``) and ``render_html`` escapes it with ``escape``."""
    panels = tuple(
        replace(
            panel, title=visible(panel.title), about=visible(panel.about), rows=tuple(_safe_row(r) for r in panel.rows)
        )
        for panel in report.panels
    )
    return replace(
        report,
        label=visible(report.label),
        source=visible(report.source),
        panels=panels,
        extras=tuple(_safe_extra(extra) for extra in report.extras),
        untouched=_safe_lines(report.untouched),
    )


def summary_line(report: Report) -> str:
    counts = report.counts
    return (
        f"параметров в списке: {counts['keys']} — изменено вами: {counts['changed']}, "
        f"задано файлом-переопределением: {counts['override']}, по умолчанию: {counts['default']}; "
        f"скрыто как секретные: {counts['hidden']}, без схемы на машине: {counts['no-schema']}"
    )


def _title(report: Report, text: Callable[[str], str] = str) -> str:
    mode = "все параметры" if report.mode == "all" else "только изменённое"
    return f"Настройки Ubuntu — {text(report.label)} ({text(report.source)}), режим: {mode}"


def _text_value(lines: tuple[str, ...], indent: str, label: str) -> list[str]:
    if len(lines) == 1:
        return [f"{indent}{label}: {lines[0]}"]
    return [f"{indent}{label}:", *(f"{indent}  • {line}" for line in lines)]


def _text_row(row: Row) -> list[str]:
    out = [f"  {row.title}  [{STATUS_LABELS[row.status]}]", f"    {row.path}"]
    out.append(f"    Что это: {row.explanation}")
    out += _text_value(row.value, "    ", "Сейчас")
    out += _text_value(row.default, "    ", "По умолчанию")
    return [*out, ""]


def _text_panel(panel: PanelSection) -> list[str]:
    head = f"═══ {panel.title} [{panel.id}] — {len(panel.rows)} ═══"
    out = [head] + ([panel.about] if panel.about else []) + [""]
    for row in panel.rows:
        out += _text_row(row)
    return out


def _text_extra(section: ExtraSection) -> list[str]:
    out = [f"═══ {section.title} ═══", section.about, ""]
    for entry in section.entries:
        out += _text_value(entry.lines, "  ", entry.label)
    return [*out, ""]


def render_text(report: Report) -> str:
    report = printable(report)
    out = [_title(report), summary_line(report), ""]
    out += ["Содержание: " + "; ".join([*(p.title for p in report.panels), *(e.title for e in report.extras)]), ""]
    for panel in report.panels:
        out += _text_panel(panel)
    if report.untouched:
        out += ["Панели без изменённых параметров: " + ", ".join(report.untouched), ""]
    for extra in report.extras:
        out += _text_extra(extra)
    return "\n".join(out).rstrip() + "\n"


_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>()&~|!#])")


def _md(text: str) -> str:
    """``text`` as literal Markdown: a label from another machine must not become a link, an image or HTML."""
    return _MD_SPECIAL.sub(r"\\\1", text)


def _code(text: str) -> str:
    return "`" + text.replace("`", "'") + "`"


def _md_value(label: str, lines: tuple[str, ...]) -> list[str]:
    if len(lines) == 1:
        return [f"- **{_md(label)}:** {_code(lines[0])}"]
    return [f"- **{_md(label)}:**", *(f"  - {_code(line)}" for line in lines)]


def _md_entry(entry: Entry) -> list[str]:
    return _md_value(entry.label, entry.lines)


def render_markdown(report: Report) -> str:
    report = printable(report)
    out = [f"# {_title(report, _md)}", "", summary_line(report), "", "## Содержание", ""]
    out += [f"- {_md(panel.title)} ({len(panel.rows)})" for panel in report.panels]
    out += [f"- {_md(extra.title)}" for extra in report.extras]
    out.append("")
    for panel in report.panels:
        out += [f"## {_md(panel.title)} ({_code(panel.id)})", ""]
        out += [f"_{_md(panel.about)}_", ""] if panel.about else []
        for row in panel.rows:
            out += [f"### {_code(row.title)} — {STATUS_LABELS[row.status]}", "", _code(row.path), ""]
            out += [f"- **Что это:** {_md(row.explanation)}"]
            out += _md_value("Сейчас", row.value) + _md_value("По умолчанию", row.default)
            out.append("")
    if report.untouched:
        out += ["Панели без изменённых параметров: " + ", ".join(_md(title) for title in report.untouched), ""]
    for extra in report.extras:
        out += [f"## {_md(extra.title)}", "", f"_{_md(extra.about)}_", ""]
        for entry in extra.entries:
            out += _md_entry(entry)
        out.append("")
    return "\n".join(out).rstrip() + "\n"
