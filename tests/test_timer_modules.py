"""``auto-dark`` and ``autoupdate``: planned by ``apply`` / ``init`` out of the box, at user level, configured by the profile.

The modules' own behaviour is tested in ``modules/<name>/tests``; this is the engine's side: the real manifests, on by
default, one root-free ``system-module`` action each, the profile's options handed to the installer and a profile that
switches one off.
"""

import json
import shutil
from collections.abc import Sequence
from pathlib import Path

from tests.util import TempDirCase, write
from ubuntu_tweaks.actions import Phase
from ubuntu_tweaks.context import REPO_ROOT, Context
from ubuntu_tweaks.manifest import discover_modules
from ubuntu_tweaks.planners import system_modules
from ubuntu_tweaks.process import CommandResult, FakeProcess
from ubuntu_tweaks.profile import Profile
from ubuntu_tweaks.settings import FakeBackend

MODULES = ("auto-dark", "autoupdate")


class Drifting(FakeProcess):
    """Every module checker reports drift (3), as on a machine where nothing is installed yet."""

    def query(self, argv: Sequence[str], *, timeout: float = 60.0, cwd: Path | None = None) -> CommandResult:
        self.queries.append(tuple(argv))
        return CommandResult(3, "", "") if argv[-1] == "check" else CommandResult(0, "", "")


class TimerModulesPlanned(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp / "repo"
        for name in MODULES:
            shutil.copytree(REPO_ROOT / "modules" / name, self.repo / "modules" / name)
        self.profile = Profile(self.tmp / "profile", "home")
        self.profile.root.mkdir()
        self.runner = Drifting()

    def actions(self) -> dict[str, system_modules.SystemModuleAction]:
        built = system_modules.build(Context(self.repo, self.profile), FakeBackend(), process=self.runner)
        return {action.scope: action for action in built}

    def test_both_are_on_by_default_and_need_no_root(self) -> None:
        actions = self.actions()
        self.assertEqual(sorted(actions), list(MODULES))
        for name, action in actions.items():
            with self.subTest(module=name):
                self.assertFalse(action.needs_root)
                self.assertEqual((action.kind, action.phase), ("system-module", Phase.SYSTEM))
                self.assertFalse(action.check())

    def test_the_preview_names_each_installer(self) -> None:
        actions = self.actions()
        self.assertIn("modules/auto-dark/auto-dark install", actions["auto-dark"].describe())
        self.assertIn("modules/autoupdate/autoupdate install", actions["autoupdate"].describe())

    def test_the_profile_options_reach_the_installer_as_json(self) -> None:
        write(
            self.profile.profile_toml,
            '[modules.autoupdate]\nchannel = "main"\nmode = "notify"\n'
            '[modules.auto-dark]\nschedule = "manual"\ndark_from = "21:00"\n',
        )
        actions = self.actions()
        for action in actions.values():
            action.check()
        carried = [
            json.loads(part.partition("=")[2])
            for call in self.runner.queries
            for part in call
            if part.startswith("UBUNTU_TWEAK_MODULE_CONFIG=")
        ]
        self.assertIn({"channel": "main", "mode": "notify"}, carried)
        self.assertIn({"schedule": "manual", "dark_from": "21:00"}, carried)
        self.assertEqual(sorted(actions), list(MODULES))

    def test_a_machine_can_stop_managing_one(self) -> None:
        write(self.profile.machine_toml, "[modules.auto-dark]\nenabled = false\n")
        self.assertEqual(sorted(self.actions()), ["autoupdate"])

    def test_orders_follow_thumbnailers_and_autoheal(self) -> None:
        orders = {manifest.name: manifest.order for manifest in discover_modules(REPO_ROOT / "modules")}
        self.assertGreater(orders["auto-dark"], orders["thumbnailers"])
        self.assertGreater(orders["autoupdate"], orders["autoheal"])
