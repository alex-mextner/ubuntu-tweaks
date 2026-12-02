"""chrome-userns-apparmor against a staged root (CHROME_USERNS_ROOT) with a fake apparmor_parser in the staged sbin."""

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
SCRIPT = MODULE / "chrome-userns-apparmor"
BINARY = "/home/alice/.local/opt/google-chrome/opt/google/chrome/chrome"
PROFILE = "etc/apparmor.d/ubuntu-tweaks-chrome-userns"
STAMP = "etc/ubuntu-tweaks/chrome-userns-apparmor.sha256"

FAKE_PARSER = """\
#!/usr/bin/python3 -B
import os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("apparmor_parser " + " ".join(args) + "\\n")
if args[:2] == ["-Q", "-K"]:
    if os.environ.get("FAKE_PARSER_EXIT"):
        sys.exit(int(os.environ["FAKE_PARSER_EXIT"]))
    if os.environ.get("FAKE_PARSER_REJECT"):
        sys.stderr.write("AppArmor parser error for " + args[2] + " at line 7: syntax error\\n")
        sys.exit(1)
    sys.exit(0)
if args[0] == "-r" and os.environ.get("FAKE_LOAD_FAIL"):
    sys.stderr.write("Cache read/write disabled: interface file missing\\nPermission denied\\n")
    sys.exit(1)
"""


def load_script():
    loader = importlib.machinery.SourceFileLoader("chrome_userns_apparmor", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module  # dataclasses resolve string annotations through sys.modules
    loader.exec_module(module)
    return module


class Staged(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / "root"
        self.log = self.tmp / "log"
        self.log.write_text("")
        self.env_extra = {}
        self.write("sys/module/apparmor/parameters/enabled", "Y\n")
        self.write("proc/sys/kernel/apparmor_restrict_unprivileged_userns", "1\n")
        self.write("usr/sbin/apparmor_parser", FAKE_PARSER, 0o755)

    def write(self, relative, text, mode=0o644):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(mode)

    def run_script(self, command, **options):
        options.setdefault("binary", BINARY)
        env = {
            **os.environ,
            "CHROME_USERNS_ROOT": str(self.root),
            "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps(options),
            "FAKE_LOG": str(self.log),
            **self.env_extra,
        }
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), command], env=env, capture_output=True, text=True, timeout=60
        )

    def calls(self):
        return self.log.read_text().splitlines()

    def read(self, relative):
        return (self.root / relative).read_text()

    def install(self, **options):
        result = self.run_script("install", **options)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result


class Converge(Staged):
    def test_fresh_machine_drifts_then_install_converges(self):
        before = self.run_script("check")
        self.assertEqual(before.returncode, 3)
        self.assertIn("holds the declared profile: missing", before.stdout)
        self.assertIn("is loaded", before.stdout)
        result = self.install()
        self.assertIn("loaded profile ubuntu-tweaks-chrome-userns", result.stdout)
        text = self.read(PROFILE)
        self.assertIn(f'profile ubuntu-tweaks-chrome-userns "{BINARY}" flags=(unconfined) {{', text)
        self.assertIn("abi <abi/4.0>,", text)
        self.assertIn("  userns,\n", text)
        self.assertNotIn(
            "exec_path", text
        )  # unconfined already allows it; Ubuntu's stock chrome profile has no such rule
        self.assertIn("include if exists <local/ubuntu-tweaks-chrome-userns>", text)
        self.assertEqual(self.run_script("check").returncode, 0)
        self.assertEqual(oct((self.root / PROFILE).stat().st_mode & 0o777), "0o644")

    def test_load_uses_the_parser_with_replace_and_validates_first(self):
        self.install()
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertRegex(calls[0], r"^apparmor_parser -Q -K [^ ]+/ubuntu-tweaks-chrome-userns$")  # full compile, no -N
        self.assertEqual(calls[1], f"apparmor_parser -r {self.root / PROFILE}")

    def test_stamp_is_sha256sum_format_of_the_profile_text(self):
        self.install()
        digest = hashlib.sha256(self.read(PROFILE).encode()).hexdigest()
        self.assertEqual(self.read(STAMP), f"{digest}  /{PROFILE}\n")

    def test_second_install_changes_nothing_and_never_calls_the_parser(self):
        self.install()
        self.log.write_text("")
        result = self.install()
        self.assertIn("nothing to change", result.stdout)
        self.assertEqual(self.calls(), [])

    def test_the_sysctl_file_is_never_touched(self):
        path = self.root / "proc/sys/kernel/apparmor_restrict_unprivileged_userns"
        self.install()
        self.assertEqual(path.read_text(), "1\n")
        status = self.run_script("status")
        self.assertIn(
            "kernel.apparmor_restrict_unprivileged_userns is left as the system has it: currently 1", status.stdout
        )
        self.assertEqual(status.returncode, 0)

    def test_sysctl_fact_is_informational_when_it_is_already_off(self):
        self.write("proc/sys/kernel/apparmor_restrict_unprivileged_userns", "0\n")
        self.install()
        self.assertEqual(self.run_script("check").returncode, 0)


class Drift(Staged):
    def test_edited_profile_is_drift_and_install_restores_it_with_a_backup_only_for_foreign_files(self):
        self.install()
        original = self.read(PROFILE)
        self.write(PROFILE, original + "  # hand edit\n")
        self.assertEqual(self.run_script("check").returncode, 3)
        self.install()
        self.assertEqual(self.read(PROFILE), original)
        # a managed file is replaced without a backup
        self.assertFalse((self.root / "var/backups").exists())

    def test_foreign_file_of_that_name_is_backed_up(self):
        self.write(PROFILE, "profile mine /x {\n}\n")
        self.install()
        backups = list(
            (self.root / "var/backups/ubuntu-tweaks/chrome-userns-apparmor").glob("*/ubuntu-tweaks-chrome-userns")
        )
        self.assertEqual([b.read_text() for b in backups], ["profile mine /x {\n}\n"])

    def test_missing_stamp_with_matching_file_reloads_without_rewriting(self):
        self.install()
        (self.root / STAMP).unlink()
        self.assertEqual(self.run_script("check").returncode, 3)
        self.log.write_text("")
        result = self.install()
        self.assertNotIn("wrote", result.stdout)
        self.assertEqual(self.calls(), [f"apparmor_parser -r {self.root / PROFILE}"])
        self.assertEqual(self.run_script("check").returncode, 0)

    def test_stamp_of_another_profile_text_does_not_vouch(self):
        self.install()
        self.assertEqual(self.run_script("check", binary="/home/alice/other/chrome").returncode, 3)

    def test_changed_binary_rewrites_and_reloads(self):
        self.install()
        self.log.write_text("")
        self.install(binary="/opt/chrome-copy/chrome")
        self.assertIn('"/opt/chrome-copy/chrome"', self.read(PROFILE))
        self.assertEqual(len(self.calls()), 2)

    def test_root_view_requires_the_kernel_list_to_name_the_profile(self):
        self.install()
        self.write("sys/kernel/security/apparmor/profiles", "unrelated (enforce)\n")
        check = self.run_script("check")
        self.assertEqual(check.returncode, 3)
        self.assertIn("the kernel's profile list does not name it", check.stdout)
        self.write("sys/kernel/security/apparmor/profiles", "ubuntu-tweaks-chrome-userns (unconfined)\n")
        self.assertEqual(self.run_script("check").returncode, 0)

    def test_unreadable_kernel_list_falls_back_to_the_stamp(self):
        self.install()
        self.write("sys/kernel/security/apparmor/profiles", "", 0o000)
        if os.geteuid() == 0:
            self.skipTest("root can read a mode-000 file")
        status = self.run_script("status")
        self.assertEqual(status.returncode, 0)
        self.assertIn("vouched by the install stamp (the kernel list is root-only)", status.stdout)


class Plan(Staged):
    def test_plan_shows_the_diff_the_load_and_the_untouched_sysctl_and_writes_nothing(self):
        before = sorted(str(p) for p in self.root.rglob("*"))
        result = self.run_script("plan")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"  write /{PROFILE}\n", result.stdout)
        self.assertIn(f"    +++ /{PROFILE}\n", result.stdout)
        self.assertIn(f'    +profile ubuntu-tweaks-chrome-userns "{BINARY}" flags=(unconfined) {{\n', result.stdout)
        self.assertIn(f"  apparmor_parser -r /{PROFILE}\n", result.stdout)
        self.assertIn("is not touched", result.stdout)
        self.assertEqual(sorted(str(p) for p in self.root.rglob("*")), before)
        self.assertEqual(self.calls(), [])

    def test_plan_of_a_foreign_file_mentions_the_backup(self):
        self.write(PROFILE, "profile mine /x {\n}\n")
        self.assertIn(
            f"  back up /{PROFILE} to /var/backups/ubuntu-tweaks/chrome-userns-apparmor/",
            self.run_script("plan").stdout,
        )

    def test_plan_after_install_is_nothing_to_change(self):
        self.install()
        self.assertEqual(self.run_script("plan").stdout, "nothing to change\n")

    def test_plan_with_only_the_stamp_missing_skips_the_write(self):
        self.install()
        (self.root / STAMP).unlink()
        plan = self.run_script("plan").stdout
        self.assertNotIn("+++", plan)
        self.assertIn("apparmor_parser -r", plan)

    def test_dry_run_alias(self):
        self.assertEqual(self.run_script("--dry-run").stdout, self.run_script("plan").stdout)


class Refusals(Staged):
    def test_binary_with_apparmor_special_characters_is_exit_1_and_writes_nothing(self):
        for bad in (
            "/home/a/chro*me",
            "/home/a/chrome?",
            "/home/a/[x]/chrome",
            "/home/a/{x,y}/chrome",
            "/home/a/^chrome",
            '/home/a/"chrome',
            "/home/a/chrome\nuserns,",
            "/home/a/ch\\rome",
        ):
            for command in ("check", "plan", "install"):
                result = self.run_script(command, binary=bad)
                self.assertEqual(result.returncode, 1, (bad, command, result.stdout))
                self.assertIn("special to AppArmor", result.stderr)
        self.assertFalse((self.root / PROFILE).exists())
        self.assertEqual(self.calls(), [])

    def test_bad_options_exit_1(self):
        for options in (
            {"binary": 3},
            {"binary": ""},
            {"binary": "relative/chrome"},
            {"binary": "/a/../chrome"},
            {"binary": "/a//chrome"},
            {"binary": "/a/chrome/"},
            {"surprise": True},
        ):
            result = self.run_script("check", **options)
            self.assertEqual(result.returncode, 1, options)
            self.assertIn("chrome-userns-apparmor:", result.stderr)

    def test_bad_config_json_exits_1(self):
        env = {**os.environ, "CHROME_USERNS_ROOT": str(self.root), "UBUNTU_TWEAK_MODULE_CONFIG": "[1]"}
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "check"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)

    def test_a_space_in_the_path_is_quoted_not_refused(self):
        self.install(binary="/home/a b/chrome")
        self.assertIn('"/home/a b/chrome" flags=(unconfined)', self.read(PROFILE))

    def test_usage_error(self):
        env = {**os.environ, "CHROME_USERNS_ROOT": str(self.root)}
        result = subprocess.run([sys.executable, "-B", str(SCRIPT), "bogus"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)


class Home(unittest.TestCase):
    def test_tilde_is_the_given_home_not_root_s(self):
        module = load_script()
        self.assertEqual(module.parse_options({}, Path("/home/alice")).binary, BINARY)
        self.assertEqual(
            module.parse_options({"binary": "~/opt/chrome"}, Path("/home/alice")).binary, "/home/alice/opt/chrome"
        )

    def test_default_resolves_through_the_account_database_not_the_HOME_variable(self):
        if os.geteuid() == 0:
            self.skipTest("as root the account database's home is /root")
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "HOME": "/root", "CHROME_USERNS_ROOT": tmp, "UBUNTU_TWEAK_MODULE_CONFIG": "{}"}
            env.pop("SUDO_USER", None)
            result = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "status"], env=env, capture_output=True, text=True
            )
        home = pwd.getpwuid(os.geteuid()).pw_dir
        self.assertIn(f"{home}/.local/opt/google-chrome/opt/google/chrome/chrome is the attach path", result.stdout)
        self.assertNotIn("/root/", result.stdout)


class NeedsManual(Staged):
    def run_manual(self, expect):
        install = self.run_script("install")
        self.assertEqual(install.returncode, 10, install.stderr + install.stdout)
        self.assertIn(expect, install.stdout)
        self.assertFalse((self.root / PROFILE).exists())
        self.assertFalse((self.root / STAMP).exists())
        check = self.run_script("check")
        self.assertEqual(check.returncode, 3)
        self.assertIn("manual", check.stdout)
        self.assertIn("needs manual", self.run_script("plan").stdout)

    def test_missing_parser(self):
        (self.root / "usr/sbin/apparmor_parser").unlink()
        self.run_manual("apparmor_parser is not installed")

    def test_apparmor_not_enabled(self):
        self.write("sys/module/apparmor/parameters/enabled", "N\n")
        self.run_manual("AppArmor is not enabled")

    def test_symlinked_binary(self):
        target = self.root / BINARY.lstrip("/")
        target.parent.mkdir(parents=True)
        real = self.tmp / "real-chrome"
        real.write_text("")
        target.symlink_to(real)
        self.run_manual("a symlink on the way")

    def test_symlinked_parent_directory_names_the_real_path(self):
        real_parent = self.root / "opt/chrome-real"
        real_parent.mkdir(parents=True)
        (real_parent / "chrome").write_text("")
        link = self.root / "home/alice/chrome-link"
        link.parent.mkdir(parents=True)
        link.symlink_to(real_parent)
        result = self.run_script("install", binary="/home/alice/chrome-link/chrome", accept_user_writable_binary=True)
        self.assertEqual(result.returncode, 10, result.stderr + result.stdout)
        self.assertIn("resolves to /opt/chrome-real/chrome", result.stdout)
        self.assertIn("set `binary` to /opt/chrome-real/chrome", result.stdout)
        self.assertFalse((self.root / PROFILE).exists())
        accept = {"binary": "/opt/chrome-real/chrome", "accept_user_writable_binary": True}
        self.assertEqual(self.run_script("check", **accept).returncode, 3)
        self.install(**accept)
        self.assertEqual(self.run_script("check", **accept).returncode, 0)

    def test_binary_under_a_world_writable_directory_is_refused(self):
        shared = self.root / "srv/shared"
        shared.mkdir(parents=True)
        shared.chmod(0o777)
        self.addCleanup(shared.chmod, 0o755)
        result = self.run_script("install", binary="/srv/shared/chrome")
        self.assertEqual(result.returncode, 10, result.stderr + result.stdout)
        self.assertIn("/srv/shared is writable by everyone", result.stdout)
        self.assertFalse((self.root / PROFILE).exists())
        self.assertFalse((self.root / STAMP).exists())
        self.assertEqual(self.run_script("check", binary="/srv/shared/chrome").returncode, 3)
        self.assertIn("needs manual", self.run_script("plan", binary="/srv/shared/chrome").stdout)

    def test_binary_under_a_scratch_directory_is_exit_1_before_anything_is_read(self):
        for bad in (
            "/tmp/chrome",
            "/var/tmp/x/chrome",
            "/dev/shm/chrome",
            "//tmp/chrome",
            "///var/tmp/chrome",
            "//dev/shm/x",
        ):
            for command in ("check", "plan", "install"):
                result = self.run_script(command, binary=bad)
                self.assertEqual(result.returncode, 1, (bad, command, result.stdout))
                self.assertIn("everyone can write to", result.stderr)
        self.assertFalse((self.root / PROFILE).exists())
        self.assertEqual(self.calls(), [])
        # a sibling whose name merely starts with /tmp is fine
        self.assertEqual(self.run_script("check", binary="/tmpfs/chrome").returncode, 3)

    def test_absent_binary_is_not_a_blocker(self):
        self.install()
        self.assertIn("not there yet", self.run_script("status").stdout)


class Warnings(Staged):
    """The grant follows the path, so a path non-root can write is needs-manual until the option accepts that risk;
    accepted, it is reported and never fails a check."""

    ACCEPT = {"accept_user_writable_binary": True}

    def exe(self, mode, binary=BINARY):
        path = self.root / binary.lstrip("/")
        path.parent.mkdir(parents=True)
        path.write_text("")
        path.chmod(mode)
        return path

    def test_user_writable_binary_is_needs_manual_without_the_opt_in(self):
        self.exe(0o775)  # group-writable: non-root writable whoever runs the test
        install = self.run_script("install")
        self.assertEqual(install.returncode, 10, install.stderr + install.stdout)
        for text in (
            "any code running as that user can place an executable there and get unprivileged user namespaces",
            "kernel.apparmor_restrict_unprivileged_userns=1 defends",
            "accept_user_writable_binary = true",
            "a copy only root can write",
        ):
            self.assertIn(text, install.stdout)
        self.assertFalse((self.root / PROFILE).exists())
        self.assertFalse((self.root / STAMP).exists())
        self.assertEqual(self.calls(), [])
        check = self.run_script("check")
        self.assertEqual(check.returncode, 3)
        self.assertIn(f"manual  {BINARY} cannot be replaced by a non-root user", check.stdout)
        self.assertIn("needs manual: the grant follows", self.run_script("plan").stdout)

    def test_accepted_writable_binary_warns_in_status_and_plan_but_check_stays_green(self):
        self.exe(0o775)
        self.install(**self.ACCEPT)
        check = self.run_script("check", **self.ACCEPT)
        self.assertEqual((check.returncode, check.stdout), (0, ""))
        status = self.run_script("status", **self.ACCEPT)
        self.assertIn(
            f"ok      {BINARY} is the attach path: WARNING: the grant follows whatever executable sits at {BINARY}",
            status.stdout,
        )
        self.assertIn("accepted: accept_user_writable_binary = true", status.stdout)
        plan = self.run_script("plan", **self.ACCEPT)
        self.assertTrue(plan.stdout.startswith("nothing to change\n  warning: the grant follows"), plan.stdout)

    def test_plan_of_a_changing_machine_ends_with_the_warning(self):
        self.exe(0o775)
        lines = self.run_script("plan", **self.ACCEPT).stdout.splitlines()
        self.assertIn("  the sysctl kernel.apparmor_restrict_unprivileged_userns is not touched", lines)
        self.assertTrue(lines[-1].startswith("  warning: the grant follows"), lines[-1])

    def test_user_owned_binary_needs_the_opt_in(self):
        if os.geteuid() == 0:
            self.skipTest("a root-owned staged tree has no non-root owner")
        self.exe(0o755)
        self.assertEqual(self.run_script("install").returncode, 10)
        self.assertIn("WARNING", self.run_script("status", **self.ACCEPT).stdout)

    def test_the_opt_in_must_be_a_boolean(self):
        for value in ("yes", 1, None):
            result = self.run_script("check", accept_user_writable_binary=value)
            self.assertEqual(result.returncode, 1, value)
            self.assertIn("accept_user_writable_binary must be true or false", result.stderr)

    def test_no_warning_and_no_block_for_a_binary_that_is_not_there(self):
        status = self.run_script("status")
        self.assertNotIn("WARNING", status.stdout)
        self.assertIn("not there yet", status.stdout)

    def test_world_writable_binary_file_blocks_even_with_the_opt_in(self):
        path = self.exe(0o777, "/opt/chrome-copy/chrome")
        self.addCleanup(path.chmod, 0o755)
        for options in ({}, self.ACCEPT):
            result = self.run_script("install", binary="/opt/chrome-copy/chrome", **options)
            self.assertEqual(result.returncode, 10, result.stderr + result.stdout)
            self.assertIn("/opt/chrome-copy/chrome is writable by everyone", result.stdout)
        self.assertFalse((self.root / PROFILE).exists())
        self.assertEqual(self.run_script("check", binary="/opt/chrome-copy/chrome", **self.ACCEPT).returncode, 3)

    def test_group_writable_binary_names_the_group_members(self):
        module = load_script()
        module.group_members = lambda gid, uid: "devs (bob, carol)"
        path = self.exe(0o775, "/opt/chrome-copy/chrome")
        self.assertTrue(path.is_file())
        options = module.Options("/opt/chrome-copy/chrome", True)
        result = module.ChromeUsernsApparmor(self.root, options, None, is_root=False).inspect()
        self.assertIn(
            "/opt/chrome-copy/chrome is group-writable: any member of group devs (bob, carol)", result.warnings[0]
        )
        blocked = module.ChromeUsernsApparmor(
            self.root, module.Options("/opt/chrome-copy/chrome", False), None, is_root=False
        ).inspect()
        self.assertIn("any member of group devs (bob, carol)", blocked.blocked)

    def test_a_private_or_unknown_group_adds_no_note(self):
        module = load_script()
        self.assertEqual(module.group_members(2**31 - 2, os.getuid()), "")


class Failures(Staged):
    def test_parser_rejection_writes_nothing(self):
        self.env_extra = {"FAKE_PARSER_REJECT": "1"}
        result = self.run_script("install")
        self.assertEqual(result.returncode, 1)
        self.assertIn("rejects the profile (1), nothing written", result.stderr)
        self.assertFalse((self.root / PROFILE).exists())
        self.assertFalse((self.root / STAMP).exists())

    def test_a_parser_that_cannot_run_is_an_error_not_a_skipped_check(self):
        for code in ("126", "127", "2"):
            self.env_extra = {"FAKE_PARSER_EXIT": code}
            result = self.run_script("install")
            self.assertEqual(result.returncode, 1, code)
            self.assertIn(f"rejects the profile ({code}), nothing written", result.stderr)
            self.assertFalse((self.root / PROFILE).exists())
            self.assertFalse((self.root / STAMP).exists())

    def test_failed_load_leaves_no_stamp_so_check_still_drifts(self):
        self.env_extra = {"FAKE_LOAD_FAIL": "1"}
        result = self.run_script("install")
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed (1): Permission denied", result.stderr)
        self.assertTrue((self.root / PROFILE).is_file())
        self.assertFalse((self.root / STAMP).exists())
        self.assertEqual(self.run_script("check").returncode, 3)
        self.env_extra = {}
        self.install()
        self.assertEqual(self.run_script("check").returncode, 0)


if __name__ == "__main__":
    unittest.main()
