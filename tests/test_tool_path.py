"""``tool_path.add_user_tool_dirs``: a run started with systemd's bare ``PATH`` still finds the user's package managers."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ubuntu_tweaks import tool_path

SYSTEMD_DEFAULT = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


class AddUserToolDirsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)
        self.home = self.root / "home"
        self.brew = self.root / "brew"
        patcher = mock.patch.object(tool_path, "DEFAULT_BREW_PREFIX", str(self.brew))
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, *relative: str) -> None:
        for name in relative:
            (self.root / name).mkdir(parents=True)

    def test_a_bare_systemd_path_gets_the_existing_tool_directories_in_front_in_login_shell_order(self) -> None:
        self.make("home/.local/bin", "home/.bun/bin", "brew/bin", "brew/sbin")
        environ = {"PATH": SYSTEMD_DEFAULT}
        tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(
            environ["PATH"],
            ":".join(
                [
                    str(self.home / ".local/bin"),
                    str(self.brew / "bin"),
                    str(self.brew / "sbin"),
                    str(self.home / ".bun/bin"),
                    SYSTEMD_DEFAULT,
                ]
            ),
        )

    def test_a_directory_already_on_path_keeps_its_place_and_a_missing_one_is_not_added(self) -> None:
        self.make("home/.local/bin", "brew/bin")
        before = f"/opt/mine:{self.brew}/bin/:/usr/bin"  # a trailing slash is the same directory
        environ = {"PATH": before}
        tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ["PATH"], f"{self.home / '.local/bin'}:{before}")  # no .bun, no .cargo, brew once

    def test_nothing_to_add_leaves_the_environment_untouched(self) -> None:
        environ = {"PATH": SYSTEMD_DEFAULT}
        tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ, {"PATH": SYSTEMD_DEFAULT})

    def test_an_environment_without_path_gets_the_directories_alone(self) -> None:
        self.make("home/.local/bin")
        environ: dict[str, str] = {}
        tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ["PATH"], str(self.home / ".local/bin"))


if __name__ == "__main__":
    unittest.main()
