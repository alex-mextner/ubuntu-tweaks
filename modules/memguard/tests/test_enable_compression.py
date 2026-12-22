"""enable-compression.py: the refusals that protect the machine, and what gets backed up."""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parent.parent / "enable-compression.py"
spec = importlib.util.spec_from_file_location("enable_compression", SCRIPT)
ec = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ec)

HEAVY = """[modules.memguard]
zram = true
[modules.memguard.swap]
heavy_locks = ["/tmp/x.lock"]
heavy_gate = "auto"
heavy_hook = "~/hook.json"
"""


class EnableCompression(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def profile(self, text):
        (self.tmp / "profile.toml").write_text(text)
        return self.tmp

    def test_the_installer_gets_the_profile_options(self):
        options = json.loads(ec.module_config(self.profile(HEAVY), self.tmp))
        self.assertEqual((options["zram"], options["swap"]["heavy_locks"]), (True, ["/tmp/x.lock"]))

    def test_refuses_a_disabled_module_or_one_without_the_heavy_run_protection(self):
        for text, why in (
            ("[modules.memguard]\nenabled = true\n", "heavy_locks"),
            ('[modules.memguard.swap]\nheavy_gate = "auto"\n', "heavy_locks"),
            (HEAVY.replace("zram = true", "enabled = false"), "disables"),
            (HEAVY.replace("zram = true", ""), "zram = true"),
        ):
            with self.assertRaisesRegex(ec.Stop, why):
                ec.module_config(self.profile(text), self.tmp)

    def test_real_run_without_root_stops_before_any_command(self):
        with mock.patch.object(os, "geteuid", return_value=1000), mock.patch.object(ec, "run") as run:
            with self.assertRaisesRegex(ec.Stop, "sudo"):
                ec.apply(self.profile(HEAVY), self.tmp, dry_run=False)
        run.assert_not_called()

    def test_an_oom_killer_that_stopped_is_a_failure_one_never_installed_is_not(self):
        ok = {
            "swappiness": "10",
            "zram": "24576 MiB, zstd, priority 100",
            "heavy-run guard": "ok: locks x",
            "swap-drain.timer": "active",
            "earlyoom.service": "inactive",
            "systemd-oomd.service": "active",
        }
        self.assertEqual(ec.failures(ok, ok, "10"), [])
        after = {**ok, "systemd-oomd.service": "failed", "zram": "4096 MiB, lzo-rle, priority 5"}
        self.assertEqual(len(ec.failures(ok, after, "10")), 2)

    def test_kernel_without_zram_is_refused(self):
        with self.assertRaisesRegex(ec.Stop, "no zram support"):
            ec.check_kernel(self.tmp / "modules", self.tmp / "zram-control")
        (self.tmp / "modules").mkdir()
        (self.tmp / "modules" / "zram.ko.zst").touch()
        ec.check_kernel(self.tmp / "modules", self.tmp / "zram-control")

    def test_every_replaced_file_is_backed_up(self):
        preview = "~ /etc/a.conf\n--- /etc/a.conf (installed)\n-old\n+ /etc/new.conf (new, mode 644)\n"
        self.assertEqual(ec.replaced_by_install(preview), [Path("/etc/a.conf"), ec.STAMP])
        self.assertEqual(ec.replaced_by_install("memguard: nothing to change\n"), [])
        source = self.tmp / "etc" / "a.conf"
        source.parent.mkdir()
        source.write_text("old")
        ec.back_up([source, self.tmp / "absent"], self.tmp / "backup")
        self.assertEqual((self.tmp / "backup" / source.relative_to("/")).read_text(), "old")


if __name__ == "__main__":
    unittest.main()
