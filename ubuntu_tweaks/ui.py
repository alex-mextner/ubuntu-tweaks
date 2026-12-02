"""Terminal presentation: colors, badges, aligned text and every explanatory sentence, in one place.

Accessed via: ``cli.main`` calls ``configure`` from the global ``--color`` / ``--plain`` / ``--lang``
flags; the commands, ``reconcile`` and ``actions.Plan.render`` call the helpers below. Stdlib only.

Two independent questions, both asked at call time of the *stream being written* (never cached):

- ``color_enabled(stream)``: may ANSI escapes be written? ``--plain`` and ``--color never`` say no,
  ``--color always`` says yes. ``--color auto`` (default) says yes only on a tty, never with ``NO_COLOR``
  (https://no-color.org, non-empty) or ``TERM=dumb``; ``CLICOLOR_FORCE`` (not ``0``) forces it on a pipe.
- ``rich(stream)``: the explained layout (headings, sections with definitions, badges). On when the stream is
  a tty (so ``NO_COLOR`` on a terminal still gets the explained layout, uncolored) or ``--color always``;
  off for ``--plain`` and for a pipe, ``CLICOLOR_FORCE`` included (it only colors). The plain layout is the
  byte-stable machine-readable text.

Color semantics are fixed: green = satisfied/ok, yellow = needs action/warning, red = error/blocking
drift, cyan = info or a command to run, dim = explanation, bold = heading. Color is never the only
carrier: every badge has a symbol and a word (``✓ ok``, ``! apply``, ``✗ error``, ``… manual``,
``+ extra``); on a stream that cannot encode them they fall back to ASCII.

Public API: ``configure``, ``cli_flags``, ``color_enabled``, ``rich``, ``width``, ``style``, ``symbol``,
``badge``, ``heading``, ``section``, ``kv``, ``table``, ``wrap``, ``legend``, ``progress``, ``command``,
``say``, ``format_error``, ``decorate``, ``t`` (localized text), ``local`` (``t`` for both layouts), ``kind_why``,
``visible_len``, ``pad``.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import textwrap
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import TextIO

LANG_ENV = "UBUNTU_TWEAK_LANG"  # the language of the explanations when --lang is not given
ANSI = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
MIN_WIDTH, MAX_WIDTH = 40, 120
REASON_LIMIT = 80  # characters of a reason shown after an action or a report row


@dataclass
class _Config:
    color: str = "auto"
    plain: bool = False
    lang: str | None = None


_config = _Config()


def configure(*, color: str = "auto", plain: bool = False, lang: str | None = None) -> None:
    _config.color = color
    _config.plain = plain
    _config.lang = lang


def cli_flags() -> list[str]:
    """The global flags that reproduce this configuration, for a child ``ubuntu-tweak`` process.

    A child's stdout is a pipe (``process.run_streamed`` copies it to ours), so ``auto`` would make it print the
    compact plain text; when this process shows the explained, colored layout the child is told ``--color always``.
    """
    if _config.color != "auto":
        flags = ["--color", _config.color]
    elif rich() and color_enabled():
        flags = ["--color", "always"]
    else:
        flags = []
    if _config.plain:
        flags.append("--plain")
    if _config.lang:
        flags += ["--lang", _config.lang]
    return flags


def _stream(stream: TextIO | None) -> TextIO:
    return sys.stdout if stream is None else stream


def _is_tty(stream: TextIO) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def color_enabled(stream: TextIO | None = None) -> bool:
    if _config.plain or _config.color == "never":
        return False
    if _config.color == "always":
        return True
    env = os.environ
    if env.get("NO_COLOR") or env.get("TERM") == "dumb":
        return False
    if env.get("CLICOLOR_FORCE", "0") not in ("", "0"):
        return True
    return _is_tty(_stream(stream))


def rich(stream: TextIO | None = None) -> bool:
    if _config.plain:
        return False
    return _is_tty(_stream(stream)) or _config.color == "always"


def plain() -> bool:
    """``--plain`` was given: the compact text, whatever else is asked for."""
    return _config.plain


def width() -> int:
    columns = shutil.get_terminal_size((80, 24)).columns
    return max(MIN_WIDTH, min(columns, MAX_WIDTH))


def visible_len(text: str) -> int:
    return len(_ANSI_RE.sub("", text))


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def style(text: str, *names: str, stream: TextIO | None = None) -> str:
    if not names or not text or not color_enabled(stream):
        return text
    codes = ";".join(ANSI[name] for name in names)
    return f"\x1b[{codes}m{text}\x1b[0m"


def _unicode(stream: TextIO | None = None) -> bool:
    encoding = getattr(_stream(stream), "encoding", None)
    if encoding is None:  # io.StringIO and friends hold text as is
        return True
    try:
        "✓✗…•—→─".encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


# kind of badge -> (unicode symbol, ASCII symbol, color); the word next to it is the "badge.<kind>" wording
_BADGES = {
    "ok": ("✓", "v", "green"),
    "need": ("!", "!", "yellow"),
    "run": ("→", "->", "cyan"),
    "error": ("✗", "x", "red"),
    "manual": ("…", "~", "yellow"),
    "extra": ("+", "+", "cyan"),
    "info": ("i", "i", "cyan"),
}


def symbol(kind: str, stream: TextIO | None = None) -> str:
    glyph, ascii_glyph, color = _BADGES[kind]
    return style(glyph if _unicode(stream) else ascii_glyph, color, "bold", stream=stream)


def badge(kind: str, *, word: bool = True, label: str | None = None, stream: TextIO | None = None) -> str:
    """Symbol and word in the badge's color; ``label`` replaces the stock word of the kind (a table that says
    ``MISSING`` rather than ``error``)."""
    glyph, ascii_glyph, color = _BADGES[kind]
    text = glyph if _unicode(stream) else ascii_glyph
    return style(f"{text} {label or t('badge.' + kind)}" if word else text, color, "bold", stream=stream)


def heading(text: str, *, stream: TextIO | None = None) -> str:
    return style(text, "bold", stream=stream)


def command(text: str, *, stream: TextIO | None = None) -> str:
    return style(text, "cyan", stream=stream)


def section(title: str, count: int | None, kind: str, *, stream: TextIO | None = None) -> str:
    color = _BADGES[kind][2]
    label = title if count is None else f"{title} ({count})"
    return f"{symbol(kind, stream)} {style(label, color, 'bold', stream=stream)}"


def pad(text: str, size: int) -> str:
    return text + " " * max(0, size - visible_len(text))


def kv(rows: Sequence[tuple[str, str]], *, indent: int = 2, stream: TextIO | None = None) -> list[str]:
    """Aligned ``key  value`` lines; the key is dim, the value as given."""
    if not rows:
        return []
    key_width = max(len(key) for key, _ in rows)
    return [" " * indent + style(pad(key, key_width), "dim", stream=stream) + "  " + value for key, value in rows]


def table(
    headers: Sequence[str], rows: Iterable[Sequence[str]], *, indent: int = 2, stream: TextIO | None = None
) -> list[str]:
    """Aligned columns (the last one is not padded); cells may carry ANSI, padding counts visible characters."""
    body = [list(row) for row in rows]
    columns = len(headers)
    sizes = [max([len(headers[i])] + [visible_len(row[i]) for row in body]) for i in range(columns)]

    def line(cells: Sequence[str]) -> str:
        parts = [pad(cell, sizes[i]) for i, cell in enumerate(cells[:-1])] + [cells[-1]]
        return " " * indent + "  ".join(parts).rstrip()

    return [line([style(h, "bold", stream=stream) for h in headers])] + [line(row) for row in body]


def wrap(
    text: str,
    *,
    indent: int = 0,
    first: str | None = None,
    names: tuple[str, ...] = ("dim",),
    accent: str = "",
    accent_names: tuple[str, ...] = ("yellow",),
    stream: TextIO | None = None,
) -> list[str]:
    """Wrap to the terminal width. ``first`` is the (possibly styled) prefix of the first line, default
    ``indent`` spaces; later lines align under it. The prefix keeps its own styling; each line of text is
    styled on its own so a break never leaves a color open. ``accent`` is plain text put in front of
    ``text`` and styled with ``accent_names`` (a ``[sudo]`` tag): it is measured unstyled and never split."""
    lead = first if first is not None else " " * indent
    blank = " " * visible_len(lead)
    glued = accent.replace(" ", "\u00a0")
    pieces: list[str] = []
    paragraphs = (glued + text).split("\n")  # a message's own line breaks are kept
    # An indented later line (an installer's preview under its action) nests two columns under the first line
    # and keeps its depth relative to the shallowest indented line, instead of carrying the producer's eight spaces.
    depths = [len(p) - len(p.lstrip(" ")) for p in paragraphs[1:] if p.strip()]
    shallowest = min((d for d in depths if d), default=0)
    for number, paragraph in enumerate(paragraphs):
        body = paragraph.lstrip(" ") if number else paragraph
        depth = len(paragraph) - len(body) if number else 0
        nested = blank + "  " + " " * (depth - shallowest) if depth else blank
        pieces += textwrap.wrap(
            body,
            width=max(MIN_WIDTH, width() - 1),
            initial_indent=nested,
            subsequent_indent=nested,
            break_long_words=False,
            break_on_hyphens=False,
        ) or [blank]
    if not pieces:
        return [lead.rstrip()]
    out = []
    for number, piece in enumerate(pieces):
        body = piece[len(blank) :]
        if number == 0 and glued and body.startswith(glued):
            body = style(accent, *accent_names, stream=stream) + style(body[len(glued) :], *names, stream=stream)
        else:
            body = style(body, *names, stream=stream)
        out.append((lead if number == 0 else blank) + body)
    return out


def progress(number: int, total: int, kind: str, text: str, *, stream: TextIO | None = None) -> str:
    counter = style(f"[{number}/{total}]", "dim", stream=stream)
    return f"{counter} {symbol(kind, stream)} {text}"


def legend(*, stream: TextIO | None = None) -> list[str]:
    lines = [heading(t("legend.title"), stream=stream)]
    for kind in ("ok", "need", "manual", "extra", "error"):
        lines.append(f"  {pad(badge(kind, stream=stream), 10)} {style(t('legend.' + kind), 'dim', stream=stream)}")
    return lines


_FIX_EXIT_CODES = (2, 4, 5)  # the exit codes that have a generic hint ("fix.<code>" in the wording table)


def format_error(message: str, exit_code: int, *, fix: str | None = None, stream: TextIO | None = None) -> str:
    """Plain: ``ubuntu-tweak: <message>`` (byte-stable). Rich: red ``error`` badge and a ``fix:`` hint line
    (``fix`` when given, else the generic hint of the exit code, if any)."""
    if not rich(stream):
        return f"ubuntu-tweak: {message}"
    lines = [f"{badge('error', stream=stream)} {style(message, 'red', stream=stream)}"]
    hint = fix or (t(f"fix.{exit_code}") if exit_code in _FIX_EXIT_CODES else None)
    if hint:
        lines.append(f"  {style(t('fix.label'), 'cyan', 'bold', stream=stream)} {style(hint, 'cyan', stream=stream)}")
    return "\n".join(lines)


_DECORATIONS: dict[str, list[tuple[re.Pattern[str], tuple[str, ...]]]] = {
    "capture": [
        (re.compile(r"^(#{1,3} .*|= \d\. .*)$"), ("bold",)),
        (re.compile(r"^(mode:|profile:|machine:|only:|режим:|профиль:|машина:|только:)"), ("dim",)),
        (
            re.compile(
                r"^(classes:|totals:|unmapped|at schema default|равны умолчанию|dconf user keys|files:|packages:|system:"
                r"|классы:|итого:|без панели|по умолчанию|пользовательских ключей dconf|файлы:|пакеты:|система:"
                r"|юниты:|переопределения keyfile:)"
            ),
            ("cyan",),
        ),
        (
            re.compile(r"^(secret findings in adopted items: [1-9].*|секретных находок в принятых объектах: [1-9].*)$"),
            ("red", "bold"),
        ),
        (re.compile(r"^(nothing was committed.*|report written.*)$"), ("dim",)),
    ],
    "show": [
        (re.compile(r"^(═══ .*)$"), ("bold",)),
        (re.compile(r"^(Настройки Ubuntu.*)$"), ("bold",)),
        (re.compile(r"^(\s+Что это:.*)$"), ("dim",)),
        (re.compile(r"^(\s+/\S+)$"), ("dim",)),
        (re.compile(r"^(\s+Сейчас:.*)$"), ("green",)),
        (re.compile(r"^(\s+По умолчанию:.*)$"), ("dim",)),
        (re.compile(r"^(\s{2}\S.*\[изменено вами\])$"), ("yellow", "bold")),
    ],
    "bundle": [
        (re.compile(r"^(# bundle .*)$"), ("bold",)),
        (re.compile(r"^(# from .*|# the overlay.*|# .* description: .*)$"), ("dim",)),
        (re.compile(r"^(# .*does not apply here.*)$"), ("yellow",)),
        (re.compile(r"^(# .*)$"), ("cyan",)),
        (re.compile(r"^(\[.*\])$"), ("bold",)),
    ],
}


def decorate(text: str, family: str, *, stream: TextIO | None = None) -> str:
    """Color an already rendered text block line by line (first matching rule wins); identity when colors are off."""
    if not color_enabled(stream):
        return text
    rules = _DECORATIONS[family]
    out = []
    for line in text.split("\n"):
        for pattern, names in rules:
            if pattern.match(line):
                line = style(line, *names, stream=stream)
                break
        out.append(line)
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------------
# Wording. Every explanation lives here; commands and actions ask for it by key.

_KIND_WHY: dict[str, dict[str, str]] = {
    "en": {
        "package": "apt/snap/flatpak packages that your modules or profile declare; never removes any",
        "package-user": "uv/npm/bun/cargo/pipx tools that your profile declares, installed as you with no sudo; never removes any",
        "package-manager": "a package manager that packages.toml needs is not installed; something else has to install it",
        "shell-rc": "created only while the file is absent; an existing file is never overwritten",
        "login-shell": "makes the shell your terminals start with the declared one (needs sudo)",
        "git-config": "writes one global git option from your profile",
        "git-credential": "lets git use your `gh` login for https remotes",
        "gh-login": "logs gh in with a token read from the keychain at run time, never stored",
        "brew-prefix": "creates the folder Homebrew installs into (needs sudo)",
        "brew-install": "downloads the pinned installer and verifies its checksum first",
        "user-timer": "installs a user timer that re-runs apply unattended (no root, no prompts)",
        "user-unit": "makes a systemd user unit from units.toml enabled (and running), or disabled; no root",
        "daemon-reload": "systemd reads unit files again, so new or changed units and drop-ins take effect",
        "linger": "lets your user services start at boot and keep running after you log out (no root)",
        "user-units": "no systemd user manager answers in this session: run the listed commands in a login session",
        "unit-file": "the unit named in units.toml has no file in your profile and none is installed",
        "submodule": "downloads the extension's code that lives in a git submodule",
        "migrate": "moves a value from an old extension id to its new one",
        "compile-schemas": "GNOME can only read an extension's settings after they are compiled",
        "system-module": "runs the module's own installer/checker script",
        "system-module-fallback": "an alternative installer, tried when the module's own install fails or root is missing",
        "system": "timezone, locale or keyboard from system.toml (needs sudo)",
        "post": "runs the module's post-install command when its check fails",
        "link": "the file or extension lives in this repo/profile and is linked into place",
        "link-replace": "something else is in the way: it is backed up first, then replaced by the link",
        "cli-link": "puts `ubuntu-tweak` on your PATH through ~/.local/bin",
        "cli-link-replace": "something else is at ~/.local/bin/ubuntu-tweak: backed up, then replaced",
        "dotfiles-link": "a link from $HOME to a file of your dotfiles repository (its .zprofile, .zshrc, .profile)",
        "dotfiles-link-replace": "another file is in $HOME: it is backed up, then replaced by a link to the dotfiles repository's file",
        "enable": "turns the extension on in GNOME Shell (loads after the next login)",
        "disable": "turns off a conflicting or retired extension",
        "set-key": "the live value differs from the one your modules/profile declare",
        "seed-key": "writes an initial value once, only while the key has no value of its own",
    },
    "ru": {
        "package": "пакеты apt/snap/flatpak, которые просят модули или профиль; ничего не удаляется",
        "package-user": "инструменты uv/npm/bun/cargo/pipx из профиля; ставятся от вашего имени без sudo; ничего не удаляется",
        "package-manager": "менеджер пакетов, нужный packages.toml, не установлен; его должен поставить кто-то другой",
        "shell-rc": "создаётся только если файла нет; существующий не перезаписывается",
        "login-shell": "делает объявленную оболочку оболочкой по умолчанию (нужен sudo)",
        "git-config": "записывает одну глобальную опцию git из профиля",
        "git-credential": "git использует вход `gh` для https-репозиториев",
        "gh-login": "вход gh по токену из keychain; токен нигде не сохраняется",
        "brew-prefix": "создаёт каталог для Homebrew (нужен sudo)",
        "brew-install": "скачивает установщик и сверяет контрольную сумму",
        "user-timer": "ставит пользовательский таймер, который сам запускает apply (без root и вопросов)",
        "user-unit": "включает (и запускает) или выключает пользовательский юнит systemd из units.toml; без root",
        "daemon-reload": "systemd заново читает файлы юнитов, чтобы новые и изменённые юниты и drop-in вступили в силу",
        "linger": "пользовательские сервисы стартуют при загрузке и живут после выхода из сессии (без root)",
        "user-units": "в этой сессии нет пользовательского менеджера systemd: выполните команды в сессии входа",
        "unit-file": "у юнита из units.toml нет файла в профиле и он не установлен",
        "submodule": "скачивает код расширения из git-подмодуля",
        "migrate": "переносит значение со старого id расширения на новый",
        "compile-schemas": "GNOME читает настройки расширения только после компиляции схем",
        "system-module": "запускает установщик/проверку самого модуля",
        "system-module-fallback": "запасной установщик: пробуется, когда основной не сработал или нет root",
        "system": "часовой пояс, локаль или раскладка из system.toml (нужен sudo)",
        "post": "запускает пост-установочную команду модуля, пока её проверка не проходит",
        "link": "файл или расширение лежит в репозитории/профиле и подключается ссылкой",
        "link-replace": "место занято чем-то другим: сначала бэкап, затем замена ссылкой",
        "cli-link": "кладёт `ubuntu-tweak` в PATH через ~/.local/bin",
        "cli-link-replace": "по пути ~/.local/bin/ubuntu-tweak лежит другое: бэкап и замена",
        "dotfiles-link": "ссылка из $HOME на файл вашего dotfiles-репозитория (его .zprofile, .zshrc, .profile)",
        "dotfiles-link-replace": "в $HOME лежит другой файл: бэкап, затем замена ссылкой на файл dotfiles-репозитория",
        "enable": "включает расширение в GNOME Shell (загрузится после перелогина)",
        "disable": "выключает конфликтующее или устаревшее расширение",
        "set-key": "текущее значение отличается от заданного в модулях/профиле",
        "seed-key": "пишет начальное значение один раз, пока у ключа нет своего",
    },
}

_TEXT: dict[str, dict[str, str]] = {
    "en": {
        "header.machine": "machine",
        "header.profile": "profile",
        "header.engine": "engine",
        "header.overlay": "overlay {path}",
        "header.no_overlay": "no overlay: shared profile only",
        "header.no_profile": "{path} (not found: module defaults only)",
        "verdict.sync": "in sync: nothing is missing or modified",
        "verdict.sync_extra": "in sync: nothing is missing or modified ({extra} extra, reported only)",
        "verdict.next": "run: ubuntu-tweak apply (preview), then ubuntu-tweak apply --commit",
        "count.missing": "{n} missing",
        "count.modified": "{n} modified",
        "count.extra": "{n} extra",
        "count.manual": "{n} need your attention",
        "section.missing": "Missing",
        "section.missing.what": "Declared by a module or your profile, but not on this machine yet.",
        "section.missing.fix": "Fix: `ubuntu-tweak apply --commit` installs or creates it.",
        "section.modified": "Modified",
        "section.modified.what": "Present, but different from what is declared (a changed value, or a link replaced by a real file).",
        "section.modified.fix": "Fix: `apply --commit` overwrites it (files are backed up first). To keep your version instead, run `ubuntu-tweak capture` to copy it into the profile.",
        "section.outlook": "What the modules do next",
        "section.extra": "Extra",
        "section.extra.what": "On this machine but declared nowhere. Reported only: ubuntu-tweak never removes anything and extras never make status fail.",
        "section.extra.fix": "Fix: declare it (`ubuntu-tweak capture`) or ignore it.",
        "section.manual": "Manual",
        "section.manual.what": "Things ubuntu-tweak cannot decide or do for you.",
        "section.manual.fix": "Fix: do each step yourself; the line says how.",
        "section.extra.not_checked": "not checked: with --only status looks at the named modules only, and an extra item belongs to no module.",
        "none": "none",
        "group.general": "profile and system",
        "verdict.sync_manual": "in sync, but {n} item(s) need your attention (see Manual below)",
        "why": "why:",
        "next": "Next",
        "next.apply": "preview what would change (changes nothing)",
        "next.commit": "make it so",
        "exit.title": "Exit codes",
        "exit.0": "0  in sync (extras alone never fail)",
        "exit.3": "3  drift: something is missing or modified",
        "exit.other": "1 internal error, 2 invalid config, 4 unknown module, 5 refused, 6 root not obtainable",
        "legend.title": "Legend",
        "legend.ok": "satisfied, nothing to do",
        "legend.need": "needs action: `apply --commit` does it",
        "legend.manual": "only you can finish it; the line says how",
        "legend.extra": "present but not declared; reported only",
        "legend.error": "failed or blocks the run",
        "apply.title": "What will change",
        "apply.summary": "{n} to do, {satisfied} already satisfied",
        "apply.root": "{n} need sudo",
        "apply.nothing": "Nothing to do: all {satisfied} declared items are already in place.",
        "apply.footer": "Nothing changed. This was a preview; run `ubuntu-tweak apply --commit` to apply it.",
        "apply.skipped_root": "skipped: --no-sudo",
        "apply.staged": "Note: this plan installs extension code or schemas. Settings that depend on them are planned after those actions ran; `apply --commit` does that in the same invocation.",
        "commit.summary": "Summary",
        "commit.changed": "{n} changed",
        "commit.manual": "{n} need you",
        "commit.skipped": "{n} skipped (--no-sudo)",
        "commit.rerun": "Run `{command}` to confirm: it should exit 0.",
        "commit.rerun_pending": "`{command}` will still list the skipped and manual items until you have done them.",
        "manual.title": "Manual steps",
        "manual.what": "What is left for you. Each line says how to finish it.",
        "skipped.title": "Skipped: needs root but --no-sudo was given",
        "failed.title": "Failed: the run went on without these",
        "blocked.title": "Blocked: not tried because something they need failed",
        "deferred.title": "Root remainder: needs root, which this run could not get",
        "commit.failed": "{n} failed",
        "commit.blocked": "{n} blocked",
        "commit.deferred": "{n} wait for root",
        "skipped.fix": "Run again without --no-sudo to do these.",
        "init.step.doctor": "check required tools",
        "init.step.apply": "apply the plan",
        "init.step": "Step {n}/{total}: {text}",
        "init.preview_footer": "Nothing changed. This was a preview; run `ubuntu-tweak init --commit` to set this machine up.",
        "update.preview_footer": "Nothing changed. This was a preview; run `ubuntu-tweak update --commit` to pull and apply.",
        "warnings": "Warnings",
        "staged": "Staged until the extension code is installed (not an error, nothing to do: the same `apply --commit` applies them)",
        "finish.title": "Finish setup",
        "finish.intro": "Only what is still left for you. Everything the machine can do it does itself.",
        "finish.checking": "Checking what is left (the plan takes a few seconds)…",
        "finish.state.done": "done",
        "finish.state.pending": "waiting for you",
        "finish.state.wait": "WAIT",
        "finish.state.blocked": "after another step",
        "finish.state.failed": "failed",
        "finish.gate.go": "GO: nothing blocks it, it can run now",
        "finish.gate.wait": "WAIT: {why}",
        "finish.gate.wait_plain": "WAIT",
        "finish.pause_again": "Press Enter to start, s to skip this step or q to quit.",
        "finish.interrupted": "Interrupted (Ctrl-C).",
        "finish.exit_code": "exit code {code}",
        "finish.reapply": "{title} is done: the apply step has more to do now, so it runs again",
        "finish.optional": "(optional)",
        "finish.why": "Why:",
        "finish.action": "You do:",
        "finish.blocked_by": "first: {titles}",
        "finish.pause": "Enter: start, s: skip, q: quit (never type a password here) > ",
        "finish.prepare": "The machine prepares everything itself…",
        "finish.prepare_failed": "The machine part failed: {detail}",
        "finish.run_failed": "The step's command exited with {code}.",
        "finish.exit.reported": "apply reported problems; what they are is listed above.",
        "finish.exit.partial": "apply finished, but not everything worked: {changed} changed, {failed} failed, {blocked} blocked.",
        "finish.exit.waiting": "{n} more wait for you (the steps below say what to do).",
        "finish.exit.item": "{name}: {cause}",
        "finish.exit.blocked_cause": "waits for {detail}",
        "finish.exit.retry": "retry: {command}",
        "finish.exit.no_output": "exited with status {code}, no output (the session log has the details)",
        "finish.exit.see_log": "failed (the session log has the details)",
        "finish.exit.carry_on": "The other steps go on: they do not depend on these. Finish them later with:",
        "finish.exit.no_root": "apply ran without the root part: root was not obtained, so the root remainder was not applied. Run this from a normal terminal:",
        "finish.exit.drift": "apply ended with settings that did not converge. Run it again; the second command shows what still differs:",
        "finish.exit.log": "Its output is in the session log: {log}",
        "finish.apply.reported": "the last run finished with {n} failed or blocked item(s): `ubuntu-tweak status` lists them",
        "finish.step_done": "Done: {title}",
        "finish.step_not_done": "Not done yet: {title}. {detail}",
        "finish.gave_up": "{title}: two tries in this run, not trying again. Run it again once the cause is fixed.",
        "finish.gate_error": "could not check the condition to run ({command} returned {code}): {detail}",
        "finish.needs_terminal": "Nothing was run: this needs a terminal. Open one and run: {command}",
        "finish.summary.title": "Summary",
        "finish.summary.all": "All done: nothing is left for you.",
        "finish.summary.left": "Left: {n}.",
        "finish.summary.wait": "Waiting for: {titles}.",
        "finish.summary.again": "Run it again when you are ready: {command}",
        "finish.apply.interrupted": "the last apply run was interrupted",
        "finish.apply.no_gi": "PyGObject (python3-gi) is missing: the sudo step installs it",
        "finish.apply.plan_error": "the plan could not be computed: {detail}",
        "finish.apply.left": "root actions: {root}; failed items of the last run: {problems}",
        "stall.stopped": "step '{step}' looks stuck: {comm} (pid {pid}) has been stopped for {seconds} s and nothing resumes it.",
        "stall.resumed": "The engine sent it SIGCONT; if it stays stopped, this is reported once more.",
        "stall.command": "What you can do: run this in another terminal (the step then goes on):",
        "stall.leave": "Ctrl-C here stops this run, and the next run continues at this same step. Nothing was killed or hidden.",
        "stall.quiet": "step '{step}' looks stuck: no output and no CPU for {seconds} s.",
        "stall.quiet_hint": "It may just be slow: wait. A step that is quiet by nature can say so with stall_seconds in its module.toml or {env}. Ctrl-C stops this run, and the next run continues at this same step.",
        "heartbeat": "  … {step} (still running, {time})",
        "module.options": "options: {names}",
        "module.more_lines": "… {n} more line(s); `ubuntu-tweak apply --only {module}` shows them all",
        "module.run": "run {module}: {command}",
        "module.preview_manual": "(needs a manual step first; `apply --commit` says which)",
        "module.preview_failed": "(preview unavailable: {detail})",
        "badge.ok": "ok",
        "badge.need": "apply",
        "badge.run": "running",
        "badge.error": "error",
        "badge.manual": "manual",
        "badge.extra": "extra",
        "badge.info": "info",
        "fix.label": "fix:",
        "fix.2": "check the file named above; `ubuntu-tweak machine` shows which files are read",
        "fix.4": "`ubuntu-tweak list` shows the module names",
        "fix.5": "nothing was written; remove the secret or the unsafe path named above and run again",
        "doctor.intro": "Checks the tools ubuntu-tweak and your enabled modules need to run.",
        "doctor.col.state": "STATE",
        "doctor.col.tool": "TOOL",
        "doctor.col.why": "WHY IT IS NEEDED",
        "doctor.state.ok": "ok",
        "doctor.state.missing": "MISSING",
        "doctor.state.planned": "planned",
        "doctor.apt": "apt package {apt}",
        "doctor.planned": "`init`/`apply` installs it (module {module})",
        "doctor.by.cli": "the CLI",
        "doctor.by.settings": "settings",
        "doctor.by.git": "submodules, update",
        "doctor.by.schemas": "extension schemas",
        "doctor.by.module": "module {name}",
        "doctor.all_present": "All requirements are present.",
        "doctor.n_missing": "{n} missing.",
        "doctor.install_with": "Install them with:",
        "doctor.this_runs": "(this runs: sudo apt-get install -y {packages})",
        "doctor.after": "After install:",
        "doctor.would_install": "{command} --commit would first install: sudo apt-get install -y {packages}",
        "doctor.no_sudo": "Not installing {packages} (--no-sudo). Later: sudo apt-get install -y {packages}",
        "doctor.still_missing": "Still missing after install: {labels}",
        "doctor.gi_missing": "{skipped} skipped: python3-gi is missing (install it first).",
        "list.title": "ubuntu-tweak modules ({n})",
        "list.intro": "A module is one tweak (an extension, a settings preset or a system installer). Enabled comes from the module default, overridden by profile.toml, then machine.toml.",
        "list.kinds": "Kinds: system = installer script, builtin = settings only, local = extension in this repository, submodule = extension from a git submodule.",
        "list.col.module": "MODULE",
        "list.col.kind": "KIND",
        "list.col.enabled": "ENABLED",
        "list.col.source": "SOURCE",
        "list.on": "on",
        "list.off": "- off",
        "list.settings_only": "(settings only)",
        "list.profile_module": "profile module {where} ({run_as})",
        "list.counts": "{on} enabled, {off} disabled",
        "list.none": "No modules.",
        "machine.title": "machine",
        "machine.from_flag": "from --machine",
        "machine.from_hostname": "from /etc/hostname",
        "machine.overlay_label": "overlay",
        "machine.present": "present",
        "machine.profile_missing": "missing: module defaults only",
        "machine.overlay_absent": "absent: shared profile only",
        "machine.modules": "Modules",
        "machine.modules.what": "Each module, whether it is on for this machine, and which layer decided: module default < shared profile < machine overlay.",
        "machine.bundles": "Settings bundles",
        "machine.bundles.what": "Groups of GNOME settings kept in the profile; for this machine an overlay key beats a shared one.",
        "machine.files": "Linked files",
        "machine.files.what": "Profile files that are symlinked into your home directory.",
        "machine.lists": "Profile lists",
        "machine.lists.what": "Packages, system settings and services; an overlay list is added to the shared one.",
        "machine.layer.module": "module default",
        "machine.layer.shared": "shared profile",
        "machine.layer.overlay": "machine overlay",
        "machine.enabled": "enabled",
        "machine.disabled": "disabled",
        "machine.no_module": "no such module",
        "machine.bundle.both": "overlay over shared (key-level)",
        "machine.bundle.overlay": "overlay",
        "machine.bundle.shared": "shared profile",
        "machine.files.summary": "{n} files: {shared} from the shared profile, {overlay} from the overlay",
        "machine.files.shadowing": "the overlay replaces the shared file:",
        "machine.files.full": "Full list: `ubuntu-tweak --plain machine`.",
        "machine.list.shared": "shared",
        "machine.list.overlay": "overlay",
        "machine.list.both": "shared + overlay (lists unioned)",
        "machine.list.none": "none",
        "machine.files.none": "none",
        "machine.options_more": "… {n} more option(s); `ubuntu-tweak --plain machine` shows them all",
        "bundles.title": "settings bundles of {root} for machine {machine}",
        "bundles.intro": "A bundle is a named group of GNOME settings that apply together; an overlay bundle (this machine only) beats a shared one key by key. `bundles --show NAME` prints the merged result.",
        "bundles.col.name": "NAME",
        "bundles.col.origin": "ORIGIN",
        "bundles.col.keys": "KEYS",
        "bundles.col.description": "DESCRIPTION",
        "bundles.origin.shared": "shared",
        "bundles.origin.overlay": "overlay",
        "bundles.inactive": "does not apply here: {reason}",
        "bundles.none": "(no bundles)",
        "bundles.shadowed": "shadowed (an overlay key beats a shared one):",
        "bundles.shadowed_by": "{key}: {shared} = {shared_value} shadowed by {overlay} = {overlay_value}",
        "bundles.same_value": "(same value)",
        "bundles.duplicated": "duplicated (same value in two bundles of one layer; warning):",
        "bundles.duplicated_in": "{key}: {first} and {second}",
        "bundles.conflicts": "CONFLICTS (different values in two bundles of one layer; apply refuses with exit 2):",
        "bundles.conflict_in": "{key}: {first} = {first_value} vs {second} = {second_value}",
        "update.preview": "(preview)",
        "update.would_run": "would run in",
        "update.plan_current": "Plan for the current checkout (computed before the pull; the pull may change it):",
        "update.not_git_plan": "{root} is not a git checkout: nothing to pull, no submodules to update. Plan:",
        "update.not_git_skip": "{root} is not a git checkout: skipping the pull and the submodule update.",
        "update.step1": "Step 1/2: {commands}",
        "update.step2": "Step 2/2: apply --commit with the updated code",
        "scope.module": "(module {name})",
        "submodule.extra": "submodule {path} is at {sha}, not the commit the umbrella records (dev work: apply never resets it, only `ubuntu-tweak update` moves it)",
        "lastrun.interrupted": "Last run: interrupted before it finished; `ubuntu-tweak apply --commit` continues it",
        "lastrun.stood_at": "stood at:",
        "lastrun.header": "Last run (`{command}`, exit {code}): {n} item(s) did not converge",
        "lastrun.status.failed": "failed",
        "lastrun.status.blocked": "blocked",
        "lastrun.status.deferred": "deferred",
        "coverage.head": "coverage",
        "coverage.open_help": "`ubuntu-tweak coverage` lists them and explains each class; `--propose` shows what capture would add",
        "coverage.classes": "Classes",
        "coverage.meaning.tracked": "declared in the profile and reconciled by `apply`, or owned by a module",
        "coverage.meaning.excluded": "deliberately not tracked, with a written reason (cache, state, generated, machine-bound)",
        "coverage.meaning.secret": "credentials: kept in the keychain, never in the profile; only their existence is reported",
        "coverage.meaning.untracked": "configuration nobody declared: track it, exclude it with a reason, or remove it",
        "coverage.col.class": "CLASS",
        "coverage.col.item": "ITEM",
        "coverage.col.ticket": "TICKET",
        "coverage.col.what": "WHAT",
        "coverage.none_of": "no {name} items",
        "coverage.none": "nothing found",
    },
    "ru": {
        "header.machine": "машина",
        "header.profile": "профиль",
        "header.engine": "версия",
        "header.overlay": "оверлей {path}",
        "header.no_overlay": "нет оверлея: только общий профиль",
        "header.no_profile": "{path} (не найден: только настройки модулей)",
        "verdict.sync": "всё синхронно: ничего не отсутствует и не изменено",
        "verdict.sync_extra": "всё синхронно: ничего не отсутствует и не изменено ({extra} лишних, только отчёт)",
        "verdict.next": "выполните: ubuntu-tweak apply (предпросмотр), затем ubuntu-tweak apply --commit",
        "count.missing": "отсутствует: {n}",
        "count.modified": "изменено: {n}",
        "count.extra": "лишних: {n}",
        "count.manual": "требуют вашего внимания: {n}",
        "section.missing": "Отсутствует",
        "section.missing.what": "Заявлено модулем или профилем, но на этой машине ещё нет.",
        "section.missing.fix": "Исправление: `ubuntu-tweak apply --commit` установит или создаст.",
        "section.modified": "Изменено",
        "section.modified.what": "Есть, но отличается от заявленного (другое значение или ссылка заменена файлом).",
        "section.modified.fix": "Исправление: `apply --commit` перезапишет (файлы сначала копируются в бэкап). Чтобы сохранить свой вариант, выполните `ubuntu-tweak capture`.",
        "section.outlook": "Что модули сделают дальше",
        "section.extra": "Лишнее",
        "section.extra.what": "Есть на машине, но нигде не заявлено. Только отчёт: ничего не удаляется, status из-за этого не падает.",
        "section.extra.fix": "Исправление: заявите это (`ubuntu-tweak capture`) или проигнорируйте.",
        "section.manual": "Вручную",
        "section.manual.what": "То, что ubuntu-tweak не может решить или сделать за вас.",
        "section.manual.fix": "Исправление: выполните шаг сами, в строке написано как.",
        "section.extra.not_checked": "не проверялось: с --only status смотрит только указанные модули, а лишнее не относится ни к одному модулю.",
        "none": "нет",
        "group.general": "профиль и система",
        "verdict.sync_manual": "синхронно, но {n} пунктов требуют вашего внимания (см. «Вручную» ниже)",
        "why": "зачем:",
        "next": "Дальше",
        "next.apply": "предпросмотр изменений (ничего не меняет)",
        "next.commit": "применить",
        "exit.title": "Коды выхода",
        "exit.0": "0  всё синхронно (лишнее само по себе не ошибка)",
        "exit.3": "3  расхождение: что-то отсутствует или изменено",
        "exit.other": "1 внутренняя ошибка, 2 неверная конфигурация, 4 неизвестный модуль, 5 отказ, 6 нет root",
        "legend.title": "Обозначения",
        "legend.ok": "выполнено, делать нечего",
        "legend.need": "нужно действие: его сделает `apply --commit`",
        "legend.manual": "закончить можете только вы; в строке написано как",
        "legend.extra": "есть, но не заявлено; только отчёт",
        "legend.error": "ошибка или блокирует запуск",
        "apply.title": "Что изменится",
        "apply.summary": "сделать: {n}, уже выполнено: {satisfied}",
        "apply.root": "нужен sudo: {n}",
        "apply.nothing": "Делать нечего: все {satisfied} заявленных пунктов уже на месте.",
        "apply.footer": "Ничего не изменено. Это предпросмотр; `ubuntu-tweak apply --commit` применит план.",
        "apply.skipped_root": "пропущено: --no-sudo",
        "apply.staged": "Примечание: план ставит код или схемы расширений. Настройки, которые от них зависят, будут запланированы после этих действий; `apply --commit` сделает это за один запуск.",
        "commit.summary": "Итог",
        "commit.changed": "изменено: {n}",
        "commit.manual": "ждут вас: {n}",
        "commit.skipped": "пропущено: {n} (--no-sudo)",
        "commit.rerun": "Проверьте `{command}`: должен вернуть 0.",
        "commit.rerun_pending": "`{command}` всё ещё покажет пропущенные и ручные пункты, пока вы их не выполните.",
        "manual.title": "Ручные шаги",
        "manual.what": "Что осталось сделать вам. В каждой строке написано как.",
        "skipped.title": "Пропущено: нужен root, а указан --no-sudo",
        "failed.title": "Сбой: запуск продолжился без этих пунктов",
        "blocked.title": "Заблокировано: не пробовали, потому что нужное им не сработало",
        "deferred.title": "Остаток для root: нужен root, а в этом запуске его получить не удалось",
        "commit.failed": "сбоев: {n}",
        "commit.blocked": "заблокировано: {n}",
        "commit.deferred": "ждут root: {n}",
        "skipped.fix": "Запустите без --no-sudo, чтобы выполнить это.",
        "init.step.doctor": "проверка нужных инструментов",
        "init.step.apply": "применение плана",
        "init.step": "Шаг {n}/{total}: {text}",
        "init.preview_footer": "Ничего не изменено. Это предпросмотр; `ubuntu-tweak init --commit` настроит эту машину.",
        "update.preview_footer": "Ничего не изменено. Это предпросмотр; `ubuntu-tweak update --commit` обновит код и применит план.",
        "warnings": "Предупреждения",
        "staged": "Отложено до установки кода расширения (не ошибка, ничего делать не нужно: тот же `apply --commit` применит)",
        "finish.title": "Завершение настройки",
        "finish.intro": "Здесь только то, что осталось именно тебе. Всё, что может сама машина, она делает сама.",
        "finish.checking": "Проверяю, что ещё осталось (план считается несколько секунд)…",
        "finish.state.done": "готово",
        "finish.state.pending": "ждёт тебя",
        "finish.state.wait": "WAIT",
        "finish.state.blocked": "после другого шага",
        "finish.state.failed": "не вышло",
        "finish.gate.go": "GO: ничего не мешает, можно запускать",
        "finish.gate.wait": "WAIT: {why}",
        "finish.gate.wait_plain": "WAIT",
        "finish.pause_again": "Нажми Enter, чтобы начать, s, чтобы пропустить шаг, или q, чтобы выйти.",
        "finish.interrupted": "Прервано (Ctrl-C).",
        "finish.exit_code": "код выхода {code}",
        "finish.reapply": "{title} выполнено: у шага применения появилась новая работа, он запустится снова",
        "finish.optional": "(по желанию)",
        "finish.why": "Зачем:",
        "finish.action": "Что делаешь ты:",
        "finish.blocked_by": "сначала: {titles}",
        "finish.pause": "Enter: начать, s: пропустить, q: выйти (не вводи здесь password/пароль) > ",
        "finish.prepare": "Машина готовит всё сама…",
        "finish.prepare_failed": "Машинная часть не удалась: {detail}",
        "finish.run_failed": "Команда шага завершилась с кодом {code}.",
        "finish.exit.reported": "apply сообщил о проблемах; что именно — написано выше.",
        "finish.exit.partial": "apply завершился, но не всё получилось: изменено {changed}, не удалось {failed}, заблокировано {blocked}.",
        "finish.exit.waiting": "Ещё {n} ждут тебя (что сделать, подскажут шаги ниже).",
        "finish.exit.item": "{name}: {cause}",
        "finish.exit.blocked_cause": "ждёт {detail}",
        "finish.exit.retry": "повтор: {command}",
        "finish.exit.no_output": "завершилась с кодом {code} без вывода (подробности в журнале сессии)",
        "finish.exit.see_log": "не удалось (подробности в журнале сессии)",
        "finish.exit.carry_on": "Остальные шаги идут дальше: они от этого не зависят. Закончить их позже:",
        "finish.exit.no_root": "apply отработал без части с root: root не получен, поэтому остаток с root не применён. Запусти это из обычного терминала:",
        "finish.exit.drift": "apply закончился с настройками, которые не сошлись. Запусти ещё раз; вторая команда покажет, что ещё отличается:",
        "finish.exit.log": "Его вывод в логе сессии: {log}",
        "finish.apply.reported": "прошлый запуск завершился: сбойных или заблокированных пунктов — {n}; список покажет `ubuntu-tweak status`",
        "finish.step_done": "Готово: {title}",
        "finish.step_not_done": "Пока не готово: {title}. {detail}",
        "finish.gave_up": "{title}: две попытки за этот запуск, дальше не пробую. Запусти ещё раз, когда разберёшься с причиной.",
        "finish.gate_error": "не удалось проверить условие запуска ({command} вернул {code}): {detail}",
        "finish.needs_terminal": "Ничего не запущено: нужен терминал. Открой терминал и выполни: {command}",
        "finish.summary.title": "Итог",
        "finish.summary.all": "Всё готово: тебе больше ничего делать не нужно.",
        "finish.summary.left": "Осталось шагов: {n}.",
        "finish.summary.wait": "Пока ждём: {titles}.",
        "finish.summary.again": "Когда будешь готов, запусти снова: {command}",
        "finish.apply.interrupted": "прошлый запуск apply оборвался",
        "finish.apply.no_gi": "нет PyGObject (python3-gi): его поставит шаг с sudo",
        "finish.apply.plan_error": "не удалось посчитать план: {detail}",
        "finish.apply.left": "действий с root: {root}; сбоев прошлого запуска: {problems}",
        "stall.stopped": "шаг «{step}» завис: {comm} (pid {pid}) остановлен уже {seconds} с, и никто его не продолжает.",
        "stall.resumed": "Движок послал ему SIGCONT; если он останется остановленным, я скажу об этом ещё раз.",
        "stall.command": "Что можно сделать: в другом терминале выполни команду (шаг пойдёт дальше):",
        "stall.leave": "Ctrl-C здесь остановит этот запуск, а следующий продолжит с этого же шага. Ничего не убито и не скрыто.",
        "stall.quiet": "шаг «{step}» не выводит ничего и не использует процессор уже {seconds} с.",
        "stall.quiet_hint": "Возможно, он просто медленный: подожди. Если шаг по природе тихий, задай stall_seconds в его module.toml или {env}. Ctrl-C остановит этот запуск, а следующий продолжит с этого же шага.",
        "heartbeat": "  … {step} (идёт, {time})",
        "module.options": "параметры: {names}",
        "module.more_lines": "… ещё строк: {n}; `ubuntu-tweak apply --only {module}` покажет все",
        "module.run": "запустить {module}: {command}",
        "module.preview_manual": "(нужен ручной шаг; `apply --commit` скажет, какой)",
        "module.preview_failed": "(предпросмотр недоступен: {detail})",
        "badge.ok": "ok",
        "badge.need": "сделать",
        "badge.run": "идёт",
        "badge.error": "ошибка",
        "badge.manual": "вручную",
        "badge.extra": "лишнее",
        "badge.info": "инфо",
        "fix.label": "исправление:",
        "fix.2": "проверьте указанный выше файл; `ubuntu-tweak machine` покажет, какие файлы читаются",
        "fix.4": "`ubuntu-tweak list` покажет имена модулей",
        "fix.5": "ничего не записано; уберите секрет или небезопасный путь, названный выше, и запустите снова",
        "doctor.intro": "Проверяет, есть ли инструменты, нужные ubuntu-tweak и вашим включённым модулям.",
        "doctor.col.state": "СОСТОЯНИЕ",
        "doctor.col.tool": "ИНСТРУМЕНТ",
        "doctor.col.why": "ЗАЧЕМ НУЖЕН",
        "doctor.state.ok": "есть",
        "doctor.state.missing": "НЕТ",
        "doctor.state.planned": "будет",
        "doctor.apt": "пакет apt {apt}",
        "doctor.planned": "`init`/`apply` поставит его (модуль {module})",
        "doctor.by.cli": "сам ubuntu-tweak",
        "doctor.by.settings": "настройки",
        "doctor.by.git": "подмодули и update",
        "doctor.by.schemas": "схемы расширений",
        "doctor.by.module": "модуль {name}",
        "doctor.all_present": "Всё необходимое установлено.",
        "doctor.n_missing": "Не хватает: {n}.",
        "doctor.install_with": "Поставить:",
        "doctor.this_runs": "(выполнится: sudo apt-get install -y {packages})",
        "doctor.after": "После установки:",
        "doctor.would_install": "{command} --commit сначала поставит: sudo apt-get install -y {packages}",
        "doctor.no_sudo": "{packages} не ставится (--no-sudo). Позже: sudo apt-get install -y {packages}",
        "doctor.still_missing": "После установки всё ещё нет: {labels}",
        "doctor.gi_missing": "{skipped} пропущен: нет python3-gi (сначала поставьте его).",
        "list.title": "модули ubuntu-tweak ({n})",
        "list.intro": "Модуль — один твик: расширение, набор настроек или системный установщик. Включён ли он, решает значение из самого модуля, поверх него profile.toml, поверх него machine.toml.",
        "list.kinds": "Типы: system — скрипт-установщик, builtin — только настройки, local — расширение из этого репозитория, submodule — расширение из git-подмодуля.",
        "list.col.module": "МОДУЛЬ",
        "list.col.kind": "ТИП",
        "list.col.enabled": "ВКЛЮЧЁН",
        "list.col.source": "ИСТОЧНИК",
        "list.on": "да",
        "list.off": "- нет",
        "list.settings_only": "(только настройки)",
        "list.profile_module": "модуль профиля {where} ({run_as})",
        "list.counts": "включено: {on}, выключено: {off}",
        "list.none": "Модулей нет.",
        "machine.title": "машина",
        "machine.from_flag": "из --machine",
        "machine.from_hostname": "из /etc/hostname",
        "machine.overlay_label": "оверлей",
        "machine.present": "есть",
        "machine.profile_missing": "нет: только настройки модулей по умолчанию",
        "machine.overlay_absent": "нет: только общий профиль",
        "machine.modules": "Модули",
        "machine.modules.what": "Каждый модуль, включён ли он на этой машине и какой слой это решил: значение модуля < общий профиль < оверлей машины.",
        "machine.bundles": "Наборы настроек",
        "machine.bundles.what": "Группы настроек GNOME, которые хранятся в профиле; для этой машины ключ из оверлея главнее общего.",
        "machine.files": "Файлы-ссылки",
        "machine.files.what": "Файлы профиля, на которые в домашнем каталоге стоят символические ссылки.",
        "machine.lists": "Списки профиля",
        "machine.lists.what": "Пакеты, системные параметры и службы; список из оверлея добавляется к общему.",
        "machine.layer.module": "по умолчанию из модуля",
        "machine.layer.shared": "общий профиль",
        "machine.layer.overlay": "оверлей машины",
        "machine.enabled": "включён",
        "machine.disabled": "выключен",
        "machine.no_module": "нет такого модуля",
        "machine.bundle.both": "оверлей поверх общего (по ключам)",
        "machine.bundle.overlay": "оверлей",
        "machine.bundle.shared": "общий профиль",
        "machine.files.summary": "файлов: {n}, из общего профиля: {shared}, из оверлея: {overlay}",
        "machine.files.shadowing": "оверлей заменяет общий файл:",
        "machine.files.full": "Полный список: `ubuntu-tweak --plain machine`.",
        "machine.list.shared": "общий",
        "machine.list.overlay": "оверлей",
        "machine.list.both": "общий + оверлей (списки объединяются)",
        "machine.list.none": "нет",
        "machine.files.none": "нет",
        "machine.options_more": "… ещё параметров: {n}; `ubuntu-tweak --plain machine` покажет все",
        "bundles.title": "наборы настроек {root} для машины {machine}",
        "bundles.intro": "Набор — именованная группа настроек GNOME, которые применяются вместе; набор из оверлея (только эта машина) главнее общего по каждому ключу. `bundles --show ИМЯ` покажет итог слияния.",
        "bundles.col.name": "ИМЯ",
        "bundles.col.origin": "ОТКУДА",
        "bundles.col.keys": "КЛЮЧЕЙ",
        "bundles.col.description": "ОПИСАНИЕ",
        "bundles.origin.shared": "общий",
        "bundles.origin.overlay": "оверлей",
        "bundles.inactive": "не применяется: {reason}",
        "bundles.none": "(наборов нет)",
        "bundles.shadowed": "перекрыто (ключ из оверлея главнее общего):",
        "bundles.shadowed_by": "{key}: {shared} = {shared_value}, перекрыто {overlay} = {overlay_value}",
        "bundles.same_value": "(то же значение)",
        "bundles.duplicated": "дубли (одно значение в двух наборах одного слоя; предупреждение):",
        "bundles.duplicated_in": "{key}: {first} и {second}",
        "bundles.conflicts": "КОНФЛИКТЫ (разные значения в двух наборах одного слоя; apply откажется, код 2):",
        "bundles.conflict_in": "{key}: {first} = {first_value} против {second} = {second_value}",
        "update.preview": "(предпросмотр)",
        "update.would_run": "выполнил бы в",
        "update.plan_current": "План для текущей копии (считается до обновления; после обновления он может измениться):",
        "update.not_git_plan": "{root} — не git-копия: тянуть нечего, подмодулей нет. План:",
        "update.not_git_skip": "{root} — не git-копия: обновление кода и подмодулей пропущено.",
        "update.step1": "Шаг 1/2: {commands}",
        "update.step2": "Шаг 2/2: apply --commit уже с обновлённым кодом",
        "scope.module": "(модуль {name})",
        "submodule.extra": "подмодуль {path} стоит на коммите {sha}, а не на том, что записан в основном репозитории (рабочая версия: apply её не трогает, подмодуль переносит только `ubuntu-tweak update`)",
        "lastrun.interrupted": "Прошлый запуск: оборвался, не закончив; `ubuntu-tweak apply --commit` продолжит его",
        "lastrun.stood_at": "остановился на:",
        "lastrun.header": "Прошлый запуск (`{command}`, код {code}): не сошлось пунктов: {n}",
        "lastrun.status.failed": "ошибка",
        "lastrun.status.blocked": "заблокировано",
        "lastrun.status.deferred": "отложено",
        "coverage.head": "покрытие",
        "coverage.open_help": "`ubuntu-tweak coverage` покажет список и объяснит каждый класс; `--propose` покажет, что добавил бы capture",
        "coverage.classes": "Классы",
        "coverage.meaning.tracked": "заявлено в профиле и приводится `apply`, либо принадлежит модулю",
        "coverage.meaning.excluded": "сознательно не отслеживается, причина записана (кэш, состояние, генерируемое, привязанное к машине)",
        "coverage.meaning.secret": "учётные данные: лежат в keychain, а не в профиле; сообщается только о том, что они есть",
        "coverage.meaning.untracked": "настройки, которые никто не заявил: добавьте в профиль, исключите с причиной или удалите",
        "coverage.col.class": "КЛАСС",
        "coverage.col.item": "ЭЛЕМЕНТ",
        "coverage.col.ticket": "ТИКЕТ",
        "coverage.col.what": "ЧТО ЭТО",
        "coverage.none_of": "элементов класса {name} нет",
        "coverage.none": "ничего не найдено",
    },
}


def lang() -> str:
    chosen = _config.lang or os.environ.get(LANG_ENV) or "en"
    return chosen if chosen in _TEXT else "en"


def t(key: str, **values: object) -> str:
    table = _TEXT[lang()]
    text = table.get(key) or _TEXT["en"][key]
    return text.format(**values) if values else text


def english(key: str, **values: object) -> str:
    """``t`` pinned to English: for text that leaves the process as data (``status --json``, journals), which
    must read the same whatever the terminal's language is."""
    text = _TEXT["en"][key]
    return text.format(**values) if values else text


def local(key: str, **values: object) -> str:
    """``t`` for a sentence that is printed in both layouts: the language applies to the interactive layout only,
    plain (piped or ``--plain``) text stays English so scripts and logs read the same whatever ``--lang`` says."""
    return t(key, **values) if rich() else english(key, **values)


_SAY_COLOR = {"ok": "green", "need": "yellow", "manual": "yellow", "error": "red"}


def say(kind: str, text: str, *, stream: TextIO | None = None) -> str:
    """One status sentence. Plain output: ``text`` as is. Interactive: a badge symbol first and the text wrapped
    and colored by the badge's meaning (cyan for info)."""
    if not rich(stream):
        return text
    color = _SAY_COLOR.get(kind, "cyan")
    return "\n".join(wrap(text, first=f"{symbol(kind, stream)} ", names=(color,), stream=stream))


def kind_why(kind: str, language: str | None = None) -> str:
    table = _KIND_WHY[language or lang()]
    return table.get(kind) or _KIND_WHY["en"].get(kind, "")
