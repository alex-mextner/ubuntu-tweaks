"""tmpdir against a staged home (TMPDIR_MODULE_HOME)."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
SCRIPT = MODULE / "tmpdir"
sys.path.insert(0, str(MODULE.parents[1]))

from ubuntu_tweaks.manifest import load_manifest  # noqa: E402
from ubuntu_tweaks.process import CommandResult, FakeProcess  # noqa: E402


def load_script():
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("tmpdir_script", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


class Staged(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)

    def run_script(self, command, **options):
        env = {**os.environ, "TMPDIR_MODULE_HOME": str(self.home), "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps(options)}
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), command], env=env, capture_output=True, text=True, timeout=30
        )

    @property
    def conf(self):
        return self.home / ".config/environment.d/61-tmpdir.conf"


class UserTimer(Staged):
    def test_a_disabled_clean_timer_is_enabled_by_the_install(self):
        script = load_script()
        asked = ("systemctl", "--user", "is-enabled", script.CLEAN_TIMER)
        process = FakeProcess({asked: CommandResult(1, "disabled\n")})
        module = script.Tmpdir(self.home, ".cache/tmp", process, staged=False)
        self.assertFalse(all(item.ok for item in module.findings()))
        self.assertIn("systemctl --user enable --now systemd-tmpfiles-clean.timer", " ".join(module.plan()))
        module.apply()
        self.assertIn(("systemctl", "--user", "enable", "--now", script.CLEAN_TIMER), [c for c, _ in process.executed])


class Tmpdir(Staged):
    def test_install_ages_out_the_directory_with_a_user_tmpfiles_rule(self):
        self.run_script("install")
        rule = (self.home / ".config/user-tmpfiles.d/ubuntu-tweaks-tmpdir.conf").read_text()
        self.assertIn("\nd %h/.cache/tmp 0700 - - 14d\n", rule)

    def test_install_writes_environment_d_and_creates_the_private_directory(self):
        result = self.run_script("install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\nTMPDIR=${HOME}/.cache/tmp\n", self.conf.read_text())
        directory = self.home / ".cache/tmp"
        self.assertTrue(directory.is_dir())
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    def test_a_second_install_changes_nothing_and_check_is_clean(self):
        self.assertEqual(self.run_script("check").returncode, 3)
        self.run_script("install")
        self.assertEqual(self.run_script("check").returncode, 0)
        self.assertIn("nothing to change", self.run_script("install").stdout)

    def test_a_loosened_directory_mode_is_drift_and_is_repaired(self):
        self.run_script("install")
        (self.home / ".cache/tmp").chmod(0o755)
        self.assertEqual(self.run_script("check").returncode, 3)
        self.run_script("install")
        self.assertEqual((self.home / ".cache/tmp").stat().st_mode & 0o777, 0o700)

    def test_the_path_option(self):
        self.run_script("install", path=".cache/scratch")
        self.assertIn("TMPDIR=${HOME}/.cache/scratch\n", self.conf.read_text())
        self.assertTrue((self.home / ".cache/scratch").is_dir())

    def test_bad_paths_are_refused_before_anything_is_written(self):
        for path in ("/tmp", "../x", "", "a b", "$HOME/x", "x'y", 5, "*", ".cache/%h", "a\rb", "a[b]"):
            with self.subTest(path=path):
                self.assertEqual(self.run_script("install", path=path).returncode, 1)
                self.assertFalse(self.conf.exists())

    def test_plan_shows_the_file_the_directory_and_the_login_note(self):
        plan = self.run_script("plan").stdout
        self.assertIn("write ~/.config/environment.d/61-tmpdir.conf", plan)
        self.assertIn("+TMPDIR=${HOME}/.cache/tmp", plan)
        self.assertIn("create ~/.cache/tmp (0700)", plan)
        self.assertIn("new logins", plan)

    def test_it_does_not_ask_for_root(self):
        self.assertFalse(load_manifest(MODULE).source.root)

    def test_manifest(self):
        manifest = load_manifest(MODULE)
        self.assertTrue(manifest.enabled)
        self.assertTrue(os.access(SCRIPT, os.X_OK))


if __name__ == "__main__":
    unittest.main()
