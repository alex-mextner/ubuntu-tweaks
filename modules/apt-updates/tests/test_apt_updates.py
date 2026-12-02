"""apt-updates against a staged root (APT_UPDATES_ROOT) with a stateful fake systemctl on PATH."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "apt-updates"
TIMERS = ("apt-daily.timer", "apt-daily-upgrade.timer")
DROP = "etc/apt/apt.conf.d/99ubuntu-tweaks-periodic"

FAKE_SYSTEMCTL = """\
#!/usr/bin/python3 -B
import json, os, sys
args = sys.argv[1:]
state = os.environ["FAKE_STATE"]
data = json.load(open(state)) if os.path.exists(state) else {"masked": [], "active": ["apt-daily.timer", "apt-daily-upgrade.timer"]}
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("systemctl " + " ".join(args) + "\\n")
units = [a for a in args[1:] if not a.startswith("--")]
code = 0
if args[0] == "is-enabled":
    print("masked" if args[1] in data["masked"] else "enabled")
    code = 1 if args[1] in data["masked"] else 0
elif args[0] == "is-active":
    print("active" if args[1] in data["active"] else "inactive")
    code = 0 if args[1] in data["active"] else 3
elif args[0] == "mask":
    if os.environ.get("FAKE_MASK_FAIL"):
        data["masked"] = sorted(set(data["masked"]) | {units[0]})
        sys.stderr.write("mask failed\\n")
        code = 1
    else:
        data["masked"] = sorted(set(data["masked"]) | set(units))
        if "--now" in args:
            data["active"] = [u for u in data["active"] if u not in units]
elif args[0] == "unmask":
    data["masked"] = [u for u in data["masked"] if u not in units]
elif args[0] == "start":
    if any(u in data["masked"] for u in units):
        sys.stderr.write("unit is masked\\n")
        code = 1
    else:
        data["active"] = sorted(set(data["active"]) | set(units))
json.dump(data, open(state, "w"))
sys.exit(code)
"""


class Staged(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "root"
        (self.root / "etc/apt/apt.conf.d").mkdir(parents=True)
        (self.root / "etc/apt/apt.conf.d/20auto-upgrades").write_text(
            'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n'
        )
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "systemctl").write_text(FAKE_SYSTEMCTL)
        (self.bin / "systemctl").chmod(0o755)
        self.log = self.tmp / "log"
        self.log.write_text("")

    def run_script(self, command, **options):
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "APT_UPDATES_ROOT": str(self.root),
            "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps(options),
            "FAKE_LOG": str(self.log),
            "FAKE_STATE": str(self.tmp / "units.json"),
        }
        env.update(getattr(self, "env_extra", {}))
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), command], env=env, capture_output=True, text=True, timeout=60
        )

    def calls(self, prefix):
        return [x for x in self.log.read_text().splitlines() if x.startswith(prefix)]

    def drop(self):
        return (self.root / DROP).read_text()


class Policy(Staged):
    def test_off_default_converges_and_leaves_stock_file(self):
        self.assertEqual(self.run_script("check").returncode, 3)
        plan = self.run_script("plan").stdout
        self.assertIn('+APT::Periodic::Unattended-Upgrade "0";', plan)
        self.assertNotIn("systemctl mask", plan)
        self.assertEqual(self.run_script("install").returncode, 0)
        self.assertIn('Update-Package-Lists "0"', self.drop())
        self.assertIn('Unattended-Upgrade "1"', (self.root / "etc/apt/apt.conf.d/20auto-upgrades").read_text())
        self.assertEqual(self.calls("systemctl mask"), [])
        self.assertEqual(self.run_script("check").returncode, 0)

    def test_second_install_is_idempotent(self):
        self.run_script("install", mask_timers=True)
        self.log.write_text("")
        result = self.run_script("install", mask_timers=True)
        self.assertIn("nothing to change", result.stdout)
        self.assertEqual(self.calls("systemctl mask"), [])
        self.assertEqual(self.run_script("plan", mask_timers=True).stdout.strip(), "nothing to change")

    def test_mask_timers_masks_both_and_drift_is_detected(self):
        self.run_script("install")
        self.assertEqual(self.run_script("check", mask_timers=True).returncode, 3)
        self.assertEqual(self.run_script("install", mask_timers=True).returncode, 0)
        self.assertEqual(self.calls("systemctl mask"), ["systemctl mask --now apt-daily.timer apt-daily-upgrade.timer"])
        self.assertEqual(self.run_script("check", mask_timers=True).returncode, 0)

    def test_security_policy_and_backup_of_foreign_file(self):
        (self.root / DROP).write_text("// mine\n")
        self.assertIn("back up", self.run_script("plan", policy="security").stdout)
        self.assertEqual(self.run_script("install", policy="security").returncode, 0)
        text = self.drop()
        self.assertIn('Automatic-Reboot "false"', text)
        self.assertNotIn("Allowed-Origins", text)  # stock 50unattended-upgrades origins stay
        self.assertNotIn("Download-Upgradeable", text)
        backups = list((self.root / "var/backups/ubuntu-tweaks/apt-updates").glob("*/99ubuntu-tweaks-periodic"))
        self.assertEqual([b.read_text() for b in backups], ["// mine\n"])
        self.assertEqual(self.run_script("check", policy="security").returncode, 0)
        self.assertEqual(self.run_script("check").returncode, 3)

    def test_mask_timers_ignored_for_security(self):
        self.run_script("install", policy="security", mask_timers=True)
        self.assertEqual(self.calls("systemctl mask"), [])

    def unit_state(self):
        path = self.tmp / "units.json"
        return json.loads(path.read_text()) if path.exists() else {"masked": [], "active": list(TIMERS)}

    def masked(self):
        return set(self.unit_state()["masked"])

    def active(self):
        return set(self.unit_state()["active"])

    def set_units(self, masked, active):
        (self.tmp / "units.json").write_text(json.dumps({"masked": sorted(masked), "active": sorted(active)}))

    def record(self):
        path = self.root / "var/lib/ubuntu-tweaks/apt-updates/masked-by-module"
        return path.read_text().split() if path.exists() else []

    def test_off_mask_then_security_unmasks_what_the_module_masked(self):
        self.run_script("install", mask_timers=True)
        self.assertEqual(self.masked(), {"apt-daily.timer", "apt-daily-upgrade.timer"})
        self.assertEqual(self.run_script("check", policy="security").returncode, 3)
        self.assertIn("systemctl unmask", self.run_script("plan", policy="security").stdout)
        self.assertEqual(self.run_script("install", policy="security").returncode, 0)
        self.assertEqual(self.masked(), set())
        self.assertEqual(self.active(), set(TIMERS))  # unmask alone leaves them stopped
        self.assertEqual(self.record(), [])
        self.assertEqual(self.run_script("check", policy="security").returncode, 0)
        self.log.write_text("")
        self.assertIn("nothing to change", self.run_script("install", policy="security").stdout)
        self.assertEqual(self.calls("systemctl unmask") + self.calls("systemctl start"), [])

    def test_security_starts_a_stopped_timer_not_manual(self):
        self.set_units(set(), {"apt-daily-upgrade.timer"})
        result = self.run_script("check", policy="security")
        self.assertEqual(result.returncode, 3)
        self.assertIn("apt-daily.timer", result.stdout)
        self.assertIn("systemctl start apt-daily.timer", self.run_script("plan", policy="security").stdout)
        self.assertEqual(self.run_script("install", policy="security").returncode, 0)
        self.assertEqual(self.active(), set(TIMERS))

    def test_record_drops_a_hand_unmasked_timer_and_never_unmasks_a_later_hand_mask(self):
        self.run_script("install", mask_timers=True)
        self.assertEqual(self.record(), list(TIMERS))
        self.set_units({"apt-daily-upgrade.timer"}, set())  # owner unmasked apt-daily.timer by hand
        self.assertEqual(self.run_script("install", mask_timers=True).returncode, 0)  # re-masks it
        self.set_units({"apt-daily-upgrade.timer"}, set())
        self.assertEqual(self.run_script("install").returncode, 0)  # off, no mask: releases the recorded one
        self.assertEqual(self.record(), [])
        self.set_units({"apt-daily.timer"}, set())  # owner masks it by hand later
        self.assertEqual(self.run_script("install", policy="security").returncode, 10)
        self.assertEqual(self.masked(), {"apt-daily.timer"})
        self.assertEqual(self.calls("systemctl unmask apt-daily.timer"), [])

    def test_stale_record_is_rewritten_without_unmasking(self):
        self.run_script("install", mask_timers=True)
        self.set_units(set(), set(TIMERS))  # both unmasked by hand
        self.assertEqual(self.run_script("check").returncode, 3)
        self.assertEqual(self.run_script("install").returncode, 0)
        self.assertEqual(self.record(), [])
        self.assertEqual(self.calls("systemctl unmask"), [])

    def test_record_written_even_when_mask_fails(self):
        self.env_extra = {"FAKE_MASK_FAIL": "1"}
        self.assertEqual(self.run_script("install", mask_timers=True).returncode, 1)
        self.assertEqual(self.record(), ["apt-daily.timer"])

    def test_off_mask_then_off_without_mask_unmasks(self):
        self.run_script("install", mask_timers=True)
        self.assertEqual(self.run_script("install").returncode, 0)
        self.assertEqual(self.masked(), set())

    def test_owner_masked_timer_is_reported_under_security_and_never_unmasked(self):
        self.set_units({"apt-daily.timer"}, {"apt-daily-upgrade.timer"})
        result = self.run_script("check", policy="security")
        self.assertEqual(result.returncode, 3)
        self.assertIn("systemctl unmask apt-daily.timer && systemctl start apt-daily.timer", result.stdout + result.stderr)
        self.assertEqual(self.run_script("install", policy="security").returncode, 10)
        self.assertEqual(self.masked(), {"apt-daily.timer"})
        self.assertEqual(self.calls("systemctl unmask"), [])
        self.assertEqual(self.run_script("check").returncode, 3)  # off: drop-in missing only
        self.run_script("install")
        self.assertEqual(self.run_script("check").returncode, 0)

    def test_status_lists_facts(self):
        out = self.run_script("status").stdout
        self.assertIn("missing", out)
        self.assertIn("stock 20auto-upgrades", out)


class BadOptions(Staged):
    def test_bad_options_exit_1(self):
        for options in ({"policy": "weekly"}, {"mask_timers": "yes"}, {"nope": 1}):
            self.assertEqual(self.run_script("check", **options).returncode, 1, options)


if __name__ == "__main__":
    unittest.main()
