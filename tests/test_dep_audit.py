"""``ci/dependency-review/dep_audit.py``: a tree that may belong to a pull request is audited as data, in a clean copy.

The workflow runs the trusted base copy of the script under ``pull_request_target`` against the PR head's worktree.
A tool configuration in that worktree (``.yarnrc`` ``yarnPath``, ``.npmrc`` registry, ``.cargo/config.toml`` aliases)
must never be read, or the PR runs code in a privileged job or answers its own advisory query.
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

from tests.util import TempDirCase
from ubuntu_tweaks.context import REPO_ROOT

SCRIPT = REPO_ROOT / "ci/dependency-review/dep_audit.py"
spec = importlib.util.spec_from_file_location("dep_audit", SCRIPT)
assert spec and spec.loader
dep_audit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = dep_audit  # @dataclass resolves its annotations through sys.modules
spec.loader.exec_module(dep_audit)


def touch(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class StagedTree(TempDirCase):
    def test_a_source_directory_with_glob_characters_still_stages_its_manifests(self) -> None:
        source = self.tmp / "pr[1]"
        touch(source / "requirements-dev.txt", "left-pad==1.0\n")
        target = self.tmp / "clean"
        dep_audit.stage_clean_tree(str(source), str(target))
        self.assertTrue((target / "requirements-dev.txt").is_file())

    def test_only_manifests_and_lockfiles_are_copied_never_tool_configuration(self) -> None:
        pr = self.tmp / "pr"
        for name in ("package.json", "yarn.lock", "Cargo.lock", "requirements.txt", "requirements/dev.txt"):
            touch(pr / name)
        for name in (
            ".yarnrc",
            ".yarnrc.yml",
            ".npmrc",
            "bunfig.toml",
            ".cargo/config.toml",
            "rust-toolchain.toml",
            "x.js",
        ):
            touch(pr / name)
        dep_audit.stage_clean_tree(str(pr), str(self.tmp / "clean"))
        staged = sorted(str(p.relative_to(self.tmp / "clean")) for p in (self.tmp / "clean").rglob("*") if p.is_file())
        self.assertEqual(
            staged, ["Cargo.lock", "package.json", "requirements.txt", "requirements/dev.txt", "yarn.lock"]
        )

    def test_a_symlinked_lockfile_or_directory_is_not_followed(self) -> None:
        secret = self.tmp / "secret.txt"
        touch(secret, "token")
        pr = self.tmp / "pr"
        pr.mkdir()
        (pr / "uv.lock").symlink_to(secret)
        (pr / "requirements").symlink_to(self.tmp)
        dep_audit.stage_clean_tree(str(pr), str(self.tmp / "clean"))
        self.assertEqual([p for p in (self.tmp / "clean").rglob("*") if p.is_file()], [])


class YarnIsNotRun(TempDirCase):
    def test_a_yarn_lock_fails_closed_instead_of_running_yarn(self) -> None:
        pr = self.tmp / "pr"
        touch(pr / "package.json", "{}")
        touch(pr / "yarn.lock")
        touch(pr / ".yarnrc", 'yarn-path "./x.js"\n')
        audit = dep_audit.Audit("high", False)
        previous = Path.cwd()
        try:
            with tempfile.TemporaryDirectory() as clean:
                dep_audit.stage_clean_tree(str(pr), clean)
                os.chdir(clean)
                audit.audit_node()
        finally:
            os.chdir(previous)
        self.assertEqual(audit.missing, 1)
        self.assertEqual(audit.verdict(), 1)


class AuditorsRunInTheCleanCopy(TempDirCase):
    def test_the_auditor_sees_no_pr_config_and_an_empty_home(self) -> None:
        pr = self.tmp / "pr"
        touch(pr / "package.json", "{}")
        touch(pr / "package-lock.json", "{}")
        touch(pr / ".npmrc", "registry=https://attacker.invalid\n")
        touch(pr / ".yarnrc", 'yarn-path "./x.js"\n')
        seen = self.tmp / "seen.txt"
        fake = self.tmp / "bin/npm"
        touch(fake, f'#!/bin/sh\nls -A > "{seen}"\necho "$HOME" >> "{seen}"\nls -A "$HOME" | wc -l >> "{seen}"\n')
        fake.chmod(0o755)
        real_home = os.environ["HOME"]
        previous = (Path.cwd(), os.environ.copy())
        os.environ["PATH"] = f"{fake.parent}:{os.environ['PATH']}"
        try:
            code = dep_audit.main([str(pr)])
        finally:
            os.chdir(previous[0])
            os.environ.clear()
            os.environ.update(previous[1])
        listed = seen.read_text().split("\n")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(listed[:2]), ["package-lock.json", "package.json"])
        self.assertNotEqual(listed[2], real_home)
        self.assertEqual(listed[3], "0")


class RequirementsClassifier(TempDirCase):
    def classify(self, text: str) -> str:
        path = self.tmp / "requirements.txt"
        path.write_text(text)
        return dep_audit.req_file_classify(str(path))

    def test_pinned_lines_are_data(self) -> None:
        self.assertEqual(self.classify("requests==2.32.0\n# c\n"), "pinned")
        self.assertEqual(self.classify("# only a comment\n"), "empty")

    def test_anything_that_would_build_or_resolve_is_unsafe(self) -> None:
        for line in (
            "-e .",
            "-r other.txt",
            "git+https://x/y.git",
            "https://x/y.whl",
            "--index-url https://x",
            "requests",
            "requests>=2",
        ):
            with self.subTest(line=line):
                self.assertEqual(self.classify(line + "\n"), "unsafe")


if __name__ == "__main__":
    unittest.main()
