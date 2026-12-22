"""The desktop-two module: ``install`` puts on-desktop-two on the user's PATH and ``check`` sees it drift."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))
sys.path.insert(0, str(MODULE))

from desktop_two_lib import DesktopTwo  # noqa: E402


class Install(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.installed = self.home / ".local/bin/on-desktop-two"

    def module(self):
        return DesktopTwo(self.home)

    def unmet(self):
        return [finding.subject for finding in self.module().findings() if not finding.ok]

    def test_install_converges_and_names_the_write_beforehand(self):
        self.assertEqual(self.unmet(), ["~/.local/bin/on-desktop-two"])
        self.assertIn("write ~/.local/bin/on-desktop-two", "\n".join(self.module().plan()))
        self.module().apply()
        self.assertEqual(self.unmet(), [])
        self.assertEqual(self.module().plan(), [])
        self.assertEqual(self.installed.read_bytes(), (MODULE / "on-desktop-two").read_bytes())
        self.assertEqual(self.installed.stat().st_mode & 0o777, 0o755)

    def test_a_hand_edit_or_lost_mode_is_drift_that_one_install_fixes(self):
        self.module().apply()
        for damage in (lambda: self.installed.write_text("#!/bin/sh\n"), lambda: self.installed.chmod(0o644)):
            damage()
            self.assertEqual(self.unmet(), ["~/.local/bin/on-desktop-two"])
            self.module().apply()
            self.assertEqual(self.unmet(), [])


if __name__ == "__main__":
    unittest.main()
