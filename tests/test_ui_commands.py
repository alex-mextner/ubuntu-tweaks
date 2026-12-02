"""The commands end to end on the scratch scenario: compact when piped, explained with ``--color always``.

A separate module from ``test_ui`` because the scenario needs PyGObject (``test_apply_commands`` skips itself
without it) while the helper tests of ``test_ui`` are stdlib only.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import json
import os
import subprocess
from collections.abc import Callable
from unittest import mock

from tests.test_apply_commands import CommandScenario, RootAction
from tests.test_ui import UiCase, strip
from tests.util import write
from ubuntu_tweaks import reconcile, ui
from ubuntu_tweaks.cli import build_parser, main
from ubuntu_tweaks.commands import bundles as bundles_command
from ubuntu_tweaks.commands import doctor
from ubuntu_tweaks.commands import list as list_command
from ubuntu_tweaks.commands import machine as machine_command
from ubuntu_tweaks.commands import status
from ubuntu_tweaks.commands._support import apply_command
from ubuntu_tweaks.identity import Location


class CommandOutputTests(UiCase, CommandScenario):
    """The real commands on the scratch scenario: plain when piped, explained with ``--color always``."""

    def test_status_piped_stays_in_the_compact_layout(self) -> None:
        ui.configure()
        code, out = self.run_status(self.context())
        self.assertEqual(code, 3)
        self.assertIn("Missing (3):", out)
        self.assertNotIn("\x1b[", out)

    def test_status_colored_is_the_explained_layout(self) -> None:
        ui.configure(color="always")
        code, out = self.run_status(self.context())
        self.assertEqual(code, 3)
        plain = strip(out)
        self.assertIn("Missing (3)", plain)
        self.assertIn("Declared by a module or your profile", plain)
        self.assertIn("\x1b[", out)

    def test_status_explain_prints_the_exit_codes_even_when_piped(self) -> None:
        ui.configure()
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            mock.patch.object(reconcile, "open_backend", return_value=self.fake),
        ):
            status.run(self.context(), argparse.Namespace(explain=True, json=False))
        self.assertIn("Exit codes", out.getvalue())
        self.assertNotIn("\x1b[", out.getvalue())

    def test_apply_preview_colored_ends_with_the_plain_nothing_changed_footer(self) -> None:
        ui.configure(color="always")
        code, out = self.run_apply(commit=False)
        self.assertEqual(code, 0)
        self.assertIn("What will change", strip(out))
        footer = "Nothing changed. This was a preview; run `ubuntu-tweak apply --commit` to apply it."
        self.assertIn(footer, " ".join(strip(out).split()))

    def test_apply_commit_colored_shows_numbered_progress_and_a_summary(self) -> None:
        ui.configure(color="always")
        code, out = self.run_apply(commit=True)
        self.assertEqual(code, 0)
        plain = strip(out)
        self.assertRegex(plain, r"\[1/3\] → ")
        self.assertRegex(plain, r"\[3/3\] ✓ done")
        self.assertIn("Summary\n  ✓ 3 changed", plain)

    def test_clicolor_force_colors_but_keeps_the_compact_layout_on_a_pipe(self) -> None:
        ui.configure()
        with mock.patch.dict(os.environ, {"CLICOLOR_FORCE": "1"}):
            code, out = self.run_apply(commit=False)
        self.assertEqual(code, 0)
        self.assertIn("Plan: 3 action(s) to run", out)
        self.assertNotIn("What will change", out)

    def test_status_json_wins_over_explain_and_keeps_the_exit_code(self) -> None:
        ui.configure(color="always")
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            mock.patch.object(reconcile, "open_backend", return_value=self.fake),
        ):
            code = status.run(self.context(), argparse.Namespace(explain=True, json=True))
        document = json.loads(out.getvalue())
        self.assertEqual((code, document["exit_code"], document["in_sync"]), (3, 3, False))
        self.assertEqual(len(document["missing"]), 3)

    def test_the_update_child_process_gets_the_output_flags(self) -> None:
        ui.configure(color="always", plain=False, lang="ru")
        command = apply_command(self.context(), no_sudo=True)
        self.assertEqual(command[-5:], ["--no-sudo", "--color", "always", "--lang", "ru"])
        args = build_parser().parse_args(command[2:])
        self.assertEqual((args.color, args.lang, args.commit), ("always", "ru", True))

    def test_a_commit_that_left_manual_or_skipped_items_does_not_promise_a_clean_status(self) -> None:
        ui.configure(color="always")
        _, out = self.run_apply(commit=True, no_sudo=True, extra=(RootAction(),))
        text = " ".join(strip(out).split())
        self.assertIn("will still list the skipped and manual items", text)
        self.assertNotIn("it should exit 0", text)
        _, out = self.run_apply(commit=True)
        self.assertIn("it should exit 0", " ".join(strip(out).split()))

    def test_the_commit_hint_asks_for_the_status_of_the_same_modules_the_run_covered(self) -> None:
        ui.configure(color="always")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reconcile.apply(self.context(frozenset({"eng"})), commit=True, no_sudo=False, backend_factory=self.factory)
        self.assertIn("`ubuntu-tweak status --only eng`", " ".join(strip(out.getvalue()).split()))

    def test_status_under_only_says_extras_were_not_looked_for_instead_of_zero(self) -> None:
        ui.configure(color="always")
        code, out = self.run_status(self.context(frozenset({"eng"})))
        text = " ".join(strip(out).split())
        self.assertEqual(code, 3)
        self.assertIn("Extra not checked: with --only status looks at the named modules only", text)
        self.assertNotIn("Extra (0)", text)

    def test_plain_status_under_only_does_not_claim_zero_extras(self) -> None:
        ui.configure(color="never")
        code, out = self.run_status(self.context(frozenset({"eng"})))
        self.assertEqual(code, 3)
        self.assertNotIn("Extra (0)", out)
        self.assertIn("Extra: not checked", out)

    def test_errors_go_through_the_red_formatter_on_stderr(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(["--color", "always", "--only", "nosuchmodule", "list"])
        self.assertEqual(code, 4)
        self.assertIn("`ubuntu-tweak list` shows the module names", strip(err.getvalue()))
        self.assertIn("\x1b[31m", err.getvalue())

    def test_plain_beats_explain(self) -> None:
        ui.configure(plain=True)
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            mock.patch.object(reconcile, "open_backend", return_value=self.fake),
        ):
            code = status.run(self.context(), argparse.Namespace(explain=True, json=False))
        self.assertEqual(code, 3)
        self.assertIn("Missing (3):", out.getvalue())
        self.assertNotIn("Exit codes", out.getvalue())

    def test_the_header_has_machine_profile_and_engine_rows(self) -> None:
        ui.configure(color="always")
        header = [strip(line) for line in reconcile.header_lines(self.context(), "status")]
        self.assertEqual(header[0], "ubuntu-tweak status")
        self.assertRegex(header[1], r"^  machine  \S+ \(")
        self.assertRegex(header[2], r"^  profile  ")
        self.assertRegex(header[3], r"^  engine   ubuntu-tweaks \S+$")

    def test_the_header_does_not_repeat_the_checkout_warning_that_cli_prints_on_stderr(self) -> None:
        ui.configure(color="always")
        away = dataclasses.replace(self.context(), running_root=self.tmp / "temporary-worktree")
        header = "\n".join(strip(line) for line in reconcile.header_lines(away, "status"))
        self.assertNotIn("running from", header)

    def test_the_header_of_a_missing_profile_says_what_discovery_did(self) -> None:
        ui.configure(color="always")
        context = self.context()
        gone = context.profile.root / "not-there"
        lost = dataclasses.replace(context.profile, root=gone, location=Location(gone, manual="gh auth login"))
        text = "\n".join(
            strip(line) for line in reconcile.header_lines(dataclasses.replace(context, profile=lost), "status")
        )
        self.assertIn("not found: module defaults only", text)
        self.assertIn("needs manual: gh auth login", text)

    def test_engine_version_of_a_tree_that_is_not_a_checkout_is_unknown(self) -> None:
        self.assertEqual(reconcile.engine_version(self.context()), "unknown")

    def test_engine_version_never_asks_git_to_scan_the_worktree(self) -> None:
        """``--dirty`` makes git scan every file of the worktree: a cost each interactive command would pay."""
        done = subprocess.CompletedProcess([], 0, stdout="v1.2.3-4-gabc\n", stderr="")
        with mock.patch.object(reconcile.subprocess, "run", return_value=done) as run:
            self.assertEqual(reconcile.engine_version(self.context()), "v1.2.3-4-gabc")
        (argv,), _ = run.call_args
        self.assertEqual(argv[-3:], ["describe", "--tags", "--always"])
        self.assertNotIn("--dirty", argv)
        self.assertEqual(run.call_count, 1)


class LanguageTests(UiCase, CommandScenario):
    """``--lang ru`` reaches the interactive layout of every command; piped text stays English whatever the language."""

    def rendered(self, render: Callable[[], str], *, color: str, lang: str) -> str:
        ui.configure(color=color, lang=lang)
        return strip(render())

    def test_list_follows_the_language_when_interactive_and_stays_english_when_piped(self) -> None:
        def render() -> str:
            return list_command.render(self.context())

        russian = self.rendered(render, color="always", lang="ru")
        self.assertIn("МОДУЛЬ", russian)
        self.assertIn("включено: 1, выключено: 0", russian)
        self.assertNotIn("MODULE", russian)
        self.assertIn("MODULE  KIND   ENABLED  SOURCE", self.rendered(render, color="never", lang="ru"))
        self.assertIn("MODULE", self.rendered(render, color="always", lang="en"))

    def test_machine_names_its_sections_in_the_language_and_never_shows_option_values_interactively(self) -> None:
        write(
            self.profile_root / "machines/home/machine.toml",
            "[modules.eng]\nenabled = true\nnote = '" + "x" * 500 + "'\naccount = 'owner@example.org'\n",
        )

        def render() -> str:
            return machine_command.render(self.context())

        russian = self.rendered(render, color="always", lang="ru")
        for title in ("Модули", "Наборы настроек", "Файлы-ссылки", "Списки профиля"):
            self.assertIn(title, russian)
        self.assertNotIn("xxxxx", russian)
        self.assertNotIn("owner@example.org", russian)
        self.assertIn("note (", russian)  # the option is listed by name and layer
        self.assertIn("Linked files", self.rendered(render, color="always", lang="en"))
        piped = self.rendered(render, color="never", lang="ru")
        self.assertIn("modules:", piped)
        self.assertIn("x" * 500, piped)

    def test_bundles_say_that_there_are_none_in_the_language(self) -> None:
        def render() -> str:
            return bundles_command.render_list(self.context())[0]

        self.assertIn("(наборов нет)", self.rendered(render, color="always", lang="ru"))
        self.assertIn("(none)", self.rendered(render, color="never", lang="ru"))

    def test_doctor_translates_its_table_its_reasons_and_its_verdict(self) -> None:
        needed = [
            doctor.Requirement("git", "git", "submodules, update", lambda: True, needed_by_key="doctor.by.git"),
            doctor.Requirement(
                "tmux", "tmux", "module ctmux", lambda: False, needed_by_key="doctor.by.module", module="ctmux"
            ),
        ]
        out = io.StringIO()
        ui.configure(color="always", lang="ru")
        with contextlib.redirect_stdout(out), mock.patch.object(doctor, "requirements", return_value=needed):
            code = doctor.run(self.context(), argparse.Namespace(yes=False))
        text = strip(out.getvalue())
        self.assertEqual(code, 3)
        for wanted in ("ИНСТРУМЕНТ", "подмодули и update", "модуль ctmux", "пакет apt tmux", "Не хватает: 1."):
            self.assertIn(wanted, text)
        self.assertNotIn("WHY IT IS NEEDED", text)

    def test_every_doctor_requirement_carries_a_wording_key_that_translates(self) -> None:
        ui.configure(color="always", lang="ru")
        needed = doctor.requirements(self.context())
        self.assertTrue(needed)
        for item in needed:
            with self.subTest(item=item.label):
                self.assertIsNotNone(item.needed_by_key)
                self.assertNotEqual(doctor._needed_by(item), item.needed_by)

    def test_an_error_hint_and_the_badge_words_follow_the_language(self) -> None:
        ui.configure(color="always", lang="ru")
        self.assertIn("исправление:", strip(ui.format_error("bad", 4)))
        self.assertIn("ошибка", strip(ui.badge("error")))
        ui.configure(color="never", lang="ru")
        self.assertEqual(ui.format_error("bad", 4), "ubuntu-tweak: bad")
