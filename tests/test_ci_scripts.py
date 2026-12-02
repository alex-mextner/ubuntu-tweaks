"""The vendored CI runners (``ci/sast/sast.sh``, ``ci/secret-scan/secret_scan.py``): exit status and the install checks."""

import hashlib
import importlib.util
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from tests.util import TempDirCase
from ubuntu_tweaks.context import REPO_ROOT

spec = importlib.util.spec_from_file_location("secret_scan", REPO_ROOT / "ci/secret-scan/secret_scan.py")
assert spec and spec.loader
secret_scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(secret_scan)


class SastExitStatus(TempDirCase):
    def run_sast(self, semgrep_exit: int, **env: str) -> subprocess.CompletedProcess[str]:
        fake = self.tmp / "bin/semgrep"
        fake.parent.mkdir()
        fake.write_text(f'#!/bin/sh\n[ "$1" = "--version" ] && echo 1.0 && exit 0\nexit {semgrep_exit}\n')
        fake.chmod(0o755)
        return subprocess.run(
            ["sh", str(REPO_ROOT / "ci/sast/sast.sh")],
            env={**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}", **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_findings_fail_the_block_tier(self) -> None:
        result = self.run_sast(1)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("FAIL", result.stderr)

    def test_a_semgrep_error_keeps_its_exit_code(self) -> None:
        self.assertEqual(self.run_sast(2).returncode, 2)

    def test_the_warn_tier_reports_without_failing(self) -> None:
        self.assertEqual(self.run_sast(1, SAST_WARN="1").returncode, 0)

    def test_no_findings_pass(self) -> None:
        self.assertEqual(self.run_sast(0).returncode, 0)


class GitleaksInstall(TempDirCase):
    def tarball(self, content: bytes) -> tuple[Path, str]:
        path = self.tmp / "gl.tgz"
        path.write_bytes(content)
        return path, hashlib.sha256(content).hexdigest()

    def run_install(self, downloaded: bytes, expected: str, installs: bool) -> tuple[bool, list[list[str]]]:
        calls: list[list[str]] = []

        def fake_run(argv: list[str], quiet_stderr: bool = False) -> bool:
            calls.append(argv)
            if argv[0] == "curl":
                Path(argv[-1]).write_bytes(downloaded)
            if argv[0] == "tar":
                (Path(argv[argv.index("-C") + 1]) / "gitleaks").write_text("#!/bin/sh\n")
            if argv[0] == "install":
                return installs
            return True

        with mock.patch.object(secret_scan, "_run", fake_run), mock.patch.dict(os.environ, {"PATH": "/usr/bin"}):
            return secret_scan._install_release("8.30.1", str(self.tmp), expected), calls

    def test_a_tarball_with_the_wrong_checksum_is_not_installed(self) -> None:
        ok, calls = self.run_install(b"evil", hashlib.sha256(b"good").hexdigest(), True)
        self.assertFalse(ok)
        self.assertFalse(any(argv[0] in ("tar", "install") for argv in calls))

    def test_a_matching_tarball_is_installed(self) -> None:
        ok, _ = self.run_install(b"good", hashlib.sha256(b"good").hexdigest(), True)
        self.assertTrue(ok)

    def test_a_failed_install_is_not_reported_as_success(self) -> None:
        ok, _ = self.run_install(b"good", hashlib.sha256(b"good").hexdigest(), False)
        self.assertFalse(ok)

    def test_an_unpinned_version_is_not_downloaded_without_a_checksum(self) -> None:
        with (
            mock.patch.dict(os.environ, {"GITLEAKS_SHA256": ""}),
            mock.patch.object(secret_scan.shutil, "which", lambda name: "/bin/x" if name in ("curl", "tar") else None),
            mock.patch.object(secret_scan, "_install_release") as release,
        ):
            self.assertFalse(secret_scan.ensure_gitleaks("9.9.9"))
        release.assert_not_called()


if __name__ == "__main__":
    unittest.main()
