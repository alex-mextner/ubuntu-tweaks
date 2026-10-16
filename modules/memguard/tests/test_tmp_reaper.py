"""tmp-reaper: candidate selection against a scratch root (never the real /tmp) and the
swap-hygiene-v2 unit/sysctl contents.

Run: python3 -B -m unittest discover -s modules/memguard/tests
"""

import mmap
import os
import re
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

    def run_reaper(self, *args):
        env = dict(
            os.environ,
            TMP_REAPER_ROOT=self.root,
            TMP_REAPER_UID=str(os.getuid()),
            TMP_REAPER_HOURS="1",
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

    def du(self, path):
        return int(subprocess.check_output(["du", "-sb", "--", path]).split()[0])


class DryRunSelection(ReaperBox):
    def test_lists_exactly_the_stale_entries(self):
        a = self.stale_dir("stale-a")
        b = self.stale_file("stale-b")
        self.stale_dir("fresh", age=600)
        self.stale_file("fresh-file", age=0)
        r = self.run_reaper("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.listed(r.stdout), {a: self.du(a), b: self.du(b)})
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


class UnitsAndSysctl(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(MODULE, name)) as fh:
            return fh.read()

    def test_units_and_sysctl_contents(self):
        timer = self.read("tmp-reaper.timer")
        self.assertIn("OnActiveSec=30min\n", timer)
        self.assertIn("OnUnitActiveSec=6h\n", timer)
        self.assertIn("AccuracySec=5min\n", timer)
        directives = [l for l in timer.splitlines() if not l.startswith("#")]
        self.assertFalse(any(l.startswith("OnBootSec=") for l in directives), directives)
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


if __name__ == "__main__":
    unittest.main()
