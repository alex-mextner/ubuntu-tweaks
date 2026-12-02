"""One trusted gsettings/dconf and no keyfile backend (ticket #200). Hermetic: fake binaries in a temp directory,
a temp HOME, no live dconf, no session bus."""

import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests.util import TempDirCase, write

try:
    from ubuntu_tweaks import gsettings_tools
    from ubuntu_tweaks.gsettings_tools import backend_problem, child_env, prepare, trusted_tool
    from ubuntu_tweaks.process import Process, run
    from ubuntu_tweaks.settings import GioBackend, SettingsError
except ImportError as error:  # pragma: no cover - PyGObject is a distro package
    raise unittest.SkipTest(f"PyGObject unavailable: {error}") from error

REPO_ROOT = Path(__file__).resolve().parent.parent


def fake_tool(directory: Path, name: str, body: str) -> Path:
    path = write(directory / name, f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class ResolverTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.trusted = self.tmp / "usr-bin"
        self.brew = self.tmp / "brew-bin"
        self.trusted.mkdir()
        self.brew.mkdir()
        patcher = mock.patch.object(gsettings_tools, "TRUSTED_DIR", self.trusted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_trusted_directory_wins_over_an_earlier_path_entry(self) -> None:
        fake_tool(self.brew, "dconf", "echo brew")
        good = fake_tool(self.trusted, "dconf", "echo trusted")
        path = f"{self.brew}{os.pathsep}{self.trusted}"
        with mock.patch.dict(os.environ, {"PATH": path}):
            self.assertEqual(trusted_tool("dconf"), str(good))
            result = Process().query(["dconf", "dump", "/"])
        self.assertEqual(result.stdout.strip(), "trusted")

    def test_a_tool_only_on_path_is_not_found_and_the_process_seam_answers_127(self) -> None:
        fake_tool(self.brew, "gsettings", "echo brew")
        with mock.patch.dict(os.environ, {"PATH": str(self.brew)}):
            self.assertIsNone(trusted_tool("gsettings"))
            with self.assertRaises(FileNotFoundError):
                prepare(["gsettings", "get", "a", "b"])
            self.assertEqual(Process().query(["gsettings", "get", "a", "b"]).returncode, 127)
            with self.assertRaisesRegex(Exception, "command not found"):
                run(["gsettings", "list-schemas"], capture=True)

    def test_a_non_executable_file_is_not_a_tool(self) -> None:
        write(self.trusted / "dconf", "#!/bin/sh\n")
        self.assertIsNone(trusted_tool("dconf"))

    def test_other_commands_are_left_alone(self) -> None:
        env = {"A": "1"}
        self.assertEqual(prepare(["git", "status"], env), (["git", "status"], env))

    def test_the_child_gets_the_dconf_backend_whatever_we_inherited(self) -> None:
        fake_tool(self.trusted, "gsettings", 'echo "$GSETTINGS_BACKEND"')
        for inherited in ("keyfile", "", None):
            env = {k: v for k, v in os.environ.items() if k != "GSETTINGS_BACKEND"}
            if inherited is not None:
                env["GSETTINGS_BACKEND"] = inherited
            with self.subTest(inherited=inherited), mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(Process().query(["gsettings", "get", "a", "b"]).stdout.strip(), "dconf")

    def test_the_memory_backend_of_a_scratch_run_is_kept(self) -> None:
        self.assertEqual(child_env({"GSETTINGS_BACKEND": "memory"})["GSETTINGS_BACKEND"], "memory")
        self.assertEqual(child_env({"GSETTINGS_BACKEND": "keyfile"})["GSETTINGS_BACKEND"], "dconf")

    def test_execute_runs_the_trusted_binary_too(self) -> None:
        marker = self.tmp / "ran"
        fake_tool(self.trusted, "dconf", f'echo "$0 $GSETTINGS_BACKEND" > {marker}')
        fake_tool(self.brew, "dconf", f"echo wrong > {marker}")
        with mock.patch.dict(
            os.environ, {"PATH": f"{self.brew}{os.pathsep}{self.trusted}", "GSETTINGS_BACKEND": "keyfile"}
        ):
            Process().execute(["dconf", "load", "/x/"], input_text="")
        self.assertEqual(marker.read_text().split(), [str(self.trusted / "dconf"), "dconf"])

    def test_list_user_keys_reads_through_the_trusted_dconf(self) -> None:
        fake_tool(self.trusted, "dconf", "printf '[org/x]\\nkey=1\\n'")
        fake_tool(self.brew, "dconf", "exit 3")
        with mock.patch.dict(os.environ, {"PATH": f"{self.brew}{os.pathsep}{self.trusted}"}):
            keys = GioBackend().list_user_keys()
        self.assertEqual([key.full for key in keys], ["/org/x/key"])

    def test_list_user_keys_says_dconf_is_missing(self) -> None:
        with self.assertRaisesRegex(SettingsError, "dconf is not installed"):
            GioBackend().list_user_keys()


class BackendTests(TempDirCase):
    def test_only_dconf_and_memory_are_accepted(self) -> None:
        self.assertIsNone(backend_problem("DConfSettingsBackend"))
        self.assertIsNone(backend_problem("GMemorySettingsBackend"))
        for name in ("GKeyfileSettingsBackend", "GNullSettingsBackend"):
            with self.subTest(name=name):
                self.assertIn(name, backend_problem(name) or "")

    def test_gio_backend_refuses_the_keyfile_backend_and_writes_nothing(self) -> None:
        home = self.tmp / "home"
        config = self.tmp / "config"
        home.mkdir()
        config.mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(config),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_RUNTIME_DIR": str(self.tmp),
            "GSETTINGS_BACKEND": "keyfile",
            "PYTHONPATH": str(REPO_ROOT),
        }
        code = (
            "from ubuntu_tweaks.settings import GioBackend\n"
            "from ubuntu_tweaks.gsettings_tools import UntrustedBackendError\n"
            "try:\n    GioBackend()\nexcept UntrustedBackendError as error:\n    print('REFUSED', error)\n"
        )
        done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
        self.assertIn("REFUSED GSettings would use GKeyfileSettingsBackend", done.stdout, done.stderr)
        files = [path for root in (config, home) for path in root.rglob("*") if path.is_file()]
        self.assertEqual(files, [])  # GKeyfile makes its empty directories on start-up, never the store

    def test_gio_backend_starts_on_the_scratch_memory_backend(self) -> None:
        self.assertEqual(os.environ.get("GSETTINGS_BACKEND"), "memory")
        GioBackend()


if __name__ == "__main__":
    unittest.main()
