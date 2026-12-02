"""claude-code-settings module against a scratch config dir: sets one key, keeps the rest, refuses what is not an object."""

import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))
sys.path.insert(0, str(MODULE))
sys.dont_write_bytecode = True

import claude_code_settings_lib as lib  # noqa: E402

from ubuntu_tweaks.manifest import load_manifest  # noqa: E402
from ubuntu_tweaks.module_script import EXIT_DRIFT, EXIT_NEEDS_MANUAL, EXIT_OK, NeedsManual, main  # noqa: E402

# Keys of the real file's shape, with values that are plainly not the owner's: the module must carry them through.
OTHER_KEYS = {
    "theme": "dark",
    "permissions": {"allow": ["Bash(ls:*)"], "deny": []},
    "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo é"}]}]},
}


class ClaudeCodeSettings(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.config_dir = self.root / ".claude"
        self.settings = self.config_dir / "settings.json"

    def module(self):
        return lib.ClaudeCodeSettings(self.config_dir)

    def write(self, text):
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(text)

    def read(self):
        return json.loads(self.settings.read_text())

    def test_a_missing_file_is_drift_and_apply_creates_it_with_only_the_key(self):
        self.assertFalse(self.module().findings()[0].ok)
        self.module().apply()
        self.assertEqual(self.read(), {"cleanupPeriodDays": 3650})
        self.assertTrue(self.settings.read_text().endswith("\n"))
        self.assertTrue(all(f.ok for f in self.module().findings()))

    def test_every_other_key_survives_in_value_and_order(self):
        self.write(json.dumps({**OTHER_KEYS, "cleanupPeriodDays": 30, "tui": "x"}, indent=2, ensure_ascii=False) + "\n")
        self.module().apply()
        after = self.read()
        self.assertEqual(after["cleanupPeriodDays"], 3650)
        self.assertEqual({k: v for k, v in after.items() if k != "cleanupPeriodDays"}, {**OTHER_KEYS, "tui": "x"})
        self.assertEqual(list(after), ["theme", "permissions", "hooks", "cleanupPeriodDays", "tui"])

    def test_an_absent_key_is_appended_to_the_existing_object(self):
        self.write(json.dumps(OTHER_KEYS, indent=2) + "\n")
        self.module().apply()
        self.assertEqual(self.read(), {**OTHER_KEYS, "cleanupPeriodDays": 3650})

    def test_a_second_apply_changes_nothing_and_plans_nothing(self):
        self.write(json.dumps(OTHER_KEYS, indent=4) + "\n")
        self.module().apply()
        first = self.settings.read_bytes()
        inode = self.settings.stat().st_ino
        self.module().apply()
        self.assertEqual(self.settings.read_bytes(), first)
        self.assertEqual(self.settings.stat().st_ino, inode, "an unchanged file is not even rewritten")
        self.assertEqual(self.module().plan(), [])

    def test_a_file_that_already_holds_the_value_is_left_byte_for_byte(self):
        text = '{ "cleanupPeriodDays":3650,\n"theme":"dark" }'
        self.write(text)
        self.assertTrue(all(f.ok for f in self.module().findings()))
        self.module().apply()
        self.assertEqual(self.settings.read_text(), text)

    def test_the_indent_and_final_newline_of_the_file_are_kept(self):
        self.write('{\n\t"theme": "dark"\n}')
        self.module().apply()
        self.assertEqual(self.settings.read_text(), '{\n\t"theme": "dark",\n\t"cleanupPeriodDays": 3650\n}')

    def test_wrong_values_are_drift_including_a_boolean_and_a_string(self):
        for value in (30, 36500, True, "3650", 3650.5, None):
            with self.subTest(value=value):
                self.write(json.dumps({"cleanupPeriodDays": value}))
                self.assertFalse(self.module().findings()[0].ok)
                self.module().apply()
                self.assertEqual(self.read(), {"cleanupPeriodDays": 3650})

    def test_malformed_json_is_refused_reported_and_left_untouched(self):
        broken = '{"theme": "dark", "hooks": {"x": [1, 2,}'
        self.write(broken)
        finding = self.module().findings()[0]
        self.assertFalse(finding.ok)
        self.assertTrue(finding.manual, "no installer run can fix a file the owner has to read")
        self.assertIn("line 1", finding.detail)
        with self.assertRaises(NeedsManual) as raised:
            self.module().apply()
        self.assertIn("not valid JSON", str(raised.exception))
        self.assertNotIn("dark", str(raised.exception), "the message names the position, never the content")
        self.assertEqual(self.settings.read_text(), broken)
        self.assertEqual(
            sorted(p.name for p in self.config_dir.iterdir()), ["settings.json"], "no temp file left behind"
        )

    def test_valid_json_that_is_not_an_object_is_refused(self):
        for text in ("[1, 2]", '"x"', "3650", "null"):
            with self.subTest(text=text):
                self.write(text)
                self.assertTrue(self.module().findings()[0].manual)
                with self.assertRaises(NeedsManual):
                    self.module().apply()
                self.assertEqual(self.settings.read_text(), text)

    def test_a_repeated_key_is_refused_because_rewriting_would_drop_one_value(self):
        text = '{"theme": "dark", "theme": "light"}'
        self.write(text)
        with self.assertRaises(NeedsManual):
            self.module().apply()
        self.assertEqual(self.settings.read_text(), text)

    def test_an_empty_file_counts_as_an_empty_object(self):
        self.write("  \n")
        self.module().apply()
        self.assertEqual(self.read(), {"cleanupPeriodDays": 3650})

    def test_a_symlinked_settings_file_outside_a_checkout_keeps_its_link_and_the_target_gets_the_key(self):
        target = self.root / "elsewhere/settings.json"
        target.parent.mkdir()
        target.write_text(json.dumps(OTHER_KEYS))
        self.config_dir.mkdir()
        self.settings.symlink_to(target)
        self.module().apply()
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(target.read_text()), {**OTHER_KEYS, "cleanupPeriodDays": 3650})

    def test_a_file_of_the_dotfiles_checkout_is_never_edited_the_key_is_a_manual_step(self):
        """An edit would dirty the tracked file and stop the dotfiles module from fast-forwarding."""
        target = self.root / "dotfiles/files/.claude/settings.json"
        target.parent.mkdir(parents=True)
        (self.root / "dotfiles/.git").mkdir()
        target.write_text(json.dumps(OTHER_KEYS))
        self.config_dir.mkdir()
        self.settings.symlink_to(target)
        self.assertTrue(any(f.manual and not f.ok for f in self.module().findings()))
        self.assertIn("commit", "\n".join(self.module().plan()))
        with self.assertRaises(NeedsManual):
            self.module().apply()
        self.assertEqual(json.loads(target.read_text()), OTHER_KEYS)
        target.write_text(json.dumps({**OTHER_KEYS, "cleanupPeriodDays": 3650}))
        self.assertEqual([f for f in self.module().findings() if not f.ok], [], "once the profile has the key it is satisfied")

    def test_a_config_directory_that_is_a_broken_link_is_a_manual_finding(self):
        self.config_dir.symlink_to(self.root / "unmounted-disk/claude")
        self.assertTrue(any(f.manual and not f.ok for f in self.module().findings()))
        with self.assertRaises(NeedsManual):
            self.module().apply()

    def test_a_link_to_nothing_is_a_manual_finding_and_creates_no_folders(self):
        target = self.root / "dotfiles/files/.claude/settings.json"
        self.config_dir.mkdir()
        self.settings.symlink_to(target)
        self.assertTrue(any(f.manual and not f.ok for f in self.module().findings()))
        with self.assertRaises(NeedsManual):
            self.module().apply()
        self.assertFalse(target.parent.exists())

    def test_the_mode_of_an_existing_file_is_kept_and_a_new_one_is_private_to_the_owner_group_readable(self):
        self.write("{}")
        self.settings.chmod(0o600)
        self.module().apply()
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        self.settings.unlink()
        self.module().apply()
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o644)

    def test_plan_says_what_changes_without_printing_other_keys(self):
        self.write(json.dumps({**OTHER_KEYS, "cleanupPeriodDays": 30}))
        text = "\n".join(self.module().plan())
        self.assertIn("cleanupPeriodDays", text)
        self.assertIn("30", text)
        self.assertIn("3650", text)
        self.assertNotIn("Bash", text)
        self.assertNotIn("dark", text)
        self.settings.unlink()
        self.assertIn("create", "\n".join(self.module().plan()))

    def test_plan_of_a_malformed_file_names_the_problem_instead_of_a_change(self):
        self.write("{")
        self.assertIn("not valid JSON", "\n".join(self.module().plan()))

    def test_the_cli_exit_codes_follow_the_checker_protocol(self):
        def run(command):
            out, err = io.StringIO(), io.StringIO()
            return main(self.module(), [command], out=out, err=err), out.getvalue()

        self.assertEqual(run("check")[0], EXIT_DRIFT)
        self.assertEqual(run("install")[0], EXIT_OK)
        self.assertEqual(run("check"), (EXIT_OK, ""))
        self.write("{")
        code, out = run("install")
        self.assertEqual(code, EXIT_NEEDS_MANUAL)
        self.assertTrue(out.startswith("needs manual:"))

    def test_manifest_declares_a_user_level_system_module(self):
        manifest = load_manifest(MODULE)
        self.assertEqual(manifest.source.kind, "system")
        self.assertFalse(manifest.source.root)
        self.assertEqual(manifest.source.check, ("claude-code-settings", "check"))
        self.assertEqual(manifest.source.install, ("claude-code-settings", "install"))
        self.assertEqual(manifest.source.preview, ("claude-code-settings", "plan"))
        self.assertTrue(manifest.manual)


class ScriptEntry(unittest.TestCase):
    def load(self):
        loader = importlib.machinery.SourceFileLoader(
            "claude_code_settings_script", str(MODULE / "claude-code-settings")
        )
        spec = importlib.util.spec_from_loader(loader.name, loader)
        script = importlib.util.module_from_spec(spec)
        loader.exec_module(script)
        return script

    def test_the_config_dir_is_claude_config_dir_else_dot_claude_in_the_home_of_the_user(self):
        script = self.load()
        home = Path("/home/alice")
        self.assertEqual(script.config_dir(home, {}), home / ".claude")
        self.assertEqual(script.config_dir(home, {"CLAUDE_CONFIG_DIR": "/srv/claude"}), Path("/srv/claude"))
        self.assertEqual(script.config_dir(home, {"CLAUDE_CONFIG_DIR": ""}), home / ".claude")

    def test_run_as_a_script_against_a_scratch_config_dir(self):
        """The account comes from the password database, never from $HOME, so the scratch dir is CLAUDE_CONFIG_DIR."""
        scratch = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        env = {"PATH": os.environ["PATH"], "CLAUDE_CONFIG_DIR": str(scratch / "claude")}
        script = [sys.executable, "-B", str(MODULE / "claude-code-settings")]
        check = lambda: subprocess.run([*script, "check"], env=env, capture_output=True, text=True)  # noqa: E731
        self.assertEqual(check().returncode, EXIT_DRIFT)
        installed = subprocess.run([*script, "install"], env=env, capture_output=True, text=True)
        self.assertEqual(installed.returncode, EXIT_OK, installed.stderr)
        self.assertEqual(json.loads((scratch / "claude/settings.json").read_text()), {"cleanupPeriodDays": 3650})
        self.assertEqual(check().returncode, EXIT_OK)


if __name__ == "__main__":
    unittest.main()
