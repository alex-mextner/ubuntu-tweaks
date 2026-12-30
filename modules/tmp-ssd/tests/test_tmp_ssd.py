import importlib.machinery
import importlib.util
import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

MODULE = pathlib.Path(__file__).resolve().parents[1]


def load(name):
    loader = importlib.machinery.SourceFileLoader(name, str(MODULE / name))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class BootTests(unittest.TestCase):
    def setUp(self):
        self.boot = load("tmp-ssd-boot")

    def test_missing_or_wrong_mount_never_creates_dir_or_mounts(self):
        with patch.object(self.boot, "mounted_uuid", return_value=None), patch.object(self.boot, "open_source") as source:
            self.assertEqual(self.boot.boot("/mnt/models", "expected"), 0)
            source.assert_not_called()
        with patch.object(self.boot, "mounted_uuid", side_effect=[None, "wrong"]), patch.object(self.boot, "open_source") as source:
            self.assertEqual(self.boot.boot("/mnt/models", "expected"), 0)
            source.assert_not_called()

    def test_existing_tmp_mount_is_not_overlaid(self):
        def uuid(path):
            return "expected" if path != "/tmp" else ""
        with patch.object(self.boot, "mounted_uuid", side_effect=uuid), patch.object(self.boot, "open_source") as source:
            self.assertEqual(self.boot.boot("/mnt/models", "expected"), 0)
            source.assert_not_called()

    def test_source_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d)
            (path / ".ubuntu-tweaks-tmp").symlink_to("/tmp")
            with self.assertRaises(OSError):
                self.boot.open_source(d)

    def test_wrong_device_does_not_create_scratch(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(OSError):
                self.boot.open_source(d, expected_dev=-1)
            self.assertFalse((pathlib.Path(d) / ".ubuntu-tweaks-tmp").exists())

    def test_source_mode_and_fd(self):
        with tempfile.TemporaryDirectory() as d, patch.object(self.boot, "ROOT_UID", os.getuid()), patch.object(self.boot, "ROOT_GID", os.getgid()):
            fd = self.boot.open_source(d)
            try:
                self.assertEqual(os.fstat(fd).st_mode & 0o7777, 0o1777)
            finally:
                os.close(fd)


class InstallerTests(unittest.TestCase):
    def test_config_is_explicit_and_unit_uses_optional_ordering(self):
        mod = load("tmp-ssd")
        unit = mod.unit_text({"mountpoint": "/mnt/models", "uuid": "7b6533f4-9421-4c6f-85e1-e3d92d8e25a5"})
        self.assertIn("Wants=mnt-models.mount", unit)
        self.assertIn("After=local-fs-pre.target mnt-models.mount", unit)
        self.assertIn("Before=local-fs.target", unit)
        self.assertNotIn("Requires=mnt-models.mount", unit)
        with self.assertRaises(ValueError):
            mod.unit_text({"mountpoint": "/mnt/models;bad", "uuid": "bad"})

    def test_install_config_check_retire_staged_never_mounts(self):
        mod = load("tmp-ssd")
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"UBUNTU_TWEAK_MODULE_CONFIG": '{"mountpoint":"/mnt/models","uuid":"7b6533f4-9421-4c6f-85e1-e3d92d8e25a5"}'}):
            root = pathlib.Path(d)
            self.assertEqual(mod.run("check", root), 3)
            self.assertEqual(mod.run("install", root), 0)
            self.assertEqual(mod.run("check", root), 0)
            self.assertEqual(mod.run("install", root), 0)
            self.assertEqual(mod.run("retire", root), 0)
            self.assertEqual(mod.run("retire-check", root), 0)


if __name__ == "__main__":
    unittest.main()
