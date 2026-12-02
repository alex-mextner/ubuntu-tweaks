"""``[[coverage_claim]]``: a module names the item ids its current options make it write, and they count as tracked.

Pure reads of manifests and the merged profile options: no machine is scanned and PyGObject is not needed.
"""

import unittest
from pathlib import Path

from tests.util import TempDirCase, write
from ubuntu_tweaks import profile_check
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.coverage import Coverage, Item
from ubuntu_tweaks.coverage_rules import load_rules
from ubuntu_tweaks.errors import ConfigError
from ubuntu_tweaks.manifest import parse_manifest
from ubuntu_tweaks.process import FakeProcess
from ubuntu_tweaks.profile import Profile

APT = """description = "apt"
[source]
kind = "builtin"
[[coverage_claim]]
option = "sources"
match = ["etc:/etc/apt/sources.list.d/{name}.sources"]
defaults = { enabled = true }
when = ["enabled"]
[[coverage_claim]]
option = "sources"
match = ["etc:/etc/apt/preferences.d/{name}"]
defaults = { enabled = true }
when = ["enabled", "pin"]
"""
DOCKER = """description = "docker"
[source]
kind = "builtin"
[[coverage_claim]]
match = ["etc:/etc/systemd/system/{slice}.slice"]
defaults = { slice = "docker-limited" }
when_any = ["memory_high", "memory_max", "memory_swap_max"]
"""


class ClaimCase(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.profile = Profile(self.tmp / "profile", "box")
        self.ctx = Context(self.repo, self.profile)
        write(self.repo / "modules/apt-sources/module.toml", APT)
        write(self.repo / "modules/docker-daemon/module.toml", DOCKER)

    def options(self, text: str) -> None:
        write(self.profile.root / "machines/box/machine.toml", text)

    def tracked(self, *ids: str) -> dict[str, str]:
        """``id -> owner`` for the ids a module claims."""
        rules = load_rules(self.ctx)
        found: dict[str, str] = {}
        for item_id in ids:
            rule = rules.classify(Item("etc", item_id, "file"))
            if rule is not None and rule.coverage is Coverage.TRACKED:
                found[item_id] = rule.owner
        return found


class ExpansionTests(ClaimCase):
    SOURCES = "etc:/etc/apt/sources.list.d/{}.sources"
    PIN = "etc:/etc/apt/preferences.d/{}"

    def test_each_enabled_source_claims_its_file_and_a_declared_pin_claims_its_pin_file(self) -> None:
        self.options(
            '[modules.apt-sources.sources.mozilla]\nenabled = true\npin = "Package: *"\n'
            "[modules.apt-sources.sources.tailscale]\nenabled = true\n"
        )
        ids = [
            self.SOURCES.format("mozilla"),
            self.SOURCES.format("tailscale"),
            self.PIN.format("mozilla"),
            self.PIN.format("tailscale"),
            self.SOURCES.format("other"),
        ]
        self.assertEqual(
            self.tracked(*ids),
            {ids[0]: "apt-sources", ids[1]: "apt-sources", ids[2]: "apt-sources"},
        )

    def test_a_source_without_enabled_counts_as_enabled_and_a_disabled_one_claims_nothing(self) -> None:
        self.options(
            "[modules.apt-sources.sources.kept]\n"
            '[modules.apt-sources.sources.dropped]\nenabled = false\npin = "Package: *"\n'
        )
        ids = [self.SOURCES.format("kept"), self.SOURCES.format("dropped"), self.PIN.format("dropped")]
        self.assertEqual(self.tracked(*ids), {ids[0]: "apt-sources"})

    def test_a_list_of_sources_names_the_files_by_their_name_field(self) -> None:
        self.options('[modules.apt-sources]\nsources = [{ name = "first" }, { name = "second", enabled = false }]\n')
        ids = [self.SOURCES.format("first"), self.SOURCES.format("second")]
        self.assertEqual(self.tracked(*ids), {ids[0]: "apt-sources"})

    def test_switching_a_source_off_or_the_module_off_drops_the_claim(self) -> None:
        item = self.SOURCES.format("mozilla")
        self.options("[modules.apt-sources.sources.mozilla]\nenabled = true\n")
        self.assertEqual(self.tracked(item), {item: "apt-sources"})
        self.options("[modules.apt-sources.sources.mozilla]\nenabled = false\n")
        self.assertEqual(self.tracked(item), {})
        self.options("[modules.apt-sources]\nenabled = false\n[modules.apt-sources.sources.mozilla]\nenabled = true\n")
        self.assertEqual(self.tracked(item), {})

    def test_the_slice_is_claimed_under_its_default_or_chosen_name_only_while_a_limit_is_set(self) -> None:
        default = "etc:/etc/systemd/system/docker-limited.slice"
        chosen = "etc:/etc/systemd/system/containers.slice"
        self.options('[modules.docker-daemon]\nmemory_max = "32G"\n')
        self.assertEqual(self.tracked(default, chosen), {default: "docker-daemon"})
        self.options('[modules.docker-daemon]\nslice = "containers"\nmemory_swap_max = "4G"\n')
        self.assertEqual(self.tracked(default, chosen), {chosen: "docker-daemon"})
        self.options("[modules.docker-daemon]\nnvidia_runtime = true\n")
        self.assertEqual(self.tracked(default, chosen), {})

    def test_a_value_that_would_widen_the_glob_claims_nothing(self) -> None:
        self.options(
            '[modules.apt-sources]\nsources = [{ name = "*" }, { name = "a b" }, { name = "x/../y" }, { name = "ok" }]\n'
        )
        self.assertEqual(
            self.tracked(self.SOURCES.format("ok"), self.SOURCES.format("*")),
            {self.SOURCES.format("ok"): "apt-sources"},
        )
        self.assertEqual(self.tracked("etc:/etc/apt/sources.list.d/other.sources"), {})

    def test_the_profile_can_still_override_a_claim(self) -> None:
        item = self.SOURCES.format("mozilla")
        self.options("[modules.apt-sources.sources.mozilla]\nenabled = true\n")
        write(
            self.profile.root / "coverage.toml",
            f'[[coverage]]\nmatch = ["{item}"]\nclass = "excluded"\nreason = "mine"\n',
        )
        self.assertEqual(self.tracked(item), {})


class ParseTests(unittest.TestCase):
    def parse(self, claim: str) -> None:
        text = f'description = "x"\n[source]\nkind = "builtin"\n[[coverage_claim]]\n{claim}'
        parse_manifest("m", text, Path("/nowhere/m"))

    def test_a_claim_needs_a_non_empty_match_list(self) -> None:
        with self.assertRaisesRegex(ConfigError, "'match' must be a non-empty list"):
            self.parse('option = "sources"\n')
        with self.assertRaisesRegex(ConfigError, "'match' must be a non-empty list"):
            self.parse("match = []\n")

    def test_unknown_keys_are_refused_naming_the_allowed_ones(self) -> None:
        with self.assertRaisesRegex(
            ConfigError, r"unknown key\(s\) class; allowed: match, option, defaults, when, when_any"
        ):
            self.parse('match = ["etc:/etc/x"]\nclass = "tracked"\n')

    def test_a_placeholder_must_be_well_formed_and_name_does_not_exist_without_option(self) -> None:
        with self.assertRaisesRegex(ConfigError, "placeholder"):
            self.parse('match = ["etc:/etc/{Bad Key}"]\n')
        with self.assertRaisesRegex(ConfigError, r"\{name\} needs 'option'"):
            self.parse('match = ["etc:/etc/apt/{name}"]\n')

    def test_conditions_and_defaults_have_the_right_shapes(self) -> None:
        with self.assertRaisesRegex(ConfigError, "'when' must be a list of option names"):
            self.parse('match = ["etc:/etc/x"]\nwhen = "pin"\n')
        with self.assertRaisesRegex(ConfigError, "'defaults' must be a table"):
            self.parse('match = ["etc:/etc/x"]\ndefaults = ["a"]\n')

    def test_a_valid_claim_parses(self) -> None:
        self.parse('match = ["etc:/etc/x/{name}"]\noption = "sources"\nwhen = ["enabled"]\n')


class CheckProfileTests(ClaimCase):
    def test_a_claim_pattern_that_can_never_match_is_a_problem_naming_the_module(self) -> None:
        write(
            self.repo / "modules/bad/module.toml",
            'description = "x"\n[source]\nkind = "builtin"\n[[coverage_claim]]\nmatch = ["~/x/{slice}"]\n',
        )
        problems = list(profile_check.check(self.ctx, online=False, process=FakeProcess()).problems)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("module bad [[coverage_claim]] #1", problems[0])

    def test_the_shipped_claims_pass_the_gate(self) -> None:
        self.assertEqual(profile_check.check(self.ctx, online=False, process=FakeProcess()).problems, ())


if __name__ == "__main__":
    unittest.main()
