"""Every sentence of the interactive `capture` output, in English and Russian.

Accessed via: ``capture/report.py`` (the document it builds) and ``commands/capture.py`` (the lines around it).

Why a table of its own: the English text is pinned byte for byte (piped output, the markdown ``--report`` file,
the golden files), so it must stay exactly what the report code always produced. The Russian text is written
for a person reading a terminal, so it follows Russian phrasing instead of mirroring the English word order.
``Wording("en")`` reproduces the pinned text; the command picks ``Wording(ui.lang())`` only when the output is
interactive (``ui.rich()``), so a pipe, ``--plain`` and the markdown file never change language.

Assumptions: identifiers stay as they are in both languages (paths, dconf keys, class names such as ``secret`` or
``state``, file names, ``--commit``). The Russian wording avoids counted nouns ("ключей 72" rather than
"72 ключа") so no plural rules are needed; the two English plurals (``bundle``, ``symlink``) arrive as ready
``*_count`` values the Russian template ignores. Reasons that come from the rule tables (``defaults.toml``,
``panels.toml``) and from the scanners are looked up by their English text; a reason with no entry (a profile
comment, a unit's ``Description=``) is shown as it is.

Public API: ``Wording(lang)`` (call it with a key; ``.cols(key)``, ``.reason(text)``, ``.note(text)``,
``.file_status(...)``, ``.commit_line(text)``), ``class_help(stream=None)``, ``LANGS``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import TextIO

LANGS = ("en", "ru")

_TEXT: dict[str, dict[str, str]] = {
    "en": {
        "title": "ubuntu-tweak capture",
        "mode.commit": "COMMIT",
        "mode.dry_run": "dry-run (nothing is written; the same as the default preview)",
        "mode.preview": "preview (nothing is written; --commit writes exactly this)",
        "header.mode": "mode: {mode}",
        "header.profile": "profile: {path}",
        "header.machine_overlay": "machine: {machine} (overlay exists)",
        "header.machine_no_overlay": "machine: {machine} (overlay does not exist yet)",
        "header.only": "only: {only}",
        "header.everything": "everything",
        "nothing": "nothing to capture",
        "target.shared": "shared",
        "target.machine": "machine",
        "unit.bytes": "B",
        # -- SUMMARY
        "summary.title": "SUMMARY",
        "summary.scope": (
            "dconf user keys in scope: {user_keys} = {captured} captured + {skipped} skipped + {unmapped} unmapped + "
            "{at_default} at schema default (values equal to the default are never captured)"
        ),
        "summary.destinations": "captured, per destination bundle",
        "summary.panels": "per Settings panel",
        "summary.classes": "not captured, per class",
        "summary.unmapped_row": "unmapped",
        "summary.default_row": "at schema default",
        "summary.overrides": (
            "keyfile overrides: {overrides} keys have their effective value from "
            "~/.config/glib-2.0/settings/keyfile (never written to the profile; {captured_too} of them are also "
            "captured from dconf and carry the `override` note)"
        ),
        "summary.files": (
            "files: {todo} to adopt, {skipped} allow-listed but not adopted, {candidates} candidates "
            "(never adopted unless promoted)"
        ),
        "summary.packages": (
            "packages: {new} new ({apt} apt, {snap} snap, {flatpak} flatpak), {known} already in the profile"
        ),
        "summary.system": "system: {count} to write{keys}",
        "summary.system_keys": " ({keys})",
        "summary.units": "units: {count} new to enable",
        "summary.secrets": "secret findings in adopted items: {count}",
        "summary.unmapped": "unmapped: {count}{schemas}",
        "summary.unmapped_schemas": " ({schemas}; schemas no panel claims)",
        # -- 1. Settings
        "settings.title": "1. Settings",
        "settings.hidden_group": "{hidden} in {destination}: already in the profile (= hidden, -v shows them)",
        "settings.hidden": "{hidden} already in the profile (= hidden, -v shows them)",
        "settings.group": "{destination} ({target})",
        "settings.was": "was {value}",
        "settings.why": "why: {reason}",
        "settings.stays": "stays in its bundle",
        "flag.path": "absolute path",
        "flag.override": "keyfile override also set",
        "flag.other-machines": "kept off the shared layer: a bundle for other machines sets it",
        "overrides.title": "keyfile overrides (not captured), per panel",
        "overrides.intro": (
            "~/.config/glib-2.0/settings/keyfile sets these keys to a value that differs from dconf, so their "
            "effective value comes from the override. They are never frozen into the profile; the keyfile itself is "
            "captured as a file."
        ),
        "overrides.active": "effective here",
        "overrides.inactive": "not effective in this process",
        # -- 2. Files
        "files.title": "2. Files",
        "files.adopted": "adopted (allow-list)",
        "files.none": "no allow-listed file to adopt",
        "files.skipped": "allow-listed but not adopted",
        "files.candidates": "candidates (not adopted; add to include_files in the profile's [capture] to promote)",
        "files.counts_symlinks": "; {symlink_count} ignored",
        "files.cache_state": "cache-state ({count}; -v lists reasons): {names}",
        "files.linked": "already linked",
        "files.action": "backup+symlink",
        "files.refuses": "REFUSES --commit: {kinds}",
        "files.status.new": "new",
        "files.status.identical": "identical",
        "files.status.linked": "linked",
        "files.status.differs": "differs (+{added} -{removed} lines)",
        "files.entries": "{count}+ files",
        # -- 3. Packages and System
        "packages.title": "3. Packages and System",
        "packages.proposal": "packages.toml proposal",
        "packages.line": "+ {manager} ({new} new, {known} already in the profile): {names}",
        "packages.known": "= {manager}: {names}",
        "system.proposal": "system.toml proposal",
        "system.none": "no system settings detected",
        # -- 3b. Units
        "units.title": "3b. Units",
        "units.proposal": "units.toml proposal",
        "units.line": "+ enable ({new} new, {known} already in the profile): {names}",
        # -- 4. Skipped
        "skipped.title": "4. Skipped",
        "skipped.classes": "classes: {counts}",
        "skipped.unmapped": "unmapped (user value, no panel owns it; nothing is captured for these): {count}",
        "skipped.default": "at schema default (not listed): {count}",
        "skipped.unmapped_title": "unmapped ({count})",
        "skipped.auto": (
            "keys the system or an app registered by itself (ids, ordering lists, bookkeeping), not choices of "
            'yours; promote any of them with `[capture] include = ["<dconf path glob>"]` in profile.toml'
        ),
        # -- 5. Totals
        "totals.title": "5. Totals",
        "totals.line": "totals: {parts}",
        "totals.settings": (
            "settings: {keys} keys in {bundle_count} ({shared} shared, {machine} machine; {new} new, {differ} differ, "
            "{same} same), {unmapped} unmapped, {skipped} skipped, {overrides} keyfile overrides, {at_default} at "
            "default, {user_keys} user keys in scope"
        ),
        "totals.files": "files: {todo} to adopt, {skipped} not adopted, {candidates} candidates",
        "totals.packages": "packages: {new} new",
        "totals.system": "system: {count} to write",
        "totals.secrets": "secret findings in adopted items: {count}",
        "refused.head": "--commit would be refused (exit 5): secret finding",
        "refused.item": "  {where}: {kind} ({cls}) line {line}",
        # -- lines the command prints around the document
        "report.written": "report written to {path}",
        "commit.nothing_committed": "nothing was committed to git: review `git diff` in {root}",
        "class_help.title": "Why keys are not captured",
    },
    "ru": {
        "title": "ubuntu-tweak capture",
        "mode.commit": "ЗАПИСЬ В ПРОФИЛЬ (--commit)",
        "mode.dry_run": "пробный запуск (ничего не записывается; то же, что просмотр по умолчанию)",
        "mode.preview": "просмотр (ничего не записывается; --commit запишет ровно это)",
        "header.mode": "режим: {mode}",
        "header.profile": "профиль: {path}",
        "header.machine_overlay": "машина: {machine} (оверлей есть)",
        "header.machine_no_overlay": "машина: {machine} (оверлея пока нет)",
        "header.only": "только: {only}",
        "header.everything": "всё",
        "nothing": "в профиль нечего переносить",
        "target.shared": "общий",
        "target.machine": "для этой машины",
        "unit.bytes": "Б",
        # -- SUMMARY
        "summary.title": "СВОДКА",
        "summary.scope": (
            "пользовательских ключей dconf в области захвата: {user_keys} = {captured} в профиль + "
            "{skipped} пропущено + {unmapped} без панели + {at_default} равны значению по умолчанию "
            "(значения, равные умолчанию, в профиль не попадают)"
        ),
        "summary.destinations": "что идёт в профиль, по файлам назначения",
        "summary.panels": "по панелям настроек",
        "summary.classes": "что не попало в профиль, по классам",
        "summary.unmapped_row": "без панели",
        "summary.default_row": "равны умолчанию",
        "summary.overrides": (
            "переопределения keyfile: {overrides}; действующее значение этих ключей берётся из "
            "~/.config/glib-2.0/settings/keyfile (в профиль оно не записывается; из dconf при этом тоже снято "
            "ключей с примечанием `override`: {captured_too})"
        ),
        "summary.files": (
            "файлы: принять {todo}; разрешены, но не приняты {skipped}; кандидатов {candidates} "
            "(кандидаты не принимаются, пока вы не включите их явно)"
        ),
        "summary.packages": "пакеты: новых {new} ({apt} apt, {snap} snap, {flatpak} flatpak), уже в профиле {known}",
        "summary.system": "система: записать {count}{keys}",
        "summary.system_keys": " ({keys})",
        "summary.units": "юниты: новых к включению {count}",
        "summary.secrets": "секретных находок в принятых объектах: {count}",
        "summary.unmapped": "без панели: {count}{schemas}",
        "summary.unmapped_schemas": " ({schemas}; схемы, которых не касается ни одна панель)",
        # -- 1. Settings
        "settings.title": "1. Настройки",
        "settings.hidden_group": "{hidden} в {destination}: уже в профиле (строки «=» скрыты, покажет -v)",
        "settings.hidden": "{hidden} уже в профиле (строки «=» скрыты, покажет -v)",
        "settings.group": "{destination} ({target})",
        "settings.was": "было {value}",
        "settings.why": "почему: {reason}",
        "settings.stays": "остаётся в своём наборе",
        "flag.path": "абсолютный путь",
        "flag.override": "есть и переопределение в keyfile",
        "flag.other-machines": "не попадает в общий слой: его задаёт набор для других машин",
        "overrides.title": "переопределения keyfile (в профиль не попадают), по панелям",
        "overrides.intro": (
            "~/.config/glib-2.0/settings/keyfile задаёт для этих ключей значение, отличное от dconf, поэтому "
            "действует именно оно. В профиль такие значения не замораживаются: сам keyfile переносится как "
            "обычный файл."
        ),
        "overrides.active": "действует здесь",
        "overrides.inactive": "в этом процессе не действует",
        # -- 2. Files
        "files.title": "2. Файлы",
        "files.adopted": "принимаются (список разрешённых)",
        "files.none": "нет файлов из списка разрешённых, которые можно принять",
        "files.skipped": "в списке разрешённых, но не приняты",
        "files.candidates": "кандидаты (не принимаются; чтобы принять, добавьте в include_files раздела [capture] профиля)",
        "files.counts_symlinks": "; симлинков проигнорировано: {symlinks}",
        "files.cache_state": "cache-state ({count}; причины покажет -v): {names}",
        "files.linked": "уже подключён",
        "files.action": "бэкап + симлинк",
        "files.refuses": "--commit ОТКАЖЕТ: {kinds}",
        "files.status.new": "новый",
        "files.status.identical": "совпадает",
        "files.status.linked": "подключён",
        "files.status.differs": "отличается (+{added} -{removed} строк)",
        "files.entries": "{count}+ файлов",
        # -- 3. Packages and System
        "packages.title": "3. Пакеты и система",
        "packages.proposal": "предложение для packages.toml",
        "packages.line": "+ {manager} (новых {new}, уже в профиле {known}): {names}",
        "packages.known": "= {manager}: {names}",
        "system.proposal": "предложение для system.toml",
        "system.none": "системных настроек не найдено",
        # -- 3b. Units
        "units.title": "3b. Юниты",
        "units.proposal": "предложение для units.toml",
        "units.line": "+ enable (новых {new}, уже в профиле {known}): {names}",
        # -- 4. Skipped
        "skipped.title": "4. Пропущено",
        "skipped.classes": "классы: {counts}",
        "skipped.unmapped": (
            "без панели (значение задал пользователь, но его не ведёт ни одна панель; в профиль такие ключи "
            "не попадают): {count}"
        ),
        "skipped.default": "равны умолчанию (не перечислены): {count}",
        "skipped.unmapped_title": "без панели ({count})",
        "skipped.auto": (
            "ключи, которые система или приложение завели сами (идентификаторы, списки порядка, служебные "
            "данные), а не ваш выбор; чтобы вернуть любой из них в профиль, добавьте в profile.toml "
            '`[capture] include = ["<маска пути dconf>"]`'
        ),
        # -- 5. Totals
        "totals.title": "5. Итоги",
        "totals.line": "итого: {parts}",
        "totals.settings": (
            "настройки: ключей {keys}, наборов {bundles} (общих ключей {shared}, машинных {machine}; новых {new}, "
            "отличаются {differ}, совпадают {same}), без панели {unmapped}, пропущено {skipped}, "
            "переопределений keyfile {overrides}, по умолчанию {at_default}, ключей в области {user_keys}"
        ),
        "totals.files": "файлы: принять {todo}, не принято {skipped}, кандидатов {candidates}",
        "totals.packages": "пакеты: новых {new}",
        "totals.system": "система: записать {count}",
        "totals.secrets": "секретных находок в принятых объектах: {count}",
        "refused.head": "--commit будет отклонён (код 5): найден секрет",
        "refused.item": "  {where}: {kind} ({cls}), строка {line}",
        # -- lines the command prints around the document
        "report.written": "отчёт записан: {path}",
        "commit.nothing_committed": "в git ничего не закоммичено: проверьте `git diff` в {root}",
        "class_help.title": "Почему ключи не попали в профиль",
    },
}

_COLS: dict[str, dict[str, tuple[str, ...]]] = {
    "en": {
        "destinations": ("destination", "keys", "new", "differ", "same", "panels"),
        "panels": ("panel", "captured", "skipped", "keyfile overrides"),
        "classes": ("class", "keys"),
        "settings": ("", "dconf path", "key", "value", "panel", "note"),
        "overrides": ("panel", "key", "keyfile value", "dconf value or default", "state"),
        "files": ("file", "size", "destination", "action", "vs profile", "note"),
        "files_skipped": ("file", "reason"),
        "candidates": ("path", "size or files", "reason"),
        "system": ("", "key", "value", "goes to", "note"),
        "units": ("", "unit", "reason"),
        "skipped": ("key", "panel", "reason"),
        "unmapped": ("key", "schema"),
    },
    "ru": {
        "destinations": ("файл назначения", "ключей", "новых", "отличаются", "совпадают", "панели"),
        "panels": ("панель", "в профиль", "пропущено", "переопределения keyfile"),
        "classes": ("класс", "ключей"),
        "settings": ("", "путь dconf", "ключ", "значение", "панель", "примечание"),
        "overrides": ("панель", "ключ", "значение в keyfile", "значение в dconf или по умолчанию", "состояние"),
        "files": ("файл", "размер", "назначение", "действие", "относительно профиля", "примечание"),
        "files_skipped": ("файл", "причина"),
        "candidates": ("путь", "размер или файлов", "причина"),
        "system": ("", "ключ", "значение", "куда пишется", "примечание"),
        "units": ("", "юнит", "описание"),
        "skipped": ("ключ", "панель", "причина"),
        "unmapped": ("ключ", "схема"),
    },
}

# What each ``not captured`` class means: the colour says whether it ever leaves the machine (red: never) or can be
# promoted back with ``[capture] include`` (yellow); dim classes are bookkeeping. Names stay English in both languages
# because they are the identifiers the report and the rules use.
_CLASS_HELP: tuple[tuple[str, str], ...] = (
    ("secret", "red"),
    ("identity", "red"),
    ("hardware", "red"),
    ("state", "yellow"),
    ("auto", "yellow"),
    ("no-schema", "dim"),
    ("excluded-by-rule", "dim"),
)

_CLASS_TEXT: dict[str, dict[str, str]] = {
    "en": {
        "secret": "looks like a credential or token: never copied into the profile",
        "identity": "names, accounts and addresses of you or your network: kept out so the profile stays shareable",
        "hardware": "pairings and devices that only make sense on this machine",
        "state": "what apps rewrite by themselves (window sizes, recents, timestamps); lift with [capture] include",
        "auto": "keys the system or an app registered on its own (ids, ordering lists); lift with [capture] include",
        "no-schema": "set in dconf but no schema on this machine describes it",
        "excluded-by-rule": "excluded by a rule (the profile's [capture] exclude, or an extension handled by modules)",
    },
    "ru": {
        "secret": "похоже на учётные данные или токен: в профиль не копируется никогда",
        "identity": "ваши имена, учётные записи и адреса, а также данные вашей сети: не попадают в профиль, чтобы им можно было делиться",
        "hardware": "сопряжения и устройства, которые имеют смысл только на этой машине",
        "state": "то, что приложения переписывают сами (размеры окон, недавние файлы, метки времени); вернуть можно через [capture] include",
        "auto": "ключи, которые система или приложение завели сами (идентификаторы, списки порядка); вернуть можно через [capture] include",
        "no-schema": "задан в dconf, но ни одна схема на этой машине его не описывает",
        "excluded-by-rule": "исключён правилом ([capture] exclude профиля или расширение, которым занимаются модули)",
    },
}

# Reasons shown next to a skipped key, a candidate file or a not-adopted file. The key is the English text the rule
# table or the scanner produces; the Russian text replaces it only in the interactive output.
_REASONS_RU: dict[str, str] = {
    # capture/defaults.toml
    "KDE Connect pairing: certificates and device ids": "сопряжение KDE Connect: сертификаты и идентификаторы устройств",
    "key name says credential": "по имени ключа это учётные данные",
    "key name says personal identity": "по имени ключа это личные данные",
    "laptop versus desktop": "ноутбук или стационарный компьютер",
    "audio device choice": "выбор звукового устройства",
    "window geometry and UI position": "размер и положение окон, расположение элементов интерфейса",
    "derived from the machine's location and rewritten by the daemon: never captured, it would put a home position into the profile": (
        "вычисляется по местоположению машины и перезаписывается демоном: в профиль не попадает, "
        "иначе туда ушли бы координаты дома"
    ),
    "timestamps, counters and last-used bookkeeping": "метки времени, счётчики и отметки «последнее использование»",
    "recents, history and layouts the Shell regenerates": "недавнее, история и раскладки, которые Shell создаёт заново",
    "application bookkeeping, not preferences": "служебные данные приложения, а не настройки",
    "the Shell registers every app that ever sent a notification; the id is derived from the app": (
        "Shell регистрирует каждое приложение, которое когда-либо присылало уведомление; "
        "идентификатор выводится из приложения"
    ),
    "random uuids Ptyxis generates for its profiles": "случайные uuid, которые Ptyxis создаёт для своих профилей",
    "Clocks remembers its last page and window: UI state, not a preference": (
        "«Часы» помнят последнюю страницу и окно: состояние интерфейса, а не настройка"
    ),
    "mirror the Clocks app rewrites from /org/gnome/clocks/world-clocks": (
        "копия, которую приложение «Часы» перезаписывает из /org/gnome/clocks/world-clocks"
    ),
    "apps register their global shortcuts through the portal; ids and bindings are generated per app": (
        "приложения регистрируют глобальные сочетания клавиш через портал; "
        "идентификаторы и привязки создаются для каждого приложения отдельно"
    ),
    "most-recently-used order of input sources, rewritten on every layout switch": (
        "порядок источников ввода по недавности использования; перезаписывается при каждом переключении раскладки"
    ),
    "app grid folders the Shell seeds at first start; their contents follow the installed apps": (
        "папки сетки приложений, которые Shell создаёт при первом запуске; "
        "их содержимое зависит от установленных приложений"
    ),
    "the extension's own bookkeeping (version marker, backup of the settings it overrides)": (
        "служебные данные самого расширения (отметка версии, копия настроек, которые оно подменяет)"
    ),
    "the keyrings last selected in the Passwords and Keys list: UI selection": (
        "связки ключей, выбранные в списке «Пароли и ключи»: выбор в интерфейсе"
    ),
    # panels.toml
    "Bluetooth pairings are machine hardware": "сопряжения Bluetooth привязаны к оборудованию машины",
    "online accounts: tokens and identities": "сетевые учётные записи: токены и личные данные",
    "NetworkManager connection data": "данные подключений NetworkManager",
    "CUPS queues are machine and network specific": "очереди CUPS зависят от машины и сети",
    "ICC profiles are tied to the display": "ICC-профили привязаны к дисплею",
    "accounts": "учётные записи",
    "extension settings and enable lists belong to modules (modules/<name>), not to panel files": (
        "настройки расширений и списки включённых расширений ведут модули (modules/<name>), а не файлы панелей"
    ),
    "extension settings belong to modules (modules/<name>), not to panel files": (
        "настройки расширений ведут модули (modules/<name>), а не файлы панелей"
    ),
    # capture/settings_scan.py
    "no installed schema describes this key": "ни одна установленная схема не описывает этот ключ",
    "profile [capture] exclude": "исключено в [capture] exclude профиля",
    # capture/files_scan.py
    "name matches a credential pattern": "имя похоже на файл с учётными данными",
    "log, database, lock, history or backup by name": "по имени это лог, база данных, блокировка, история или резервная копия",
    "empty marker file": "пустой файл-маркер",
    "small text config, no credential pattern or key name": (
        "небольшой текстовый конфиг, без шаблонов учётных данных и подозрительных имён ключей"
    ),
    "small text file, no credential pattern or key name": (
        "небольшой текстовый файл, без шаблонов учётных данных и подозрительных имён ключей"
    ),
    "socket, pipe or device": "сокет, канал или устройство",
    "credential store or browser profile by name": "по имени это хранилище учётных данных или профиль браузера",
    "state and data of many apps, including credential stores (keyrings): not descended": (
        "состояние и данные многих приложений, в том числе хранилища учётных данных (связки ключей): внутрь не заходим"
    ),
    "cache, runtime or tool state by name": "по имени это кэш, рабочие файлы или состояние инструмента",
    "symlink into the profile, but the profile copy is gone": "симлинк в профиль, но копии в профиле уже нет",
    "profile copy larger than the scan limit: not adopted": "копия в профиле больше предела сканирования: не принята",
    "not a regular file": "не обычный файл",
    "not UTF-8 text": "не текст в кодировке UTF-8",
}

# Reasons that carry a value: (English pattern, Russian template over the pattern's named groups).
_REASON_PATTERNS_RU: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), template)
    for pattern, template in (
        (r"value matches: (?P<kinds>.+) \(masked\)", "значение похоже на: {kinds} (скрыто)"),
        (r"content matches: (?P<kinds>.+)", "содержимое похоже на: {kinds}"),
        (r"key names suggest credentials: (?P<listed>.+)", "имена ключей похожи на учётные данные: {listed}"),
        (
            r"application data directory \((?P<count>\d+)\+ files\): state, caches and config interleaved",
            "каталог данных приложения ({count}+ файлов): состояние, кэш и конфигурация вперемешку",
        ),
        (r"deeper than (?P<levels>\d+) levels", "уровень вложенности больше {levels}"),
        (r"profile copy unreadable: (?P<error>.+)", "копию в профиле не удалось прочитать: {error}"),
        (r"symlink to (?P<target>.+): not adopted", "симлинк на {target}: не принят"),
        (r"larger than (?P<size>\d+) KiB", "больше {size} КиБ"),
        (r"unreadable: (?P<error>.+)", "не удалось прочитать: {error}"),
        (
            r"secret finding \((?P<kinds>.+)\): not adopted; keep the secret in the keychain",
            "найден секрет ({kinds}): файл не принят; храните секрет в связке ключей",
        ),
    )
)

# The one-line note of the packages proposal (``scan_packages``) and the lines ``commit`` reports.
_NOTE_PATTERNS_RU: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), template)
    for pattern, template in (
        (
            r"apt baseline: dependencies of (?P<names>.+) \(no installer baseline file\)",
            "базовый набор apt: зависимости {names} (файла базового набора установщика нет)",
        ),
        (r"apt baseline: (?P<path>.+)", "базовый набор apt: {path}"),
    )
)
_COMMIT_PATTERNS_RU: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), template)
    for pattern, template in (
        (r"wrote (?P<path>.+)", "записан {path}"),
        (
            r"adopted (?P<source>.+) -> (?P<dest>.+) \(backup (?P<backup>.+)\)",
            "принят {source} -> {dest} (бэкап {backup})",
        ),
    )
)


def _translate(text: str, patterns: tuple[tuple[re.Pattern[str], str], ...]) -> str:
    for pattern, template in patterns:
        match = pattern.fullmatch(text)
        if match:
            return template.format(**match.groupdict())
    return text


class Wording:
    """The sentences of one language; an unknown language is English."""

    def __init__(self, lang: str = "en") -> None:
        self.lang = lang if lang in LANGS else "en"
        self._text = _TEXT[self.lang]
        self._cols = _COLS[self.lang]

    def __call__(self, key: str, **values: object) -> str:
        return self._text[key].format(**values)

    def cols(self, key: str) -> tuple[str, ...]:
        return self._cols[key]

    def reason(self, text: str) -> str:
        if self.lang == "en":
            return text
        return _REASONS_RU.get(text) or _translate(text, _REASON_PATTERNS_RU)

    def note(self, text: str) -> str:
        return text if self.lang == "en" else _translate(text, _NOTE_PATTERNS_RU)

    def commit_line(self, text: str) -> str:
        return text if self.lang == "en" else _translate(text, _COMMIT_PATTERNS_RU)

    def file_status(self, status: str, added: int = 0, removed: int = 0) -> str:
        return self(f"files.status.{status}", added=added, removed=removed)


def class_help(*, lang: str | None = None, stream: TextIO | None = None) -> list[str]:
    """What each ``not captured`` class means, in ``lang`` (default: the language of ``ui.lang()``)."""
    from ubuntu_tweaks import ui

    words = Wording(lang or ui.lang())
    texts = _CLASS_TEXT[words.lang]
    lines = [ui.heading(words("class_help.title"), stream=stream)]
    size = max(len(name) for name, _color in _CLASS_HELP)
    for name, color in _CLASS_HELP:
        lines.append(
            f"  {ui.style(name.ljust(size), color, 'bold', stream=stream)}  {ui.style(texts[name], 'dim', stream=stream)}"
        )
    return lines
