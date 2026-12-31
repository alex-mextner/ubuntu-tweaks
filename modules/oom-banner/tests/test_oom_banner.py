"""oom-banner module against a scratch home and a fake user manager: drop-in written, reload only when needed."""

import io
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))
sys.path.insert(0, str(MODULE))
sys.dont_write_bytecode = True

import oom_banner_lib as lib  # noqa: E402

from ubuntu_tweaks.module_script import main  # noqa: E402
from ubuntu_tweaks.process import CommandError, Process  # noqa: E402

RELOAD = ["systemctl", "--user", "daemon-reload"]


class FakeSystemd(Process):
    def __init__(self, bus_down: bool = False) -> None:
        self.bus_down = bus_down
        self.executed: list[list[str]] = []

    def execute(self, argv, *, input_text=None, cwd=None):
        self.executed.append(list(argv))
        if self.bus_down:
            raise CommandError("daemon-reload failed: Failed to connect to bus", 1)


class OomBannerTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.dropin = self.home / ".config/systemd/user/run-.scope.d/50-ubuntu-tweaks-oom-banner.conf"
        self.systemd = FakeSystemd()

    def run_module(self, command, systemd=None):
        out, err = io.StringIO(), io.StringIO()
        code = main(lib.OomBanner(self.home, systemd or self.systemd), [command], out=out, err=err)
        return code, out.getvalue() + err.getvalue()

    def test_install_makes_capped_transient_scopes_keep_running_after_an_oom_kill(self):
        self.assertEqual(self.run_module("check")[0], 3)

        self.assertEqual(self.run_module("install")[0], 0)

        self.assertIn("[Scope]\nOOMPolicy=continue\n", self.dropin.read_text())
        self.assertEqual(self.systemd.executed, [RELOAD])
        self.assertEqual(self.run_module("check")[0], 0)

    def test_second_install_changes_nothing(self):
        self.run_module("install")
        self.systemd.executed.clear()

        self.assertEqual(self.run_module("install")[0], 0)

        self.assertEqual(self.systemd.executed, [])
        self.assertEqual(self.run_module("plan")[1].strip(), "")

    def test_a_hand_edit_is_drift_and_is_repaired(self):
        self.run_module("install")
        self.dropin.write_text("[Scope]\nOOMPolicy=stop\n")

        code, report = self.run_module("check")
        self.assertEqual(code, 3, report)
        self.assertIn("+OOMPolicy=continue", self.run_module("plan")[1])
        self.run_module("install")
        self.assertEqual(self.run_module("check")[0], 0)

    def test_a_failed_reload_is_a_manual_step_and_is_retried_by_the_next_install(self):
        code, report = self.run_module("install", FakeSystemd(bus_down=True))

        self.assertEqual(code, 10, report)
        self.assertEqual(self.run_module("check")[0], 3)
        self.assertEqual(self.run_module("install")[0], 0)
        self.assertEqual(self.systemd.executed, [RELOAD])

    def test_disabling_the_module_removes_the_drop_in(self):
        self.run_module("install")
        self.systemd.executed.clear()
        self.assertEqual(self.run_module("retire-check")[0], 3)

        self.assertEqual(self.run_module("retire")[0], 0)

        self.assertEqual(self.run_module("retire-check")[0], 0)
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.systemd.executed, [RELOAD])

    def test_a_failed_reload_during_retirement_is_retried_too(self):
        self.run_module("install")

        self.assertEqual(self.run_module("retire", FakeSystemd(bus_down=True))[0], 10)

        self.assertEqual(self.run_module("retire-check")[0], 3)


if __name__ == "__main__":
    unittest.main()
