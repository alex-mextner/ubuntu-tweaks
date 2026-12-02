"""The ``user-timer`` step behind the opt-in ``autoheal`` module: user units, never root."""

import unittest
from collections.abc import Sequence
from pathlib import Path

from tests.util import TempDirCase
from ubuntu_tweaks.errors import ConfigError
from ubuntu_tweaks.manifest import load_manifest
from ubuntu_tweaks.process import CommandResult, FakeProcess
from ubuntu_tweaks.profile import Config
from ubuntu_tweaks.steps import StepEnv, UserTimerAction, get_step

REPO = Path(__file__).resolve().parent.parent


class Systemd(FakeProcess):
    """``systemctl --user`` double.

    ``enable`` makes ``is-enabled`` answer ``enabled``; ``start`` and ``restart`` make ``is-active`` answer ``active``.
    """

    def __init__(self) -> None:
        super().__init__()
        self.enabled: set[str] = set()
        self.active: set[str] = set()

    def query(self, argv: Sequence[str], **kwargs: object) -> CommandResult:  # type: ignore[override]
        self.queries.append(tuple(argv))
        if tuple(argv[:3]) == ("systemctl", "--user", "is-enabled"):
            return CommandResult(0, "enabled\n", "") if argv[3] in self.enabled else CommandResult(1, "disabled\n", "")
        if tuple(argv[:3]) == ("systemctl", "--user", "is-active"):
            return CommandResult(0, "active\n", "") if argv[3] in self.active else CommandResult(3, "inactive\n", "")
        return CommandResult(127, "", "")

    def execute(self, argv: Sequence[str], **kwargs: object) -> None:  # type: ignore[override]
        self.executed.append((tuple(argv), None))
        if tuple(argv[:3]) == ("systemctl", "--user", "enable"):
            self.enabled.update(argv[3:])
        if tuple(argv[:3]) in (("systemctl", "--user", "start"), ("systemctl", "--user", "restart")):
            self.active.update(argv[3:])


class UserTimerTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.process = Systemd()
        self.env = StepEnv(Config(), self.process, root=self.tmp, home=self.tmp / "home")

    def action(self) -> UserTimerAction:
        (action,) = get_step("user-timer")(
            self.env, "autoheal", {"command": "%h/.local/bin/ubuntu-tweak apply --commit --no-sudo"}
        )
        assert isinstance(action, UserTimerAction)
        return action

    def test_run_writes_both_units_enables_them_and_converges(self) -> None:
        action = self.action()
        self.assertFalse(action.check())
        action.run()
        self.assertTrue(action.check())
        units = self.tmp / "home/.config/systemd/user"
        self.assertIn(
            "ExecStart=%h/.local/bin/ubuntu-tweak apply --commit --no-sudo", (units / "autoheal.service").read_text()
        )
        self.assertIn("OnCalendar=daily", (units / "autoheal.timer").read_text())
        self.assertIn(
            (("systemctl", "--user", "enable", "autoheal.service", "autoheal.timer"), None), self.process.executed
        )

    def test_the_timer_is_restarted_but_the_service_is_not_started(self) -> None:
        action = self.action()
        action.run()
        argvs = [call[0] for call in self.process.executed]
        # starting the service would run `apply --commit` inside the apply that is installing it
        self.assertIn(("systemctl", "--user", "restart", "autoheal.timer"), argvs)
        self.assertNotIn(("systemctl", "--user", "start", "autoheal.service"), argvs)
        self.assertNotIn(("systemctl", "--user", "restart", "autoheal.service"), argvs)

    def test_a_timer_that_is_enabled_but_not_running_is_drift_and_run_starts_it(self) -> None:
        action = self.action()
        action.run()
        self.process.active.clear()  # enabled at boot, never started in this session
        self.assertFalse(action.check())
        self.process.executed.clear()
        action.run()
        self.assertIn((("systemctl", "--user", "restart", "autoheal.timer"), None), self.process.executed)
        self.assertTrue(action.check())

    def test_a_changed_unit_file_is_drift(self) -> None:
        action = self.action()
        action.run()
        (self.tmp / "home/.config/systemd/user/autoheal.timer").write_text("[Timer]\nOnCalendar=weekly\n")
        self.assertFalse(action.check())

    def test_it_never_asks_for_root(self) -> None:
        action = self.action()
        action.run()
        self.assertFalse(action.needs_root)
        self.assertFalse(any(call[0][0] == "sudo" for call in self.process.executed))

    def test_a_bad_unit_name_is_refused(self) -> None:
        with self.assertRaisesRegex(ConfigError, "name"):
            get_step("user-timer")(self.env, "autoheal", {"name": "../x", "command": "true"})


class AutohealModuleTests(unittest.TestCase):
    def test_the_module_is_off_by_default_and_user_level(self) -> None:
        manifest = load_manifest(REPO / "modules/autoheal")
        self.assertFalse(manifest.enabled)
        self.assertEqual([step.name for step in manifest.steps], ["user-timer"])
        self.assertIn("--no-sudo", str(manifest.steps[0].args["command"]))


class UserTimerHardeningTests(TempDirCase):
    def test_a_newline_in_the_command_cannot_inject_unit_directives(self) -> None:
        env = StepEnv(Config(), Systemd(), root=self.tmp, home=self.tmp / "home")
        with self.assertRaisesRegex(ConfigError, "control characters"):
            get_step("user-timer")(env, "autoheal", {"command": "true\nExecStart=/bin/evil"})
        with self.assertRaisesRegex(ConfigError, "control characters"):
            get_step("user-timer")(env, "autoheal", {"command": "true", "calendar": "daily\n[Service]"})
        with self.assertRaisesRegex(ConfigError, "control characters"):
            get_step("user-timer")(env, "autoheal", {"command": "true", "precheck": "true\nExecStart=/bin/evil"})


class UserTimerEnvironmentTests(TempDirCase):
    """Ticket #203: a polluted systemd user manager environment must not reach the unit."""

    def service(self, **args: str) -> str:
        env = StepEnv(Config(), Systemd(), root=self.tmp, home=self.tmp / "home")
        (action,) = get_step("user-timer")(env, "autoheal", {"command": "%h/.local/bin/ubuntu-tweak apply", **args})
        assert isinstance(action, UserTimerAction)
        action.run()
        return (self.tmp / "home/.config/systemd/user/autoheal.service").read_text(encoding="utf-8")

    def test_the_service_sets_home_and_xdg_from_systemd_specifiers_before_it_starts(self) -> None:
        text = self.service()
        for line in (
            "Environment=HOME=%h",
            "Environment=XDG_RUNTIME_DIR=%t",
            "Environment=XDG_CONFIG_HOME=%h/.config",
            "Environment=XDG_DATA_HOME=%h/.local/share",
            "Environment=XDG_CACHE_HOME=%h/.cache",
            "Environment=XDG_STATE_HOME=%h/.local/state",
            "Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=%t/bus",
        ):
            self.assertIn(line + "\n", text)
            self.assertLess(text.index(line), text.index("ExecStart="))

    def test_the_service_marks_itself_unattended_and_unsets_what_could_redirect_dconf_or_backups(self) -> None:
        text = self.service()
        self.assertIn("Environment=UBUNTU_TWEAK_UNATTENDED=1\n", text)
        (unset,) = [line for line in text.splitlines() if line.startswith("UnsetEnvironment=")]
        self.assertEqual(
            set(unset.removeprefix("UnsetEnvironment=").split()),
            {
                "DCONF_PROFILE",
                "DCONF_USER_CONFIG_DIR",
                "GSETTINGS_BACKEND",
                "UBUNTU_TWEAK_ALLOW_FOREIGN_ENV",
                "UBUNTU_TWEAK_KEY_BACKUP_DIR",
                "UBUNTU_TWEAK_LOG_DIR",
                "UBUNTU_TWEAK_SESSION_LOG",
                "UBUNTU_TWEAK_SHELL_LOADED",
            },
        )  # exactly these: an unset wins over a set in systemd, so no pinned variable may ever be listed

    def test_the_precheck_runs_before_the_command_and_the_timer_stays_persistent(self) -> None:
        env = StepEnv(Config(), Systemd(), root=self.tmp, home=self.tmp / "home")
        (action,) = get_step("user-timer")(
            env,
            "autoheal",
            {"command": "%h/.local/bin/ubuntu-tweak apply", "precheck": "%h/.local/bin/ubuntu-tweak env-check"},
        )
        assert isinstance(action, UserTimerAction)
        action.run()
        units = self.tmp / "home/.config/systemd/user"
        service = (units / "autoheal.service").read_text(encoding="utf-8")
        self.assertLess(service.index("ExecStartPre=%h/.local/bin/ubuntu-tweak env-check"), service.index("ExecStart="))
        self.assertIn("Persistent=true\n", (units / "autoheal.timer").read_text(encoding="utf-8"))

    def test_no_precheck_means_no_pre_command(self) -> None:
        self.assertNotIn("ExecStartPre", self.service())

    def test_the_autoheal_module_runs_env_check_first(self) -> None:
        step = load_manifest(REPO / "modules/autoheal").steps[0]
        self.assertEqual(step.args["precheck"], "%h/.local/bin/ubuntu-tweak env-check")
        self.assertEqual(step.args["calendar"], "daily")


if __name__ == "__main__":
    unittest.main()
