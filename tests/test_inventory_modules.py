"""Manifests of the modules that turn the 2026-11-03 inventory gaps into scenarios: every one parses, and the ones with a
hardware, privacy, policy or app-install effect are opt-in system modules whose dry-run shows what they will do."""

import unittest
from pathlib import Path

from ubuntu_tweaks.context import REPO_ROOT
from ubuntu_tweaks.manifest import SourceKind, load_manifest

MODULES = Path(REPO_ROOT) / "modules"

# name -> does the module need root (its `install` runs through the root session, so the dry-run marks it `sudo`)
SCRIPT_MODULES = {
    "apt-updates": True,
    "service-diet": True,
    "nvidia-power": True,
    "chrome-userns-apparmor": True,
    "user-local-apps": False,
}


class InventoryManifestTests(unittest.TestCase):
    def test_script_modules_are_opt_in_system_modules_with_a_checker_and_a_preview(self) -> None:
        for name, root in SCRIPT_MODULES.items():
            with self.subTest(module=name):
                manifest = load_manifest(MODULES / name)
                self.assertFalse(manifest.enabled, "a policy, hardware or app decision of the owner: a machine opts in")
                self.assertIs(manifest.source.kind, SourceKind.SYSTEM)
                self.assertEqual(manifest.source.root, root)
                self.assertTrue(manifest.source.check)
                self.assertTrue(manifest.source.preview, "apply --dry-run must show what the module is going to do")


if __name__ == "__main__":
    unittest.main()
