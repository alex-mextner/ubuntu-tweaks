import hashlib
import importlib.machinery
import importlib.util
import io
import pathlib
import tarfile
import tempfile
import unittest
from unittest.mock import patch

MODULE = pathlib.Path(__file__).resolve().parents[1]


def load():
    loader = importlib.machinery.SourceFileLoader("blood_cli_pilot", str(MODULE / "blood-cli-pilot"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def fixture(name="bgrep", link=False):
    data = b"synthetic-only"
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        member = tarfile.TarInfo(name)
        if link:
            member.type = tarfile.SYMTYPE
            member.linkname = "/etc/passwd"
            archive.addfile(member)
        else:
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    archive = out.getvalue()
    release = dict(version="0.0.0", url="https://example.invalid/tool.tgz", size=len(archive),
                   sha256=hashlib.sha256(archive).hexdigest(), binary_size=len(data),
                   binary_sha256=hashlib.sha256(data).hexdigest())
    return release, archive, data


class BloodTests(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)

    def test_staged_install_drift_repair_retire(self):
        release, archive, data = fixture()
        calls = []
        with patch.object(self.mod, "RELEASES", {"bgrep": release}):
            def fetch(r):
                calls.append(r)
                return archive if len(calls) == 1 else self.fail("unexpected redownload")
            self.assertEqual(self.mod.check(self.home), 3)
            self.mod.install(self.home, fetch)
            self.assertEqual(self.mod.check(self.home), 0)
            self.mod.install(self.home, fetch)
            self.assertEqual(len(calls), 1)
            self.assertEqual((self.home / ".local/bin/bgrep").read_bytes(), data)
            self.assertFalse((self.home / ".local/bin/grep").exists())
            (self.home / ".local/bin/bgrep").resolve().write_bytes(b"modified")
            self.assertEqual(self.mod.check(self.home), 3)
            self.mod.install(self.home, lambda r: archive)
            self.assertEqual(self.mod.check(self.home), 0)
            self.mod.retire(self.home)
            self.assertEqual(self.mod.retire_check(self.home), 0)

    def test_foreign_command_not_overwritten(self):
        release, archive, _ = fixture()
        path = self.home / ".local/bin/bgrep"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"user command")
        with patch.object(self.mod, "RELEASES", {"bgrep": release}):
            with self.assertRaises(ValueError):
                self.mod.install(self.home, lambda r: self.fail("download before preflight"))
            self.mod.retire(self.home)
            self.assertEqual(path.read_bytes(), b"user command")

    def test_corrupt_archive_and_symlink_member_refused(self):
        release, archive, _ = fixture()
        with self.assertRaises(ValueError):
            self.mod.binary("bgrep", release, archive + b"x")
        release, archive, _ = fixture(link=True)
        with self.assertRaises(ValueError):
            self.mod.binary("bgrep", release, archive)

    def test_unowned_install_directory_and_symlink_ancestor_refused(self):
        release, archive, _ = fixture()
        with patch.object(self.mod, "RELEASES", {"bgrep": release}):
            path = self.home / ".local/opt/blood-cli-pilot/bgrep-0.0.0"
            path.mkdir(parents=True)
            with self.assertRaises(ValueError):
                self.mod.install(self.home, lambda r: archive)
            self.mod.retire(self.home)
            self.assertTrue(path.is_dir())


if __name__ == "__main__":
    unittest.main()
