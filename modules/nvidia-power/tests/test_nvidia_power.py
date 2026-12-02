"""nvidia-power against a staged root (NVIDIA_POWER_ROOT) with a stateful fake systemctl on PATH."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "nvidia-power"
UNITS = ("nvidia-suspend.service", "nvidia-hibernate.service", "nvidia-resume.service")

# State lives in FAKE_STATE (one enabled unit per line); a unit not listed in FAKE_KNOWN is "not-found".
FAKE_SYSTEMCTL = """\
#!/usr/bin/python3 -B
import os, sys
args = sys.argv[1:]
state = os.environ["FAKE_STATE"]
enabled = set(open(state).read().split())
known = set(os.environ["FAKE_KNOWN"].split())
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("systemctl " + " ".join(args) + "\\n")
if args[0] == "is-enabled":
    unit = args[1]
    if unit not in known:
        print("not-found"); sys.exit(1)
    if unit in enabled:
        print("enabled"); sys.exit(0)
    print("disabled"); sys.exit(1)
if args[0] == "enable":
    enabled.update(args[1:])
    open(state, "w").write("\\n".join(sorted(enabled)))
"""


class Staged(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "root"
        (self.root / "etc/modprobe.d").mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "systemctl").write_text(FAKE_SYSTEMCTL)
        (self.bin / "systemctl").chmod(0o755)
        self.log = self.tmp / "log"
        self.log.write_text("")
        self.state = self.tmp / "state"
        self.state.write_text("")
        self.known = " ".join(UNITS)

    def run_script(self, command, **options):
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "NVIDIA_POWER_ROOT": str(self.root),
            "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps(options),
            "FAKE_STATE": str(self.state),
            "FAKE_KNOWN": self.known,
            "FAKE_LOG": str(self.log),
        }
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), command], env=env, capture_output=True, text=True, timeout=60
        )

    def conf(self):
        return (self.root / "etc/modprobe.d/nvidia-zz-ubuntu-tweaks.conf").read_text()

    def calls(self, prefix=""):
        return [line for line in self.log.read_text().splitlines() if line.startswith(prefix)]

    def tree(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())


class Converge(Staged):
    def test_defaults_write_the_recovered_value_and_enable_the_units(self):
        result = self.run_script("install")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        text = self.conf()
        self.assertIn("options nvidia NVreg_DynamicPowerManagement=0x00\n", text)
        self.assertIn("options nvidia NVreg_PreserveVideoMemoryAllocations=1\n", text)
        self.assertIn("options nvidia NVreg_TemporaryFilePath=/var\n", text)
        self.assertEqual(sorted(self.state.read_text().split()), sorted(UNITS))
        self.assertIn("reboot", result.stdout)
        self.assertEqual(self.tree(), ["etc/modprobe.d/nvidia-zz-ubuntu-tweaks.conf"])
        self.assertEqual(self.run_script("check").returncode, 0)

    def test_second_run_changes_nothing_and_calls_no_enable(self):
        self.run_script("install")
        self.log.write_text("")
        result = self.run_script("install")
        self.assertEqual((result.returncode, result.stdout), (0, "nothing to change\n"))
        self.assertEqual(self.calls("systemctl enable"), [])

    def test_never_reloads_the_driver_or_touches_systemd_beyond_enable(self):
        self.run_script("install", dynamic_power="fine", runtime_pm_udev=True)
        for call in self.calls():
            self.assertTrue(call.startswith(("systemctl is-enabled", "systemctl enable")), call)

    def test_levels_and_udev_rule(self):
        for level, value, control in (("coarse", "0x01", "auto"), ("fine", "0x02", "auto"), ("off", "0x00", "on")):
            with self.subTest(level=level):
                self.assertEqual(self.run_script("install", dynamic_power=level, runtime_pm_udev=True).returncode, 0)
                self.assertIn(f"NVreg_DynamicPowerManagement={value}\n", self.conf())
                rule = (self.root / "etc/udev/rules.d/80-ubuntu-tweaks-nvidia-pm.rules").read_text()
                self.assertIn(f'ATTR{{power/control}}="{control}"', rule)
                self.assertEqual(self.run_script("check", dynamic_power=level, runtime_pm_udev=True).returncode, 0)

    def test_preserve_off_writes_zero_and_leaves_units_alone(self):
        result = self.run_script("install", preserve_video_memory=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("NVreg_PreserveVideoMemoryAllocations=0\n", self.conf())
        self.assertNotIn("TemporaryFilePath", self.conf())
        self.assertEqual(self.calls("systemctl"), [])

    def test_custom_temporary_path(self):
        self.run_script("install", temporary_file_path="/var/tmp")
        self.assertIn("NVreg_TemporaryFilePath=/var/tmp\n", self.conf())

    def test_turning_the_udev_rule_off_removes_only_our_file(self):
        self.run_script("install", runtime_pm_udev=True)
        result = self.run_script("install", runtime_pm_udev=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("etc/udev/rules.d/80-ubuntu-tweaks-nvidia-pm.rules", self.tree())

    def test_foreign_udev_file_is_never_removed(self):
        rule = self.root / "etc/udev/rules.d/80-ubuntu-tweaks-nvidia-pm.rules"
        rule.parent.mkdir(parents=True)
        rule.write_text("# mine\n")
        self.run_script("install", runtime_pm_udev=False)
        self.assertEqual(rule.read_text(), "# mine\n")


class Drift(Staged):
    def test_missing_file_is_drift_3(self):
        result = self.run_script("check")
        self.assertEqual(result.returncode, 3)
        self.assertIn("nvidia-zz-ubuntu-tweaks.conf", result.stdout)

    def test_disabled_unit_is_drift_and_install_enables_it(self):
        self.run_script("install")
        self.state.write_text("nvidia-resume.service")
        self.assertEqual(self.run_script("check").returncode, 3)
        self.assertEqual(self.run_script("install").returncode, 0)
        self.assertEqual(sorted(self.state.read_text().split()), sorted(UNITS))

    def test_foreign_conf_is_backed_up_before_replacement(self):
        path = self.root / "etc/modprobe.d/nvidia-zz-ubuntu-tweaks.conf"
        path.write_text("options nvidia NVreg_DynamicPowerManagement=0x02\n")
        self.assertEqual(self.run_script("install").returncode, 0)
        backups = list((self.root / "var/backups/ubuntu-tweaks/nvidia-power").glob("*/nvidia-zz-ubuntu-tweaks.conf"))
        self.assertEqual(len(backups), 1)
        self.assertIn("0x02", backups[0].read_text())

    def test_package_file_is_never_edited_and_sorts_before_the_drop_in(self):
        package = self.root / "etc/modprobe.d/nvidia-graphics-drivers-kms.conf"
        original = "options nvidia_drm modeset=1\noptions nvidia NVreg_PreserveVideoMemoryAllocations=1\n"
        package.write_text(original)
        self.assertEqual(self.run_script("install", preserve_video_memory=False).returncode, 0)
        self.assertEqual(package.read_text(), original)
        # modprobe reads by file name and the last value wins: the drop-in has to come after the package file
        self.assertGreater("nvidia-zz-ubuntu-tweaks.conf", package.name)
        self.assertGreater("nvidia-zz-ubuntu-tweaks.conf", "nvidia-runtimepm.conf")
        self.assertEqual(self.run_script("check", preserve_video_memory=False).returncode, 0)

    def test_later_sorting_file_overriding_a_managed_option_is_manual_drift(self):
        self.run_script("install")
        later = self.root / "usr/lib/modprobe.d/zzz-local.conf"
        later.parent.mkdir(parents=True)
        later.write_text('options nvidia "NVreg_DynamicPowerManagement=0x02"\n')
        check = self.run_script("check")
        self.assertEqual(check.returncode, 3)
        self.assertIn("manual", check.stdout)
        self.assertIn("zzz-local.conf sets NVreg_DynamicPowerManagement=0x02", check.stdout)
        self.assertIn("needs manual", self.run_script("plan").stdout)
        install = self.run_script("install")
        self.assertEqual(install.returncode, 10)
        self.assertEqual(later.read_text(), 'options nvidia "NVreg_DynamicPowerManagement=0x02"\n')

    def test_earlier_sorting_or_equal_value_files_are_fine(self):
        self.run_script("install")
        base = self.root / "usr/lib/modprobe.d"
        base.mkdir(parents=True)
        (base / "nvidia-runtimepm.conf").write_text("options nvidia NVreg_DynamicPowerManagement=0x02\n")
        (base / "zzz-same.conf").write_text("options nvidia NVreg_DynamicPowerManagement=0x00\n")
        self.assertEqual(self.run_script("check").returncode, 0)

    def test_same_value_in_another_notation_is_not_a_conflict(self):
        self.run_script("install")
        base = self.root / "usr/lib/modprobe.d"
        base.mkdir(parents=True)
        (base / "zzz-decimal.conf").write_text('options nvidia "NVreg_DynamicPowerManagement=0"\n')
        self.assertEqual(self.run_script("check").returncode, 0)
        (base / "zzz-decimal.conf").write_text("options nvidia NVreg_DynamicPowerManagement=2\n")
        self.assertEqual(self.run_script("check").returncode, 3)

    def test_foreign_udev_rule_is_reported_as_left_alone_not_as_absent(self):
        rule = self.root / "etc/udev/rules.d/80-ubuntu-tweaks-nvidia-pm.rules"
        rule.parent.mkdir(parents=True)
        rule.write_text("# mine\n")
        status = self.run_script("status")
        self.assertIn("is not the module's file: left alone, not removed", status.stdout)
        self.assertNotIn("is absent", status.stdout)

    def test_module_toml_manual_hint_covers_all_three_exit_10_causes(self):
        text = (SCRIPT.parent / "module.toml").read_text()
        line = next(line for line in text.splitlines() if line.startswith("manual = "))
        self.assertLessEqual(len(line) - len('manual = ""'), 260)
        for part in ("install the NVIDIA driver", "unmask", "later-sorting"):
            self.assertIn(part, line)

    def test_run_and_local_lib_dirs_are_read_and_a_shadowed_name_is_not(self):
        self.run_script("install")
        run = self.root / "run/modprobe.d"
        run.mkdir(parents=True)
        (run / "zzz-a.conf").write_text("options nvidia NVreg_TemporaryFilePath=/tmp\n")
        shadow = self.root / "usr/local/lib/modprobe.d"
        shadow.mkdir(parents=True)
        (shadow / "zzz-b.conf").write_text("options nvidia NVreg_PreserveVideoMemoryAllocations=0\n")
        (self.root / "etc/modprobe.d/zzz-b.conf").write_text("# shadows the local-lib file of the same name\n")
        check = self.run_script("check")
        self.assertIn("/run/modprobe.d/zzz-a.conf", check.stdout)
        self.assertNotIn("zzz-b.conf sets", check.stdout)

    def test_merged_usr_lib_symlink_is_not_listed_twice(self):
        self.run_script("install")
        base = self.root / "usr/lib/modprobe.d"
        base.mkdir(parents=True)
        (base / "zzz.conf").write_text("options nvidia NVreg_DynamicPowerManagement=0x02\n")
        (self.root / "lib").symlink_to("usr/lib")
        self.assertEqual(self.run_script("check").stdout.count("zzz.conf sets"), 1)

    def test_masked_sleep_unit_is_manual_not_a_failing_enable(self):
        self.state.write_text("")
        (self.bin / "systemctl").write_text(FAKE_SYSTEMCTL.replace('print("disabled")', 'print("masked")'))
        install = self.run_script("install")
        self.assertEqual(install.returncode, 10)
        self.assertIn("masked", install.stdout)
        self.assertEqual(self.calls("systemctl enable"), [])

    def test_status_compares_with_the_running_driver(self):
        params = self.root / "proc/driver/nvidia/params"
        params.parent.mkdir(parents=True)
        params.write_text("PreserveVideoMemoryAllocations: 1\nDynamicPowerManagement: 3\n")
        status = self.run_script("status")
        self.assertIn("running driver has 3; the wanted 0 applies after a reboot", status.stdout)


class Plan(Staged):
    def test_plan_is_read_only_and_shows_diffs_and_the_reboot_note(self):
        before = self.tree()
        result = self.run_script("plan", dynamic_power="fine")
        self.assertEqual(result.returncode, 0)
        self.assertIn("+options nvidia NVreg_DynamicPowerManagement=0x02", result.stdout)
        self.assertIn("systemctl enable nvidia-suspend.service", result.stdout)
        self.assertIn("reboot", result.stdout)
        self.assertIn("update-initramfs", result.stdout)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.calls("systemctl enable"), [])

    def test_plan_converged(self):
        self.run_script("install")
        self.assertEqual(self.run_script("plan").stdout, "nothing to change\n")


class NeedsManual(Staged):
    def test_missing_units_need_the_driver_package(self):
        self.known = ""
        install = self.run_script("install")
        self.assertEqual(install.returncode, 10)
        self.assertIn("needs manual", install.stdout)
        self.assertEqual(self.tree(), [])
        self.assertEqual(self.run_script("check").returncode, 3)
        self.assertIn("needs manual", self.run_script("plan").stdout)

    def test_without_preserve_the_units_are_not_required(self):
        self.known = ""
        self.assertEqual(self.run_script("install", preserve_video_memory=False).returncode, 0)


class BadOptions(Staged):
    def test_bad_options_exit_1(self):
        for options in (
            {"nope": 1},
            {"dynamic_power": "max"},
            {"dynamic_power": 2},
            {"dynamic_power": ["off"]},
            {"dynamic_power": {"off": 1}},
            {"preserve_video_memory": "yes"},
            {"runtime_pm_udev": 1},
            {"temporary_file_path": "var"},
            {"temporary_file_path": "/var tmp"},
        ):
            with self.subTest(options=options):
                result = self.run_script("check", **options)
                self.assertEqual(result.returncode, 1)
                self.assertIn("[modules.nvidia-power]", result.stderr)


if __name__ == "__main__":
    unittest.main()
