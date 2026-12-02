"""``hot_reload``: the planner contract with a fake host, the staleness rules without one, and the Shell-restart note."""

import json
import os
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests.util import TempDirCase, write
from ubuntu_tweaks.errors import ConfigError

try:
    from tests.actions_scenario import Scenario
    from ubuntu_tweaks import hot_reload
    from ubuntu_tweaks.hot_reload import (
        HOST_UUID,
        ExtensionInfo,
        HostAbsent,
        HostError,
        HostUnavailable,
        ReloadReport,
        ScanReport,
        Status,
    )
except ImportError as error:  # pragma: no cover - PyGObject is a distro package
    raise unittest.SkipTest(f"PyGObject unavailable: {error}") from error

DOCK = "dock@example"
PLAIN = "plain@example"


def info(
    uuid: str, *, known: bool = True, state: str = "ACTIVE", stale: bool = False, **extra: object
) -> ExtensionInfo:
    return ExtensionInfo(uuid=uuid, known=known, state=state, stale=stale, **extra)  # type: ignore[arg-type]


class FakeHost:
    """The host's four methods over a dict of extension states; records every call."""

    def __init__(
        self, states: dict[str, ExtensionInfo], *, protocol: int = hot_reload.PROTOCOL, locked: bool = False
    ) -> None:
        self.states = dict(states)
        self.locked = locked
        self._protocol = protocol
        self.discovered: dict[str, ExtensionInfo] = {}
        self.skipped: tuple[tuple[str, str], ...] = ()
        self.after_reload: dict[str, ExtensionInfo] = {}
        self.refuse: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []

    def protocol(self) -> int:
        self.calls.append(("protocol", ""))
        return self._protocol

    def scan(self) -> ScanReport:
        self.calls.append(("scan", ""))
        for uuid, found in self.discovered.items():
            self.states[uuid] = found
        return ScanReport(tuple(self.discovered.values()), self.skipped)

    def state(self, uuid: str) -> ExtensionInfo:
        self.calls.append(("state", uuid))
        return self.states.get(uuid, info(uuid, known=False, locked=self.locked))

    def reload(self, uuid: str) -> ReloadReport:
        self.calls.append(("reload", uuid))
        if uuid in self.refuse:
            raise HostError(self.refuse[uuid])
        after = self.after_reload.get(uuid, replace(self.states[uuid], stale=False, generation=1))
        self.states[uuid] = after
        return ReloadReport("reloaded", after)


class SyncTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.extensions = self.tmp / "extensions"
        self.system = self.tmp / "system"
        for uuid in (DOCK, PLAIN, HOST_UUID):
            (self.extensions / uuid).mkdir(parents=True)

    def run_sync(self, host: FakeHost, uuids: tuple[str, ...] = (DOCK, PLAIN), *, code_changed: bool = False):
        return hot_reload.sync(
            uuids,
            code_changed=code_changed,
            opener=lambda: host,
            extensions_dir=self.extensions,
            system_dirs=[self.system],
            patience=0,
        )

    def test_current_extensions_say_nothing_and_are_not_reloaded_or_scanned(self) -> None:
        host = FakeHost({DOCK: info(DOCK), PLAIN: info(PLAIN)})
        result = self.run_sync(host)
        self.assertEqual([outcome.status for outcome in result.outcomes], [Status.CURRENT, Status.CURRENT])
        self.assertEqual(hot_reload.render(result), [])
        self.assertNotIn(("reload", DOCK), host.calls)
        self.assertNotIn(("scan", ""), host.calls)

    def test_a_stale_extension_is_reloaded_and_reported_per_extension(self) -> None:
        host = FakeHost({DOCK: info(DOCK, stale=True), PLAIN: info(PLAIN)})
        result = self.run_sync(host)
        self.assertEqual(
            [(outcome.uuid, outcome.status) for outcome in result.outcomes],
            [(DOCK, Status.RELOADED), (PLAIN, Status.CURRENT)],
        )
        self.assertEqual(host.calls.count(("reload", DOCK)), 1)
        self.assertNotIn(("reload", PLAIN), host.calls)
        text = "\n".join(hot_reload.render(result))
        self.assertIn("no logout needed", text)
        self.assertIn(f"reloaded {DOCK}", text)
        self.assertNotIn("Log out", text)

    def test_the_protocol_is_read_before_anything_is_changed_and_only_changed_code_asks_for_the_login(self) -> None:
        host = FakeHost({DOCK: info(DOCK, stale=True)}, protocol=hot_reload.PROTOCOL + 1)
        quiet = self.run_sync(host, (DOCK,))
        self.assertEqual(
            quiet.outcomes, ()
        )  # nothing installed by this run, nothing known stale: not every uuid is listed
        result = self.run_sync(host, (DOCK,), code_changed=True)
        self.assertEqual((result.outcomes[0].uuid, result.outcomes[0].status), (None, Status.LOGIN))
        self.assertIn(
            f"protocol {hot_reload.PROTOCOL + 1}, this checkout needs {hot_reload.PROTOCOL}", result.outcomes[0].detail
        )
        self.assertEqual({call for call in host.calls}, {("protocol", "")})  # no Scan, no State, no Reload

    def test_a_directory_the_shell_never_saw_is_loaded_by_scan_once(self) -> None:
        host = FakeHost({PLAIN: info(PLAIN)})
        host.discovered = {DOCK: info(DOCK, state="ACTIVE")}
        result = self.run_sync(host)
        self.assertEqual(
            [(o.uuid, o.status) for o in result.outcomes], [(DOCK, Status.LOADED), (PLAIN, Status.CURRENT)]
        )
        self.assertIn(f"loaded   {DOCK}", "\n".join(hot_reload.render(result)))
        self.assertEqual(host.calls.count(("scan", "")), 1)
        self.assertNotIn(("reload", DOCK), host.calls)

    def test_an_extension_the_scan_loaded_into_error_is_a_failure_with_the_shells_message(self) -> None:
        host = FakeHost({})
        host.discovered = {DOCK: info(DOCK, state="ERROR", errors=("SyntaxError: nope @ extension.js:3",))}
        result = self.run_sync(host, (DOCK,))
        self.assertEqual(
            (result.outcomes[0].status, result.outcomes[0].detail),
            (Status.FAILED, "SyntaxError: nope @ extension.js:3"),
        )

    def test_an_out_of_date_extension_is_a_failure_and_stays_one_on_every_run_without_being_reloaded(self) -> None:
        host = FakeHost({})
        host.discovered = {DOCK: info(DOCK, state="OUT_OF_DATE")}
        self.assertEqual(self.run_sync(host, (DOCK,)).outcomes[0].status, Status.FAILED)
        again = self.run_sync(host, (DOCK,))  # the next run, as the failure told the user to do
        self.assertEqual(again.outcomes[0].status, Status.FAILED)
        self.assertNotIn(("reload", DOCK), host.calls)

    def test_an_error_the_last_reload_could_not_clear_is_reported_again_but_not_reloaded_again(self) -> None:
        host = FakeHost({DOCK: info(DOCK, state="ERROR", enabled=True, generation=3, errors=("boom",), retry=False)})
        result = self.run_sync(host, (DOCK,))
        self.assertEqual((result.outcomes[0].status, result.outcomes[0].detail), (Status.FAILED, "boom"))
        self.assertNotIn(("reload", DOCK), host.calls)  # every run would otherwise keep one more copy of its code

    def test_a_stale_extension_left_in_error_by_the_reload_is_a_failure_that_becomes_a_failure_of_the_run(self) -> None:
        host = FakeHost({DOCK: info(DOCK, stale=True)})
        host.after_reload[DOCK] = info(DOCK, state="ERROR", errors=("SyntaxError: nope @ extension.js:3",))
        result = self.run_sync(host, (DOCK,))
        self.assertTrue(result.failed)
        self.assertEqual(hot_reload.render(result), [])  # the run's Failed block prints it
        (failure,) = hot_reload.failures(result)
        self.assertIn(DOCK, failure.action.describe())
        self.assertEqual(failure.message, "SyntaxError: nope @ extension.js:3")
        self.assertFalse(failure.transient)

    def test_an_extension_left_in_error_by_the_login_is_tried_once_though_nothing_changed(self) -> None:
        host = FakeHost({DOCK: info(DOCK, state="ERROR", enabled=True, retry=True)})
        host.after_reload[DOCK] = info(DOCK, state="ACTIVE", enabled=True, generation=2)
        result = self.run_sync(host, (DOCK,))
        self.assertEqual(result.outcomes[0].status, Status.RELOADED)
        self.assertEqual(host.calls.count(("reload", DOCK)), 1)

    def test_a_reload_the_host_refuses_is_a_failure_with_the_hosts_own_text(self) -> None:
        host = FakeHost({DOCK: info(DOCK, stale=True)})
        host.refuse[DOCK] = "dock@example was unloaded and could not be created again: boom"
        result = self.run_sync(host, (DOCK,))
        self.assertEqual(result.outcomes[0].status, Status.FAILED)
        self.assertIn("could not be created again: boom", result.outcomes[0].detail)

    def test_the_host_cannot_reload_itself_so_its_own_change_needs_a_login_and_says_why(self) -> None:
        host = FakeHost({HOST_UUID: info(HOST_UUID, stale=True), DOCK: info(DOCK, stale=True)})
        result = self.run_sync(host, (HOST_UUID, DOCK))
        self.assertEqual([o.status for o in result.outcomes], [Status.LOGIN, Status.RELOADED])
        self.assertNotIn(("reload", HOST_UUID), host.calls)
        text = " ".join("\n".join(hot_reload.render(result)).split())
        self.assertIn(hot_reload.LOGIN_HEADING, text)
        self.assertIn("an extension cannot reload itself", text)

    def test_a_degraded_host_names_what_the_shell_renamed_and_asks_for_a_login(self) -> None:
        host = FakeHost(
            {DOCK: info(DOCK, stale=True, degraded="this Shell renamed ExtensionManager._unloadedExtensions")}
        )
        result = self.run_sync(host, (DOCK,))
        self.assertEqual(result.outcomes[0].status, Status.LOGIN)
        self.assertIn("ExtensionManager._unloadedExtensions", result.outcomes[0].detail)
        self.assertNotIn(("reload", DOCK), host.calls)

    def test_a_directory_the_shell_skipped_is_a_failure_with_the_hosts_reason(self) -> None:
        host = FakeHost({})
        host.skipped = ((DOCK, "a session-mode extension: the Shell does not load it from the user directory"),)
        result = self.run_sync(host, (DOCK,))
        self.assertEqual(result.outcomes[0].status, Status.FAILED)  # a login would not change it
        self.assertIn("session-mode extension", result.outcomes[0].detail)

    def test_a_system_extension_installed_by_a_package_is_found_in_the_system_directories(self) -> None:
        (self.system / "gsc@example").mkdir(parents=True)
        host = FakeHost({})
        host.discovered = {"gsc@example": info("gsc@example", kind="system")}
        result = self.run_sync(host, ("gsc@example",))
        self.assertEqual((result.outcomes[0].uuid, result.outcomes[0].status), ("gsc@example", Status.LOADED))

    def test_a_user_copy_shadowing_a_loaded_system_extension_needs_a_login(self) -> None:
        host = FakeHost({PLAIN: info(PLAIN, kind="system")})
        result = self.run_sync(host, (PLAIN,))
        self.assertEqual(result.outcomes[0].status, Status.LOGIN)
        self.assertIn("shadows the system extension", result.outcomes[0].detail)

    def test_an_extension_without_a_directory_anywhere_is_not_a_problem(self) -> None:
        host = FakeHost({})
        result = self.run_sync(host, ("gone@example",))
        self.assertEqual(result.outcomes[0].status, Status.CURRENT)
        self.assertNotIn(("scan", ""), host.calls)

    def test_a_host_that_errors_on_one_extension_does_not_stop_the_others(self) -> None:
        class Broken(FakeHost):
            def state(self, uuid: str) -> ExtensionInfo:
                if uuid == DOCK:
                    raise HostError("boom")
                return super().state(uuid)

        host = Broken({PLAIN: info(PLAIN, stale=True)})
        result = self.run_sync(host)
        self.assertEqual(
            [(o.uuid, o.status) for o in result.outcomes], [(DOCK, Status.FAILED), (PLAIN, Status.RELOADED)]
        )

    def test_a_host_that_stops_answering_leaves_the_rest_to_the_login_without_asking_again(self) -> None:
        class Stuck(FakeHost):
            def reload(self, uuid: str) -> ReloadReport:
                self.calls.append(("reload", uuid))
                raise HostUnavailable("the hot-reload host did not answer Reload within 90 s")

        host = Stuck({DOCK: info(DOCK, stale=True), PLAIN: info(PLAIN, stale=True)})
        result = self.run_sync(host)
        self.assertEqual([o.status for o in result.outcomes], [Status.LOGIN, Status.LOGIN])
        self.assertIn("did not answer Reload", result.outcomes[1].detail)
        self.assertEqual(host.calls.count(("reload", DOCK)) + host.calls.count(("reload", PLAIN)), 1)

    def test_a_timeout_does_not_ask_a_login_for_an_extension_that_is_current(self) -> None:
        class Stuck(FakeHost):
            def reload(self, uuid: str) -> ReloadReport:
                raise HostUnavailable("the hot-reload host did not answer Reload within 90 s")

        host = Stuck({DOCK: info(DOCK, stale=True), PLAIN: info(PLAIN)})
        result = self.run_sync(host)
        self.assertEqual([(o.uuid, o.status) for o in result.outcomes], [(DOCK, Status.LOGIN), (PLAIN, Status.CURRENT)])
        self.assertNotIn(PLAIN, "\n".join(hot_reload.render(result)))

    def test_a_uuid_the_host_would_refuse_is_named_for_the_login_only_when_its_files_changed(self) -> None:
        host = FakeHost({})
        quiet = self.run_sync(host, ("Bad Name@example",), code_changed=True)
        self.assertEqual(quiet.outcomes, ())  # what this run installed was loaded: that is not this uuid's login
        self.assertEqual(host.calls, [("protocol", "")])  # the host was never asked about it
        self.assertTrue(hot_reload.UUID_PATTERN.fullmatch("Hide_Activities@example"))
        self.assertIsNone(hot_reload.UUID_PATTERN.fullmatch("a@b\n"))  # no trailing newline, as in the host

    def test_after_a_timeout_an_extension_that_does_not_exist_is_not_a_login_either(self) -> None:
        class Stuck(FakeHost):
            def reload(self, uuid: str) -> ReloadReport:
                raise HostUnavailable("the hot-reload host did not answer Reload within 90 s")

        host = Stuck({DOCK: info(DOCK, stale=True)})
        result = self.run_sync(host, (DOCK, "gsc@example"))
        self.assertEqual(
            [(o.uuid, o.status) for o in result.outcomes], [(DOCK, Status.LOGIN), ("gsc@example", Status.CURRENT)]
        )

    def test_a_locked_screen_postpones_the_reload_without_a_failure_or_a_login(self) -> None:
        host = FakeHost({DOCK: info(DOCK, stale=True, locked=True), PLAIN: info(PLAIN, locked=True)})
        result = self.run_sync(host)
        self.assertEqual([(o.uuid, o.status) for o in result.outcomes], [(DOCK, Status.LATER), (PLAIN, Status.CURRENT)])
        self.assertNotIn(("reload", DOCK), host.calls)
        self.assertFalse(result.failed)
        text = " ".join("\n".join(hot_reload.render(result)).split())
        self.assertIn("not reloaded now", text)
        self.assertNotIn(hot_reload.LOGIN_HEADING, text)

    def test_an_error_after_a_good_reload_is_tried_again_once_the_host_says_so(self) -> None:
        # the Shell's own disable/enable threw in an extension this host had reloaded fine: the host flags `retry`
        host = FakeHost({DOCK: info(DOCK, state="ERROR", enabled=True, generation=4, retry=True)})
        host.after_reload[DOCK] = info(DOCK, state="ACTIVE", enabled=True, generation=5)
        self.assertEqual(self.run_sync(host, (DOCK,)).outcomes[0].status, Status.RELOADED)

    def test_the_state_of_the_rest_is_read_again_after_a_reload_may_have_broken_it(self) -> None:
        class Breaking(FakeHost):
            def reload(self, uuid: str) -> ReloadReport:
                done = super().reload(uuid)
                # the Shell disabled and enabled PLAIN around the reload, and its enable() threw
                self.states[PLAIN] = info(PLAIN, state="ERROR", enabled=True, errors=("enable() threw",), retry=False)
                return done

        host = Breaking({DOCK: info(DOCK, stale=True), PLAIN: info(PLAIN)})
        result = self.run_sync(host)
        self.assertEqual(
            [(o.uuid, o.status) for o in result.outcomes], [(DOCK, Status.RELOADED), (PLAIN, Status.FAILED)]
        )

    def test_a_lock_that_arrives_between_the_state_and_the_reload_postpones_instead_of_failing(self) -> None:
        class Locking(FakeHost):
            def reload(self, uuid: str) -> ReloadReport:
                raise hot_reload.HostLocked("the screen is locked: run it again after unlocking")

        result = self.run_sync(Locking({DOCK: info(DOCK, stale=True)}), (DOCK,))
        self.assertEqual((result.outcomes[0].status, result.failed), (Status.LATER, False))

    def test_a_host_that_stops_answering_keeps_a_known_failure_as_a_failure(self) -> None:
        class Stuck(FakeHost):
            def reload(self, uuid: str) -> ReloadReport:
                raise HostUnavailable("the hot-reload host did not answer Reload within 90 s")

        host = Stuck({DOCK: info(DOCK, stale=True), PLAIN: info(PLAIN, state="ERROR", enabled=True, errors=("boom",))})
        result = self.run_sync(host)
        self.assertEqual([(o.uuid, o.status) for o in result.outcomes], [(DOCK, Status.LOGIN), (PLAIN, Status.FAILED)])

    def test_a_locked_screen_does_not_scan_either(self) -> None:
        (self.system / "gsc@example").mkdir(parents=True)
        host = FakeHost({PLAIN: info(PLAIN, locked=True)}, locked=True)
        result = self.run_sync(host, (PLAIN, "gsc@example"))
        self.assertEqual([o.status for o in result.outcomes], [Status.CURRENT, Status.LATER])
        self.assertNotIn(("scan", ""), host.calls)


class NoHostTests(TempDirCase):
    """Without the host the engine still names what needs a login, and why."""

    def setUp(self) -> None:
        super().setUp()
        self.extensions = self.tmp / "extensions"
        self.system = self.tmp / "system"
        (self.extensions / DOCK).mkdir(parents=True)
        write(self.extensions / DOCK / "extension.js", "// code")
        self.proc = self.tmp / "proc"

    def fake_shell(self, *, btime: int) -> None:
        write(self.proc / "stat", f"cpu 1 2 3\nbtime {btime}\n")
        process = self.proc / "4242"
        write(process / "comm", "gnome-shell\n")
        (process / "cmdline").write_bytes(b"gnome-shell\0")
        fields = ["S"] + ["0"] * 18 + ["0"] + ["0"] * 10
        write(process / "stat", "4242 (gnome-shell) " + " ".join(fields))

    def absent(self) -> hot_reload.Host:
        raise HostAbsent(f"{hot_reload.BUS_NAME} is not on the session bus: the host is not loaded in this session")

    def run_sync(
        self,
        uuids: tuple[str, ...] = (DOCK,),
        *,
        code_changed: bool = False,
        opener=None,
        host_enabled: bool = True,
        patience: float = 0,
        pause=lambda _seconds: None,
    ):
        return hot_reload.sync(
            uuids,
            code_changed=code_changed,
            opener=opener or self.absent,
            proc=self.proc,
            extensions_dir=self.extensions,
            system_dirs=[self.system],
            host_enabled=host_enabled,
            patience=patience,
            pause=pause,
        )

    def test_no_session_and_no_change_says_nothing(self) -> None:
        self.assertEqual(hot_reload.render(self.run_sync()), [])

    def test_a_link_this_run_made_needs_a_login_and_the_first_install_of_the_host_is_the_reason(self) -> None:
        write(self.extensions / HOST_UUID / "extension.js", "// host, linked by this run")
        result = self.run_sync((HOST_UUID, DOCK), code_changed=True)
        (outcome,) = result.outcomes
        self.assertEqual((outcome.uuid, outcome.status), (None, Status.LOGIN))
        self.assertIn(HOST_UUID, outcome.detail)
        self.assertIn("later updates need no logout", outcome.detail)
        text = "\n".join(hot_reload.render(result))
        self.assertIn(hot_reload.LOGIN_HEADING, text)
        self.assertIn(hot_reload.INSTALLED_CODE, text)

    def test_a_profile_without_the_host_module_is_told_to_enable_it_instead_of_a_false_promise(self) -> None:
        (outcome,) = self.run_sync((DOCK,), code_changed=True, host_enabled=False).outcomes
        self.assertIn("switched off", outcome.detail)
        self.assertNotIn("this one login also loads the host", outcome.detail)

    def test_only_leaving_the_host_out_of_the_list_does_not_say_the_module_is_off(self) -> None:
        write(self.extensions / HOST_UUID / "extension.js", "// host, linked by an earlier run")
        (outcome,) = self.run_sync((DOCK,), code_changed=True, host_enabled=True).outcomes  # --only dock
        self.assertNotIn("switched off", outcome.detail)
        self.assertIn("this one login also loads the host", outcome.detail)

    def test_a_host_that_was_on_disk_at_login_and_is_still_not_running_is_one_failure_and_the_rest_wait_for_the_login(
        self,
    ) -> None:
        write(self.extensions / HOST_UUID / "extension.js", "// host")
        self.fake_shell(btime=int(time.time()) + 3600)  # the Shell started after every file above
        result = self.run_sync((HOST_UUID, DOCK), code_changed=True)
        broken, rest = result.outcomes
        self.assertEqual((broken.uuid, broken.status), (HOST_UUID, Status.FAILED))
        self.assertIn("another login does not change that", broken.detail)
        self.assertEqual(broken.fix, f"gnome-extensions info {HOST_UUID}")
        self.assertEqual((rest.uuid, rest.status), (None, Status.LOGIN))  # the code this run installed
        self.assertIn("see the failure above", rest.detail)
        (failure,) = hot_reload.failures(result)  # one root cause, one failure
        self.assertEqual(failure.next_command(), f"gnome-extensions info {HOST_UUID}")

    def test_a_host_that_is_not_installed_says_so_instead_of_promising_the_login(self) -> None:
        (outcome,) = self.run_sync((DOCK,), code_changed=True).outcomes  # --only dock on a machine without the host
        self.assertEqual(outcome.status, Status.LOGIN)
        self.assertIn("is not installed yet", outcome.detail)
        self.assertIn("without --only", outcome.detail)
        self.assertNotIn("this one login also loads the host", outcome.detail)

    def test_a_host_that_ran_at_login_is_waited_for_before_it_is_called_broken(self) -> None:
        write(self.extensions / HOST_UUID / "extension.js", "// host")
        self.fake_shell(btime=int(time.time()) + 3600)  # the Shell started after the host was installed
        host = FakeHost({HOST_UUID: info(HOST_UUID)})
        attempts: list[int] = []
        pauses: list[float] = []

        def opener() -> hot_reload.Host:
            attempts.append(1)
            if len(attempts) < 3:  # the Shell has not published the bus name yet
                raise HostAbsent("not on the bus")
            return host

        result = self.run_sync((HOST_UUID,), opener=opener, patience=10, pause=pauses.append)
        self.assertEqual((len(attempts), pauses), (3, [1.0, 1.0]))
        self.assertEqual([o.status for o in result.outcomes], [Status.CURRENT])  # no failure, no login

    def test_the_wait_is_over_after_the_patience_and_the_failure_follows(self) -> None:
        write(self.extensions / HOST_UUID / "extension.js", "// host")
        self.fake_shell(btime=int(time.time()) + 3600)
        pauses: list[float] = []
        result = self.run_sync((HOST_UUID,), code_changed=True, patience=3, pause=pauses.append)
        self.assertEqual(pauses, [1.0, 1.0, 1.0])
        self.assertEqual(result.outcomes[0].status, Status.FAILED)

    def test_a_host_installed_after_the_shell_started_is_not_waited_for(self) -> None:
        write(self.extensions / HOST_UUID / "extension.js", "// host")
        self.fake_shell(btime=int(time.time()) - 3600)
        pauses: list[float] = []
        self.run_sync((HOST_UUID,), code_changed=True, patience=10, pause=pauses.append)
        self.assertEqual(pauses, [])  # the first install: nothing to wait for, the login is what loads it

    def test_a_host_installed_after_the_shell_started_is_the_login_promise(self) -> None:
        write(self.extensions / HOST_UUID / "extension.js", "// host")
        self.fake_shell(btime=int(time.time()) - 3600)
        (outcome,) = self.run_sync((HOST_UUID,), code_changed=True).outcomes
        self.assertEqual(outcome.status, Status.LOGIN)
        self.assertIn("this one login also loads the host", outcome.detail)

    def test_a_file_changed_after_the_shell_started_is_named(self) -> None:
        self.fake_shell(btime=int(time.time()) - 3600)
        result = self.run_sync()
        self.assertEqual([(o.uuid, o.status) for o in result.outcomes], [(DOCK, Status.LOGIN)])

    def test_a_system_extension_installed_after_the_shell_started_is_named(self) -> None:
        write(self.system / "gsc@example" / "extension.js", "// code")
        self.fake_shell(btime=int(time.time()) - 3600)
        result = self.run_sync(("gsc@example",))
        self.assertEqual([(o.uuid, o.status) for o in result.outcomes], [("gsc@example", Status.LOGIN)])

    def test_a_file_older_than_the_shell_is_not_stale(self) -> None:
        self.fake_shell(btime=int(time.time()) + 3600)  # the Shell "started" in the future: every file is older
        self.assertEqual(hot_reload.render(self.run_sync()), [])

    def test_the_reason_of_a_bus_that_is_missing_is_reported_as_it_is(self) -> None:
        def no_bus() -> hot_reload.Host:
            raise HostUnavailable("no session bus to reach the running Shell (could not connect)")

        result = self.run_sync(code_changed=True, opener=no_bus)
        self.assertIn("could not connect", result.outcomes[0].detail)

    def test_a_host_that_answers_its_protocol_with_an_error_is_treated_as_gone_with_the_error_text(self) -> None:
        class Refusing(FakeHost):
            def protocol(self) -> int:
                raise HostError("boom")

        result = self.run_sync(code_changed=True, opener=lambda: Refusing({}))
        self.assertIn("did not answer: boom", result.outcomes[0].detail)


class NewestChangeTests(TempDirCase):
    def test_hidden_entries_markdown_and_doc_directories_are_not_code(self) -> None:
        for name in ("extension.js", "docs/a.js", "tests/b.js", ".git/HEAD", "README.md", "node_modules/c.js"):
            write(self.tmp / name, "first")
        time.sleep(0.05)
        for name in ("docs/a.js", "tests/b.js", ".git/HEAD", "README.md", "node_modules/c.js"):
            (self.tmp / name).write_text("changed", encoding="utf-8")  # in place: no parent directory changes
        code = [self.tmp.stat(), (self.tmp / "extension.js").stat()]
        expected = max(max(stat.st_ctime, stat.st_mtime) for stat in code)
        self.assertEqual(hot_reload.newest_change(self.tmp), expected)
        time.sleep(0.05)
        (self.tmp / "extension.js").write_text("second", encoding="utf-8")
        self.assertGreater(hot_reload.newest_change(self.tmp), expected)

    def test_a_relinked_extension_is_newer_than_its_old_target(self) -> None:
        target = self.tmp / "checkout"
        target.mkdir()
        link = self.tmp / "ext"
        link.symlink_to(target)
        real_stat = Path.stat

        def ancient_unless_the_link(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            # everything the walk can see (the target and its files) is ancient; only the link itself is new. lstat is
            # stat(follow_symlinks=False) on Python 3.10 to 3.13 and a direct os.lstat on 3.14: both reach the real one.
            if not follow_symlinks:
                return real_stat(path, follow_symlinks=False)
            return os.stat_result((0,) * 10)

        with mock.patch.object(Path, "stat", autospec=True, side_effect=ancient_unless_the_link):
            self.assertGreater(hot_reload.newest_change(link), time.time() - 60)

    def test_a_missing_directory_is_zero(self) -> None:
        self.assertEqual(hot_reload.newest_change(self.tmp / "nope"), 0.0)


class ShellRestartTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.proc = self.tmp / "proc"

    def shell(
        self, pid: int, maps: str, *, argv: tuple[str, ...] = ("gnome-shell",), comm: bytes = b"gnome-shell"
    ) -> None:
        process = self.proc / str(pid)
        (process).mkdir(parents=True, exist_ok=True)
        (process / "comm").write_bytes(comm + b"\n")
        (process / "cmdline").write_bytes(b"\0".join(arg.encode() for arg in argv) + b"\0")
        write(process / "maps", maps)

    def test_a_replaced_mutter_library_is_reported_once_with_the_honest_reason(self) -> None:
        maps = (
            "7f00-7f01 r-xp 00000000 08:01 11 /usr/lib/x86_64-linux-gnu/libmutter-18.so.0.0.0 (deleted)\n"
            "7f02-7f03 r-xp 00000000 08:01 12 /usr/lib/x86_64-linux-gnu/libglib-2.0.so.0\n"
            "7f04-7f05 r-xp 00000000 08:01 13 /usr/lib/gnome-shell/libshell-18.so (deleted)\n"
        )
        self.shell(4242, maps)
        message = hot_reload.pending_shell_restart(self.proc, os.getuid())
        assert message is not None
        self.assertIn("libmutter-18.so.0.0.0", message)
        self.assertIn("libshell-18.so", message)
        self.assertNotIn("libglib", message)
        self.assertIn("pid 4242", message)
        self.assertIn("cannot be restarted in place", message)
        self.assertIn("never restarts it for you", message)

    def test_unreplaced_libraries_or_unrelated_deleted_files_report_nothing(self) -> None:
        self.shell(
            4242,
            "7f00-7f01 r-xp 0 08:01 11 /usr/lib/libmutter-18.so.0.0.0\n"
            "7f02-7f03 r--s 0 00:01 9 /memfd:mutter-shared (deleted)\n",
        )
        self.assertIsNone(hot_reload.pending_shell_restart(self.proc, os.getuid()))

    def test_a_deleted_file_inside_a_gnome_shell_extension_directory_is_not_a_package_upgrade(self) -> None:
        self.shell(
            4242,
            "7f00-7f01 r--p 0 08:01 11 /home/u/.local/share/gnome-shell/extensions/dock@x/schemas/gschemas.compiled (deleted)\n",
        )
        self.assertIsNone(hot_reload.pending_shell_restart(self.proc, os.getuid()))

    def test_no_shell_process_is_not_a_report(self) -> None:
        self.assertIsNone(hot_reload.pending_shell_restart(self.proc, os.getuid()))

    def test_a_process_name_that_is_not_utf8_does_not_stop_the_search(self) -> None:
        self.shell(100, "", comm="./синхронизация".encode()[:15])  # the kernel cut it inside a character
        self.shell(4242, "7f00-7f01 r-xp 0 08:01 11 /usr/lib/libmutter-18.so.0.0.0 (deleted)\n")
        message = hot_reload.pending_shell_restart(self.proc, os.getuid())
        assert message is not None
        self.assertIn("pid 4242", message)

    def test_a_nested_headless_shell_is_not_the_session(self) -> None:
        self.shell(
            4242,
            "7f00-7f01 r-xp 0 08:01 11 /usr/lib/libmutter-18.so.0.0.0 (deleted)\n",
            argv=("gnome-shell", "--headless"),
        )
        self.assertIsNone(hot_reload.pending_shell_restart(self.proc, os.getuid()))


class ManagedTests(Scenario):
    def test_managed_are_the_enabled_modules_with_the_host_first(self) -> None:
        self.add_extension("gnome-extensions/dock", "dock@example")
        self.add_extension(f"gnome-extensions/{HOST_UUID}", HOST_UUID)
        self.add_extension("gnome-extensions/off", "off@example")
        self.add_module("dock", path="gnome-extensions/dock")
        self.add_module("shell-hot-reload", path=f"gnome-extensions/{HOST_UUID}")
        self.add_module("off", path="gnome-extensions/off", enabled=False)
        found = hot_reload.managed(self.context())
        self.assertEqual(found.uuids, (HOST_UUID, "dock@example"))
        self.assertEqual(found.modules, frozenset({"dock", "shell-hot-reload"}))

    def test_only_does_not_narrow_what_is_checked_and_another_modules_broken_metadata_is_skipped(self) -> None:
        self.add_extension(f"gnome-extensions/{HOST_UUID}", HOST_UUID)
        self.add_extension("gnome-extensions/other", "other@example")
        self.add_extension("gnome-extensions/sub", "sub@example")
        self.add_module("shell-hot-reload", path=f"gnome-extensions/{HOST_UUID}")
        self.add_module("other", path="gnome-extensions/other")
        self.add_module("sub", kind="submodule", path="gnome-extensions/sub")
        found = hot_reload.managed(self.context(frozenset({"other"})))
        self.assertEqual((found.uuids, found.host_enabled), ((HOST_UUID, "other@example", "sub@example"), True))
        (self.repo / "gnome-extensions/sub/metadata.json").write_text(
            "{ broken", encoding="utf-8"
        )  # mid-edit submodule
        self.assertEqual(hot_reload.managed(self.context(frozenset({"other"}))).uuids, (HOST_UUID, "other@example"))
        with self.assertRaises(ConfigError):  # a SELECTED module's broken file is the run's own problem
            hot_reload.managed(self.context(frozenset({"sub"})))

    def test_a_builtin_module_contributes_the_uuids_it_enables(self) -> None:
        write(
            self.repo / "modules/gsc/module.toml",
            'enabled = true\n[source]\nkind = "builtin"\n[extension]\nenable = ["gsc@example"]\n',
        )
        found = hot_reload.managed(self.context())
        self.assertEqual((found.uuids, found.modules), (("gsc@example",), frozenset({"gsc"})))


class FakeConnection:
    """A session-bus connection whose calls fail with a given GLib.Error, or answer a given variant."""

    def __init__(self, *, error=None, answer=None) -> None:
        self.error = error
        self.answer = answer
        self.calls: list[tuple] = []

    def call_sync(self, *args):
        self.calls.append(args)
        if self.error is not None:
            raise self.error
        return self.answer


class ClientTests(unittest.TestCase):
    def host(self, connection: FakeConnection) -> hot_reload.BusHost:
        host = hot_reload.BusHost.__new__(hot_reload.BusHost)
        from gi.repository import GLib, Gio

        host._gio, host._glib, host._connection = Gio, GLib, connection
        return host

    def remote_error(self, name: str, text: str, code: int):
        from gi.repository import Gio, GLib

        return GLib.Error.new_literal(Gio.dbus_error_quark(), f"GDBus.Error:{name}: {text}", code)

    def test_an_unreachable_bus_is_unavailable_not_a_crash(self) -> None:
        with self.assertRaises(HostUnavailable) as caught:
            hot_reload.BusHost("unix:path=/nonexistent/ubuntu-tweak-test-bus")
        self.assertIn("no session bus", caught.exception.reason)

    def test_the_hosts_own_error_text_reaches_the_user_without_the_dbus_prefix(self) -> None:
        from gi.repository import Gio

        error = self.remote_error(
            "org.ubuntu_tweaks.ShellHotReload.Error", "not an extension uuid: 'x/y'", Gio.DBusError.FAILED
        )
        with self.assertRaises(HostError) as caught:
            self.host(FakeConnection(error=error)).state("x/y")
        self.assertEqual(str(caught.exception), "not an extension uuid: 'x/y'")

    def test_nobody_owning_the_name_is_the_absent_host_and_an_old_host_is_unavailable(self) -> None:
        from gi.repository import Gio

        none = self.remote_error("org.freedesktop.DBus.Error.ServiceUnknown", "no owner", Gio.DBusError.SERVICE_UNKNOWN)
        with self.assertRaises(HostAbsent):
            self.host(FakeConnection(error=none)).scan()
        old = self.remote_error("org.freedesktop.DBus.Error.UnknownMethod", "no Scan", Gio.DBusError.UNKNOWN_METHOD)
        with self.assertRaises(HostUnavailable) as caught:
            self.host(FakeConnection(error=old)).scan()
        self.assertNotIsInstance(caught.exception, HostAbsent)

    def test_a_call_that_times_out_is_the_host_gone_with_the_number_of_seconds(self) -> None:
        from gi.repository import Gio, GLib

        error = GLib.Error.new_literal(Gio.io_error_quark(), "Timeout was reached", Gio.IOErrorEnum.TIMED_OUT)
        with self.assertRaises(HostUnavailable) as caught:
            self.host(FakeConnection(error=error)).reload("a@b")
        self.assertIn(f"within {hot_reload.CALL_TIMEOUT_MS // 1000} s", caught.exception.reason)

    def test_an_old_host_without_the_property_is_named_by_the_property_not_by_get(self) -> None:
        from gi.repository import Gio

        old = self.remote_error(
            "org.freedesktop.DBus.Error.UnknownProperty", "no Protocol", Gio.DBusError.UNKNOWN_PROPERTY
        )
        with self.assertRaises(HostUnavailable) as caught:
            self.host(FakeConnection(error=old)).protocol()
        self.assertIn("does not answer Protocol", caught.exception.reason)

    def test_the_protocol_is_read_from_the_property_and_nothing_is_changed(self) -> None:
        from gi.repository import GLib

        connection = FakeConnection(answer=GLib.Variant("(v)", (GLib.Variant("u", 1),)))
        self.assertEqual(self.host(connection).protocol(), 1)
        self.assertEqual(connection.calls[0][2:4], ("org.freedesktop.DBus.Properties", "Get"))

    def test_extension_info_parses_what_the_host_sends(self) -> None:
        data = json.loads(
            '{"uuid":"a@b","known":true,"state":"ERROR","enabled":true,"version":3,"type":"user","path":"/x",'
            '"error":"e","errors":["one","two"],"generation":4,"stale":true,"degraded":"this Shell renamed X","extra":1}'
        )
        parsed = ExtensionInfo.parse(data)
        self.assertEqual((parsed.uuid, parsed.state, parsed.generation, parsed.stale), ("a@b", "ERROR", 4, True))
        self.assertEqual((parsed.failure, parsed.degraded), ("two", "this Shell renamed X"))
        self.assertIn("unknown", ExtensionInfo.parse({"uuid": "u", "known": False}).failure)


class RunFailureTests(unittest.TestCase):
    def test_a_failed_extension_names_the_next_command(self) -> None:
        (failure,) = hot_reload.failures(
            hot_reload.SyncResult((hot_reload.Outcome(DOCK, Status.FAILED, "SyntaxError: x"),))
        )
        self.assertEqual(failure.next_command(), "ubuntu-tweak apply --commit")
        self.assertEqual(failure.action.kind, "shell-extension")


if __name__ == "__main__":
    unittest.main()
