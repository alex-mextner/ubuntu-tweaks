"""status / apply warn while the stray GKeyfile settings store exists (ticket #200, module from #180)."""

import unittest
from pathlib import Path

from tests.util import write

try:
    from tests.actions_scenario import Scenario
    from ubuntu_tweaks import planners
    from ubuntu_tweaks.planners import gsettings_hygiene
except ImportError as error:  # pragma: no cover - PyGObject is a distro package
    raise unittest.SkipTest(f"PyGObject unavailable: {error}") from error

KEYFILE = ".config/glib-2.0/settings/keyfile"
MODULE_TOML = (
    'enabled = {enabled}\n[source]\nkind = "system"\nroot = false\n'
    'install = "stray-gsettings-keyfile install"\ncheck = "stray-gsettings-keyfile check"\n'
)


class StrayKeyfileWarningTests(Scenario):
    def stray(self) -> Path:
        return write(self.home / KEYFILE, "[org/gnome/desktop/interface]\ncolor-scheme='prefer-dark'\n")

    def warnings(self) -> list[str]:
        return planners.collect_warnings(self.context(), self.backend())

    def test_no_warning_without_the_file(self) -> None:
        self.assertEqual(self.warnings(), [])

    def test_the_file_is_reported_without_module_advice_when_the_module_is_not_shipped(self) -> None:
        self.stray()
        (line,) = self.warnings()
        self.assertIn("exists", line)
        self.assertNotIn("stray-gsettings-keyfile", line)

    def test_the_file_is_reported_with_the_module_that_retires_it(self) -> None:
        self.stray()
        write(self.repo / "modules/stray-gsettings-keyfile/module.toml", MODULE_TOML.format(enabled="false"))
        (line,) = self.warnings()
        self.assertIn("~/.config/glib-2.0/settings/keyfile exists", line)
        self.assertIn("stray-gsettings-keyfile", line)
        self.assertIn("/usr/bin/gsettings", line)

    def test_the_hook_takes_the_home_it_is_given(self) -> None:
        other = self.tmp / "other"
        write(other / KEYFILE, "")
        self.assertEqual(len(gsettings_hygiene.warnings(self.context(), self.backend(), home=other)), 1)
        self.assertEqual(gsettings_hygiene.warnings(self.context(), self.backend(), home=self.tmp / "empty"), [])

    def test_the_file_is_never_planned_for_removal_here(self) -> None:
        self.stray()
        self.assertEqual(gsettings_hygiene.build(self.context(), self.backend()), [])
        self.assertTrue((self.home / KEYFILE).is_file())

    def test_a_disabled_module_still_warns_and_an_enabled_one_owns_the_report(self) -> None:
        self.stray()
        write(self.repo / "modules/stray-gsettings-keyfile/module.toml", MODULE_TOML.format(enabled="false"))
        self.assertEqual(len(self.warnings()), 1)
        write(self.profile_root / "profile.toml", "[modules.stray-gsettings-keyfile]\nenabled = true\n")
        self.assertEqual(self.warnings(), [])


if __name__ == "__main__":
    unittest.main()
