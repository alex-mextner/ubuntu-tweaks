"""fstrim-daily: drift detection against what systemd reports, and the converge step with a fake systemctl."""

import importlib.machinery
import importlib.util
import io
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))

from ubuntu_tweaks.module_script import ModuleError  # noqa: E402
from ubuntu_tweaks.process import CommandResult, FakeProcess  # noqa: E402


def load_script():
    loader = importlib.machinery.SourceFileLoader("fstrim_daily_script", str(MODULE / "fstrim-daily"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


script = load_script()
INSTALL = [
    ["systemctl", *argv] for argv in (["daemon-reload"], ["enable", "fstrim.timer"], ["restart", "fstrim.timer"])
]


def shown(calendar="*-*-* 00:00:00", without=None):
    lines = [f"TimersCalendar={{ OnCalendar={c} ; next_elapse=n/a }}" for c in calendar.split("|")]
    return "\n".join(lines + [want for want in script.REQUIRED if want != without]) + "\n"


# `systemctl show` of the untouched vendor timer, as printed by systemd on Ubuntu
WEEKLY = """ActiveState=active
UnitFileState=enabled
NeedDaemonReload=no
Unit=fstrim.service
TimersCalendar={ OnCalendar=Mon *-*-* 00:00:00 ; next_elapse=Mon 2027-01-04 00:00:00 CET }
Persistent=yes
"""


class Systemd(FakeProcess):
    """`show` answers `before`; `restart` switches it to `after`; an empty answer is a dead bus."""

    def __init__(self, before, after=None):
        super().__init__(effects=self._restart)
        self.state, self.after = before, after or shown()

    def _restart(self, argv, _):
        if argv[1] == "restart":
            self.state = self.after

    def query(self, argv, **_):
        assert argv == script.SHOW, argv
        return CommandResult(0, self.state, "") if self.state else CommandResult(1, "", "no bus")

    def ran(self):
        return [list(argv) for argv, _ in self.executed]


class FstrimDaily(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.drop_in = self.root / script.DROP_IN

    def module(self, process):
        return script.FstrimDaily(self.root, process, is_root=True)

    def apply(self, process):
        with redirect_stdout(io.StringIO()) as out:
            self.module(process).apply()
        return out.getvalue()

    def ok(self, process):
        return all(finding.ok for finding in self.module(process).findings())

    def test_a_weekly_machine_is_drift_and_install_makes_it_daily_once(self):
        systemd = Systemd(WEEKLY)
        self.assertFalse(self.ok(systemd))
        self.apply(systemd)
        self.assertIn("\nOnCalendar=\nOnCalendar=daily\nPersistent=true\n", self.drop_in.read_text())
        self.assertEqual(systemd.ran(), INSTALL)
        self.assertTrue(self.ok(systemd))
        systemd.executed.clear()
        self.assertIn("nothing to change", self.apply(systemd))
        self.assertEqual(systemd.ran(), [])
        self.assertEqual(self.module(systemd).plan(), ["nothing to change"])

    def test_a_missing_edited_or_private_drop_in_is_drift_and_is_rewritten(self):
        self.apply(Systemd(WEEKLY))
        for damage in (
            lambda: self.drop_in.unlink(),
            lambda: self.drop_in.write_text("[Timer]\nOnCalendar=monthly\n"),
            lambda: self.drop_in.write_bytes(b"# \xe4\n"),
            lambda: self.drop_in.chmod(0o600),
            lambda: self.drop_in.parent.chmod(0o700),
            lambda: self.drop_in.chmod(0o666),
            lambda: self.drop_in.parent.chmod(0o777),
        ):
            damage()
            self.assertFalse(self.ok(Systemd(shown())))
            self.apply(Systemd(shown()))
            self.assertTrue(self.ok(Systemd(shown())))
            self.assertEqual(self.drop_in.stat().st_mode & 0o777, 0o644)
            self.assertEqual(self.drop_in.parent.stat().st_mode & 0o777, 0o755)

    def test_a_timer_that_systemd_would_not_run_daily_is_drift_and_is_converged(self):
        self.apply(Systemd(WEEKLY))
        for state in (WEEKLY, *(shown(without=want) for want in script.REQUIRED)):
            with self.subTest(state=state):
                systemd = Systemd(state)
                self.assertFalse(self.ok(systemd))
                self.assertIn("systemctl daemon-reload", self.module(systemd).plan()[-1])
                self.apply(systemd)
                self.assertEqual(systemd.ran(), INSTALL)
        self.assertTrue(self.ok(Systemd(shown("Mon *-*-* 00:00:00|*-*-* 00:00:00"))))
        self.assertTrue(self.ok(Systemd(WEEKLY.replace("Mon *-*-* 00:00:00", "*-*-* 00:00:00"))))

    def test_options_and_an_unprivileged_install_are_refused(self):
        with self.assertRaisesRegex(ModuleError, "takes no options"):
            script.build({"UBUNTU_TWEAK_MODULE_CONFIG": '{"x": 1}'})
        systemd = Systemd(WEEKLY)
        with self.assertRaisesRegex(ModuleError, "must run as root"):
            script.FstrimDaily(self.root, systemd, is_root=False).apply()
        self.assertFalse(self.drop_in.exists())
        self.assertEqual(systemd.ran(), [])

    def test_an_unanswered_systemctl_is_drift(self):
        self.apply(Systemd(WEEKLY))
        detail = self.module(Systemd("")).findings()[-1].detail
        self.assertEqual(detail, "wants systemctl show failed: no bus")

    def test_a_timer_that_stays_weekly_after_the_restart_is_an_error(self):
        with self.assertRaisesRegex(ModuleError, "still not as declared.*a daily calendar"):
            self.apply(Systemd(WEEKLY, after=WEEKLY))


if __name__ == "__main__":
    unittest.main()
