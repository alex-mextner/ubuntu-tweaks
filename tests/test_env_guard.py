"""The environment gate (``env_guard``), the list-key backup (``key_backup``) and ``restore-keys`` (ticket #203).

Hermetic: a fake passwd home and fake dconf profiles in temporary directories, a recording settings backend, no real
dconf, no session bus, no shell. ``test_polluted_environment_replays_the_2026_11_02_incident`` runs the real
``cli.main`` for ``apply --commit --no-sudo --plain`` in the environment the autoheal unit had that night.
"""

import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Iterator
from unittest import mock

from tests.test_cli import run_main
from tests.util import TempDirCase
from ubuntu_tweaks import env_guard, key_backup
from ubuntu_tweaks.commands import restore_keys
from ubuntu_tweaks.errors import ExitCode, UbuntuTweakError
from ubuntu_tweaks.process import CommandError
from ubuntu_tweaks.settings import FakeBackend, FakeKey, FakeSchema

UID = 1000
KEY = "/org/gnome/shell/enabled-extensions"


class EnvCase(TempDirCase):
    """An account home with the standard XDG directories and a runtime directory, all temporary."""

    def setUp(self) -> None:
        super().setUp()
        self.home = self.tmp / "account"
        for name in (".config", ".local/share", ".cache", ".local/state"):
            (self.home / name).mkdir(parents=True)
        self.runtime = self.tmp / "runtime"
        self.runtime.mkdir()
        self.no_profiles = self.tmp / "no-dconf-profiles"  # never the host's /etc/dconf/profile
        self.no_profiles.mkdir()
        patcher = mock.patch.object(env_guard, "_PROFILE_DIR", self.no_profiles)
        patcher.start()
        self.addCleanup(patcher.stop)
        # a mapping the code reads instead of os.environ: the account's own, as systemd gives it
        self.clean = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_DATA_HOME": str(self.home / ".local/share"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_STATE_HOME": str(self.home / ".local/state"),
        }

    def problems(self, **env: str) -> list[str]:
        # /run/user/<uid> does not exist in a sandbox: the runtime directory is covered by its own tests
        return env_guard.problems({**self.clean, **env}, home=self.home, uid=UID)


class ProblemTests(EnvCase):
    def test_the_accounts_own_environment_has_no_problem(self) -> None:
        self.assertEqual(self.problems(), [])

    def test_unset_variables_are_not_a_problem(self) -> None:
        self.assertEqual(env_guard.problems({}, home=self.home, uid=UID), [])

    def test_home_must_be_the_passwd_home(self) -> None:
        found = self.problems(HOME=str(self.tmp / "elsewhere"))
        self.assertEqual(len(found), 1)
        self.assertIn("HOME=", found[0])
        self.assertIn("passwd", found[0])

    def test_a_symlinked_home_is_the_same_home(self) -> None:
        link = self.tmp / "home-link"
        link.symlink_to(self.home)
        self.assertEqual(self.problems(HOME=str(link)), [])

    def test_an_xdg_directory_outside_the_home_is_refused(self) -> None:
        other = self.tmp / "other"
        other.mkdir()
        found = self.problems(XDG_CONFIG_HOME=str(other))
        self.assertEqual(len(found), 1)
        self.assertIn("XDG_CONFIG_HOME", found[0])
        self.assertIn("expected inside", found[0])

    def test_an_xdg_directory_under_tmp_is_named_as_temporary(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as scratch:
            found = self.problems(XDG_DATA_HOME=scratch)
        self.assertEqual(len(found), 1)
        self.assertIn("temporary directory", found[0])

    def test_an_xdg_directory_that_does_not_exist_is_refused(self) -> None:
        found = self.problems(XDG_STATE_HOME=str(self.home / "gone"))
        self.assertEqual(len(found), 1)
        self.assertIn("does not exist", found[0])

    def test_a_relative_xdg_directory_is_refused(self) -> None:
        self.assertIn("not an absolute path", self.problems(XDG_CACHE_HOME=".cache")[0])

    def test_every_xdg_variable_is_checked(self) -> None:
        names = ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME")
        found = self.problems(**{name: str(self.tmp / "other") for name in names})
        self.assertEqual(len(found), len(names))

    def test_an_xdg_directory_that_is_a_symlink_out_of_the_home_still_names_a_path_of_the_home(self) -> None:
        elsewhere = self.tmp / "ssd-cache"
        elsewhere.mkdir()
        (self.home / ".cache").rmdir()
        (self.home / ".cache").symlink_to(elsewhere)  # ~/.cache on another disk: the autoheal unit pins %h/.cache
        self.assertEqual(self.problems(), [])

    def test_an_empty_home_is_a_problem(self) -> None:
        (found,) = self.problems(HOME="")
        self.assertIn("HOME=''", found)

    def test_the_standard_xdg_directories_may_not_exist_yet_but_a_made_up_one_may_not_be_missing(self) -> None:
        (self.home / ".cache").rmdir()
        self.assertEqual(self.problems(), [])
        self.assertIn("does not exist", self.problems(XDG_CACHE_HOME=str(self.home / "elsewhere"))[0])

    def test_a_uid_without_a_passwd_entry_is_unsafe_to_write_but_read_only_commands_still_run(self) -> None:
        with mock.patch.object(env_guard.pwd, "getpwuid", side_effect=KeyError("1000")):
            with self.assertRaises(env_guard.EnvironmentUnsafe):
                env_guard.enforce(mutating=True, env={}, stream=io.StringIO())
            out = io.StringIO()
            env_guard.enforce(mutating=False, env={}, stream=out)
        self.assertIn("passwd", out.getvalue())

    def test_the_runtime_directory_must_be_run_user_uid(self) -> None:
        found = self.problems(XDG_RUNTIME_DIR=str(self.runtime))
        self.assertEqual(len(found), 1)
        self.assertIn(f"/run/user/{UID}", found[0])

    def test_the_runtime_directory_of_the_user_session_is_accepted(self) -> None:
        with mock.patch.object(env_guard.os.path, "isdir", return_value=True):
            self.assertEqual(self.problems(XDG_RUNTIME_DIR=f"/run/user/{UID}"), [])

    def test_a_session_bus_socket_outside_the_runtime_directory_is_refused(self) -> None:
        found = self.problems(DBUS_SESSION_BUS_ADDRESS=f"unix:path={self.tmp}/bus,guid=abc")
        self.assertEqual(len(found), 1)
        self.assertIn("DBUS_SESSION_BUS_ADDRESS", found[0])

    def test_only_the_sessions_own_bus_socket_is_accepted(self) -> None:
        self.assertEqual(self.problems(DBUS_SESSION_BUS_ADDRESS=f"unix:path=/run/user/{UID}/bus"), [])
        self.assertEqual(self.problems(DBUS_SESSION_BUS_ADDRESS="unix:runtime=yes"), [])
        for foreign in ("unix:abstract=/tmp/dbus-x,guid=abc", "tcp:host=localhost,port=1", "unixexec:path=/bin/x"):
            with self.subTest(foreign):
                (found,) = self.problems(DBUS_SESSION_BUS_ADDRESS=foreign)
                self.assertIn("not the session bus socket", found)


class DconfTargetTests(EnvCase):
    def setUp(self) -> None:
        super().setUp()
        self.profiles = self.tmp / "etc-dconf-profile"
        self.profiles.mkdir()
        patcher = mock.patch.object(env_guard, "_PROFILE_DIR", self.profiles)
        patcher.start()
        self.addCleanup(patcher.stop)

    def problem(self, **env: str) -> str | None:
        return env_guard.dconf_write_problem({**self.clean, **env}, self.home)

    def test_the_default_profile_reads_the_passwd_home_database(self) -> None:
        (self.profiles / "user").write_text("user-db:user\nsystem-db:local\n", encoding="utf-8")
        self.assertIsNone(self.problem())

    def test_no_profile_file_means_user_db_user(self) -> None:
        self.assertIsNone(self.problem())

    def test_an_xdg_config_home_elsewhere_is_a_different_database(self) -> None:
        elsewhere = self.tmp / "temp-config"
        message = self.problem(XDG_CONFIG_HOME=str(elsewhere))
        assert message is not None
        self.assertIn(str(elsewhere / "dconf/user"), message)
        self.assertIn(str(self.home / ".config/dconf/user"), message)

    def test_a_profile_that_names_another_user_database_is_refused(self) -> None:
        profile = self.tmp / "scratch-profile"
        profile.write_text("user-db:scratch\n", encoding="utf-8")
        self.assertIsNotNone(self.problem(DCONF_PROFILE=str(profile)))

    def test_a_profile_that_names_the_standard_user_database_is_accepted(self) -> None:
        profile = self.tmp / "same-profile"
        profile.write_text("# comment\nuser-db:user\nfile-db:/x\n", encoding="utf-8")
        self.assertIsNone(self.problem(DCONF_PROFILE=str(profile)))

    def test_an_unreadable_named_profile_is_refused(self) -> None:
        self.assertIn("no readable user database", self.problem(DCONF_PROFILE="absent") or "")

    def test_a_profile_without_a_user_database_is_refused(self) -> None:
        (self.profiles / "system-only").write_text("system-db:local\n", encoding="utf-8")
        self.assertIn("no readable user database", self.problem(DCONF_PROFILE="system-only") or "")

    def test_a_private_bus_needs_a_scratch_dconf_writer_even_under_the_override(self) -> None:
        env = {**self.clean, env_guard.ALLOW_ENV: "1", "DBUS_SESSION_BUS_ADDRESS": "unix:abstract=/tmp/scratch"}
        scratch_profile = self.tmp / "scratch-profile"
        scratch_profile.write_text("user-db:scratch\n", encoding="utf-8")
        with mock.patch.object(env_guard, "account_home", return_value=self.home):
            with self.assertRaises(env_guard.EnvironmentUnsafe):
                env_guard.require_dconf_write_target(env)  # user-db:user: the bus's service may hold the real HOME
            # a writer not named "user" can never be the account's ~/.config/dconf/user, whatever the service's HOME
            env_guard.require_dconf_write_target({**env, "DCONF_PROFILE": str(scratch_profile)})
            env_guard.require_dconf_write_target({**env, "GSETTINGS_BACKEND": "memory"})  # nothing is written at all
            with self.assertRaises(env_guard.EnvironmentUnsafe):  # the dconf tool ignores the memory backend
                env_guard.require_dconf_write_target({**env, "GSETTINGS_BACKEND": "memory"}, via_cli=True)

    def test_a_profile_named_user_that_does_not_exist_is_dconfs_built_in_one(self) -> None:
        self.assertIsNone(self.problem(DCONF_PROFILE="user"))

    def test_a_leaked_dconf_user_config_dir_moves_the_database_the_check_expects(self) -> None:
        self.assertIn("dconf database", self.problem(DCONF_USER_CONFIG_DIR=".scratch-dconf") or "")

    def test_home_is_the_base_when_xdg_config_home_is_unset_like_glib(self) -> None:
        env = {"HOME": str(self.tmp / "nested")}
        self.assertIn("dconf database", env_guard.dconf_write_problem(env, self.home) or "")

    def test_an_inline_comment_or_binary_junk_in_the_profile_is_handled(self) -> None:
        (self.profiles / "user").write_text("user-db:user  # personal\n", encoding="utf-8")
        self.assertIsNone(self.problem())
        (self.profiles / "user").write_bytes(b"\xff\xfe\x00user-db:user")
        self.assertIn("no readable user database", self.problem() or "")

    def test_the_memory_backend_of_tests_is_not_dconf(self) -> None:
        self.assertIsNone(self.problem(GSETTINGS_BACKEND="memory", XDG_CONFIG_HOME=str(self.tmp / "x")))

    def test_the_override_lets_a_scratch_session_through_but_never_an_unattended_run(self) -> None:
        profile = self.tmp / "scratch-profile"
        profile.write_text("user-db:scratch\n", encoding="utf-8")
        bad = {
            **self.clean,
            "XDG_CONFIG_HOME": str(self.tmp / "scratch"),
            "DCONF_PROFILE": str(profile),
            "DBUS_SESSION_BUS_ADDRESS": "unix:abstract=/tmp/scratch",  # a private bus with its own dconf writer
        }
        with mock.patch.object(env_guard, "account_home", return_value=self.home):
            env_guard.require_dconf_write_target({**bad, env_guard.ALLOW_ENV: "1"})
            with self.assertRaises(env_guard.EnvironmentUnsafe):
                env_guard.require_dconf_write_target(bad)
            with self.assertRaises(env_guard.EnvironmentUnsafe):
                env_guard.require_dconf_write_target({**bad, env_guard.ALLOW_ENV: "1", env_guard.UNATTENDED_ENV: "1"})


class EnforceTests(EnvCase):
    def enforce(self, env: dict[str, str], *, mutating: bool) -> str:
        out = io.StringIO()
        with mock.patch.object(env_guard, "account_home", return_value=self.home):
            env_guard.enforce(mutating=mutating, env=env, stream=out)
        return out.getvalue()

    def test_a_mutating_command_is_refused_with_exit_8_naming_the_variable(self) -> None:
        with self.assertRaises(env_guard.EnvironmentUnsafe) as caught:
            self.enforce({"HOME": str(self.tmp / "elsewhere")}, mutating=True)
        self.assertEqual(caught.exception.exit_code, ExitCode.ENVIRONMENT)
        self.assertEqual(int(ExitCode.ENVIRONMENT), 8)
        self.assertIn("HOME=", str(caught.exception))

    def test_the_dconf_database_is_part_of_the_gate_before_anything_is_planned(self) -> None:
        profiles = self.tmp / "profiles"
        profiles.mkdir()
        scratch = self.home / "scratch"
        (scratch / "dconf").mkdir(parents=True)
        env = {**self.clean, "XDG_CONFIG_HOME": str(scratch)}  # inside the home and existing: the XDG rules pass
        with mock.patch.object(env_guard, "_PROFILE_DIR", profiles):
            with self.assertRaises(env_guard.EnvironmentUnsafe) as caught:
                self.enforce(env, mutating=True)
            self.assertIn("dconf database", str(caught.exception))
            self.assertIn("dconf database", self.enforce(env, mutating=False))  # status warns too

    def test_the_memory_backend_exemption_does_not_cover_commands_that_write_with_the_dconf_tool(self) -> None:
        env = {**self.clean, "GSETTINGS_BACKEND": "memory", "XDG_CONFIG_HOME": str(self.home / ".config2")}
        self.assertIsNone(env_guard.dconf_write_problem(env, self.home))
        self.assertIn("dconf database", env_guard.dconf_write_problem(env, self.home, via_cli=True) or "")

    def test_a_read_only_command_warns_loudly_and_runs(self) -> None:
        warning = self.enforce({"HOME": str(self.tmp / "elsewhere")}, mutating=False)
        self.assertIn("WARNING", warning)
        self.assertIn("HOME=", warning)
        self.assertIn("exit 8", warning)

    def test_a_sane_environment_is_silent_in_both_modes(self) -> None:
        self.assertEqual(self.enforce(dict(self.clean), mutating=True), "")
        self.assertEqual(self.enforce(dict(self.clean), mutating=False), "")

    def test_the_override_does_not_open_the_real_dconf_service(self) -> None:
        profiles = self.tmp / "profiles"
        profiles.mkdir()
        scratch = self.home / "scratch"
        scratch.mkdir()
        scratch_profile = self.tmp / "scratch-profile"
        scratch_profile.write_text("user-db:scratch\n", encoding="utf-8")
        polluted = {
            **self.clean,
            "XDG_CONFIG_HOME": str(scratch),
            "DCONF_PROFILE": str(scratch_profile),
            env_guard.ALLOW_ENV: "1",
        }
        with mock.patch.object(env_guard, "_PROFILE_DIR", profiles):
            # no private bus, no memory backend: a write would reach the session's own service from a foreign database
            with self.assertRaises(env_guard.EnvironmentUnsafe):
                env_guard.require_dconf_write_target(polluted)
            for private in (
                {"GSETTINGS_BACKEND": "memory"},
                {"DBUS_SESSION_BUS_ADDRESS": "unix:abstract=/tmp/scratch"},
            ):
                with self.subTest(private):
                    env_guard.require_dconf_write_target({**polluted, **private})

    def test_the_override_with_a_reachable_real_service_is_refused_before_anything_is_planned(self) -> None:
        env = {"HOME": str(self.tmp / "elsewhere"), env_guard.ALLOW_ENV: "1"}  # no private bus, no memory backend
        with self.assertRaises(env_guard.EnvironmentUnsafe) as caught:
            self.enforce(env, mutating=True)
        self.assertIn("dconf database", str(caught.exception))

    def test_the_override_runs_a_mutating_command_with_a_warning_and_a_read_only_one_silently(self) -> None:
        profile = self.tmp / "scratch-profile"
        profile.write_text("user-db:scratch\n", encoding="utf-8")
        env = {
            "HOME": str(self.tmp / "elsewhere"),
            env_guard.ALLOW_ENV: "1",
            "DCONF_PROFILE": str(profile),
            "DBUS_SESSION_BUS_ADDRESS": "unix:abstract=/tmp/scratch",
        }
        self.assertIn("overrides the environment check", self.enforce(dict(env), mutating=True))
        self.assertEqual(self.enforce(dict(env), mutating=False), "")

    def test_the_override_is_not_honored_under_the_autoheal_unit(self) -> None:
        env = {"HOME": str(self.tmp / "elsewhere"), env_guard.ALLOW_ENV: "1", env_guard.UNATTENDED_ENV: "1"}
        self.assertFalse(env_guard.override_honored(env))
        with self.assertRaises(env_guard.EnvironmentUnsafe):
            self.enforce(env, mutating=True)
        self.assertIn("WARNING", self.enforce(env, mutating=False))


class ManagerEnvironmentTests(EnvCase):
    def listing(self, **env: str) -> str:
        values = {"HOME": str(self.home), "XDG_RUNTIME_DIR": f"/run/user/{UID}", **env}
        return "\n".join(f"{name}={value}" for name, value in values.items())

    def problems_of(self, **env: str) -> list[str]:
        with mock.patch.object(env_guard.os.path, "isdir", return_value=True):
            return env_guard.manager_problems(self.listing(**env), home=self.home, uid=UID)

    def test_the_accounts_own_manager_environment_has_no_problem(self) -> None:
        self.assertEqual(self.problems_of(), [])

    def test_systemd_quoted_values_are_decoded_before_they_are_judged(self) -> None:
        spaced = self.home / "Dropbox (Personal)" / "dots"
        spaced.mkdir(parents=True)
        listing = f"HOME={self.home}\nUBUNTU_TWEAK_PROFILE=$'{spaced}'\n"
        self.assertEqual(env_guard.manager_problems(listing, home=self.home, uid=UID), [])

    def test_a_moved_data_or_state_directory_in_the_manager_is_refused_like_a_moved_config_directory(self) -> None:
        (found,) = self.problems_of(XDG_DATA_HOME=str(self.home / ".xdg/data"))
        self.assertIn("XDG_DATA_HOME", found)
        self.assertEqual(self.problems_of(XDG_STATE_HOME=str(self.home / ".local/state")), [])

    def test_a_polluted_manager_environment_is_named(self) -> None:
        found = self.problems_of(HOME=str(self.tmp / "nested"), XDG_DATA_HOME=str(self.tmp / "nested/data"))
        self.assertTrue(all(item.startswith("the systemd user manager's") for item in found))
        self.assertEqual(len(found), 3)  # HOME, XDG_DATA_HOME outside the home, and it is not the pinned default

    def test_a_session_wide_xdg_config_home_elsewhere_is_refused_because_the_dconf_service_inherits_it(self) -> None:
        (found,) = self.problems_of(XDG_CONFIG_HOME=str(self.home / ".xdg/config"))
        self.assertIn("dconf service writes its database", found)
        self.assertEqual(self.problems_of(XDG_CONFIG_HOME=str(self.home / ".config")), [])


class OverrideLeftoverTests(EnvCase):
    def test_an_override_with_the_real_bus_and_a_foreign_xdg_directory_never_writes(self) -> None:
        env = {**self.clean, env_guard.ALLOW_ENV: "1", "XDG_DATA_HOME": str(self.tmp / "scratch-data")}
        with mock.patch.object(env_guard, "account_home", return_value=self.home):
            with self.assertRaises(env_guard.EnvironmentUnsafe) as caught:
                env_guard.require_dconf_write_target(env)  # real bus, real database: only the override is "foreign"
            self.assertIn("not confined", str(caught.exception))

    def test_an_exported_override_in_a_clean_environment_changes_nothing(self) -> None:
        env = {**self.clean, env_guard.ALLOW_ENV: "1"}
        with mock.patch.object(env_guard, "account_home", return_value=self.home):
            self.assertFalse(env_guard.scratch_session(env))
            env_guard.require_dconf_write_target(env)  # the ordinary rule: it reads the database the session writes


class SteeringTests(EnvCase):
    def test_a_profile_reached_through_a_symlink_out_of_the_home_is_still_in_the_home(self) -> None:
        elsewhere = self.tmp / "other-disk"
        elsewhere.mkdir()
        (self.home / "dots").symlink_to(elsewhere)
        self.assertEqual(
            env_guard.steering_problems({"UBUNTU_TWEAK_PROFILE": str(self.home / "dots")}, home=self.home), []
        )

    def test_a_profile_or_checkout_variable_must_name_a_directory_inside_the_home(self) -> None:
        mine = self.home / "dots/ubuntu"
        mine.mkdir(parents=True)
        self.assertEqual(env_guard.steering_problems({"UBUNTU_TWEAK_PROFILE": str(mine)}, home=self.home), [])
        self.assertEqual(env_guard.steering_problems({}, home=self.home), [])
        for bad in (str(self.tmp / "scratch-profile"), str(self.home / "gone")):
            with self.subTest(bad):
                (found,) = env_guard.steering_problems({"UBUNTU_TWEAKS_DIR": bad}, home=self.home)
                self.assertIn("UBUNTU_TWEAKS_DIR", found)

    def test_the_repair_sets_the_variables_that_have_one_right_value_and_unsets_the_rest(self) -> None:
        from ubuntu_tweaks.commands import env_check

        found = [
            "the systemd user manager's HOME='/tmp/x' is not the account's home",
            "XDG_CACHE_HOME=/tmp/x/c is a temp",
        ]
        advice = env_check._repair_advice(found)
        self.assertIn("systemctl --user set-environment HOME=", advice)
        self.assertIn("systemctl --user unset-environment XDG_CACHE_HOME", advice)
        self.assertNotIn("unset-environment HOME", advice)

    def test_an_unreadable_manager_fails_the_unattended_check(self) -> None:
        with (
            mock.patch.dict(os.environ, {env_guard.UNATTENDED_ENV: "1", "GSETTINGS_BACKEND": "memory"}),
            mock.patch("ubuntu_tweaks.commands.env_check.run_command", side_effect=FileNotFoundError("systemctl")),
            mock.patch.object(env_guard, "enforce"),
            mock.patch.object(env_guard, "require_dconf_write_target"),
        ):
            os.environ.pop(env_guard.ALLOW_ENV, None)
            code, _, err = run_main("env-check")
        self.assertEqual(code, 8)
        self.assertIn("unchecked", err)

    def test_env_check_names_the_command_that_unsets_the_leaked_variable(self) -> None:
        with (
            mock.patch.dict(
                os.environ, {"GSETTINGS_BACKEND": "memory", "UBUNTU_TWEAK_PROFILE": str(self.tmp / "leaked")}
            ),
            mock.patch("ubuntu_tweaks.commands.env_check.run_command", return_value=""),
            mock.patch.object(env_guard, "enforce"),
            mock.patch.object(env_guard, "require_dconf_write_target"),
        ):
            os.environ.pop(env_guard.ALLOW_ENV, None)
            code, _, err = run_main("env-check")
        self.assertEqual(code, 8)
        self.assertRegex(err, r"systemctl --user unset-environment .*UBUNTU_TWEAK_PROFILE")  # the suite's own
        # UBUNTU_TWEAKS_DIR may sit outside the home too: the command names every leaked variable

    def test_dry_run_of_a_standalone_command_still_says_so(self) -> None:
        with mock.patch("ubuntu_tweaks.commands.env_check.run_command", return_value=""):
            code, _, err = run_main("--dry-run", "restore-keys")
        self.assertEqual(code, 0)
        self.assertIn("dry run: nothing was changed", err)


class IncidentReplayTests(TempDirCase):
    """The environment of autoheal.service at 2026-11-02 00:08:47: a nested shell's temporary directory, deleted."""

    def polluted(self) -> dict[str, str]:
        nested = self.tmp / "nested-shell-env"
        env = {
            "HOME": str(nested),
            "XDG_RUNTIME_DIR": str(nested / "runtime"),
            "XDG_CONFIG_HOME": str(nested / "config"),
            "XDG_DATA_HOME": str(nested / "data"),
            "XDG_CACHE_HOME": str(nested / "cache"),
            "XDG_STATE_HOME": str(nested / "state"),
            "WAYLAND_DISPLAY": "d2da-nested-2313994",
        }
        return env  # the directory was never created here, like the deleted one

    @contextlib.contextmanager
    def environment(self, extra: dict[str, str] | None = None) -> Iterator[None]:
        with mock.patch.dict(os.environ, self.polluted()):
            os.environ.pop(env_guard.ALLOW_ENV, None)
            os.environ.pop(env_guard.UNATTENDED_ENV, None)
            os.environ.update(extra or {})
            yield

    def test_polluted_environment_replays_the_2026_11_02_incident(self) -> None:
        backend = FakeBackend(
            [FakeSchema("org.gnome.shell", {"enabled-extensions": FakeKey("as", "@as []")}, path="/org/gnome/shell/")]
        )
        backend.set_user("org.gnome.shell", None, "enabled-extensions", "['a@b', 'c@d', 'e@f', 'g@h', 'i@j']")
        with (
            self.environment({env_guard.UNATTENDED_ENV: "1", env_guard.ALLOW_ENV: "1"}),
            mock.patch("ubuntu_tweaks.reconcile.open_backend", return_value=backend) as opened,
        ):
            code, out, err = run_main("apply", "--commit", "--no-sudo", "--plain")
        self.assertEqual(code, 8)
        self.assertEqual(code, int(ExitCode.ENVIRONMENT))
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
            self.assertIn(f"{name}=", err)
        self.assertIn("refusing to change anything", err)
        self.assertEqual(out, "")
        opened.assert_not_called()  # the real apply handler never ran: no settings backend was even opened
        self.assertEqual(backend.writes, [])
        self.assertEqual(backend.resets, [])

    def test_the_same_polluted_environment_still_lets_a_preview_run_with_a_loud_warning(self) -> None:
        with self.environment():
            code, _, err = run_main("list")
        self.assertEqual(code, 0)
        self.assertIn("WARNING: this is not the account's own environment", err)
        self.assertIn("HOME=", err)

    def test_dry_run_of_apply_is_a_preview_and_not_refused(self) -> None:
        with self.environment(), mock.patch("ubuntu_tweaks.commands.apply.run", return_value=0) as handler:
            code, _, err = run_main("apply", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("WARNING", err)
        handler.assert_called_once()

    def test_update_commit_is_refused_too(self) -> None:
        with self.environment(), mock.patch("ubuntu_tweaks.commands.update.run") as handler:
            code, _, err = run_main("update", "--commit")
        self.assertEqual(code, 8)
        self.assertIn("HOME=", err)
        handler.assert_not_called()

    def test_env_check_fails_with_exit_8_in_the_polluted_environment(self) -> None:
        with self.environment():
            code, _, err = run_main("env-check")
        self.assertEqual(code, 8)
        self.assertIn("HOME=", err)

    def scratch_session(self) -> dict[str, str]:
        profile = self.tmp / "scratch-profile"
        profile.write_text("user-db:scratch\n", encoding="utf-8")
        return {
            env_guard.ALLOW_ENV: "1",
            "DCONF_PROFILE": str(profile),
            "DBUS_SESSION_BUS_ADDRESS": "unix:abstract=/tmp/scratch",
        }

    def test_env_check_in_a_declared_scratch_session_passes_but_says_it_is_not_the_account_s(self) -> None:
        with self.environment(self.scratch_session()):
            code, out, _ = run_main("env-check")
        self.assertEqual(code, 0)
        self.assertIn("NOT the account's own", out)
        self.assertNotIn("environment is the account's own", out)

    def test_env_check_resolves_no_profile_and_no_checkout(self) -> None:
        with (
            self.environment(self.scratch_session()),
            mock.patch("ubuntu_tweaks.cli._resolve_profile", side_effect=AssertionError("profile looked up")),
        ):
            self.assertEqual(run_main("env-check")[0], 0)

    def test_env_check_fails_when_the_systemd_user_manager_holds_the_polluted_environment(self) -> None:
        polluted = f"HOME={self.tmp / 'nested'}\nXDG_RUNTIME_DIR=/run/user/{os.getuid()}\n"
        with (
            mock.patch.dict(os.environ, {"GSETTINGS_BACKEND": "memory"}),
            mock.patch("ubuntu_tweaks.commands.env_check.run_command", return_value=polluted),
            mock.patch.object(env_guard, "require_dconf_write_target"),
            mock.patch.object(env_guard, "enforce"),
        ):
            os.environ.pop(env_guard.ALLOW_ENV, None)
            code, _, err = run_main("env-check")
        self.assertEqual(code, 8)
        self.assertIn("systemd user manager", err)

    def test_env_check_fails_even_under_the_override_when_the_real_service_is_reachable(self) -> None:
        with self.environment({env_guard.ALLOW_ENV: "1", "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}):
            code, _, err = run_main("env-check")
        self.assertEqual(code, 8)
        self.assertIn("dconf database", err)

    def test_the_memory_backend_does_not_cover_a_run_that_can_reach_the_live_bus_through_the_dconf_tool(self) -> None:
        reachable = {env_guard.ALLOW_ENV: "1", "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
        with self.environment(reachable), mock.patch("ubuntu_tweaks.commands.apply.run") as handler:
            # GSETTINGS_BACKEND=memory is the test suite's own; `dconf load` of a migration would ignore it
            code, _, err = run_main("apply", "--commit", "--no-sudo")
        self.assertEqual(code, 8)
        self.assertIn("dconf database", err)
        handler.assert_not_called()

    def test_finish_without_yes_is_refused_too_but_its_dry_run_is_not(self) -> None:
        with self.environment(), mock.patch("ubuntu_tweaks.commands.finish.run", return_value=0) as handler:
            code, _, err = run_main("finish")
            self.assertEqual(code, 8)
            self.assertIn("HOME=", err)
            handler.assert_not_called()
            self.assertEqual(run_main("--dry-run", "finish")[0], 0)


class GioBackendWiringTests(TempDirCase):
    """``GioBackend.write`` on GSettings' in-memory backend: refusal writes nothing, a write leaves a backup."""

    def setUp(self) -> None:
        super().setUp()
        try:
            from gi.repository import GLib

            from ubuntu_tweaks.settings import GioBackend
        except ImportError as error:
            self.skipTest(f"PyGObject unavailable: {error}")
        compile_schemas = shutil.which("glib-compile-schemas", path="/usr/bin:/bin") or shutil.which(
            "glib-compile-schemas"
        )
        if compile_schemas is None:
            self.skipTest("glib-compile-schemas is required")
        schemas = self.tmp / "schemas"
        schemas.mkdir()
        (schemas / "test.envguard.gschema.xml").write_text(
            '<schemalist><schema id="test.envguard" path="/test/envguard/">'
            '<key name="names" type="as"><default>[\'a\']</default></key>'
            '<key name="count" type="u"><default>3</default></key></schema></schemalist>',
            encoding="utf-8",
        )
        subprocess.run([compile_schemas, str(schemas)], check=True, capture_output=True)
        self.glib = GLib
        self.backend = GioBackend([schemas])
        self.backups = self.tmp / "backups"
        patcher = mock.patch.dict(os.environ, {key_backup.BACKUP_DIR_ENV: str(self.backups)})
        patcher.start()
        self.addCleanup(patcher.stop)
        quiet = mock.patch("sys.stderr", io.StringIO())  # key_backup says where it saved each value
        quiet.start()
        self.addCleanup(quiet.stop)
        self.addCleanup(key_backup.new_run)
        key_backup.new_run()
        self.clear()  # GSettings' memory backend is process-global: start from, and leave, unset keys
        self.addCleanup(self.clear)

    def clear(self) -> None:
        for key in ("names", "count"):
            self.backend._open("test.envguard", None, key).reset(key)

    def names(self) -> list[str] | None:
        value = self.backend.user_value("test.envguard", None, "names")
        return None if value is None else list(value.unpack())

    def test_the_memory_backend_is_refused_outside_a_declared_scratch_session(self) -> None:
        from ubuntu_tweaks.gsettings_tools import UntrustedBackendError
        from ubuntu_tweaks.settings import GioBackend

        with mock.patch.dict(os.environ):
            os.environ.pop(env_guard.ALLOW_ENV, None)
            with self.assertRaises(UntrustedBackendError):
                GioBackend()

    def test_a_refused_write_changes_nothing_and_leaves_no_backup(self) -> None:
        with mock.patch.object(env_guard, "dconf_write_problem", return_value="a different database"):
            with mock.patch.dict(os.environ):
                os.environ.pop(env_guard.ALLOW_ENV, None)
                with self.assertRaises(env_guard.EnvironmentUnsafe):
                    self.backend.write("test.envguard", None, "names", self.glib.Variant.new_strv(["x"]))
                with self.assertRaises(env_guard.EnvironmentUnsafe):
                    self.backend.reset("test.envguard", None, "names")
        self.assertIsNone(self.names())
        self.assertFalse(self.backups.exists())

    def test_replacing_a_list_saves_its_previous_value_first(self) -> None:
        self.backend.write("test.envguard", None, "names", self.glib.Variant.new_strv(["one", "two"]))
        self.backend.write("test.envguard", None, "names", self.glib.Variant.new_strv(["one"]))
        run = key_backup.runs(self.backups)[0]
        entries = key_backup.entries_of(run)
        self.assertEqual([(e.key, e.state, e.value) for e in entries][0], ("/test/envguard/names", "unset", None))
        self.assertEqual([(e.state, e.value) for e in entries][1], ("set", "['one', 'two']"))
        self.assertEqual(self.names(), ["one"])

    def test_the_first_backup_of_a_run_is_the_value_from_before_the_run(self) -> None:
        self.backend.write("test.envguard", None, "names", self.glib.Variant.new_strv(["real1", "real2"]))
        key_backup.new_run()  # a new process run
        self.backend.write("test.envguard", None, "names", self.glib.Variant.new_strv(["clobbered"]))
        self.backend.write("test.envguard", None, "names", self.glib.Variant.new_strv(["clobbered", "again"]))
        (entry,) = key_backup.run_entries(key_backup.last_run(self.backups))
        self.assertEqual((entry.key, entry.state, entry.value), ("/test/envguard/names", "set", "['real1', 'real2']"))

    def test_an_unchanged_write_and_a_scalar_key_leave_no_backup(self) -> None:
        self.backend.write("test.envguard", None, "names", self.glib.Variant.new_strv(["one"]))
        before = list(self.backups.rglob("*.dconf"))
        self.backend.write("test.envguard", None, "names", self.glib.Variant.new_strv(["one"]))
        self.backend.write("test.envguard", None, "count", self.glib.Variant("u", 5))
        self.assertEqual(list(self.backups.rglob("*.dconf")), before)

    def test_a_backup_that_cannot_be_written_stops_the_write(self) -> None:
        self.backups.parent.mkdir(parents=True, exist_ok=True)
        self.backups.write_text("a file where the directory should be", encoding="utf-8")
        with self.assertRaises(key_backup.BackupError):
            self.backend.write("test.envguard", None, "names", self.glib.Variant.new_strv(["x"]))
        self.assertIsNone(self.names())


class KeyBackupTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        profiles = self.tmp / "no-dconf-profiles"  # never the host's /etc/dconf/profile
        profiles.mkdir()
        patcher = mock.patch.object(env_guard, "_PROFILE_DIR", profiles)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = self.tmp / "key-backups"
        key_backup.new_run()
        self.addCleanup(key_backup.new_run)

    def test_the_default_location_is_under_the_passwd_home_not_xdg_state_home(self) -> None:
        env = {"XDG_STATE_HOME": str(self.tmp / "polluted"), "HOME": str(self.tmp / "polluted")}
        with mock.patch.object(env_guard, "account_home", return_value=self.tmp / "account"):
            self.assertEqual(key_backup.backup_root(env), self.tmp / "account/.local/state/ubuntu-tweaks/key-backups")

    def test_the_test_seam_is_ignored_unless_the_override_is_honored(self) -> None:
        seam = {key_backup.BACKUP_DIR_ENV: str(self.tmp / "seam")}
        with mock.patch.object(env_guard, "account_home", return_value=self.tmp / "account"):
            self.assertNotEqual(key_backup.backup_root(seam), self.tmp / "seam")
            foreign = {**seam, env_guard.ALLOW_ENV: "1", "HOME": str(self.tmp / "scratch-home")}
            self.assertEqual(key_backup.backup_root(foreign), self.tmp / "seam")
            clean = {
                **seam,
                env_guard.ALLOW_ENV: "1",
            }  # an exported override in a clean environment is no scratch session
            self.assertNotEqual(key_backup.backup_root(clean), self.tmp / "seam")
            unattended = {**foreign, env_guard.UNATTENDED_ENV: "1"}
            self.assertNotEqual(key_backup.backup_root(unattended), self.tmp / "seam")

    def test_a_scratch_session_that_would_back_up_into_the_real_store_is_refused(self) -> None:
        account = self.tmp / "account"
        with mock.patch.object(env_guard, "account_home", return_value=account):
            with self.assertRaises(key_backup.BackupError):
                key_backup.backup_root(
                    {env_guard.ALLOW_ENV: "1", "HOME": str(account), "XDG_STATE_HOME": str(account / ".local/state")}
                    | {"XDG_DATA_HOME": str(self.tmp / "scratch-data")}  # foreign: this is a scratch session
                )

    def test_the_memory_backend_needs_a_declared_scratch_session_not_just_an_exported_override(self) -> None:
        try:
            from ubuntu_tweaks.gsettings_tools import UntrustedBackendError
            from ubuntu_tweaks.settings import GioBackend
        except ImportError as error:
            self.skipTest(f"PyGObject unavailable: {error}")
        account = self.tmp / "account"
        for name in (".config", ".local/share", ".cache", ".local/state"):
            (account / name).mkdir(parents=True)
        clean = {
            "HOME": str(account),
            "XDG_CONFIG_HOME": str(account / ".config"),
            "XDG_DATA_HOME": str(account / ".local/share"),
            "XDG_CACHE_HOME": str(account / ".cache"),
            "XDG_STATE_HOME": str(account / ".local/state"),
            env_guard.ALLOW_ENV: "1",
            "GSETTINGS_BACKEND": "memory",
        }
        with (
            mock.patch.object(env_guard, "account_home", return_value=account),
            mock.patch.dict(os.environ, clean, clear=True),
        ):
            with self.assertRaises(UntrustedBackendError):
                GioBackend()

    def test_a_run_being_restored_and_the_originals_are_never_pruned_by_restore_runs(self) -> None:
        with mock.patch.object(key_backup, "KEEP_RUNS", 2), contextlib.redirect_stderr(io.StringIO()):
            key_backup.record(KEY, "['original']", root=self.root)
            (original,) = key_backup.runs(self.root)
            key_backup.new_run()
            key_backup.hold(original)
            for _ in range(3):
                key_backup.new_run()
                key_backup.hold(original)
                key_backup.mark_restore(root=self.root)
        self.assertEqual(key_backup.last_run(self.root), original)  # restore runs never push out an original
        self.assertLessEqual(len(key_backup.runs(self.root)), 3)  # KEEP_RUNS - 1 newest + the original + the new run

    def test_an_empty_run_directory_does_not_hide_an_older_run_and_stray_directories_are_not_runs(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            key_backup.record(KEY, "['good']", root=self.root)
        good = key_backup.runs(self.root)[0]
        (self.root / "99991231T235959999999Z-1").mkdir()  # what a failed write leaves: a run with nothing in it
        (self.root / "zzz-hand-made").mkdir()
        self.assertEqual(key_backup.last_run(self.root), good)
        self.assertNotIn("zzz-hand-made", [run.name for run in key_backup.runs(self.root)])

    def test_a_backup_directory_override_inside_the_real_store_is_refused_too(self) -> None:
        account = self.tmp / "account"
        inside = account / ".local/state/ubuntu-tweaks/key-backups/scratch"
        with mock.patch.object(env_guard, "account_home", return_value=account):
            with self.assertRaises(key_backup.BackupError):
                key_backup.backup_root(
                    {
                        env_guard.ALLOW_ENV: "1",
                        key_backup.BACKUP_DIR_ENV: str(inside),
                        "XDG_DATA_HOME": str(self.tmp / "scratch-data"),
                    }
                )

    def test_only_the_newest_runs_are_kept(self) -> None:
        with mock.patch.object(key_backup, "KEEP_RUNS", 2), contextlib.redirect_stderr(io.StringIO()):
            for number in range(4):
                key_backup.new_run()
                key_backup.record(KEY, f"['v{number}']", root=self.root)
        self.assertEqual(len(key_backup.runs(self.root)), 2)
        self.assertEqual(key_backup.run_entries(key_backup.last_run(self.root))[0].value, "['v3']")

    def test_a_scratch_session_never_backs_up_into_the_real_home(self) -> None:
        scratch = {env_guard.ALLOW_ENV: "1", "HOME": str(self.tmp / "scratch-home")}
        with mock.patch.object(env_guard, "account_home", return_value=self.tmp / "account"):
            root = key_backup.backup_root(scratch)
            self.assertEqual(root, self.tmp / "scratch-home/.local/state/ubuntu-tweaks/key-backups")
            state = {**scratch, "XDG_STATE_HOME": str(self.tmp / "scratch-state")}
            self.assertEqual(key_backup.backup_root(state), self.tmp / "scratch-state/ubuntu-tweaks/key-backups")

    def test_a_backup_reads_like_dconf_dump_with_header_comments(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as log:
            path = key_backup.record(KEY, "['a@b', 'c@d']", root=self.root)
        text = path.read_text(encoding="utf-8")
        self.assertIn("# key: /org/gnome/shell/enabled-extensions\n", text)
        self.assertIn("# state: set\n[org/gnome/shell]\nenabled-extensions=['a@b', 'c@d']\n", text)
        self.assertIn(str(path), log.getvalue())  # logged

    def test_an_unset_key_is_recorded_without_a_section(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            path = key_backup.record(KEY, None, root=self.root)
        self.assertIn("# state: unset\n", path.read_text(encoding="utf-8"))
        self.assertNotIn("[", path.read_text(encoding="utf-8"))
        (entry,) = key_backup.run_entries(key_backup.last_run(self.root))
        self.assertEqual((entry.state, entry.value), ("unset", None))

    def test_one_run_is_one_directory_in_write_order(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            first = key_backup.record(KEY, "['a']", root=self.root)
            second = key_backup.record("/org/gnome/shell/disabled-extensions", "['b']", root=self.root)
        self.assertEqual(first.parent, second.parent)
        self.assertTrue(first.name.startswith("001-"))
        self.assertTrue(second.name.startswith("002-"))

    def test_a_corrupt_backup_is_skipped_not_fatal(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            path = key_backup.record(KEY, "['a']", root=self.root)
        (path.parent / "002-broken.dconf").write_text("nothing useful\n", encoding="utf-8")
        self.assertEqual([entry.value for entry in key_backup.run_entries(key_backup.last_run(self.root))], ["['a']"])


class RestoreKeysTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.tmp / "key-backups"
        profile = self.tmp / "scratch-dconf-profile"
        profile.write_text("user-db:scratch\n", encoding="utf-8")
        scratch = {  # a declared scratch session on a private bus with its own dconf writer: nothing host-dependent
            key_backup.BACKUP_DIR_ENV: str(self.root),
            "XDG_CONFIG_HOME": str(self.tmp / "scratch-config"),
            "DCONF_PROFILE": str(profile),
            "DBUS_SESSION_BUS_ADDRESS": "unix:abstract=/tmp/ubuntu-tweak-test-bus",
        }
        patcher = mock.patch.dict(os.environ, scratch)
        patcher.start()
        self.addCleanup(patcher.stop)
        key_backup.new_run()
        self.addCleanup(key_backup.new_run)
        with contextlib.redirect_stderr(io.StringIO()):
            key_backup.record(KEY, "['real1', 'real2']", root=self.root)
            key_backup.record(KEY, "['clobbered']", root=self.root)
        key_backup.new_run()  # whatever restore-keys records is a new run

    def calls(self, current: str = "['clobbered']\n") -> tuple[list[list[str]], mock.MagicMock]:
        seen: list[list[str]] = []

        def fake(argv: list[str], **kwargs: object) -> str:
            seen.append(list(argv))
            return current if argv[1] == "read" else ""

        patcher = mock.patch.object(restore_keys, "run_command", side_effect=fake)
        return seen, patcher.start()

    def test_listing_names_the_runs_and_keys(self) -> None:
        code, out, _ = run_main("restore-keys")
        self.assertEqual(code, 0)
        self.assertIn(KEY, out)

    def test_last_previews_the_value_from_before_the_run_and_writes_nothing(self) -> None:
        seen, patcher = self.calls()
        self.addCleanup(patcher.stop)
        code, out, _ = run_main("restore-keys", "--last")
        self.assertEqual(code, 0)
        self.assertIn(f"{KEY} -> ['real1', 'real2']", out)
        self.assertEqual(seen, [])

    def test_last_commit_writes_the_old_list_back_and_backs_up_what_it_replaced(self) -> None:
        seen, patcher = self.calls()
        self.addCleanup(patcher.stop)
        code, out, err = run_main("restore-keys", "--last", "--commit")
        self.assertEqual(code, 0, err)
        self.assertEqual(seen, [["dconf", "read", KEY], ["dconf", "write", KEY, "['real1', 'real2']"]])
        self.assertIn(f"restored {KEY}", out)
        undo_run = key_backup.runs(self.root)[0]
        self.assertTrue(key_backup.is_restore(undo_run))
        (undo,) = key_backup.run_entries(undo_run)
        self.assertEqual(undo.value, "['clobbered']")  # a restore can itself be undone with --run

    def test_repeating_last_commit_restores_the_same_run_not_the_values_the_restore_replaced(self) -> None:
        seen, patcher = self.calls()
        self.addCleanup(patcher.stop)
        run_main("restore-keys", "--last", "--commit")
        key_backup.new_run()
        seen.clear()
        code, _, err = run_main("restore-keys", "--last", "--commit")
        self.assertEqual(code, 0, err)
        self.assertEqual(seen[-1], ["dconf", "write", KEY, "['real1', 'real2']"])

    def test_run_undoes_a_restore_and_an_unknown_run_is_an_error(self) -> None:
        seen, patcher = self.calls()
        self.addCleanup(patcher.stop)
        run_main("restore-keys", "--last", "--commit")
        undo_run = key_backup.runs(self.root)[0]
        key_backup.new_run()
        seen.clear()
        self.assertEqual(run_main("restore-keys", "--run", undo_run.name, "--commit")[0], 0)
        self.assertEqual(seen[-1], ["dconf", "write", KEY, "['clobbered']"])
        code, _, err = run_main("restore-keys", "--run", "nope")
        self.assertEqual(code, 2)
        self.assertIn("no key backup run named nope", err)

    def test_an_unreadable_backup_file_is_skipped(self) -> None:
        run = key_backup.runs(self.root)[0]
        (run / "009-bad.dconf").write_bytes(b"\xff\xfe\x00")
        (run / "010-dir.dconf").mkdir()
        self.assertEqual([entry.value for entry in key_backup.run_entries(run)], ["['real1', 'real2']"])

    def test_a_key_that_had_no_user_value_is_reset(self) -> None:
        shutil.rmtree(self.root)
        with contextlib.redirect_stderr(io.StringIO()):
            key_backup.record(KEY, None, root=self.root)
        key_backup.new_run()
        seen, patcher = self.calls("")
        self.addCleanup(patcher.stop)
        self.assertEqual(run_main("restore-keys", "--last", "--commit")[0], 0)
        self.assertEqual(seen[-1], ["dconf", "reset", KEY])

    def test_commit_without_last_is_a_usage_error(self) -> None:
        self.assertEqual(run_main("restore-keys", "--commit")[0], 2)

    def test_nothing_to_restore_is_exit_2(self) -> None:
        shutil.rmtree(self.root)
        code, _, err = run_main("restore-keys", "--last")
        self.assertEqual(code, 2)
        self.assertIn("nothing to restore", err)

    def test_a_failing_dconf_is_reported_not_swallowed(self) -> None:
        patcher = mock.patch.object(restore_keys, "run_command", side_effect=CommandError("dconf write failed"))
        patcher.start()
        self.addCleanup(patcher.stop)
        code, _, err = run_main("restore-keys", "--last", "--commit")
        self.assertEqual(code, 2)
        self.assertIn("cannot restore", err)

    def test_restore_keys_commit_is_refused_in_a_polluted_environment(self) -> None:
        seen, patcher = self.calls()
        self.addCleanup(patcher.stop)
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "nested")}):
            os.environ.pop(env_guard.ALLOW_ENV, None)
            code, _, err = run_main("restore-keys", "--last", "--commit")
        self.assertEqual(code, 8)
        self.assertIn("HOME=", err)
        self.assertEqual(seen, [])


class ErrorTypeTests(unittest.TestCase):
    def test_the_error_is_an_expected_failure_with_exit_8_and_a_fix_hint(self) -> None:
        self.assertTrue(issubclass(env_guard.EnvironmentUnsafe, UbuntuTweakError))
        self.assertEqual(env_guard.EnvironmentUnsafe.exit_code, 8)
        self.assertIn("normal desktop session", env_guard.EnvironmentUnsafe.fix or "")


if __name__ == "__main__":
    unittest.main()
