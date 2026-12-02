"""``tool_path.add_user_tool_dirs``: a run started with systemd's bare ``PATH`` still finds the user's package managers."""

import os
import stat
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
        self.uid = 4242  # not root, whoever runs the suite: every directory of the test appears to belong to it
        self.owners: dict[str, int] = {}  # path prefix -> owner, for the tests that want another one
        real_stat = os.stat

        def stat_as_user(path: str, *arguments: object, **options: object) -> os.stat_result:
            fields = list(real_stat(path, *arguments, **options))
            fields[stat.ST_UID] = next(
                (uid for prefix, uid in self.owners.items() if str(path).startswith(prefix)), self.uid
            )
            return os.stat_result(fields)

        patcher = mock.patch.object(os, "stat", stat_as_user)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.home = self.root / "home"
        self.brew = self.root / "brew"
        for patcher in (
            mock.patch.object(tool_path, "DEFAULT_BREW_PREFIX", str(self.brew)),
            mock.patch.object(tool_path.os, "geteuid", return_value=self.uid),
        ):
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

    def test_a_directory_owned_by_another_account_is_not_trusted(self) -> None:
        self.make("home/.local/bin", "brew/bin")
        self.owners[str(self.brew)] = self.uid + 1
        environ = {"PATH": SYSTEMD_DEFAULT}
        tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ["PATH"], f"{self.home / '.local/bin'}:{SYSTEMD_DEFAULT}")

    def test_a_world_writable_directory_is_not_trusted_but_a_group_writable_one_is(self) -> None:
        self.make("home/.local/bin", "home/.cargo/bin", "home/.bun/bin")
        (self.home / ".cargo/bin").chmod(0o757)
        (self.home / ".bun/bin").chmod(0o775)
        environ = {"PATH": SYSTEMD_DEFAULT}
        tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ["PATH"], f"{self.home / '.local/bin'}:{self.home / '.bun/bin'}:{SYSTEMD_DEFAULT}")

    def test_a_dotdot_spelling_is_not_taken_for_the_directory_it_might_reach(self) -> None:
        self.make("home/.local/bin")
        spelled = f"{self.home}/.local/missing/../bin"  # the lookup cannot walk through a directory that is not there
        environ = {"PATH": f"{spelled}:/usr/bin"}
        tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ["PATH"], f"{self.home / '.local/bin'}:{spelled}:/usr/bin")

    def test_a_directory_the_user_cannot_search_is_skipped_not_fatal(self) -> None:
        self.make("home/.local/bin", "home/.cargo/bin")
        environ = {"PATH": SYSTEMD_DEFAULT}
        real = os.stat  # the fixture's

        def refuse_cargo(path: str, *arguments: object, **options: object) -> os.stat_result:
            if str(path).startswith(str(self.home / ".cargo")):
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *arguments, **options)

        with mock.patch.object(os, "stat", refuse_cargo):
            tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ["PATH"], f"{self.home / '.local/bin'}:{SYSTEMD_DEFAULT}")

    def test_an_unset_path_keeps_the_default_lookup_of_the_system_commands(self) -> None:
        self.make("home/.local/bin")
        environ: dict[str, str] = {}
        tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ["PATH"], f"{self.home / '.local/bin'}:{os.defpath}")

    def test_existing_entries_are_kept_exactly_including_the_empty_one(self) -> None:
        self.make("home/.local/bin")
        environ = {"PATH": "/usr/bin::/bin"}
        tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ["PATH"], f"{self.home / '.local/bin'}:/usr/bin::/bin")

    def test_root_never_gets_user_writable_directories_in_front_of_its_path(self) -> None:
        self.make("home/.local/bin", "brew/bin")
        environ = {"PATH": SYSTEMD_DEFAULT}
        with mock.patch.object(tool_path.os, "geteuid", return_value=0):
            tool_path.add_user_tool_dirs(environ, self.home)
        self.assertEqual(environ, {"PATH": SYSTEMD_DEFAULT})


if __name__ == "__main__":
    unittest.main()
