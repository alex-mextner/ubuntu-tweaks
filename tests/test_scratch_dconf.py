"""Scratch dconf helper: writes only the scratch database; refuses the live one.

The "live" database here is a file in a temp HOME fixture standing in for ~/.config/dconf/user; the real one is
never read or written.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.scratch_guard import scratch_problem
from ubuntu_tweaks.gsettings_tools import trusted_tool
from ubuntu_tweaks.scratch_dconf import LiveDatabaseError, ScratchDconf, ScratchWriteError, live_database

DCONF = trusted_tool("dconf")
SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "scratch-dconf"


def compile_database(database: Path, keyfile: str) -> None:
    assert DCONF is not None
    source = database.parent / "src"
    source.mkdir(parents=True, exist_ok=True)
    (source / "a").write_text(keyfile, encoding="utf-8")
    subprocess.run([DCONF, "compile", str(database), str(source)], check=True, env={"PATH": "/usr/bin"})


@unittest.skipIf(DCONF is None, "dconf-cli not installed")
class ScratchDconfTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.live = self.tmp / "home" / ".config" / "dconf" / "user"
        self.live.parent.mkdir(parents=True)
        compile_database(self.live, "[org/live]\nkey='kept'\n")
        self.root = self.tmp / "scratch"

    def live_state(self) -> tuple[int, bytes]:
        return self.live.stat().st_mtime_ns, self.live.read_bytes()

    def test_a_write_lands_in_the_scratch_database_and_reads_back(self) -> None:
        scratch = ScratchDconf(self.root, live=self.live)
        scratch.write("/org/example/app/name", "'scratch'")
        scratch.write("/org/example/app/count", "uint32 3")
        self.assertEqual(scratch.read("/org/example/app/name"), "'scratch'")
        self.assertIn("name='scratch'", scratch.dump())
        self.assertTrue(scratch.database.is_file())

    def test_the_live_database_keys_and_mtime_are_unchanged(self) -> None:
        before = self.live_state()
        scratch = ScratchDconf(self.root, live=self.live)
        scratch.write("/org/live/key", "'overwritten?'")
        scratch.write("/org/example/app/name", "'x'")
        self.assertEqual(self.live_state(), before)
        live_env = {"PATH": "/usr/bin", "XDG_CONFIG_HOME": str(self.live.parents[1]), "HOME": str(self.tmp / "home")}
        profile = self.tmp / "live-profile"
        profile.write_text("user-db:user\n", encoding="utf-8")
        assert DCONF is not None
        shown = subprocess.run(
            [DCONF, "read", "/org/live/key"],
            env={**live_env, "DCONF_PROFILE": str(profile)},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(shown, "'kept'")
        self.assertEqual(scratch.read("/org/live/key"), "'overwritten?'")

    def test_no_session_bus_reaches_the_child(self) -> None:
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/nonexistent-live-bus"
        self.addCleanup(os.environ.pop, "DBUS_SESSION_BUS_ADDRESS", None)
        env = ScratchDconf(self.root, live=self.live).environment()
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", env)
        self.assertEqual(env["XDG_CONFIG_HOME"], str(self.root / "config"))
        self.assertEqual(env["GSETTINGS_BACKEND"], "dconf")

    def test_refuses_when_the_scratch_database_is_the_live_one(self) -> None:
        home_like = self.tmp / "as-live"
        live = home_like / "config" / "dconf" / "user"
        live.parent.mkdir(parents=True)
        compile_database(live, "[org/live]\nkey='kept'\n")
        before = (live.stat().st_mtime_ns, live.read_bytes())
        with self.assertRaises(LiveDatabaseError) as raised:
            ScratchDconf(home_like, live=live)
        self.assertIn("live dconf database", str(raised.exception))
        self.assertEqual(int(raised.exception.exit_code), 5)
        self.assertEqual((live.stat().st_mtime_ns, live.read_bytes()), before)

    def test_refuses_through_a_symlink_to_the_live_config(self) -> None:
        self.root.mkdir()
        (self.root / "config").symlink_to(self.live.parents[1])
        before = self.live_state()
        with self.assertRaises(LiveDatabaseError):
            ScratchDconf(self.root, live=self.root / "config" / "dconf" / "user")
        self.assertEqual(self.live_state(), before)

    def test_a_malformed_key_path_is_rejected(self) -> None:
        with self.assertRaises(ScratchWriteError):
            ScratchDconf(self.root, live=self.live).write("org/no-slash", "1")

    def test_the_command_writes_reads_and_dumps(self) -> None:
        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, str(SCRIPT), str(self.root), *args], capture_output=True, text=True)

        wrote = run("write", "/org/example/app/name", "'cli'")
        self.assertEqual(wrote.returncode, 0, wrote.stderr)
        self.assertIn("verified by readback", wrote.stdout)
        self.assertEqual(run("read", "/org/example/app/name").stdout.strip(), "'cli'")
        self.assertIn("name='cli'", run("dump").stdout)
        self.assertEqual(run("bogus").returncode, 2)


class GuardTests(unittest.TestCase):
    def test_the_engine_scratch_guard_refuses_the_live_database(self) -> None:
        live_config = live_database().parents[1]
        root = live_config.parent
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(
            UBUNTU_TWEAKS_SCRATCH="1",
            GSETTINGS_BACKEND="dconf",
            DBUS_SESSION_BUS_ADDRESS="unix:path=/scratch-bus",
            HOME=str(root / "h"),
            XDG_CONFIG_HOME=str(live_config),
            XDG_DATA_HOME=str(root / "d"),
            XDG_CACHE_HOME=str(root / "c"),
            XDG_STATE_HOME=str(root / "s"),
            XDG_RUNTIME_DIR=str(root / "r"),
            DCONF_PROFILE=str(root / "p"),
        )
        problem = scratch_problem(root)
        self.assertIsNotNone(problem)
        self.assertIn("live one", problem or "")


if __name__ == "__main__":
    unittest.main()
