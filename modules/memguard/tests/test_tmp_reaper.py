"""tmp-reaper: candidate selection against a scratch root (never the real /tmp) and the
swap-hygiene-v2 unit/sysctl contents.

Needs Python >= 3.13 (mmap trackfd=False, so the mmap-only hold really has no fd).
Run: python3 -B -m unittest discover -s modules/memguard/tests
"""

import mmap
import os
import re
import stat
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MODULE = os.path.dirname(HERE)
REAPER = os.path.join(MODULE, "tmp-reaper")
HEADER = "# installed by ubuntu-tweaks/memguard"
HOUR = 3600


def _age(path, seconds):
    t = time.time() - seconds
    os.utime(path, (t, t))


class ReaperBox(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tmp-reaper-test-")
        self.addCleanup(subprocess.run, ["rm", "-rf", "--", self.root])

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def stale_dir(self, name, age=3 * HOUR):
        d = self.path(name)
        os.mkdir(d)
        f = os.path.join(d, "payload")
        with open(f, "w") as fh:
            fh.write("x" * 100)
        _age(f, age)
        _age(d, age)
        return d

    def stale_file(self, name, age=3 * HOUR):
        f = self.path(name)
        with open(f, "w") as fh:
            fh.write("y" * 50)
        _age(f, age)
        return f

    def run_reaper(self, *args, root=None, **extra_env):
        env = dict(
            os.environ,
            TMP_REAPER_ROOT=root or self.root,
            TMP_REAPER_UID=str(os.getuid()),
            TMP_REAPER_HOURS="1",
            **extra_env,
        )
        return subprocess.run([REAPER, *args], env=env, capture_output=True, text=True, timeout=60)

    def listed(self, out):
        """{entry: bytes} from the dry-run lines; the summary line is excluded."""
        found = {}
        for line in out.splitlines():
            m = re.match(r"^\s*(\d+)\s\s(/.+)$", line)
            if m:
                found[m.group(2)] = int(m.group(1))
        return found

    def apparent(self, path):
        """Bytes the reaper reports: st_size of every non-directory in the tree (what deleting frees
        on tmpfs). Not `du -sb`: GNU du adds directory st_size, uutils du does not."""
        paths = [path]
        for dirpath, dirnames, filenames in os.walk(path):
            paths += [os.path.join(dirpath, n) for n in dirnames + filenames]
        sizes = (os.lstat(p) for p in paths)
        return sum(st.st_size for st in sizes if not stat.S_ISDIR(st.st_mode))


class DryRunSelection(ReaperBox):
    def test_lists_exactly_the_stale_entries(self):
        a = self.stale_dir("stale-a")
        b = self.stale_file("stale-b")
        self.stale_dir("fresh", age=600)
        self.stale_file("fresh-file", age=0)
        r = self.run_reaper("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.listed(r.stdout), {a: self.apparent(a), b: self.apparent(b)})
        self.assertEqual(self.apparent(a), 100)  # the payload only; stale-a's directory inode is not counted
        self.assertIn("tmp-reaper: dry-run: would delete 2 entries", r.stdout)
        self.assertIn(f"(idle > 1h) under {self.root}", r.stdout)
        self.assertTrue(os.path.exists(a))
        self.assertTrue(os.path.exists(b))

    def test_skip_list_names_are_never_candidates(self):
        for name in ("tmux-1000", ".omp-x", "omp-run", "memguard-y", "hang-z", "dbus-q"):
            self.stale_dir(name)
        r = self.run_reaper("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.listed(r.stdout), {})
        self.assertIn("would delete 0 entries, 0 bytes", r.stdout)

    def test_open_file_keeps_the_entry(self):
        held = self.stale_dir("held")
        mapped = self.stale_dir("mapped")
        fd = os.open(os.path.join(held, "payload"), os.O_RDONLY)
        mfd = os.open(os.path.join(mapped, "payload"), os.O_RDONLY)
        mm = mmap.mmap(mfd, 0, prot=mmap.PROT_READ, trackfd=False)  # no dup fd kept by mmap
        os.close(mfd)  # mapped but no fd anywhere: only map_files sees it
        self.assertNotIn(
            os.path.join(mapped, "payload"),
            [
                os.readlink(f"/proc/self/fd/{n}")
                for n in os.listdir("/proc/self/fd")
                if os.path.exists(f"/proc/self/fd/{n}")
            ],
        )
        _age(os.path.join(mapped, "payload"), 3 * HOUR)  # mmap() itself refreshes atime
        try:
            r = self.run_reaper("--dry-run")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.listed(r.stdout), {})
        finally:
            os.close(fd)
            mm.close()
        r = self.run_reaper("--dry-run")
        self.assertEqual(set(self.listed(r.stdout)), {held, mapped})

    @unittest.skipUnless(os.getuid() == 0, "chown to another uid needs root")
    def test_other_uid_inode_keeps_the_tree(self):
        d = self.stale_dir("foreign")
        os.chown(os.path.join(d, "payload"), os.getuid() + 1, -1)
        _age(d, 3 * HOUR)
        r = self.run_reaper("--dry-run")
        self.assertEqual(self.listed(r.stdout), {})

    def test_dir_atime_is_ignored(self):
        d = self.stale_dir("listed")
        old = time.time() - 3 * HOUR
        os.utime(d, (time.time(), old))  # atime now, mtime stale
        r = self.run_reaper("--dry-run")
        self.assertEqual(set(self.listed(r.stdout)), {d})

    def test_lock_files_are_kept(self):
        for name in ("3d-cli-heavy.lock", "heavy-run.lock", "build.lock"):
            self.stale_file(name)
        self.stale_dir("scratch.lock")
        plain = self.stale_file("lockfile")  # the keep is a .lock suffix, not a substring
        r = self.run_reaper("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(self.listed(r.stdout)), {plain})

    def test_in_use_match_is_anchored(self):
        # an open /other/<root>/build/x contains "<root>/build/" as a substring but is not below it
        build = self.stale_dir("build")
        other = tempfile.mkdtemp(prefix="tmp-reaper-other-")
        self.addCleanup(subprocess.run, ["rm", "-rf", "--", other])
        decoy_dir = os.path.join(other, self.root.lstrip("/"), "build")
        os.makedirs(decoy_dir)
        fd = os.open(os.path.join(decoy_dir, "x"), os.O_CREAT | os.O_RDWR)
        self.addCleanup(os.close, fd)
        r = self.run_reaper("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(self.listed(r.stdout)), {build})

    def test_trailing_slash_root_lists_the_same_paths(self):
        a = self.stale_dir("stale-a")
        held = self.stale_dir("held")
        fd = os.open(os.path.join(held, "payload"), os.O_RDONLY)
        self.addCleanup(os.close, fd)
        r = self.run_reaper("--dry-run", root=self.root + "/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(self.listed(r.stdout)), {a})
        self.assertIn(f"under {self.root}\n", r.stdout)

    @unittest.skipIf(os.getuid() == 0, "root reads any directory; the keep is for owner bits")
    def test_unreadable_subdir_is_kept_and_run_continues(self):
        # the pre-fix script aborted here (du partial failure under pipefail -> "N\n0" -> set -e)
        opaque = self.stale_dir("opaque")
        sub = os.path.join(opaque, "sub")
        os.mkdir(sub)
        with open(os.path.join(sub, "f"), "w") as fh:
            fh.write("z")
        _age(sub, 3 * HOUR)
        _age(opaque, 3 * HOUR)
        os.chmod(sub, 0)
        self.addCleanup(os.chmod, sub, 0o700)
        other = self.stale_file("stale-b")
        r = self.run_reaper("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(self.listed(r.stdout)), {other})
        self.assertIn("would delete 1 entries", r.stdout)

    @unittest.skipUnless(os.getuid() == 0, "bind mount needs root")
    def test_submount_below_entry_is_kept(self):
        # same-filesystem bind mount: the device number does not change, only the mount table knows
        d = self.stale_dir("with-mount")
        mnt = os.path.join(d, "mnt")
        os.mkdir(mnt)
        src = tempfile.mkdtemp(prefix="tmp-reaper-src-", dir=os.path.dirname(self.root))
        self.addCleanup(subprocess.run, ["rm", "-rf", "--", src])
        keep = os.path.join(src, "precious")
        with open(keep, "w") as fh:
            fh.write("do not delete")
        m = subprocess.run(["mount", "--bind", src, mnt], capture_output=True, text=True)
        if m.returncode != 0 and ("permission" in m.stderr.lower() or "not permitted" in m.stderr.lower()):
            self.skipTest(f"no mount capability: {m.stderr.strip()}")  # root in a container
        self.assertEqual(m.returncode, 0, m.stderr)
        self.addCleanup(subprocess.call, ["umount", mnt])
        for p in (keep, mnt, d):
            _age(p, 3 * HOUR)
        other = self.stale_file("stale-b")
        r = self.run_reaper("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(self.listed(r.stdout)), {other})
        r = self.run_reaper()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(keep))
        self.assertTrue(os.path.exists(d))
        self.assertFalse(os.path.exists(other))

    def test_tab_in_name_is_kept_and_does_not_alias_a_sibling(self):
        tabbed = self.stale_dir("x\t")
        plain = self.stale_dir("x")
        fresh_tabbed = self.stale_dir("fresh\t")
        self.stale_dir("fresh", age=600)
        r = self.run_reaper("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(self.listed(r.stdout)), {plain})
        r = self.run_reaper()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(plain))
        for kept in (tabbed, fresh_tabbed, self.path("fresh")):
            self.assertTrue(os.path.exists(kept), kept)


class Arguments(ReaperBox):
    def test_unknown_args_exit_2_without_deleting(self):
        a = self.stale_dir("stale-a")
        for argv in (["--help"], ["-n"], ["--dry-run=1"], ["--dry-run", "extra"], ["/"]):
            r = self.run_reaper(*argv)
            self.assertEqual(r.returncode, 2, argv)
            self.assertEqual(r.stdout, "", argv)
            self.assertIn("usage: tmp-reaper [--dry-run]", r.stderr)
            self.assertTrue(os.path.exists(a), argv)


class RealRun(ReaperBox):
    def test_real_run_deletes_only_candidates(self):
        a = self.stale_dir("stale-a")
        b = self.stale_file("stale-b")
        fresh = self.stale_dir("fresh", age=600)
        kept = self.stale_dir("tmux-1000")
        r = self.run_reaper()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(a))
        self.assertFalse(os.path.exists(b))
        self.assertTrue(os.path.exists(fresh))
        self.assertTrue(os.path.exists(kept))
        self.assertIn("tmp-reaper: deleted 2 entries", r.stdout)
        self.assertEqual(self.listed(r.stdout), {})

    def test_file_opened_or_written_after_selection_is_kept(self):
        late = self.stale_dir("late")  # the hook leaves a process holding late/payload open
        touched = self.stale_dir("touched")  # the hook appends to touched/payload and closes it
        gone = self.stale_dir("gone")
        aux = tempfile.mkdtemp(prefix="tmp-reaper-hook-")
        self.addCleanup(subprocess.run, ["rm", "-rf", "--", aux])
        pidfile = os.path.join(aux, "holder.pid")
        hook = os.path.join(aux, "hook.sh")
        with open(hook, "w") as fh:
            fh.write(
                f'#!/bin/sh\nsleep 30 3<"{os.path.join(late, "payload")}" >/dev/null 2>&1 </dev/null &\n'
                f'echo $! >"{pidfile}"\n'
                f'echo more >>"{os.path.join(touched, "payload")}"\n'
            )
        os.chmod(hook, 0o755)

        def stop_holder():
            with open(pidfile) as fh:
                os.kill(int(fh.read()), 15)

        self.addCleanup(stop_holder)
        r = self.run_reaper(TMP_REAPER_AFTER_SELECT=hook)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(late))
        self.assertTrue(os.path.exists(touched))
        self.assertFalse(os.path.exists(gone))
        self.assertIn("tmp-reaper: deleted 1 entries", r.stdout)

    def test_after_select_seam_is_ignored_under_systemd(self):
        """The seam ships with the file to /usr/local/sbin: under the unit (JOURNAL_STREAM set)
        an inherited TMP_REAPER_AFTER_SELECT must run nothing."""
        self.stale_dir("stale-a")
        aux = tempfile.mkdtemp(prefix="tmp-reaper-hook-")
        self.addCleanup(subprocess.run, ["rm", "-rf", "--", aux])
        marker = os.path.join(aux, "ran")
        hook = os.path.join(aux, "hook.sh")
        with open(hook, "w") as fh:
            fh.write(f'#!/bin/sh\ntouch "{marker}"\n')
        os.chmod(hook, 0o755)
        r = self.run_reaper("--dry-run", TMP_REAPER_AFTER_SELECT=hook, JOURNAL_STREAM="9:12345")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(marker), "the seam ran under systemd")
        self.assertIn("would delete 1 entries", r.stdout)
        r = self.run_reaper("--dry-run", TMP_REAPER_AFTER_SELECT=hook)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(marker), "the seam is live outside systemd")

    def test_summary_journaled_once(self):
        bindir = tempfile.mkdtemp(prefix="tmp-reaper-bin-")
        self.addCleanup(subprocess.run, ["rm", "-rf", "--", bindir])
        calls = os.path.join(bindir, "calls")
        with open(os.path.join(bindir, "logger"), "w") as fh:
            fh.write(f'#!/bin/sh\necho "$@" >>"{calls}"\n')
        os.chmod(os.path.join(bindir, "logger"), 0o755)
        path = bindir + os.pathsep + os.environ["PATH"]
        self.stale_file("stale-a")
        r = self.run_reaper(PATH=path, JOURNAL_STREAM="9:12345")  # as under systemd
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("tmp-reaper: deleted 1 entries", r.stdout)
        self.assertFalse(os.path.exists(calls), "stdout is the journal: no second logger line")
        self.stale_file("stale-b")
        env = {k: v for k, v in os.environ.items() if k != "JOURNAL_STREAM"}
        r = subprocess.run(
            [REAPER],
            env=dict(env, PATH=path, TMP_REAPER_ROOT=self.root, TMP_REAPER_UID=str(os.getuid()), TMP_REAPER_HOURS="1"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(calls) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("-t tmp-reaper -- deleted 1 entries", lines[0])


class UnitsAndSysctl(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(MODULE, name)) as fh:
            return fh.read()

    def test_units_and_sysctl_contents(self):
        timer = self.read("tmp-reaper.timer")
        self.assertIn("OnActiveSec=30min\n", timer)
        self.assertIn("OnUnitActiveSec=6h\n", timer)
        self.assertIn("AccuracySec=5min\n", timer)
        directives = [line for line in timer.splitlines() if not line.startswith("#")]
        self.assertFalse(any(line.startswith("OnBootSec=") for line in directives), directives)
        service = self.read("tmp-reaper.service")
        self.assertIn("Type=oneshot\n", service)
        self.assertIn("ExecStart=/usr/local/sbin/tmp-reaper\n", service)
        self.assertIn("Nice=10\n", service)
        self.assertIn("IOSchedulingClass=idle\n", service)
        sysctl = self.read("93-memguard-reclaim.sysctl.conf")
        self.assertIn("vm.watermark_boost_factor = 0", sysctl.splitlines())
        for name in (
            "tmp-reaper",
            "tmp-reaper.service",
            "tmp-reaper.timer",
            "93-memguard-reclaim.sysctl.conf",
        ):
            lines = self.read(name).splitlines()
            first = lines[1] if lines[0].startswith("#!") else lines[0]
            self.assertTrue(first.startswith(HEADER), f"{name}: {first!r}")
        reaper = self.read("tmp-reaper")
        self.assertNotIn("kill", reaper)  # R5: deletes files, never signals
        self.assertIn("rm -rf --one-file-system -- ", reaper)


if __name__ == "__main__":
    unittest.main()
