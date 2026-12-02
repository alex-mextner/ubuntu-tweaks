"""`capture` in Russian: the interactive report follows ``--lang ru``; piped text and the markdown file stay English."""

import re
import string
import tomllib
import unittest
import unittest.mock
from pathlib import Path

from tests.test_capture import CaptureRunner
from tests.util import write
from ubuntu_tweaks import ui
from ubuntu_tweaks.capture import wording
from ubuntu_tweaks.capture.rules import DEFAULTS_TOML, PANELS_TOML, SKIP_CLASSES

ANSI = re.compile(r"\x1b\[[0-9;]*m")

ENGLISH_MARKERS = (
    "SUMMARY",
    "1. Settings",
    "2. Files",
    "3. Packages and System",
    "4. Skipped",
    "5. Totals",
    "mode: preview",
    "totals:",
    "per destination bundle",
    "Why keys are not captured",
    "not captured, per class",
    "at schema default",
)


class RussianCaptureCase(CaptureRunner):
    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(ui.configure)  # back to the defaults the other tests expect
        write(self.tmp / "home/.config/mimeapps.list", "x\n")

    def run_with(self, *flags: str, color: str, lang: str) -> str:
        ui.configure(color=color, lang=lang)
        code, out = self.run_capture(*flags)
        self.assertEqual(code, 0)
        return ANSI.sub("", out)


class InteractiveRussianTests(RussianCaptureCase):
    def test_rich_ru_output_has_russian_headings_and_no_english_ones(self) -> None:
        out = self.run_with(color="always", lang="ru")
        for heading in (
            "= СВОДКА",
            "= 1. Настройки",
            "= 2. Файлы",
            "= 3. Пакеты и система",
            "= 4. Пропущено",
            "= 5. Итоги",
            "режим: просмотр (ничего не записывается; --commit запишет ровно это)",
            "итого: ",
            "Почему ключи не попали в профиль",
        ):
            self.assertIn(heading, out)
        for marker in ENGLISH_MARKERS:
            self.assertNotIn(marker, out)

    def test_identifiers_stay_untranslated(self) -> None:
        out = self.run_with(color="always", lang="ru")
        for name in (*SKIP_CLASSES, "mimeapps.list", "include_files", "--commit"):
            self.assertIn(name, out)

    def test_rule_reasons_are_translated_in_the_skipped_tables(self) -> None:
        out = self.run_with("-v", color="always", lang="ru")
        self.assertIn("ни одна установленная схема не описывает этот ключ", out)
        self.assertNotIn("no installed schema describes this key", out)

    def test_env_language_selects_russian_too(self) -> None:
        with unittest.mock.patch.dict("os.environ", {ui.LANG_ENV: "ru"}):
            ui.configure(color="always")
            _code, out = self.run_capture()
        self.assertIn("= СВОДКА", ANSI.sub("", out))

    def test_summary_only_has_no_class_help(self) -> None:
        out = self.run_with("--summary", color="always", lang="ru")
        self.assertIn("= СВОДКА", out)
        self.assertNotIn("Почему ключи не попали в профиль", out)

    def test_commit_lines_are_russian(self) -> None:
        out = self.run_with("--commit", color="always", lang="ru")
        self.assertIn("режим: ЗАПИСЬ В ПРОФИЛЬ (--commit)", out)
        self.assertIn("в git ничего не закоммичено", out)
        self.assertNotIn("nothing was committed", out)

    def test_report_written_line_is_russian_but_the_file_is_english(self) -> None:
        target = self.tmp / "out/ru.md"
        out = self.run_with("--report", str(target), color="always", lang="ru")
        self.assertIn(f"отчёт записан: {target}", out)
        markdown = target.read_text(encoding="utf-8")
        self.assertIn("## SUMMARY", markdown)
        self.assertNotIn("СВОДКА", markdown)


class EnglishStaysEnglishTests(RussianCaptureCase):
    def test_plain_output_ignores_the_language(self) -> None:
        english = self.run_with(color="never", lang="en")
        self.assertIn("mode: preview", english)
        self.assertEqual(self.run_with(color="never", lang="ru"), english)
        self.assertEqual(self.run_with(color="auto", lang="ru"), english)

    def test_plain_flag_keeps_english_under_always_color(self) -> None:
        english = self.run_with(color="never", lang="en")
        ui.configure(color="always", plain=True, lang="ru")
        _code, out = self.run_capture()
        self.assertEqual(ANSI.sub("", out), english)

    def test_markdown_report_is_the_same_for_every_language(self) -> None:
        reports = []
        for index, (color, lang) in enumerate((("never", "en"), ("always", "ru"), ("never", "ru"))):
            target = self.tmp / f"out/{index}.md"
            self.run_with("--report", str(target), color=color, lang=lang)
            reports.append(target.read_text(encoding="utf-8"))
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0], reports[2])

    def test_report_written_line_stays_english_in_plain_output(self) -> None:
        target = self.tmp / "out/en.md"
        out = self.run_with("--report", str(target), color="never", lang="ru")
        self.assertIn(f"report written to {target}", out)


class WordingTableTests(unittest.TestCase):
    @staticmethod
    def fields(text: str) -> set[str]:
        return {name for _literal, name, _spec, _conv in string.Formatter().parse(text) if name}

    def test_both_languages_have_the_same_ids(self) -> None:
        self.assertEqual(wording._TEXT["en"].keys(), wording._TEXT["ru"].keys())
        self.assertEqual(wording._COLS["en"].keys(), wording._COLS["ru"].keys())
        self.assertEqual(wording._CLASS_TEXT["en"].keys(), wording._CLASS_TEXT["ru"].keys())
        for key, columns in wording._COLS["en"].items():
            self.assertEqual(len(columns), len(wording._COLS["ru"][key]), key)

    def test_ru_text_uses_only_placeholders_its_caller_supplies(self) -> None:
        # The report passes the values the English template names, plus the plain counts that the English text
        # spells through its ``*_count`` plural helpers; any other Russian placeholder would raise KeyError.
        for key, english in wording._TEXT["en"].items():
            supplied = self.fields(english) | {"symlinks", "bundles"}
            self.assertLessEqual(self.fields(wording._TEXT["ru"][key]), supplied, key)

    def test_every_rule_table_reason_has_a_russian_text(self) -> None:
        def reasons(node: object) -> set[str]:
            if isinstance(node, dict):
                found = {v for k, v in node.items() if k == "reason" and isinstance(v, str)}
                return found.union(*(reasons(v) for v in node.values()))
            if isinstance(node, list):
                return set().union(*(reasons(v) for v in node))
            return set()

        for path in (DEFAULTS_TOML, PANELS_TOML):
            for reason in reasons(tomllib.loads(Path(path).read_text(encoding="utf-8"))):
                self.assertIn(reason, wording._REASONS_RU, f"{path.name}: {reason}")

    def test_value_carrying_reasons_and_notes_are_translated(self) -> None:
        ru = wording.Wording("ru")
        self.assertEqual(ru.reason("content matches: email"), "содержимое похоже на: email")
        self.assertEqual(ru.reason("deeper than 5 levels"), "уровень вложенности больше 5")
        self.assertEqual(ru.reason("a description nobody translated"), "a description nobody translated")
        self.assertEqual(ru.note("apt baseline: /var/log/installer/x"), "базовый набор apt: /var/log/installer/x")
        self.assertEqual(ru.commit_line("wrote /p/x.ini"), "записан /p/x.ini")

    def test_english_wording_is_the_identity(self) -> None:
        en = wording.Wording("en")
        self.assertEqual(en.reason("not a regular file"), "not a regular file")
        self.assertEqual(en.file_status("differs", 3, 1), "differs (+3 -1 lines)")
        self.assertEqual(en.file_status("new"), "new")

    def test_unknown_language_falls_back_to_english(self) -> None:
        self.assertEqual(wording.Wording("de")("summary.title"), "SUMMARY")

    def test_class_help_lists_every_class_in_both_languages(self) -> None:
        for lang, title in (("en", "Why keys are not captured"), ("ru", "Почему ключи не попали в профиль")):
            text = ANSI.sub("", "\n".join(wording.class_help(lang=lang)))
            self.assertIn(title, text)
            for name in SKIP_CLASSES:
                self.assertIn(name, text)

    def test_class_help_defaults_to_the_ui_language(self) -> None:
        self.addCleanup(ui.configure)
        ui.configure(lang="ru")
        self.assertIn("Почему ключи не попали в профиль", ANSI.sub("", "\n".join(wording.class_help())))


if __name__ == "__main__":
    unittest.main()
