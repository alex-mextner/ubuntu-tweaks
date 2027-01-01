"""scripts/check-tmp-scratch.sh: flags scratch under /tmp, passes $TMPDIR / plain mktemp, honours the marker."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-tmp-scratch.sh"

VIOLATIONS = (
    "git clone https://github.com/a/b /tmp/b-clone",
    "git clone --depth 1 https://github.com/a/b /tmp/b",
    "python3 -m venv /tmp/venv-x",
    "uv venv /tmp/uvx",
    "virtualenv /tmp/v",
    "chromium --user-data-dir=/tmp/chrome-profile",
    "dir=$(mktemp -d /tmp/review.XXXXXX)",
    "pip install --target /tmp/site foo",
    "git worktree add /tmp/wt main",
    'git clone "$url" "/tmp/x"',
    "git clone $url '/tmp/x'",
    "mktemp -d -p /tmp",
    "mktemp --tmpdir=/tmp -d",
    'venv.create("/tmp/x")',
)
CLEAN = (
    'git clone https://github.com/a/b "$TMPDIR/b"',
    "git clone https://github.com/a/b ~/.cache/tmp/b",
    "dir=$(mktemp -d)",
    'python3 -m venv "$tmp/venv"',
    "ls /tmp/ | head",
    "cat /tmp/status.txt",
    "git clone https://github.com/a/b /tmp/b  # tmp-scratch: ok",
)
MARKER_NOT_AT_THE_END = "git clone https://github.com/a/b /tmp/b  # tmp-scratch: ok but more text"


class CheckTmpScratch(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def check(self, line):
        path = self.dir / "sample.sh"
        path.write_text(line + "\n")
        return subprocess.run([str(SCRIPT), str(path)], capture_output=True, text=True)

    def test_a_violation_is_flagged_with_file_line_and_the_advice(self):
        for line in VIOLATIONS:
            with self.subTest(line=line):
                result = self.check(line)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("sample.sh:1:", result.stdout)
                self.assertIn("$TMPDIR", result.stderr)

    def test_tmpdir_plain_mktemp_reading_and_the_marker_pass(self):
        for line in CLEAN:
            with self.subTest(line=line):
                self.assertEqual(self.check(line).returncode, 0, line)

    def test_the_marker_counts_only_at_the_end_of_the_line(self):
        self.assertEqual(self.check(MARKER_NOT_AT_THE_END).returncode, 1)

    def test_the_tracked_tree_is_clean(self):
        result = subprocess.run([str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    unittest.main()
