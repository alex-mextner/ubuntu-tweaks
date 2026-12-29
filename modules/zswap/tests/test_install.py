"""install.sh / status.sh against a fake root (ZSWAP_ROOT: /sys, /proc and /etc under it) with
stubbed modprobe/modinfo.

Run: python3 -B -m unittest discover -s modules/zswap/tests
"""

import os
import subprocess
import tempfile
import textwrap
import unittest

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL = os.path.join(MODULE, "install.sh")
STATUS = os.path.join(MODULE, "status.sh")
PARAMS = "/sys/module/zswap/parameters"
TMPFILES = "/etc/tmpfiles.d/zswap.conf"
MODLOAD = "/etc/modules-load.d/zswap-deps.conf"

MODPROBE = '#!/bin/bash\necho "modprobe $*" >>"$STUB_LOG"\n'
MODINFO = textwrap.dedent("""\
    #!/bin/bash
    # modinfo -F filename NAME: $STUB_STATE/module.NAME holds the answer; absent = not found.
    echo "modinfo $*" >>"$STUB_LOG"
    f=$STUB_STATE/module.$3
    [ -e "$f" ] || { echo "modinfo: ERROR: Module $3 not found." >&2; exit 1; }
    cat "$f"
    """)


class FakeRoot:
    def __init__(self, tmp, zpool=False):
        self.root = os.path.join(tmp, "root")
        self.state = os.path.join(tmp, "state")
        self.stubs = os.path.join(tmp, "stubs")
        self.log = os.path.join(tmp, "calls.log")
        for d in (self.root, self.state, self.stubs):
            os.makedirs(d)
        for name, body in (("modprobe", MODPROBE), ("modinfo", MODINFO)):
            p = os.path.join(self.stubs, name)
            with open(p, "w") as f:
                f.write(body)
            os.chmod(p, 0o755)
        # the kernel's defaults, as on 7.0.0-15 (compressor shown among the available ones)
        self.param("compressor", "[lzo] zstd")
        self.param("max_pool_percent", "20")
        self.param("shrinker_enabled", "Y")
        self.param("enabled", "N")
        if zpool:
            self.param("zpool", "[zbud] zsmalloc")
        self.write("/proc/vmstat", "nr_free_pages 1\nzswpin 7\nzswpout 42\n")
        # zstd is a module, zsmalloc built in (this kernel)
        self.mark("module.zstd", "/lib/modules/7.0.0-15-generic/kernel/crypto/zstd.ko.zst\n")
        self.mark("module.zsmalloc", "(builtin)\n")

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

    def param(self, name, value):
        self.write(f"{PARAMS}/{name}", value + "\n")

    def mark(self, name, text=""):
        with open(os.path.join(self.state, name), "w") as f:
            f.write(text)

    def run(self, script, *args):
        env = dict(os.environ)
        env.update(
            ZSWAP_ROOT=self.root,
            ZSWAP_MODPROBE=os.path.join(self.stubs, "modprobe"),
            ZSWAP_MODINFO=os.path.join(self.stubs, "modinfo"),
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
        self.tmp = tempfile.TemporaryDirectory(prefix="zswap-")
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeRoot(self.tmp.name)


class Installer(Case):
    def test_dry_run_lists_files_and_parameter_writes_and_changes_nothing(self):
        r = self.fake.install("--dry-run")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn(f"+ {TMPFILES} (new, mode 644", r.stdout)
        self.assertIn(f"+ {MODLOAD} (new, mode 644", r.stdout)
        self.assertIn(f"* {PARAMS}/compressor: lzo -> zstd", r.stdout)
        self.assertIn(f"* {PARAMS}/max_pool_percent: 20 -> 25", r.stdout)
        self.assertIn(f"* {PARAMS}/enabled: N -> Y", r.stdout)
        self.assertNotIn("shrinker_enabled:", "\n".join(line for line in r.stdout.splitlines() if line.startswith("*")))
        self.assertIn(f"{PARAMS}/zpool: absent on this kernel, skipped", r.stdout)
        self.assertIn("zswpout 42", r.stdout)
        self.assertEqual(self.fake.read(f"{PARAMS}/enabled"), "N\n")
        self.assertFalse(os.path.exists(self.fake.path(TMPFILES)))
        self.assertEqual([c for c in self.fake.calls() if c.startswith("modprobe")], [])

    def test_install_applies_in_order_persists_and_is_idempotent(self):
        r = self.fake.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("modprobe zstd", self.fake.calls())
        self.assertNotIn("modprobe zsmalloc", self.fake.calls())
        lines = [line for line in r.stdout.splitlines() if line.startswith(PARAMS)]
        self.assertEqual(
            lines,
            [f"{PARAMS}/compressor <- zstd", f"{PARAMS}/max_pool_percent <- 25", f"{PARAMS}/enabled <- Y"],
        )
        self.assertEqual(self.fake.read(f"{PARAMS}/compressor"), "zstd\n")
        self.assertEqual(self.fake.read(f"{PARAMS}/enabled"), "Y\n")
        tmpfiles = self.fake.read(TMPFILES)
        self.assertTrue(tmpfiles.startswith("# installed by ubuntu-tweaks/zswap"), tmpfiles)
        self.assertNotIn("zpool", tmpfiles)
        w_lines = [line for line in tmpfiles.splitlines() if line.startswith("w ")]
        self.assertEqual(
            [line.split()[1].rsplit("/", 1)[1] for line in w_lines],
            ["compressor", "max_pool_percent", "shrinker_enabled", "enabled"],
        )
        self.assertEqual([line.split()[-1] for line in w_lines], ["zstd", "25", "Y", "Y"])
        self.assertEqual(self.fake.read(MODLOAD).splitlines()[2:], ["zstd"])
        second = self.fake.install()
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("zswap: nothing to change", second.stdout)
        self.assertEqual(self.fake.install("--dry-run").returncode, 0)

    def test_zpool_parameter_is_set_and_persisted_where_it_exists(self):
        fake = FakeRoot(tempfile.mkdtemp(dir=self.tmp.name), zpool=True)
        r = fake.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(fake.read(f"{PARAMS}/zpool"), "zsmalloc\n")
        tmpfiles = fake.read(TMPFILES).splitlines()
        self.assertIn("zpool", tmpfiles[3])
        self.assertTrue(tmpfiles[-1].endswith(" Y") and "enabled" in tmpfiles[-1], tmpfiles)

    def test_no_modules_load_file_when_backends_are_built_in(self):
        self.fake.mark("module.zstd", "(builtin)\n")
        r = self.fake.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(self.fake.path(MODLOAD)))
        self.assertEqual([c for c in self.fake.calls() if c.startswith("modprobe")], [])

    def test_kernel_without_zswap_is_refused(self):
        fake = FakeRoot(tempfile.mkdtemp(dir=self.tmp.name))
        import shutil

        shutil.rmtree(fake.path("/sys/module/zswap"))
        r = fake.install("--dry-run")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no zswap", r.stderr)
        self.assertEqual(fake.status().returncode, 3)

    @unittest.skipIf(os.geteuid() == 0, "root would apply for real")
    def test_root_required_without_dry_run(self):
        env = dict(os.environ, ZSWAP_ROOT="")
        r = subprocess.run([INSTALL], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1)
        self.assertIn("run with sudo", r.stderr)

    def test_help_prints_the_header_only(self):
        for script in (INSTALL, STATUS):
            r = subprocess.run([script, "--help"], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("zswap module", r.stdout)
            self.assertNotIn("set -euo pipefail", r.stdout)


class Status(Case):
    def test_drift_then_ok_then_live_drift(self):
        r = self.fake.status()
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn(f"~ {TMPFILES} missing", r.stdout)
        self.assertIn(f"~ {MODLOAD} missing", r.stdout)
        self.assertIn(f"~ {PARAMS}/compressor = lzo (want zstd)", r.stdout)
        self.assertIn(f"~ {PARAMS}/enabled = N (want Y)", r.stdout)
        self.fake.install()
        r = self.fake.status()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("compressor: zstd", r.stdout)
        self.assertIn("zswpin 7", r.stdout)
        self.assertIn("zswpout 42", r.stdout)
        self.fake.param("enabled", "N")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn(f"~ {PARAMS}/enabled = N (want Y)", r.stdout)
        self.fake.param("enabled", "Y")
        self.fake.write(TMPFILES, "w /sys/module/zswap/parameters/enabled - - - - N\n")
        r = self.fake.status()
        self.assertEqual(r.returncode, 3)
        self.assertIn(f"~ {TMPFILES} differs", r.stdout)


if __name__ == "__main__":
    unittest.main()
