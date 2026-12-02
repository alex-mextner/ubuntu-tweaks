"""apply / init / doctor / update ask for root once, up front, and only when they are going to use it."""

import argparse
import shlex
import contextlib
import io
from collections.abc import Callable
import types
import unittest
from pathlib import Path
from unittest import mock

from tests.util import RootStep, Said, host

try:
    from tests.test_apply_commands import MY_PLANNERS, CloneProfile, CommandScenario
    from ubuntu_tweaks import planners, reconcile, root_scan
    from ubuntu_tweaks.actions import Action
    from ubuntu_tweaks.adapters import etc
    from ubuntu_tweaks.adapters._system import System, use
    from ubuntu_tweaks.cli import build_parser
    from ubuntu_tweaks.commands import apply, doctor, init, update
    from ubuntu_tweaks.commands._support import rerun_command
    from ubuntu_tweaks.context import Context
    from ubuntu_tweaks.elevation import (
        SUDO_ASK,
        SUDO_CHECK,
        Host,
        RootSession,
        RootUnavailable,
    )
    from ubuntu_tweaks.identity import Location
    from ubuntu_tweaks.process import CommandResult, FakeProcess
    from ubuntu_tweaks.profile import Profile
except ImportError as error:  # pragma: no cover - PyGObject is a distro package
    raise unittest.SkipTest(f"PyGObject unavailable: {error}") from error

PASSWORD_NEEDED = CommandResult(1, "", "sudo: a password is required")


class RootUntilCloned(RootStep):
    """A root action the not-yet-cloned profile still plans and the cloned one switches off."""

    def __init__(self, events: list[str], profile: Path) -> None:
        super().__init__(events)
        self._profile = profile

    def check(self) -> bool:
        return self._profile.exists()


class CloneAndNote(CloneProfile):
    """What the dotfiles module does, noting in ``events`` when it ran."""

    def __init__(self, root: Path, events: list[str]) -> None:
        super().__init__(root)
        self._events = events

    def run(self) -> None:
        self._events.append("clone")
        super().run()


class WiringScenario(CommandScenario):
    def setUp(self) -> None:
        super().setUp()
        self.events: list[str] = []
        self.fake_process = FakeProcess({SUDO_CHECK: PASSWORD_NEEDED}, effects=self.on_execute)
        self.the_host = host(terminal=True)
        self.said = Said()
        self.wanted: list[Action] = []
        self.rootfs = self.tmp / "rootfs"  # the etc root scan reads this scratch machine, never the developer's /etc
        self.rootfs.mkdir()
        machine = use(System(FakeProcess(), self.home, self.rootfs))
        machine.__enter__()
        self.addCleanup(machine.__exit__, None, None, None)
        planner = types.SimpleNamespace(build=lambda ctx, backend: self.wanted)
        patcher = mock.patch.object(planners, "discover_planners", return_value=[*MY_PLANNERS, planner])
        patcher.start()
        self.addCleanup(patcher.stop)
        requirements = mock.patch.object(doctor, "requirements", return_value=[])  # no dpkg-query of the dev box
        requirements.start()
        self.addCleanup(requirements.stop)
        self.run_apply(commit=True, no_sudo=True)  # converge the scenario's own extension module first

    def on_execute(self, argv: tuple[str, ...], input_text: str | None) -> None:
        if argv == SUDO_ASK:
            self.events.append("sudo")

    def root(self) -> RootSession:
        session = RootSession(
            command="ubuntu-tweak apply --commit",
            skip="ubuntu-tweak apply --commit --no-sudo",
            process=self.fake_process,
            host=self.the_host,
            say=self.said,
        )
        self.addCleanup(session.close)  # a kept-alive ticket runs a thread
        return session

    def commit(self, *, no_sudo: bool = False) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reconcile.apply(
                self.context(), commit=True, no_sudo=no_sudo, backend_factory=self.factory, root=self.root()
            )
        return out.getvalue()


class ApplyRootTests(WiringScenario):
    def test_the_password_is_asked_before_the_first_root_action_and_once(self) -> None:
        self.wanted = [RootStep(self.events, "a"), RootStep(self.events, "b")]

        out = self.commit()

        self.assertEqual(self.events, ["sudo", "run:a", "run:b"])
        self.assertIn("2 changed", out)
        self.assertEqual(len(self.said.lines), 1)
        self.assertIn("2 root action(s)", self.said.lines[0])
        self.assertIn("system", self.said.lines[0])

    def test_a_preview_never_asks(self) -> None:
        self.wanted = [RootStep(self.events)]

        code, out = self.run_apply(commit=False)

        self.assertEqual(code, 0)
        self.assertIn("[sudo]", out)
        self.assertEqual((self.fake_process.queries, self.fake_process.executed, self.events), ([], [], []))

    def test_no_sudo_never_asks_and_never_runs_root_actions(self) -> None:
        self.wanted = [RootStep(self.events)]

        out = self.commit(no_sudo=True)

        self.assertEqual((self.fake_process.queries, self.fake_process.executed, self.events), ([], [], []))
        self.assertIn("Skipped 1 root action(s) because of --no-sudo", out)

    def test_a_plan_without_root_actions_never_asks_even_where_root_is_impossible(self) -> None:
        self.the_host = host(no_new_privs=True)

        out = self.commit()

        self.assertIn("0 changed", out)
        self.assertEqual((self.fake_process.queries, self.fake_process.executed), ([], []))

    def test_passwordless_sudo_runs_without_a_prompt(self) -> None:
        self.fake_process = FakeProcess({SUDO_CHECK: CommandResult(0)}, effects=self.on_execute)
        self.wanted = [RootStep(self.events)]

        self.commit()

        self.assertEqual(self.events, ["run:timezone"])
        self.assertEqual((self.fake_process.executed, self.said.lines), ([], []))

    def test_a_commit_that_holds_root_saves_the_etc_root_scan_and_replaces_the_old_one(self) -> None:
        self.wanted = [RootStep(self.events)]
        root_scan.save(root_scan.RootScan(root_scan.current_host(), 1.0, {}, {"/etc/old.conf": "changed"}), self.home)

        self.commit()

        fresh = root_scan.load(self.home)
        assert fresh is not None
        self.assertEqual((fresh.host, dict(fresh.dirs), dict(fresh.conffiles)), (root_scan.current_host(), {}, {}))
        self.assertGreater(fresh.taken, 1.0)

    def test_no_sudo_saves_no_scan_and_asks_nothing(self) -> None:
        self.wanted = [RootStep(self.events)]

        self.commit(no_sudo=True)

        self.assertFalse(root_scan.scan_path(self.home).exists())
        self.assertEqual((self.fake_process.queries, self.fake_process.executed), ([], []))

    def test_a_run_that_never_needed_root_leaves_the_previous_scan_alone(self) -> None:
        root_scan.save(root_scan.RootScan(root_scan.current_host(), root_scan.current_time(), {}, {}), self.home)
        before = root_scan.scan_path(self.home).read_bytes()

        self.commit()  # nothing to do as root: no password, no scan

        self.assertEqual(root_scan.scan_path(self.home).read_bytes(), before)
        self.assertEqual((self.fake_process.queries, self.fake_process.executed), ([], []))

    def test_root_that_could_not_be_had_leaves_the_previous_scan_alone(self) -> None:
        root_scan.save(root_scan.RootScan(root_scan.current_host(), root_scan.current_time(), {}, {}), self.home)
        before = root_scan.scan_path(self.home).read_bytes()
        self.the_host = host(no_new_privs=True)
        self.wanted = [RootStep(self.events)]

        self.commit()

        self.assertEqual(root_scan.scan_path(self.home).read_bytes(), before)

    def test_a_scan_that_cannot_be_read_is_one_line_and_never_fails_the_run(self) -> None:
        self.wanted = [RootStep(self.events)]
        err = io.StringIO()
        error = root_scan.RootScanError("cannot list /etc/polkit-1/rules.d as root: boom")

        with contextlib.redirect_stderr(err), mock.patch.object(etc, "take_root_scan", side_effect=error):
            out = self.commit()

        self.assertIn("1 changed", out)
        self.assertIn("etc root scan not saved (cannot list /etc/polkit-1/rules.d as root: boom)", err.getvalue())
        self.assertFalse(root_scan.scan_path(self.home).exists())

    def test_root_that_cannot_be_had_defers_the_root_actions_instead_of_stopping(self) -> None:
        self.the_host = host(no_new_privs=True)
        self.wanted = [RootStep(self.events)]

        out = self.commit()

        self.assertIn("root is not available", out)
        self.assertIn("Root remainder (1)", out)
        self.assertIn("ubuntu-tweak apply --commit", out)
        self.assertEqual(self.events, [])

    def commit_cloning_a_profile(self, late: Callable[[Path], Action] | None = None) -> str:
        profile = self.tmp / "later-profile"
        # by default a step that is only planned once the profile exists
        step = late(profile) if late else RootStep(self.events, ready=profile)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            reconcile.apply(
                Context(self.repo, Profile(profile, "home")),
                commit=True,
                no_sudo=False,
                backend_factory=self.factory,
                extra_actions=(CloneAndNote(profile, self.events), step),
                relocate=lambda: Location(profile),
                root=self.root(),
            )
        return out.getvalue()

    def test_a_rebuilt_plan_that_gains_root_actions_asks_then_not_at_the_start(self) -> None:
        self.commit_cloning_a_profile()

        self.assertEqual(self.events, ["clone", "sudo", "run:timezone"])

    def test_root_missing_after_earlier_steps_ran_still_finishes_the_rest(self) -> None:
        self.the_host = host(no_new_privs=True)

        out = self.commit_cloning_a_profile()

        self.assertEqual(self.events, ["clone"])
        self.assertIn("Root remainder", out)

    def test_a_root_action_the_cloned_profile_switches_off_never_asks(self) -> None:
        self.the_host = host(no_new_privs=True)  # asking would fail: it must not happen

        self.commit_cloning_a_profile(late=lambda profile: RootUntilCloned(self.events, profile))

        self.assertEqual((self.events, self.fake_process.queries, self.fake_process.executed), (["clone"], [], []))


class CommandRootTests(WiringScenario):
    """The commands build their own session: the command lines it names are the ones the user ran."""

    init_needed: list[doctor.Requirement]

    def setUp(self) -> None:
        super().setUp()
        self.init_needed = []

    @staticmethod
    def no_new_privs() -> contextlib.AbstractContextManager[object]:
        return mock.patch.object(Host, "detect", return_value=host(no_new_privs=True))

    def test_apply_names_apply_commit_keeps_the_flags_and_defers_the_root_actions(self) -> None:
        self.wanted = [RootStep(self.events, scope="eng")]
        args = argparse.Namespace(commit=True, no_sudo=False, only="eng")
        out = io.StringIO()
        with (
            self.no_new_privs(),
            mock.patch.object(reconcile, "open_backend", return_value=self.fake),
            contextlib.redirect_stdout(out),
        ):
            code = apply.run(self.context(frozenset({"eng"})), args)

        self.assertNotEqual(code, 0)
        self.assertIn("Root remainder (1)", out.getvalue())
        self.assertIn("ubuntu-tweak apply --commit --only eng", out.getvalue())
        self.assertIn(
            "Or skip the root actions (they are listed): ubuntu-tweak apply --commit --no-sudo --only eng",
            out.getvalue(),
        )
        self.assertEqual(self.events, [])

    def test_apply_preview_does_not_look_at_sudo(self) -> None:
        self.wanted = [RootStep(self.events)]
        with (
            mock.patch.object(Host, "detect", side_effect=AssertionError("a preview must not look at sudo")),
            mock.patch.object(reconcile, "open_backend", return_value=self.fake),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = apply.run(self.context(), argparse.Namespace(commit=False, no_sudo=False))

        self.assertEqual(code, 0)

    def test_doctor_yes_asks_for_root_before_the_install(self) -> None:
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: "install" in self.events)]
        with (
            mock.patch.object(doctor, "requirements", return_value=needed),
            mock.patch.object(doctor, "install", side_effect=lambda absent: self.events.append("install")),
            mock.patch.object(doctor, "root_session", return_value=self.root()),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = doctor.run(self.context(), argparse.Namespace(yes=True))

        self.assertEqual((code, self.events), (0, ["sudo", "install"]))
        self.assertIn("apt-get install tmux", self.said.lines[0])

    def test_doctor_without_yes_never_asks(self) -> None:
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: False)]
        with (
            mock.patch.object(doctor, "requirements", return_value=needed),
            mock.patch.object(doctor, "root_session", side_effect=AssertionError("no session without --yes")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = doctor.run(self.context(), argparse.Namespace(yes=False))

        self.assertEqual(code, 3)

    def test_doctor_yes_where_root_is_impossible_names_the_command_and_has_no_skip(self) -> None:
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: False)]
        with (
            self.no_new_privs(),
            mock.patch.object(doctor, "requirements", return_value=needed),
            mock.patch.object(doctor, "install", side_effect=AssertionError("must not install")),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(RootUnavailable) as caught,
        ):
            doctor.run(self.context(), argparse.Namespace(yes=True))

        self.assertEqual(caught.exception.fix, "ubuntu-tweak doctor --yes")
        self.assertNotIn("skip", str(caught.exception))  # skipping the root step of doctor means no install

    def run_init(self, **flags: bool) -> str:
        real_apply = reconcile.apply
        args = argparse.Namespace(**{"commit": True, "no_sudo": False, **flags})
        out = io.StringIO()
        with (
            mock.patch.object(doctor, "requirements", return_value=self.init_needed),
            mock.patch.object(doctor, "install", side_effect=lambda absent: self.events.append("install")),
            mock.patch.object(
                reconcile,
                "apply",
                side_effect=lambda ctx, **kw: real_apply(ctx, **{**kw, "backend_factory": self.factory}),
            ),
            contextlib.redirect_stdout(out),
        ):
            init.run(self.context(), args)
        return out.getvalue()

    def test_init_uses_one_session_for_the_apt_install_and_the_plan(self) -> None:
        self.init_needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: "install" in self.events)]
        self.wanted = [RootStep(self.events)]
        with mock.patch.object(init, "root_session", return_value=self.root()):
            self.run_init()

        self.assertEqual(self.events, ["sudo", "install", "run:timezone"])  # one prompt for both root steps
        self.assertEqual(self.fake_process.executed, [(SUDO_ASK, None)])

    def test_apply_commit_asks_once_then_installs_the_packages_then_runs_the_plan(self) -> None:
        present = {"tmux": False}
        needed = [doctor.Requirement("tmux", "tmux", "module x", lambda: present["tmux"])]
        self.wanted = [RootStep(self.events)]
        args = argparse.Namespace(commit=True, no_sudo=False)

        def run_apply() -> int:
            with (
                mock.patch.object(doctor, "requirements", return_value=needed),
                mock.patch.object(
                    doctor,
                    "install",
                    side_effect=lambda absent: (self.events.append("install"), present.update(tmux=True)),
                ),
                mock.patch.object(apply, "root_session", side_effect=lambda *a, **k: self.root()),
                mock.patch.dict(reconcile.apply.__kwdefaults__, {"backend_factory": self.factory}),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                return apply.run(self.context(), args)

        self.assertEqual(run_apply(), 0)
        self.assertEqual(self.events, ["sudo", "install", "run:timezone"])  # one prompt for both root steps
        self.assertEqual(self.fake_process.executed, [(SUDO_ASK, None)])

        self.assertEqual(run_apply(), 0)  # the second run changes nothing and asks nothing
        self.assertEqual(self.events, ["sudo", "install", "run:timezone"])
        self.assertEqual(self.fake_process.executed, [(SUDO_ASK, None)])

    def test_init_where_root_is_impossible_defers_root_and_names_init_commit(self) -> None:
        self.wanted = [RootStep(self.events)]
        with self.no_new_privs():
            out = self.run_init()

        self.assertIn("Root remainder (1)", out)
        self.assertIn("ubuntu-tweak init --commit", out)
        self.assertEqual(self.events, [])

    def test_init_no_sudo_and_preview_never_ask(self) -> None:
        self.wanted = [RootStep(self.events)]
        with mock.patch.object(Host, "detect", side_effect=AssertionError("must not look at sudo")):
            self.run_init(no_sudo=True)
            self.run_init(commit=False)

        self.assertEqual(self.events, [])


class UpdateRootTests(WiringScenario):
    def test_update_hands_the_commit_to_an_apply_child_which_asks_for_itself(self) -> None:
        (self.repo / ".git").mkdir(exist_ok=True)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            mock.patch.object(Host, "detect", side_effect=AssertionError("the parent must not look at sudo")),
            mock.patch.object(update, "run_command", return_value=""),
            mock.patch.object(update, "_code_state", return_value="same"),
            mock.patch.object(update, "run_streamed", return_value=6) as spawn,
        ):
            code = update.run(self.context(), argparse.Namespace(commit=True, no_sudo=False))

        (command,) = spawn.call_args.args
        self.assertEqual((command[2:4], "--no-sudo" in command), (["apply", "--commit"], False))
        self.assertEqual(code, 6)  # the child's exit 6 (root not obtainable) is update's own


class RerunCommandTests(unittest.TestCase):
    def test_the_command_is_the_subcommand_plus_the_global_flags_given(self) -> None:
        self.assertEqual(rerun_command(argparse.Namespace(), "apply --commit"), "ubuntu-tweak apply --commit")
        args = argparse.Namespace(profile="/my profile", machine=None, only="b,a", dotfiles_repo="me/.files")

        command = rerun_command(args, "apply --commit")

        self.assertEqual(
            command, "ubuntu-tweak apply --commit --profile '/my profile' --only b,a --dotfiles-repo me/.files"
        )
        parsed = build_parser().parse_args(shlex.split(command)[1:])  # what we print must be accepted
        self.assertEqual((parsed.profile, parsed.only, parsed.dotfiles_repo), ("/my profile", "b,a", "me/.files"))
        self.assertTrue(parsed.commit)


if __name__ == "__main__":
    unittest.main()
