"""apply / status / init / doctor / update on top of a fake backend and a throwaway HOME."""

import argparse
import contextlib
import dataclasses
import io
import os
import types
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from tests.util import host, write

try:
    from tests.actions_scenario import Scenario
    from ubuntu_tweaks import planners, reconcile
    from ubuntu_tweaks.actions import Action, Phase
    from ubuntu_tweaks.commands import _support, apply, doctor, init, status, update
    from ubuntu_tweaks.commands import coverage as coverage_command
    from ubuntu_tweaks import process
    from ubuntu_tweaks.actions import Permanent
    from ubuntu_tweaks.process import CommandError
    from ubuntu_tweaks.context import Context
    from ubuntu_tweaks.elevation import RootSession
    from ubuntu_tweaks.errors import ExitCode, UnknownModuleError
    from ubuntu_tweaks import hot_reload, journal
    from ubuntu_tweaks.hot_reload import LOGIN_HEADING
    from ubuntu_tweaks.planners import extension_links, schemas, submodule, toggle
    from ubuntu_tweaks.identity import Location, RepoRef, Source
    from ubuntu_tweaks.profile import Profile
    from ubuntu_tweaks.settings import FakeBackend
except ImportError as error:  # pragma: no cover - PyGObject is a distro package
    raise unittest.SkipTest(f"PyGObject unavailable: {error}") from error

EXTENSION_MODULE = '[extension]\nconflicts = ["dock@x"]\n'
MY_PLANNERS = [submodule, schemas, extension_links, toggle]


class RecordingAction(Action):
    """A settings-phase action that notes what the world looked like when it ran."""

    kind = "set-key"
    phase = Phase.SETTINGS_MODULE

    def __init__(self, observe: Callable[[], object], log: list[object]) -> None:
        self._observe = observe
        self._log = log
        self._done = False

    def describe(self) -> str:
        return "record"

    def check(self) -> bool:
        return self._done

    def run(self) -> None:
        self._log.append(self._observe())
        self._done = True


class RootAction(Action):
    kind = "system"
    phase = Phase.SYSTEM
    needs_root = True

    def describe(self) -> str:
        return "set timezone"

    def check(self) -> bool:
        return False

    def run(self) -> None:
        raise AssertionError("must not run without sudo")


class CloneProfile(Action):
    """What the dotfiles module does: a system module whose install makes the profile appear."""

    kind = "system-module"
    phase = Phase.SYSTEM
    scope = "dotfiles"

    def __init__(self, root: Path) -> None:
        self._root = root

    def describe(self) -> str:
        return "run dotfiles"

    def check(self) -> bool:
        return self._root.is_dir()

    def run(self) -> None:
        write(self._root / "profile.toml", "")


class CommandScenario(Scenario):
    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(planners, "discover_planners", return_value=MY_PLANNERS)
        patcher.start()
        self.addCleanup(patcher.stop)
        # status ends with the coverage summary: the scan reads the real machine, which these scenarios must not
        scan = mock.patch.object(coverage_command, "scan", return_value=[])
        scan.start()
        self.addCleanup(scan.stop)
        self.source = self.add_extension("gnome-extensions/eng@example", "eng@example")
        self.add_module("eng", path="gnome-extensions/eng@example", extension=EXTENSION_MODULE)
        self.link = self.extensions_dir / "eng@example"
        self.fake: FakeBackend = self.backend()
        self.factory_calls = 0

    def factory(self, ctx: Context) -> FakeBackend:
        self.factory_calls += 1
        return self.fake

    def run_apply(self, *, commit: bool, no_sudo: bool = False, extra: tuple[Action, ...] = ()) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = reconcile.apply(
                self.context(), commit=commit, no_sudo=no_sudo, extra_actions=extra, backend_factory=self.factory
            )
        return code, out.getvalue()

    def run_status(self, ctx: Context | None = None) -> tuple[int, str]:
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            mock.patch.object(reconcile, "open_backend", return_value=self.fake),
        ):
            code = status.run(ctx or self.context(), argparse.Namespace())
        return code, out.getvalue()


class ApplyTests(CommandScenario):
    def test_a_profile_cloned_by_this_run_is_applied_by_this_run(self) -> None:
        root = self.tmp / "later-profile"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = reconcile.apply(
                Context(self.repo, Profile(root, "home")),
                backend_factory=self.factory,
                commit=True,
                no_sudo=False,
                extra_actions=(CloneProfile(root),),
                relocate=lambda: Location(root),
            )
        self.assertEqual(code, 0)
        self.assertIn("no dotfiles repository", out.getvalue())  # the preview said what was missing
        self.assertIn(f"profile: {root} (cloned by this run)", out.getvalue())
        self.assertGreaterEqual(self.factory_calls, 2)  # the plan was built again with the profile in place

    def test_base_tool_installs_run_before_the_clone_so_git_and_gh_exist(self) -> None:
        root = self.tmp / "later-profile"
        order: list[str] = []

        class Tools(CloneProfile):
            kind = "package"
            phase = Phase.BASE
            scope = "base-tools"

            def check(self) -> bool:
                return bool(order)

            def run(self) -> None:
                order.append("tools")

        class Dotfiles(CloneProfile):
            def run(self) -> None:
                order.append("dotfiles")
                super().run()

        with contextlib.redirect_stdout(io.StringIO()):
            reconcile.apply(
                Context(self.repo, Profile(root, "home")),
                backend_factory=self.factory,
                commit=True,
                no_sudo=False,
                extra_actions=(Dotfiles(root), Tools(self.tmp / "t")),
                relocate=lambda: Location(root),
            )
        self.assertEqual(order[:2], ["tools", "dotfiles"])

    def test_the_profile_is_cloned_before_any_other_action_runs(self) -> None:
        root = self.tmp / "later-profile"
        order: list[str] = []

        class Other(CloneProfile):
            scope = "ssh-server"

            def run(self) -> None:
                order.append("other")
                super().run()

        class Dotfiles(CloneProfile):
            def run(self) -> None:
                order.append("dotfiles")
                super().run()

        with contextlib.redirect_stdout(io.StringIO()):
            reconcile.apply(
                Context(self.repo, Profile(root, "home")),
                backend_factory=self.factory,
                commit=True,
                no_sudo=False,
                extra_actions=(Other(self.tmp / "other"), Dotfiles(root)),
                relocate=lambda: Location(root),
            )
        self.assertEqual(order[0], "dotfiles")

    def test_another_system_module_never_triggers_a_profile_lookup(self) -> None:
        class Other(CloneProfile):
            scope = "ssh-server"

        def relocate() -> Location:
            raise AssertionError("only the dotfiles module may bring a profile")

        with contextlib.redirect_stdout(io.StringIO()):
            reconcile.apply(
                Context(self.repo, Profile(self.tmp / "none", "home")),
                backend_factory=self.factory,
                commit=True,
                no_sudo=False,
                extra_actions=(Other(self.tmp / "other"),),
                relocate=relocate,
            )

    def test_no_profile_pass_when_the_installer_did_not_produce_one(self) -> None:
        root = self.tmp / "never"
        with contextlib.redirect_stdout(io.StringIO()):
            reconcile.apply(
                Context(self.repo, Profile(root, "home")),
                backend_factory=self.factory,
                commit=True,
                no_sudo=False,
                extra_actions=(CloneProfile(self.tmp / "elsewhere"),),
                relocate=lambda: Location(root),
            )
        self.assertFalse(root.exists())

    def test_preview_prints_the_plan_and_changes_nothing(self) -> None:
        code, out = self.run_apply(commit=False)
        self.assertEqual(code, 0)
        self.assertIn("Plan: 3 action(s) to run", out)
        self.assertIn("[link]", out)
        self.assertIn("[enable] enable eng@example", out)
        self.assertIn("Preview only, nothing was changed", out)
        self.assertFalse(self.link.exists())
        self.assertEqual(self.fake.writes, [])

    def test_preview_header_names_machine_and_missing_profile(self) -> None:
        _, out = self.run_apply(commit=False)
        self.assertIn("machine: home (no overlay: shared profile only)", out)
        write(self.profile_root / "machines/home/machine.toml", "")
        _, out = self.run_apply(commit=False)
        self.assertIn("machine: home (overlay ", out)

    def test_commit_reports_changed_and_the_relogin_hint_and_converges(self) -> None:
        code, out = self.run_apply(commit=True)
        self.assertEqual(code, 0)
        self.assertIn("3 changed", out)
        self.assertIn(LOGIN_HEADING, out)
        self.assertTrue(self.link.is_symlink())
        code, out = self.run_apply(commit=True)
        self.assertIn("0 changed", out)
        self.assertNotIn(LOGIN_HEADING, out)
        self.assertIn("Nothing to do", out)

    def test_commit_without_code_changes_prints_no_relogin_hint(self) -> None:
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.source)
        _, out = self.run_apply(commit=True)
        self.assertIn("2 changed", out)
        self.assertNotIn(LOGIN_HEADING, out)

    def test_the_first_install_of_the_extension_asks_for_a_login_and_names_the_reason(self) -> None:
        _, out = self.run_apply(commit=True)
        flat = " ".join(out.split())
        self.assertIn(LOGIN_HEADING, flat)
        self.assertIn("the extension code this run installed", flat)
        self.assertIn("no session bus", flat)  # the tests have none: the exact reason is shown

    def test_commit_loads_what_changed_into_the_running_shell_and_asks_for_no_login(self) -> None:
        reloaded = hot_reload.SyncResult(
            (hot_reload.Outcome("eng@example", hot_reload.Status.RELOADED, "active, load 1"),)
        )
        with mock.patch.object(hot_reload, "sync", return_value=reloaded) as sync:
            code, out = self.run_apply(commit=True)
        self.assertEqual(code, 0)
        sync.assert_called_once_with(("eng@example",), code_changed=True, host_enabled=False)
        self.assertIn("no logout needed", out)
        self.assertIn("reloaded eng@example (active, load 1)", out)
        self.assertNotIn(LOGIN_HEADING, out)

    def test_a_second_apply_with_nothing_new_syncs_with_code_changed_false(self) -> None:
        self.run_apply(commit=True)
        with mock.patch.object(hot_reload, "sync", return_value=hot_reload.SyncResult()) as sync:
            _, out = self.run_apply(commit=True)
        sync.assert_called_once_with(("eng@example",), code_changed=False, host_enabled=False)
        self.assertNotIn(LOGIN_HEADING, out)

    def test_an_extension_the_shell_refuses_is_a_failure_of_the_run_in_the_failed_block_and_the_exit_code(self) -> None:
        broken = hot_reload.SyncResult((hot_reload.Outcome("eng@example", hot_reload.Status.FAILED, "SyntaxError: x"),))
        with mock.patch.object(hot_reload, "sync", return_value=broken):
            code, out = self.run_apply(commit=True)
        self.assertEqual(code, int(ExitCode.PARTIAL))
        self.assertIn("[shell-extension] load eng@example into the running Shell: SyntaxError: x", out)
        self.assertIn("next: ubuntu-tweak apply --commit", out)

    def test_a_failed_extension_is_recorded_as_failed_in_the_run_journal(self) -> None:
        broken = hot_reload.SyncResult((hot_reload.Outcome("eng@example", hot_reload.Status.FAILED, "SyntaxError: x"),))
        with mock.patch.object(hot_reload, "sync", return_value=broken):
            self.run_apply(commit=True)
        run = journal.previous(journal.journal_path())
        self.assertIsNotNone(run)
        assert run is not None
        shell = [entry for entry in run.entries if entry.kind == "shell-extension"]
        self.assertEqual([(entry.status, entry.detail) for entry in shell], [("failed", "SyntaxError: x")])
        self.assertEqual((run.finished, run.exit_code), (True, int(ExitCode.PARTIAL)))

    def test_a_link_that_failed_is_not_extension_code_this_run_installed(self) -> None:
        with (
            mock.patch.object(extension_links.ExtensionLink, "run", side_effect=Permanent("the link failed")),
            mock.patch.object(hot_reload, "sync", return_value=hot_reload.SyncResult()) as sync,
        ):
            self.run_apply(commit=True)
        sync.assert_called_once_with(("eng@example",), code_changed=False, host_enabled=False)

    def test_the_conflicting_extension_is_switched_off_in_the_run_that_loads_its_replacement(self) -> None:
        known: list[str] = []

        class FakeProcess:
            def query(self, argv, timeout=None):
                return types.SimpleNamespace(ok=True, stdout=" ".join(known))

        def load(uuids, **_kwargs):
            known.extend(uuids)  # the host Scan loaded it: the Shell now lists it
            return hot_reload.SyncResult((hot_reload.Outcome("eng@example", hot_reload.Status.LOADED, "active"),))

        with (
            mock.patch.dict(os.environ),
            mock.patch.object(toggle, "Process", FakeProcess),
            mock.patch.object(hot_reload, "sync", side_effect=load),
        ):
            os.environ.pop(toggle.ASSUME_LOADED_ENV, None)
            _, out = self.run_apply(commit=True)
        self.assertIn("dock@x", toggle.user_list(self.fake, toggle.DISABLED))
        self.assertNotIn("stays enabled until the running shell has loaded", out)  # no manual step is left over

    def test_the_conflicting_extension_stays_on_when_the_replacement_loaded_into_error(self) -> None:
        class FakeProcess:
            def query(self, argv, timeout=None):
                return types.SimpleNamespace(ok=True, stdout="")  # not known at plan time: the step waits

        broken = hot_reload.SyncResult((hot_reload.Outcome("eng@example", hot_reload.Status.FAILED, "SyntaxError: x"),))
        with (
            mock.patch.dict(os.environ),
            mock.patch.object(toggle, "Process", FakeProcess),
            mock.patch.object(hot_reload, "sync", return_value=broken),
        ):
            os.environ.pop(toggle.ASSUME_LOADED_ENV, None)
            self.run_apply(commit=True)
        self.assertNotIn("dock@x", toggle.user_list(self.fake, toggle.DISABLED))  # no dock must not be the result

    def test_the_conflicting_extension_stays_on_when_nothing_was_loaded(self) -> None:
        class FakeProcess:
            def query(self, argv, timeout=None):
                return types.SimpleNamespace(ok=True, stdout="")

        with (
            mock.patch.dict(os.environ),
            mock.patch.object(toggle, "Process", FakeProcess),
            mock.patch.object(hot_reload, "sync", return_value=hot_reload.SyncResult()),
        ):
            os.environ.pop(toggle.ASSUME_LOADED_ENV, None)
            _, out = self.run_apply(commit=True)
        self.assertNotIn("dock@x", toggle.user_list(self.fake, toggle.DISABLED))
        self.assertIn("stays enabled until the running shell has loaded", out)

    def test_a_broken_shell_check_does_not_skip_the_summary_and_the_journal(self) -> None:
        with mock.patch.object(hot_reload, "managed", side_effect=RuntimeError("boom")):
            code, out = self.run_apply(commit=True)
        self.assertEqual(code, int(ExitCode.PARTIAL))
        self.assertIn("the Shell extensions could not be checked: boom", out)
        self.assertIn("3 changed", out)

    def test_a_pending_shell_package_upgrade_is_reported_once(self) -> None:
        note = "A GNOME Shell / mutter package upgrade is installed but the running Shell (pid 1) still runs the old files."
        with (
            mock.patch.object(hot_reload, "pending_shell_restart", return_value=note) as pending,
            mock.patch.object(hot_reload, "sync", return_value=hot_reload.SyncResult()),
        ):
            _, out = self.run_apply(commit=True)
        pending.assert_called_once_with()
        self.assertEqual(out.count(note), 1)

    def test_preview_never_touches_the_shell(self) -> None:
        with mock.patch.object(hot_reload, "sync") as sync, mock.patch.object(hot_reload, "managed") as managed:
            self.run_apply(commit=False)
        sync.assert_not_called()
        managed.assert_not_called()

    def test_settings_phase_runs_after_a_fresh_backend_when_code_was_installed(self) -> None:
        log: list[object] = []
        recorder = RecordingAction(lambda: (self.link.is_symlink(), self.factory_calls), log)
        self.run_apply(commit=True, extra=(recorder,))
        self.assertEqual(log, [(True, 2)])  # the link existed and the backend had been re-opened

    def test_preview_notes_staged_settings(self) -> None:
        _, out = self.run_apply(commit=False)
        self.assertIn("planned after those actions ran", out)

    def test_no_sudo_skips_root_actions_and_says_so(self) -> None:
        code, out = self.run_apply(commit=True, no_sudo=True, extra=(RootAction(),))
        self.assertEqual(code, 0)
        self.assertIn("[sudo, skipped: --no-sudo]", out)
        self.assertIn("Skipped 1 root action(s) because of --no-sudo", out)

    def test_commands_that_need_pygobject_say_so_instead_of_a_traceback(self) -> None:
        with mock.patch.object(_support, "has_gi", return_value=False):
            for command in (apply, status, update):
                with self.subTest(command=command.__name__), self.assertRaisesRegex(CommandError, "doctor --yes"):
                    command.run(self.context(), argparse.Namespace(commit=False, no_sudo=False))

    def test_unknown_only_name_is_exit_4(self) -> None:
        ctx = self.context(frozenset({"nope"}))
        with self.assertRaises(UnknownModuleError):
            reconcile.build_plan(ctx, self.fake)

    def test_only_limits_the_plan_to_the_module(self) -> None:
        self.add_extension("gnome-extensions/other", "other@x")
        self.add_module("other", path="gnome-extensions/other")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reconcile.apply(
                self.context(frozenset({"other"})), commit=False, no_sudo=False, backend_factory=self.factory
            )
        self.assertIn("other@x", out.getvalue())
        self.assertNotIn("eng@example", out.getvalue())

    def test_a_plan_that_does_not_converge_ends_partial_not_in_a_traceback(self) -> None:
        class Stubborn(RecordingAction):
            def check(self) -> bool:
                return False

        code, out = self.run_apply(commit=True, extra=(Stubborn(lambda: None, []),))
        self.assertEqual(code, 7)
        self.assertIn("Failed (1)", out)

    def test_planner_warnings_are_printed_under_the_plan(self) -> None:
        warn = types.SimpleNamespace(
            build=lambda ctx, backend: [], warnings=lambda ctx, backend: ["skipped x: no schema"]
        )
        with mock.patch.object(planners, "discover_planners", return_value=[*MY_PLANNERS, warn]):
            _, out = self.run_apply(commit=False)
        self.assertIn("Warnings:\n  skipped x: no schema", out)


class StatusTests(CommandScenario):
    def test_missing_items_exit_3(self) -> None:
        code, out = self.run_status()
        self.assertEqual(code, ExitCode.DRIFT)
        self.assertIn("Missing (3):", out)
        self.assertIn("Modified (0):", out)

    def test_clean_system_exits_0_and_extras_alone_do_not_fail(self) -> None:
        self.run_apply(commit=True)
        self.fake.set_user("org.gnome.shell", None, "enabled-extensions", "['eng@example', 'gsconnect@x']")
        code, out = self.run_status()
        self.assertEqual(code, 0)
        self.assertIn("Missing (0):", out)
        self.assertIn("Extra (1):\n  extension gsconnect@x is enabled but no module declares it", out)

    def test_replaced_link_is_modified_not_missing(self) -> None:
        self.run_apply(commit=True)
        self.link.unlink()
        write(self.link / "metadata.json", "{}")
        code, out = self.run_status()
        self.assertEqual(code, ExitCode.DRIFT)
        self.assertIn("Modified (1):\n  [link-replace]", out)
        self.assertIn("Missing (0):", out)

    def test_status_ignores_a_disabled_local_module_with_missing_metadata(self) -> None:
        self.add_module("gone", path="gnome-extensions/gone", enabled=False)
        self.run_apply(commit=True)
        code, out = self.run_status()
        self.assertEqual(code, 0)
        self.assertIn("Missing (0):", out)

    def test_only_hides_extras(self) -> None:
        self.run_apply(commit=True)
        self.fake.set_user("org.gnome.shell", None, "enabled-extensions", "['eng@example', 'gsconnect@x']")
        _, out = self.run_status(self.context(frozenset({"eng"})))
        self.assertIn("Extra (0):", out)

    def test_classify_maps_set_key_and_link_replace_to_modified(self) -> None:
        plan = reconcile.build_plan(self.context(), self.fake, [RecordingAction(lambda: None, [])])
        missing, modified = status.classify(plan)
        self.assertEqual([a.kind for a in modified], ["set-key"])
        self.assertEqual(sorted(a.kind for a in missing), ["disable", "enable", "link"])


class InitCommandTests(CommandScenario):
    def setUp(self) -> None:
        super().setUp()
        self.real_apply = reconcile.apply
        for patcher in (
            mock.patch.object(doctor, "requirements", return_value=[]),
            mock.patch.object(init, "root_session", return_value=RootSession(command="x", host=host(euid=0))),
            mock.patch.object(
                reconcile,
                "apply",
                side_effect=lambda ctx, **kwargs: self.real_apply(ctx, backend_factory=self.factory, **kwargs),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_init(self, ctx: Context | None = None, **flags: bool) -> tuple[int, str]:
        args = argparse.Namespace(**{"commit": False, "no_sudo": False, **flags})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = init.run(ctx or self.context(), args)
        return code, out.getvalue()

    def test_preview_plans_the_cli_link_and_changes_nothing(self) -> None:
        code, out = self.run_init()
        self.assertEqual(code, 0)
        self.assertIn("[cli-link] link ~/.local/bin/ubuntu-tweak -> ", out)
        self.assertFalse((self.home / ".local/bin/ubuntu-tweak").exists())

    def test_commit_links_the_cli_and_is_rerunnable(self) -> None:
        code, out = self.run_init(commit=True)
        self.assertEqual(code, 0)
        self.assertEqual((self.home / ".local/bin/ubuntu-tweak").readlink(), self.repo / "bin/ubuntu-tweak")
        self.assertIn("4 changed", out)
        _, out = self.run_init(commit=True)
        self.assertIn("0 changed", out)

    def test_cli_link_targets_the_stable_checkout_not_the_running_worktree(self) -> None:
        ctx = dataclasses.replace(self.context(), running_root=self.tmp / "temporary-worktree")
        self.run_init(ctx, commit=True)
        self.assertEqual((self.home / ".local/bin/ubuntu-tweak").readlink(), self.repo / "bin/ubuntu-tweak")

    def test_missing_profile_says_what_was_looked_for_and_continues(self) -> None:
        ctx = Context(self.repo, Profile(self.home / ".files/ubuntu", "home"))
        code, out = self.run_init(ctx)
        self.assertEqual(code, 0)
        self.assertIn("no dotfiles repository", out)
        self.assertIn("--dotfiles-repo OWNER/NAME", out)
        self.assertIn("Plan: ", out)

    def test_a_discovered_but_not_yet_cloned_repository_is_named_with_the_command_that_clones_it(self) -> None:
        location = Location(
            self.home / ".files/ubuntu", self.home / ".files", RepoRef("alice/.files"), Source.GH, login="alice"
        )
        ctx = Context(self.repo, Profile(self.home / ".files/ubuntu", "home", location=location))
        code, out = self.run_init(ctx)
        self.assertEqual(code, 0)
        self.assertIn("found your dotfiles repository alice/.files", out)
        self.assertIn("ubuntu-tweak init --commit", out)

    def test_a_logged_out_gh_is_a_needs_manual_line_in_the_header(self) -> None:
        location = Location(self.home / ".files/ubuntu", manual="not logged in to GitHub: run `gh auth login`")
        ctx = Context(self.repo, Profile(self.home / ".files/ubuntu", "home", location=location))
        _, out = self.run_init(ctx)
        self.assertIn("needs manual: not logged in to GitHub: run `gh auth login`", out)

    def test_commit_installs_missing_packages_without_a_question(self) -> None:
        state = {"present": False}
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: state["present"])]

        def fake_install(absent: list[object]) -> None:
            state["present"] = True

        with (
            mock.patch.object(doctor, "requirements", return_value=needed),
            mock.patch.object(doctor, "install", side_effect=fake_install) as install,
            mock.patch("builtins.input", side_effect=AssertionError("--commit is the consent: nothing is asked")),
        ):
            code, _ = self.run_init(commit=True)
        self.assertEqual(code, 0)
        install.assert_called_once()

    def test_cli_link_alone_is_not_extension_code(self) -> None:
        self.run_init(commit=True)
        (self.home / ".local/bin/ubuntu-tweak").unlink()
        before = self.factory_calls
        code, out = self.run_init(commit=True)
        self.assertEqual(code, 0)
        self.assertIn("1 changed", out)
        self.assertNotIn(LOGIN_HEADING, out)
        self.assertNotIn("planned after those actions ran", out)
        self.assertEqual(self.factory_calls - before, 1)  # no staged second pass

    def test_commit_no_sudo_does_not_install_and_goes_on(self) -> None:
        absent = doctor.Requirement("tmux", "tmux", "module x", lambda: False)
        with (
            mock.patch.object(doctor, "requirements", return_value=[absent]),
            mock.patch.object(doctor, "install") as install,
        ):
            code, out = self.run_init(commit=True, no_sudo=True)
        self.assertEqual(code, 0)
        install.assert_not_called()
        self.assertIn("Not installing tmux (--no-sudo)", out)
        self.assertTrue((self.home / ".local/bin/ubuntu-tweak").is_symlink())

    def test_preview_with_missing_packages_does_not_install(self) -> None:
        absent = doctor.Requirement("tmux", "tmux", "module x", lambda: False)
        with (
            mock.patch.object(doctor, "requirements", return_value=[absent]),
            mock.patch.object(doctor, "install") as install,
        ):
            code, out = self.run_init()
        self.assertEqual(code, 0)
        install.assert_not_called()
        self.assertIn("init --commit would first install: sudo apt-get install -y tmux", out)

    def test_missing_gi_skips_the_apply_preview(self) -> None:
        gi = doctor.Requirement("python3-gi (PyGObject)", "python3-gi", "the CLI", lambda: False)
        with mock.patch.object(doctor, "requirements", return_value=[gi]):
            code, out = self.run_init()
        self.assertEqual(code, ExitCode.DRIFT)
        self.assertIn("apply preview skipped", out)


class ApplyRequirementsTests(CommandScenario):
    """``apply --commit`` is the repair: missing apt packages are installed in the same run, with no question."""

    def setUp(self) -> None:
        super().setUp()
        real_apply = reconcile.apply
        for patcher in (
            mock.patch.object(apply, "root_session", return_value=RootSession(command="x", host=host(euid=0))),
            mock.patch.object(
                reconcile,
                "apply",
                side_effect=lambda ctx, **kwargs: real_apply(ctx, backend_factory=self.factory, **kwargs),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_apply_command(self, needed: list[doctor.Requirement], **flags: bool) -> tuple[int, str]:
        args = argparse.Namespace(**{"commit": False, "no_sudo": False, **flags})
        out = io.StringIO()
        with mock.patch.object(doctor, "requirements", return_value=needed), contextlib.redirect_stdout(out):
            code = apply.run(self.context(), args)
        return code, out.getvalue()

    def test_commit_installs_the_missing_packages_then_applies_without_asking(self) -> None:
        state = {"present": False}
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: state["present"])]

        def fake_install(absent: list[object]) -> None:
            state["present"] = True

        with (
            mock.patch.object(doctor, "install", side_effect=fake_install) as install,
            mock.patch("builtins.input", side_effect=AssertionError("--commit is the consent: nothing is asked")),
        ):
            code, out = self.run_apply_command(needed, commit=True)
        self.assertEqual(code, 0)
        install.assert_called_once()
        self.assertIn("changed", out)

    def test_preview_names_the_packages_and_installs_nothing(self) -> None:
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: False)]
        with mock.patch.object(doctor, "install") as install:
            code, out = self.run_apply_command(needed)
        self.assertEqual(code, 0)
        install.assert_not_called()
        self.assertIn("apply --commit would first install: sudo apt-get install -y tmux", out)
        self.assertIn("Plan: ", out)

    def test_still_missing_after_the_install_ends_the_run_with_drift(self) -> None:
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: False)]
        with mock.patch.object(doctor, "install"):
            code, out = self.run_apply_command(needed, commit=True)
        self.assertEqual(code, ExitCode.DRIFT)
        self.assertIn("Still missing after install: tmux", out)

    def test_no_sudo_does_not_install_and_goes_on(self) -> None:
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: False)]
        with mock.patch.object(doctor, "install") as install:
            code, out = self.run_apply_command(needed, commit=True, no_sudo=True)
        self.assertEqual(code, 0)
        install.assert_not_called()
        self.assertIn("Not installing tmux (--no-sudo)", out)

    def test_missing_gi_ends_the_run_before_the_plan(self) -> None:
        gi = doctor.Requirement("python3-gi (PyGObject)", "python3-gi", "the CLI", lambda: False)
        with mock.patch.object(doctor, "install") as install:
            code, out = self.run_apply_command([gi], commit=True, no_sudo=True)
        self.assertEqual(code, ExitCode.DRIFT)
        install.assert_not_called()
        self.assertIn("apply skipped: python3-gi is missing", out)


class DoctorTests(CommandScenario):
    def run_doctor(self, needed: list[object], *, yes: bool = False) -> tuple[int, str]:
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            mock.patch.object(doctor, "requirements", return_value=needed),
            mock.patch.object(doctor, "root_session", return_value=RootSession(command="x", host=host(euid=0))),
        ):
            code = doctor.run(self.context(), argparse.Namespace(yes=yes))
        return code, out.getvalue()

    def test_everything_present_exits_0(self) -> None:
        code, out = self.run_doctor([doctor.Requirement("git", "git", "x", lambda: True)])
        self.assertEqual(code, 0)
        self.assertIn("ok      git", out)

    def test_missing_without_yes_exits_3_and_names_the_install_command(self) -> None:
        with mock.patch.object(doctor, "install") as install:
            code, out = self.run_doctor([doctor.Requirement("tmux", "tmux", "module x", lambda: False)])
        self.assertEqual(code, ExitCode.DRIFT)
        install.assert_not_called()
        self.assertIn("MISSING tmux", out)
        self.assertIn("sudo apt-get install -y tmux", out)

    def test_yes_installs_and_rechecks(self) -> None:
        state = {"present": False}
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: state["present"])]
        with mock.patch.object(doctor, "install", side_effect=lambda absent: state.update(present=True)) as install:
            code, _ = self.run_doctor(needed, yes=True)
        self.assertEqual(code, 0)
        install.assert_called_once()

    def test_requirements_cover_the_base_tools_and_enabled_module_deps(self) -> None:
        write(self.repo / "modules/eng/module.toml", self.module_with_deps(enabled=True))
        self.add_extension("gnome-extensions/off", "off@x")
        self.add_module("off", path="gnome-extensions/off", enabled=False)
        write(self.repo / "modules/off/module.toml", self.module_with_deps(enabled=False, apt="never-needed"))
        labels = {item.label for item in doctor.requirements(self.context())}
        self.assertTrue({"python3-gi (PyGObject)", "dconf", "git", "glib-compile-schemas", "tmux"} <= labels)
        self.assertNotIn("never-needed", labels)

    @staticmethod
    def module_with_deps(*, enabled: bool, apt: str = "tmux") -> str:
        return (
            f"enabled = {str(enabled).lower()}\n"
            '[source]\nkind = "local"\npath = "gnome-extensions/eng@example"\n'
            f'[deps]\napt = ["{apt}"]\n'
        )

    def test_install_runs_through_the_open_sessions_prefix(self) -> None:
        absent = [doctor.Requirement("tmux", "tmux", "x", lambda: False)]
        self.addCleanup(process.use_root_prefix, None)
        for prefix in (("pkexec",), ("sudo", "-A", "--")):
            process.use_root_prefix(prefix)
            with (
                mock.patch.object(doctor, "run_command") as run_command,
                mock.patch.object(process.os, "geteuid", return_value=1000),
            ):
                doctor.install(absent)
            run_command.assert_called_once_with([*prefix, "apt-get", "install", "-y", "tmux"])

    def test_install_uses_sudo_unless_root(self) -> None:
        absent = [
            doctor.Requirement("tmux", "tmux", "x", lambda: False),
            doctor.Requirement("git", "git", "x", lambda: False),
        ]
        with (
            mock.patch.object(doctor, "run_command") as run_command,
            mock.patch.object(process.os, "geteuid", return_value=1000),
            mock.patch.object(process.shutil, "which", return_value="/usr/bin/sudo"),
        ):
            doctor.install(absent)
        run_command.assert_called_once_with(["sudo", "--", "apt-get", "install", "-y", "git", "tmux"])
        with (
            mock.patch.object(doctor, "run_command") as run_command,
            mock.patch.object(process.os, "geteuid", return_value=0),
        ):
            doctor.install(absent)
        run_command.assert_called_once_with(["apt-get", "install", "-y", "git", "tmux"])


class UpdateTests(CommandScenario):
    def run_update(self, **flags: bool) -> tuple[int, str]:
        args = argparse.Namespace(**{"commit": False, "no_sudo": False, **flags})
        out = io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            mock.patch.object(
                reconcile,
                "apply",
                side_effect=lambda ctx, **kwargs: self.real_apply(ctx, backend_factory=self.factory, **kwargs),
            ),
        ):
            code = update.run(self.context(), args)
        return code, out.getvalue()

    def setUp(self) -> None:
        super().setUp()
        self.real_apply = reconcile.apply
        (Path(self.repo) / ".git").mkdir(exist_ok=True)

    def test_preview_prints_the_git_commands_and_the_current_plan(self) -> None:
        with mock.patch.object(update, "run_command") as run_command:
            code, out = self.run_update()
        self.assertEqual(code, 0)
        run_command.assert_not_called()
        self.assertIn("git pull --ff-only", out)
        self.assertIn("git submodule update --init --recursive", out)
        self.assertIn("Plan: ", out)

    def test_commit_pulls_updates_submodules_then_applies_in_a_fresh_interpreter(self) -> None:
        calls: list[object] = []

        def fake_run(argv: tuple[str, ...] | list[str], **kwargs: object) -> str:
            calls.append((list(argv), kwargs.get("cwd")))
            return ""

        with (
            mock.patch.object(update, "run_command", side_effect=fake_run),
            mock.patch.object(update, "run_streamed", return_value=0) as spawn,
        ):
            code, out = self.run_update(commit=True, no_sudo=True)
        self.assertEqual(code, 0)
        self.assertEqual(
            calls,
            [(["git", "pull", "--ff-only"], self.repo), (list(update.SUBMODULES), self.repo)],
        )
        (command,) = spawn.call_args.args
        self.assertEqual(command[1:3], [str(Path(self.repo) / "bin" / "ubuntu-tweak"), "apply"])
        self.assertIn("--commit", command)
        self.assertIn("--no-sudo", command)
        self.assertEqual(command[command.index("--machine") + 1], "home")
        self.assertEqual(command[command.index("--profile") + 1], str(self.profile_root))

    def test_commit_runs_git_even_when_this_interpreter_lacks_pygobject(self) -> None:
        # The child `apply` guards itself; the parent must not refuse (or pull) based on its own gi.
        with (
            mock.patch.object(_support, "has_gi", return_value=False),
            mock.patch.object(update, "run_command", return_value="") as run_command,
            mock.patch.object(update, "run_streamed", return_value=0) as spawn,
        ):
            code, _ = self.run_update(commit=True)
        self.assertEqual(code, 0)
        self.assertEqual(run_command.call_count, 2)
        spawn.assert_called_once()

    def test_commit_propagates_the_exit_code_of_the_child_apply(self) -> None:
        with (
            mock.patch.object(update, "run_command", return_value=""),
            mock.patch.object(update, "run_streamed", return_value=3),
        ):
            code, _ = self.run_update(commit=True)
        self.assertEqual(code, 3)

    def test_a_tree_without_dot_git_skips_the_git_steps_and_still_applies(self) -> None:
        (Path(self.repo) / ".git").rmdir()
        with (
            mock.patch.object(update, "run_command") as run_command,
            mock.patch.object(update, "run_streamed", return_value=0) as spawn,
        ):
            code, out = self.run_update(commit=True)
        self.assertEqual(code, 0)
        run_command.assert_not_called()
        spawn.assert_called_once()
        self.assertIn("is not a git checkout: skipping the pull and the submodule update", out)

    def test_the_preview_of_a_tree_without_dot_git_names_no_git_command(self) -> None:
        (Path(self.repo) / ".git").rmdir()
        code, out = self.run_update()
        self.assertEqual(code, 0)
        self.assertNotIn("git pull", out)
        self.assertIn("is not a git checkout", out)


if __name__ == "__main__":
    unittest.main()
