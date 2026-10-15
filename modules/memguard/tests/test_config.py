"""memguard_config: the daemon's memguard.toml over DEFAULTS, user overrides, rendering.

Run: python3 -B -m unittest discover -s modules/memguard/tests
"""

import os
import subprocess
import sys
import tempfile
import tomllib
import unittest

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, MODULE)
import memguard_swap as ms  # noqa: E402
from memguard_config import DEFAULTS, ConfigError, load_config, merge_overrides, render  # noqa: E402


def toml_file(text):
    f = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
    f.write(text)
    f.close()
    return f.name


class Defaults(unittest.TestCase):
    def test_defaults_match_spec(self):
        self.assertEqual(DEFAULTS["warn"]["low_avail_pct"], 25)
        self.assertEqual(DEFAULTS["critical"]["psi_full_avg10"], 20)
        self.assertEqual(DEFAULTS["warn"]["repeat_cooldown_s"], 900)
        self.assertEqual(DEFAULTS["daemon"]["interval_s"], 2)
        self.assertEqual(DEFAULTS["warn"]["swap_blame_gb"], 0.5)
        self.assertEqual(DEFAULTS["warn"]["repeat_delta_gb"], 1)
        self.assertEqual(DEFAULTS["warn"]["kill_min_gb"], 0.5)
        self.assertEqual(DEFAULTS["critical"]["avail_pct"], 10)
        self.assertEqual(DEFAULTS["daemon"]["log"], "/var/log/memguard/memguard.log")
        self.assertIs(DEFAULTS["swap"], ms.DEFAULTS)
        self.assertEqual(list(DEFAULTS), ["daemon", "warn", "critical", "swap"])

    def test_missing_file_is_defaults(self):
        self.assertEqual(load_config("/nonexistent"), DEFAULTS)

    def test_missing_file_returns_fresh_copy(self):
        cfg = load_config("/nonexistent")
        self.assertIsNot(cfg, DEFAULTS)
        cfg["warn"]["low_avail_pct"] = 1
        cfg["swap"]["drain_min_used_gb"] = 1.0
        cfg["daemon"] = {}
        self.assertEqual(DEFAULTS["warn"]["low_avail_pct"], 25)
        self.assertEqual(ms.DEFAULTS["drain_min_used_gb"], 4.0)
        self.assertEqual(DEFAULTS["daemon"]["interval_s"], 2)
        cfg["swap"]["heavy_locks"].clear()
        self.assertEqual(ms.DEFAULTS["heavy_locks"], ["/tmp/3d-cli-heavy.lock"])
        self.assertEqual(ms.load_config("/nonexistent")["heavy_locks"], ["/tmp/3d-cli-heavy.lock"])
        self.assertEqual(load_config("/nonexistent")["swap"]["heavy_locks"], ["/tmp/3d-cli-heavy.lock"])

    def test_layout_covers_every_default_key(self):
        import memguard_config

        self.assertEqual(set(memguard_config.LAYOUT), set(DEFAULTS))
        for name, (_, _, rows) in memguard_config.LAYOUT.items():
            self.assertEqual({k for k, _ in rows if not k.startswith("#")}, set(DEFAULTS[name]), name)
        self.assertEqual(set(tomllib.loads(render(DEFAULTS))["swap"]), set(ms.DEFAULTS))

    def test_known_sections_validated_by_memguard_swap_apply_section(self):
        with self.assertRaisesRegex(ValueError, r"unknown \[warn\] key 'nope'"):
            ms.apply_section(DEFAULTS["warn"], {"nope": 1}, "x", "warn")
        self.assertEqual(
            ms.apply_section(
                DEFAULTS["warn"], {"growth_gb": 5}, "x", "warn", base={**DEFAULTS["warn"], "top_abs_gb": 9}
            ),
            {**DEFAULTS["warn"], "growth_gb": 5, "top_abs_gb": 9},
        )

    def test_shipped_toml_equals_defaults(self):
        self.assertEqual(load_config(os.path.join(MODULE, "memguard.toml")), DEFAULTS)
        with open(os.path.join(MODULE, "memguard.toml")) as f:
            text = f.read()
        self.assertEqual(text, render(DEFAULTS))
        self.assertTrue(text.startswith("# installed by ubuntu-tweaks/memguard -> /etc/memguard/memguard.toml\n"))

    def test_wrong_type_raises(self):
        path = toml_file('[critical]\navail_pct = "ten"\n')
        with self.assertRaises(ConfigError) as cm:
            load_config(path)
        self.assertEqual(cm.exception.key, "critical.avail_pct")
        self.assertIn("critical.avail_pct", str(cm.exception))
        # bool is not a number, a float is not an int-only field's problem (ints and floats mix)
        with self.assertRaises(ConfigError):
            load_config(toml_file("[daemon]\ninterval_s = true\n"))
        self.assertEqual(load_config(toml_file("[daemon]\ninterval_s = 2.5\n"))["daemon"]["interval_s"], 2.5)
        with self.assertRaises(ConfigError) as cm:
            load_config(toml_file("[warn]\nlow_avail_pt = 25\n"))
        self.assertEqual(cm.exception.key, "warn.low_avail_pt")
        with self.assertRaises(ConfigError):
            load_config(toml_file("warn = 1\n"))
        with self.assertRaises(ConfigError) as cm:
            load_config(toml_file('[swap]\n"" = 1\n'))
        self.assertEqual(cm.exception.key, "swap.")

    def test_known_key_override_and_unknown_section_kept(self):
        cfg = load_config(toml_file("[warn]\nlow_avail_pct = 20\n[extra]\nx = 1\n"))
        self.assertEqual(cfg["warn"]["low_avail_pct"], 20)
        self.assertEqual(cfg["warn"]["top_share_pct"], 30)
        self.assertEqual(cfg["extra"], {"x": 1})
        self.assertEqual(cfg["swap"], ms.DEFAULTS)
        self.assertEqual(DEFAULTS["warn"]["low_avail_pct"], 25)  # DEFAULTS untouched

    def test_swap_section_validated_by_memguard_swap(self):
        with self.assertRaises(ConfigError) as cm:
            load_config(toml_file("[swap]\nbogus = 1\n"))
        self.assertEqual(cm.exception.key, "swap.bogus")
        cfg = load_config(toml_file("[swap]\ndrain_min_used_gb = 6.0\n"))
        self.assertEqual(cfg["swap"]["drain_min_used_gb"], 6.0)
        self.assertEqual(cfg["swap"]["drain_headroom_gb"], 8.0)
        self.assertEqual(ms.DEFAULTS["drain_min_used_gb"], 4.0)  # not mutated

    def test_user_override_wins(self):
        user = "[modules.memguard.config.critical]\navail_pct = 12\n[modules.other]\ny = 2\n"
        cfg = merge_overrides(DEFAULTS, user)
        self.assertEqual(cfg["critical"]["avail_pct"], 12)
        self.assertEqual(cfg["critical"]["psi_full_avg10"], 20)
        self.assertEqual(cfg["warn"], DEFAULTS["warn"])
        self.assertEqual(DEFAULTS["critical"]["avail_pct"], 10)
        self.assertEqual(merge_overrides(DEFAULTS, "[modules.other]\ny = 2\n"), DEFAULTS)
        with self.assertRaises(ConfigError) as cm:
            merge_overrides(DEFAULTS, "[modules.memguard.config.swap]\nbogus = 1\n")
        self.assertEqual(cm.exception.key, "swap.bogus")
        with self.assertRaises(ConfigError):
            merge_overrides(DEFAULTS, '[modules.memguard.config.warn]\ngrowth_gb = "4"\n')

    def test_render_round_trips(self):
        base = toml_file('[warn]\nlow_avail_pct = 20\n[swap]\nheavy_locks = []\n[extra]\nx = 1\ns = "a\\"b"\n')
        cfg = merge_overrides(load_config(base), "[modules.memguard.config.critical]\navail_pct = 12\n")
        self.assertEqual(tomllib.loads(render(cfg)), cfg)
        self.assertEqual(tomllib.loads(render(DEFAULTS)), DEFAULTS)
        odd = {**DEFAULTS, "extra.section": {"a.b": 1, "with space": True, "t": {"x.y": [1.5, "z"]}}}
        self.assertEqual(tomllib.loads(render(odd)), odd)
        dated = merge_overrides(
            DEFAULTS,
            "[modules.memguard.config.extra]\nd = 2026-10-15\n"
            "dt = 2026-10-15T10:20:30.5+02:00\nlocal = 2026-10-15T10:20:30\nt = 10:20:30\n",
        )
        self.assertEqual(tomllib.loads(render(dated)), dated)
        loose = merge_overrides(
            load_config(toml_file("flag = true\n[[extra]]\nx = 1\n[[extra]]\nx = 2\n")),
            "[modules.memguard.config.warn]\ngrowth_gb = 5\n",
        )
        self.assertEqual((loose["extra"], loose["flag"]), ([{"x": 1}, {"x": 2}], True))
        self.assertEqual(loose["warn"]["growth_gb"], 5)
        self.assertEqual(tomllib.loads(render(loose)), loose)
        ugly = {
            **DEFAULTS,
            "swap": {**ms.DEFAULTS, "heavy_locks": ["/tmp/a\x7fb", "tab\there", 'q"\\']},
            "🚀": {"ключ": "значение\x01\n"},
        }
        self.assertEqual(tomllib.loads(render(ugly)), ugly)


class Cli(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", os.path.join(MODULE, "memguard_config.py"), *args], capture_output=True, text=True
        )

    def test_render_and_get(self):
        base = toml_file("[warn]\nlow_avail_pct = 20\n")
        user = toml_file("[modules.memguard.config.critical]\navail_pct = 12\n")
        r = self.run_cli("--render", base, "--user-config", user)
        self.assertEqual(r.returncode, 0, r.stderr)
        rendered = tomllib.loads(r.stdout)
        self.assertEqual(rendered["warn"]["low_avail_pct"], 20)
        self.assertEqual(rendered["critical"]["avail_pct"], 12)
        self.assertEqual(rendered["swap"], ms.DEFAULTS)
        r = self.run_cli("--config", base, "--user-config", user, "--get", "critical.avail_pct")
        self.assertEqual((r.returncode, r.stdout), (0, "12\n"))
        r = self.run_cli("--config", base, "--get", "swap.user")
        self.assertEqual((r.returncode, r.stdout), (0, "ultra\n"))
        r = self.run_cli("--config", base, "--get", "swap.heavy_locks")
        self.assertEqual((r.returncode, r.stdout), (0, "/tmp/3d-cli-heavy.lock\n"))
        r = self.run_cli("--config", toml_file("[extra]\nflag = true\nn = 2.5\n"), "--get", "extra.flag")
        self.assertEqual((r.returncode, r.stdout), (0, "true\n"))
        r = self.run_cli("--config", toml_file("[extra]\nflag = true\nn = 2.5\n"), "--get", "extra.n")
        self.assertEqual((r.returncode, r.stdout), (0, "2.5\n"))
        r = self.run_cli("--config", base, "--get", "nope.key")
        self.assertEqual(r.returncode, 2)
        r = self.run_cli("--render", toml_file('[critical]\navail_pct = "ten"\n'))
        self.assertEqual(r.returncode, 1)
        self.assertIn("critical.avail_pct", r.stderr)


if __name__ == "__main__":
    unittest.main()
