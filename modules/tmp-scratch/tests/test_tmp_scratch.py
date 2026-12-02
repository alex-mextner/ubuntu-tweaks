"""tmp-scratch: staged scripts (TMP_SCRATCH_ROOT, real git), the live-mount logic with a fake mount, the manifest."""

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
from collections import namedtuple
from contextlib import redirect_stdout
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
SCRIPT = MODULE / "tmp-scratch"
sys.path.insert(0, str(MODULE.parents[1]))

from ubuntu_tweaks.manifest import load_manifest  # noqa: E402
from ubuntu_tweaks.module_script import ModuleError, NeedsManual  # noqa: E402
from ubuntu_tweaks.process import CommandResult, Process  # noqa: E402

loader = importlib.machinery.SourceFileLoader("tmp_scratch_script", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
script = importlib.util.module_from_spec(spec)
loader.exec_module(script)

GIB = 1024**3
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.org",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.org",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}
Stat = namedtuple("Stat", "f_blocks f_frsize f_bavail f_ffree f_files")


def git(repo, *argv):
    subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True, env={**os.environ, **GIT_ENV})


def make_clone(top, name, *, dirty=False, commits=1, remote=False, stash=False):
    """A repo under top/name; `remote` pushes it to a bare sibling so nothing is unpushed."""
    repo = top / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    for number in range(commits):
        (repo / f"f{number}").write_text("x")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", f"c{number}")
    if remote:
        bare = top.parent / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
        git(repo, "remote", "add", "origin", str(bare))
        git(repo, "push", "-q", "origin", "main")
    if stash:
        (repo / "f0").write_text("changed")
        git(repo, "stash")
    if dirty:
        (repo / "new").write_text("y")
    return repo


class Staged(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "tmp").mkdir()

    def run_script(self, command, **options):
        env = {
            **os.environ,
            **GIT_ENV,
            script.ROOT_ENV: str(self.root),
            "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps(options),
        }
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), command], env=env, capture_output=True, text=True, timeout=60
        )

    def text(self, relative):
        return (self.root / relative).read_text()


class Files(Staged):
    def test_install_writes_the_cap_and_one_age_rule_per_pattern(self):
        result = self.run_script("install")
        self.assertEqual(result.returncode, 0, result.stderr)
        drop_in = self.text(script.MOUNT_DROP_IN)
        self.assertIn("[Mount]\nOptions=mode=1777,strictatime,nosuid,nodev,size=8G,nr_inodes=200k,", drop_in)
        rules = [line for line in self.text(script.TMPFILES).splitlines() if not line.startswith("#")]
        self.assertEqual(
            rules,
            [
                "e /tmp/review-cli-omp-* - - - 1d",
                "e /tmp/bunx-* - - - 1d",
                "e /tmp/uv-* - - - 1d",
                "e /tmp/tmp* - - - 1d",
                "e /tmp/hyp* - - - 1d",
                "e /tmp/omp-sshots* - - - 1d",
            ],
        )

    def test_the_options_change_the_files(self):
        self.run_script("install", size="4G", max_inodes="100k", age="12h", patterns=["foo-*"])
        self.assertIn("size=4G,nr_inodes=100k", self.text(script.MOUNT_DROP_IN))
        self.assertIn("e /tmp/foo-* - - - 12h\n", self.text(script.TMPFILES))
        self.assertNotIn("bunx", self.text(script.TMPFILES))

    def test_check_install_check_and_idempotence(self):
        self.assertEqual(self.run_script("check").returncode, 3)
        self.assertEqual(self.run_script("install").returncode, 0)
        self.assertEqual(self.run_script("check").returncode, 0)
        self.assertIn("nothing to change", self.run_script("install").stdout)

    def test_a_drifted_age_rule_is_found_and_planned(self):
        self.run_script("install")
        path = self.root / script.TMPFILES
        path.write_text(path.read_text().replace("bunx-* - - - 1d", "bunx-* - - - 30d"))
        self.assertEqual(self.run_script("check").returncode, 3)
        plan = self.run_script("plan").stdout
        self.assertIn("-e /tmp/bunx-* - - - 30d", plan)
        self.assertIn("+e /tmp/bunx-* - - - 1d", plan)

    def test_bad_options_are_refused_and_nothing_is_written(self):
        for options in (
            {"size": "0G"},
            {"size": "50%"},
            {"size": 8},
            {"max_inodes": "lots"},
            {"age": "soon"},
            {"patterns": ["*"]},
            {"patterns": ["."]},
            {"patterns": [".."]},
            {"patterns": ["?*"]},
            {"age": "0s"},
            {"size": "010G"},
            {"max_inodes": "08k"},
            {"patterns": ["a b"]},
            {"patterns": ["../etc"]},
            {"patterns": "bunx-*"},
            {"bogus": 1},
        ):
            with self.subTest(options=options):
                self.assertEqual(self.run_script("install", **options).returncode, 1)
                self.assertFalse((self.root / script.TMPFILES).exists())

    def test_the_age_rules_are_valid_for_systemd_tmpfiles(self):
        """The real parser reads the rendered file and the clean pass finds the contents of an old scratch directory."""
        self.run_script("install", age="1s")
        scratch = self.root / "tmp/review-cli-omp-abc/sub"
        scratch.mkdir(parents=True)
        (scratch / "big").write_text("x")
        import time

        time.sleep(2.5)
        result = subprocess.run(
            ["systemd-tmpfiles", f"--root={self.root}", "--clean", "--dry-run", str(self.root / script.TMPFILES)],
            capture_output=True,
            text=True,
            env={**os.environ, "SYSTEMD_LOG_LEVEL": "debug"},
        )
        if "--dry-run" in result.stderr and "unrecognized" in result.stderr:
            self.skipTest("systemd-tmpfiles without --dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'Would remove "{scratch / "big"}"', result.stderr)


class UnsavedClones(Staged):
    def test_every_kind_of_unsaved_work_stops_the_install_and_nothing_is_written(self):
        top = self.root / "tmp"
        make_clone(top, "gb-clone-plug")  # one commit, no remote
        make_clone(top, "chunk-proof", remote=True, dirty=True)
        make_clone(top, "sbc-check", remote=True, stash=True)
        make_clone(top / "wrapper", "nested")  # depth 2
        result = self.run_script("install")
        self.assertEqual(result.returncode, 10, result.stderr)
        for name in ("gb-clone-plug", "chunk-proof", "sbc-check", "wrapper/nested"):
            self.assertIn(f"/tmp/{name}:", result.stdout)
        self.assertIn("1 commit(s) no remote has", result.stdout)
        self.assertIn("1 uncommitted file(s)", result.stdout)
        self.assertIn("1 stash entry", result.stdout)
        self.assertFalse((self.root / script.TMPFILES).exists())
        self.assertFalse((self.root / script.MOUNT_DROP_IN).exists())

    def test_a_pushed_clean_clone_does_not_block(self):
        make_clone(self.root / "tmp", "pushed", remote=True)
        self.assertEqual(self.run_script("install").returncode, 0)

    def test_the_plan_names_the_clones_and_check_stays_a_read_only_fact_check(self):
        make_clone(self.root / "tmp", "gb-clone-plug")
        self.assertIn("needs manual: git clones under /tmp", self.run_script("plan").stdout)
        self.assertEqual(self.run_script("check").returncode, 3)

    def test_a_bare_dot_git_directory_is_no_repository_and_blocks_nothing(self):
        (self.root / "tmp/broken/.git").mkdir(parents=True)
        self.assertEqual(self.run_script("install").returncode, 0)

    def test_commits_on_a_detached_head_count_as_unsaved(self):
        repo = make_clone(self.root / "tmp", "detached", remote=True)
        (repo / "g").write_text("z")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "only here")
        git(repo, "checkout", "-q", "--detach")
        git(repo, "branch", "-q", "-D", "main")
        result = self.run_script("install")
        self.assertEqual(result.returncode, 10)
        self.assertIn("commit(s) no remote has", result.stdout)

    def test_a_clean_filter_from_the_repository_config_is_not_run(self):
        repo = make_clone(self.root / "tmp", "filtered", remote=True)
        marker = self.root / "filter-ran"
        (repo / ".gitattributes").write_text("* filter=x\n")
        git(repo, "config", "filter.x.clean", f"touch {marker}; cat")
        (repo / "f0").write_text("changed so that git must hash it again")
        self.run_script("plan")
        self.assertFalse(marker.exists())

    def test_a_repository_config_cannot_make_the_scan_run_a_program(self):
        repo = make_clone(self.root / "tmp", "planted", remote=True)
        marker = self.root / "ran"
        git(repo, "config", "core.fsmonitor", f"touch {marker}; echo")
        (repo / "new").write_text("y")
        self.run_script("plan")
        self.assertFalse(marker.exists())

    def test_a_clean_machine_is_not_blocked_by_clones(self):
        self.run_script("install")
        make_clone(self.root / "tmp", "gb-clone-plug")
        again = self.run_script("install")
        self.assertEqual(again.returncode, 0)
        self.assertIn("nothing to change", again.stdout)


class FakeMount(Process):
    """A /tmp tmpfs of a given size: `mount -o remount,size=…,nr_inodes=… /tmp` changes it."""

    def __init__(self, size, inodes, used, used_inodes=1000, fstype="tmpfs", fragment=None, dropins=""):
        self.size, self.inodes, self.used, self.used_inodes, self.fstype = size, inodes, used, used_inodes, fstype
        self.fragment = fragment or "/usr/lib/systemd/system/tmp.mount"
        self.dropins = dropins
        self.executed = []

    def stat(self):
        free = self.size - self.used
        return Stat(self.size // 4096, 4096, free // 4096, self.inodes - self.used_inodes, self.inodes)

    def query(self, argv, *, timeout=60.0, cwd=None):
        if argv[0] == "findmnt":
            return CommandResult(0, self.fstype + "\n", "")
        if argv[:3] == ["systemctl", "show", "-P"]:
            return CommandResult(0, (self.fragment if argv[3] == "FragmentPath" else self.dropins) + "\n", "")
        return CommandResult(0, "", "")

    def execute(self, argv, **_):
        self.executed.append(list(argv))
        if argv[0] == "mount":
            options = dict(part.partition("=")[::2] for part in argv[2].split(",")[1:])
            self.size = script._count("size", options["size"])[1]
            self.inodes = script._count("max_inodes", options["nr_inodes"])[1]


class Live(Staged):
    def module(self, machine):
        class Module(script.TmpScratch):
            def _live_tmpfs(self):
                return machine.stat() if machine.fstype == "tmpfs" else None

        return Module(self.root, script.Options({}), machine, is_root=True, staged=False)

    def apply(self, module):
        with redirect_stdout(io.StringIO()) as out:
            module.apply()
        return out.getvalue()

    def test_a_tmpfs_that_fits_is_remounted_with_the_cap_after_a_daemon_reload(self):
        machine = FakeMount(16 * GIB, 1048576, used=2 * GIB)
        module = self.module(machine)
        self.assertEqual(module.findings()[-1].ok, False)
        self.assertIn("mount -o remount,size=8G,nr_inodes=200k /tmp", "\n".join(module.plan()))
        output = self.apply(module)
        self.assertEqual(
            machine.executed,
            [["systemctl", "daemon-reload"], ["mount", "-o", "remount,size=8G,nr_inodes=200k", "/tmp"]],
        )
        self.assertIn("/tmp is now capped at 8G", output)
        self.assertTrue(all(f.ok for f in self.module(machine).findings()))

    def test_a_tmpfs_below_the_cap_is_never_raised(self):
        machine = FakeMount(2 * GIB, 100000, used=1)
        self.assertEqual(self.apply(self.module(machine)).count("remount"), 0)
        self.assertEqual([c for c in machine.executed if c[0] == "mount"], [])

    def test_a_tmp_mount_that_is_not_the_stock_unit_gets_no_drop_in(self):
        cases = (
            {"fragment": "/run/systemd/generator/tmp.mount"},  # from /etc/fstab
            {"fragment": "/dev/null"},  # masked
            {"dropins": "/etc/systemd/system/tmp.mount.d/override.conf"},
        )
        for case in cases:
            with self.subTest(case=case):
                machine = FakeMount(31 * GIB, 1048576, used=1 * GIB, **case)
                self.assertIn("no tmp.mount cap is written", "\n".join(self.module(machine).plan()))
                self.apply(self.module(machine))
                self.assertFalse((self.root / script.MOUNT_DROP_IN).exists())
                self.assertTrue((self.root / script.TMPFILES).exists())
                self.assertEqual([c for c in machine.executed if c[0] in ("mount", "systemctl")], [])
                (self.root / script.TMPFILES).unlink()

    def test_a_capped_machine_runs_nothing(self):
        machine = FakeMount(8 * GIB, 204800, used=1 * GIB)
        self.apply(self.module(machine))
        machine.executed.clear()
        self.assertIn("nothing to change", self.apply(self.module(machine)))
        self.assertEqual(machine.executed, [])

    def test_a_clean_files_machine_with_a_wrong_mount_is_remounted_without_a_reload(self):
        machine = FakeMount(16 * GIB, 1048576, used=1 * GIB)
        self.apply(self.module(machine))
        machine.size, machine.inodes = 16 * GIB, 1048576  # a reboot that lost the remount
        machine.executed.clear()
        self.apply(self.module(machine))
        self.assertEqual(machine.executed, [["mount", "-o", "remount,size=8G,nr_inodes=200k", "/tmp"]])

    def test_a_tmpfs_holding_more_than_the_cap_gets_the_files_and_then_needs_manual(self):
        machine = FakeMount(31 * GIB, 1048576, used=9 * GIB)
        module = self.module(machine)
        finding = module.findings()[-1]
        self.assertTrue(finding.manual)
        self.assertIn("above the cap", finding.detail)
        with self.assertRaisesRegex(NeedsManual, "free /tmp, then run apply again"):
            self.apply(module)
        self.assertTrue((self.root / script.MOUNT_DROP_IN).exists())  # the cap is in place for the next boot
        self.assertNotIn(["mount", "-o", "remount,size=8G,nr_inodes=200k", "/tmp"], machine.executed)

    def test_too_many_inodes_count_as_full_too(self):
        machine = FakeMount(31 * GIB, 1048576, used=1 * GIB, used_inodes=250000)
        self.assertTrue(self.module(machine).findings()[-1].manual)

    def test_a_disk_tmp_has_no_cap_to_apply(self):
        machine = FakeMount(0, 0, 0, fstype="ext4")
        self.apply(self.module(machine))
        self.assertEqual(machine.executed, [["systemctl", "daemon-reload"]])
        self.assertEqual(len(self.module(machine).findings()), 2)

    def test_a_remount_that_does_not_take_is_an_error(self):
        machine = FakeMount(16 * GIB, 1048576, used=1 * GIB)
        machine.execute = lambda argv, **_: machine.executed.append(list(argv))
        with self.assertRaisesRegex(ModuleError, "did not apply the cap"):
            self.apply(self.module(machine))


class Caps(unittest.TestCase):
    def test_the_cap_never_exceeds_half_of_the_memory(self):
        small = script.Options({}, ram_bytes=4 * 1024**3)
        self.assertEqual(small.size_bytes, 2 * 1024**3)
        self.assertEqual(script.Options({}, ram_bytes=64 * 1024**3).size, "8G")

    def test_a_size_that_is_no_multiple_of_a_page_is_rounded_up(self):
        self.assertEqual(script.Options({"size": "10K"}).size_bytes, 12288)


class Manifest(unittest.TestCase):
    def test_enabled_script_executable_and_tracked(self):
        manifest = load_manifest(MODULE)
        self.assertTrue(manifest.enabled)
        self.assertTrue(os.access(SCRIPT, os.X_OK))
        self.assertTrue(any(rule.coverage.value == "tracked" for rule in manifest.coverage))


if __name__ == "__main__":
    unittest.main()
