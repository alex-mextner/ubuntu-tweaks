"""install.sh / status.sh against a fake root (TMPONDISK_ROOT) with stubbed systemctl/findmnt.

Run: python3 -B -m unittest discover -s modules/tmp-on-disk/tests
"""

import os
import subprocess
import tempfile
import textwrap
import unittest

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL = os.path.join(MODULE, "install.sh")
STATUS = os.path.join(MODULE, "status.sh")
TARGET = "/etc/tmpfiles.d/tmp-on-disk.conf"

SYSTEMCTL = textwrap.dedent("""\
    #!/bin/bash
    # systemctl stub: $STUB_STATE/masked.<unit> marks a masked unit; every call logged.
    echo "systemctl $*" >>"$STUB_LOG"
    case "$1" in
      is-enabled) if [ -e "$STUB_STATE/masked.$2" ]; then echo masked; else echo static; exit 1; fi ;;
      mask) touch "$STUB_STATE/masked.$2" ;;
      *) echo "systemctl stub: unknown verb $1" >&2; exit 2 ;;
    esac
    """)

FINDMNT = textwrap.dedent("""\
    #!/bin/bash
    # findmnt stub: /tmp's filesystem type from $STUB_STATE/tmp.fstype (default ext4).
    echo "findmnt $*" >>"$STUB_LOG"
    if [ -e "$STUB_STATE/tmp.fstype" ]; then cat "$STUB_STATE/tmp.fstype"; else echo ext4; fi
    """)


class FakeRoot:
    def __init__(self, tmp):
        self.root = os.path.join(tmp, "root")
        self.state = os.path.join(tmp, "state")
        self.stubs = os.path.join(tmp, "stubs")
        self.log = os.path.join(tmp, "calls.log")
        for d in (self.root, self.state, self.stubs):
            os.makedirs(d)
        for name, body in (("systemctl", SYSTEMCTL), ("findmnt", FINDMNT)):
            p = os.path.join(self.stubs, name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)

    def path(self, absolute):
        return self.root + absolute

    def write(self, absolute, text, mode=None):
        p = self.path(absolute)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        if mode is not None:
            os.chmod(p, mode)

    def read(self, absolute):
        with open(self.path(absolute)) as f:
            return f.read()

    def mark(self, name, text=""):
        with open(os.path.join(self.state, name), "w") as f:
            f.write(text)

    def run(self, script, *args):
        env = dict(os.environ)
        env.update(
            TMPONDISK_ROOT=self.root,
            TMPONDISK_SYSTEMCTL=os.path.join(self.stubs, "systemctl"),
            TMPONDISK_FINDMNT=os.path.join(self.stubs, "findmnt"),
            STUB_STATE=self.state,
            STUB_LOG=self.log,
        )
        return subprocess.run([script, *args], env=env, capture_output=True, text=True, timeout=60)

    def install(self, *args):
        return self.run(INSTALL, *args)

    def status(self):
        return self.run(STATUS)

    def calls(self):
        try:
            with open(self.log) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tmp-on-disk-")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeRoot(self.tmp.name)


class Installer(Case):
    def test_dry_run_shows_the_file_and_the_mask_and_writes_nothing(self):
        self.fake.mark("tmp.fstype", "tmpfs\n")
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(f"+ {TARGET} (new, mode 644", r.stdout)
        self.assertIn("* systemctl mask tmp.mount (now: static)", r.stdout)
        self.assertIn("reboot required", r.stdout)
        self.assertFalse(os.path.exists(self.fake.path(TARGET)))
        self.assertNotIn("systemctl mask tmp.mount", self.fake.calls())

    def test_install_then_nothing_to_change(self):
        r = self.fake.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"installed {TARGET}", r.stdout)
        self.assertIn("masked tmp.mount", r.stdout)
        self.assertIn("systemctl mask tmp.mount", self.fake.calls())
        with open(os.path.join(MODULE, "tmp-on-disk.conf")) as f:
            self.assertEqual(self.fake.read(TARGET), f.read())
        self.assertEqual(oct(os.stat(self.fake.path(TARGET)).st_mode & 0o777), "0o644")
        second = self.fake.install()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("tmp-on-disk: nothing to change", second.stdout)
        self.assertEqual(self.fake.install("--dry-run").returncode, 0)

    def test_modified_file_is_shown_as_a_diff_and_restored(self):
        self.fake.install()
        self.fake.write(TARGET, "q /tmp 1777 root root 30d\n")
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 3)
        self.assertIn(f"~ {TARGET}", r.stdout)
        self.assertIn("-q /tmp 1777 root root 30d", r.stdout)
        self.assertIn("+q /tmp 1777 root root 10d", r.stdout)
        self.fake.install()
        with open(os.path.join(MODULE, "tmp-on-disk.conf")) as f:
            self.assertEqual(self.fake.read(TARGET), f.read())

    def test_wrong_mode_alone_is_reported_and_fixed(self):
        self.fake.install()
        os.chmod(self.fake.path(TARGET), 0o600)
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 3)
        self.assertIn(f"~ {TARGET} (mode 600 -> 644)", r.stdout)
        self.fake.install()
        self.assertEqual(oct(os.stat(self.fake.path(TARGET)).st_mode & 0o777), "0o644")

    @unittest.skipIf(os.geteuid() == 0, "root would apply for real")
    def test_root_required_without_dry_run(self):
        env = dict(os.environ, TMPONDISK_ROOT="")
        r = subprocess.run([INSTALL], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("run with sudo", r.stderr)

    def test_help_prints_the_header_only(self):
        for script in (INSTALL, STATUS):
            r = subprocess.run([script, "--help"], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("tmp-on-disk module", r.stdout)
            self.assertNotIn("set -euo pipefail", r.stdout)


class Status(Case):
    def test_missing_then_ok_then_drift(self):
        r = self.fake.status()
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn(f"~ {TARGET} missing", r.stdout)
        self.assertIn("~ tmp.mount not masked (static)", r.stdout)
        self.fake.install()
        r = self.fake.status()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("/tmp: on disk (ext4)", r.stdout)
        os.chmod(self.fake.path(TARGET), 0o600)
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn(f"~ {TARGET} mode 600 (want 644)", r.stdout)

    def test_reboot_pending_is_informational(self):
        self.fake.install()
        self.fake.mark("tmp.fstype", "tmpfs\n")
        r = self.fake.status()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("! /tmp is still tmpfs: reboot required", r.stdout)


if __name__ == "__main__":
    unittest.main()
