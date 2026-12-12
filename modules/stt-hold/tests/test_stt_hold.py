"""Exercise the dictation gesture on synthetic Linux input and local IPC only."""

import hashlib
import importlib.util
import os
import select
import socket
import sys
import threading
import unittest
import warnings
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("stt_hold", MODULE / "stt_hold.py")
assert SPEC is not None and SPEC.loader is not None
helper = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = helper


class HoldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Path(SPEC.origin).is_file():
            raise AssertionError("No modifier-hold helper exists to process the fixture")
        SPEC.loader.exec_module(helper)

    def test_left_and_right_modifiers_in_either_order(self):
        for first, second in [(29, 100), (56, 97), (97, 56), (100, 29)]:
            with self.subTest(first=first, second=second):
                hold = helper.Hold(set())
                self.assertIsNone(hold.key(first, 1, 0))
                self.assertIsNone(hold.key(second, 1, 0.01))
                self.assertIsNone(hold.tick(0.07))
                self.assertEqual(hold.tick(0.15), b"begin\n")
                self.assertEqual(hold.key(first, 0, 0.16), b"end\n")
                self.assertIsNone(hold.key(second, 0, 0.17))

    def test_shortcuts_and_repeat_never_arm_before_clear(self):
        hold = helper.Hold(set())
        for code, value in [(29, 1), (56, 1), (57, 1), (57, 0), (56, 2), (56, 0), (56, 1)]:
            self.assertIsNone(hold.key(code, value, 0.04))
        self.assertIsNone(hold.tick(10))
        hold.key(29, 0, 10)
        hold.key(56, 0, 10)
        hold.report()
        hold.key(29, 1, 11)
        hold.key(56, 1, 11)
        self.assertEqual(hold.tick(12), b"begin\n")
        self.assertIsNone(hold.key(29, 2, 12))
        self.assertEqual(hold.key(57, 1, 12), b"cancel\n")
        self.assertIsNone(hold.key(29, 0, 12))

    def test_duplicate_press_after_hidden_release_cannot_use_old_dwell(self):
        hold = helper.Hold(set())
        hold.key(29, 1, 0)
        hold.key(56, 1, 0)
        hold.key(29, 1, helper.DWELL * 0.9)
        self.assertIsNone(hold.tick(helper.DWELL))
        hold.key(29, 0, 1)
        hold.key(56, 0, 1)
        hold.report()
        hold.key(56, 1, 2)
        hold.key(29, 1, 2)
        self.assertEqual(hold.tick(3), b"begin\n")
        self.assertEqual(hold.key(56, 1, 3), b"cancel\n")

    def test_additional_modifier_is_a_third_key(self):
        hold = helper.Hold(set())
        hold.key(29, 1, 0)
        hold.key(56, 1, 0)
        self.assertEqual(hold.tick(1), b"begin\n")
        self.assertEqual(hold.key(97, 1, 1), b"cancel\n")
        self.assertIsNone(hold.key(29, 0, 1))
        self.assertIsNone(hold.tick(2))
        self.assertIsNone(hold.key(97, 0, 2))
        self.assertIsNone(hold.key(56, 0, 2))

    def test_initial_held_keys_and_session_loss(self):
        hold = helper.Hold({29})
        hold.key(56, 1, 0)
        self.assertIsNone(hold.tick(1))
        hold.key(56, 0, 1)
        hold.key(29, 0, 1)
        hold.report()
        hold.key(56, 1, 2)
        hold.key(29, 1, 2)
        self.assertEqual(hold.tick(3), b"begin\n")
        self.assertEqual(hold.cancel(), b"cancel\n")
        self.assertIsNone(hold.cancel())
        self.assertIsNone(hold.tick(10))

    def test_activation_requires_exact_distinct_named_descriptors(self):
        self.assertEqual(helper.named_keyboard_fds("100", "2", "state:keyboard", 100), (4, 3))
        for count, names in (("1", "keyboard"), ("2", "keyboard:keyboard"), ("3", "keyboard:state:extra")):
            with self.subTest(names=names), self.assertRaises(ValueError):
                helper.named_keyboard_fds("100", count, names, 100)

    def test_activation_does_not_accept_different_descriptor_identities(self):
        expected = "a" * 64
        with (
            patch.object(helper, "check_device"),
            patch.object(helper.os, "fstat", return_value=SimpleNamespace(st_rdev=13)),
            patch.object(helper, "device_fingerprint", side_effect=(expected, "b" * 64)),
        ):
            with self.assertRaisesRegex(ValueError, "descriptors do not match"):
                helper.validate_keyboard_fds(3, 4, expected)

    def test_disarmed_baseline_flushes_the_event_queue_not_the_state_client(self):
        reader, writer = os.pipe()
        server, client = socket.socketpair()
        events = ((29, 1), (56, 1), (29, 0), (56, 0), (29, 1), (56, 1))
        queue = b"".join(helper.EVENT.pack(0, 0, helper.EV_KEY, *event) for event in events)
        injected = False
        unloaded = []

        def kernel_snapshot(fd, _request):
            nonlocal injected
            if not injected:
                injected = True
                os.write(writer, queue)
            if fd == reader:
                os.read(reader, len(queue))
            return {29, 56}

        with (
            client,
            os.fdopen(reader, "rb"),
            os.fdopen(writer, "wb"),
            patch.object(helper.os, "geteuid", return_value=60000),
            patch.object(helper, "named_keyboard_fds", return_value=(reader, -1)),
            patch.object(helper, "check_device", side_effect=lambda fd: os.set_blocking(fd, False)),
            patch.object(helper, "validate_keyboard_fds"),
            patch.object(helper.socket, "socket", return_value=server),
            patch.object(helper, "peer_uid", return_value=60000),
            patch.object(helper, "account_matches", return_value=True),
            patch.object(helper.os.path, "isfile", return_value=True),
            patch.object(
                helper,
                "LoginSeat",
                return_value=SimpleNamespace(
                    session=lambda: helper.Session("fixture", True),
                    current_generation=lambda: 0,
                ),
            ),
            patch.object(helper, "matches_device_metadata", return_value=True),
            patch.object(helper, "device_facts"),
            patch.object(helper, "evdev_bits", side_effect=kernel_snapshot),
        ):
            worker = threading.Thread(
                target=lambda: unloaded.append(helper.main(["60000", "seat0", "a" * 64, "b" * 64]))
            )
            worker.start()
            try:
                client.settimeout(2)
                with client.makefile("rb") as frames:
                    self.assertEqual(frames.readline(), b"ready\n")
                    self.assertFalse(select.select([client], [], [], helper.DWELL * 3)[0])
            finally:
                client.shutdown(socket.SHUT_RDWR)
                worker.join(2)
            self.assertEqual(unloaded, [0])

    def test_live_metadata_and_inherited_descriptors_must_match_the_enrollment(self):
        expected = hashlib.sha256(b"fixture-one").hexdigest()
        for serial, seat, accepted in (
            (b"fixture-one", b"seat0", True),
            (b"fixture-two", b"seat0", False),
            (b"fixture-one", b"seat1", False),
            (None, b"seat0", False),
        ):
            with self.subTest(serial=serial, seat=seat):
                facts = {b"ID_INPUT_KEYBOARD": b"1", b"ID_SERIAL_SHORT": serial, b"ID_SEAT": seat}
                self.assertEqual(helper.matches_device_metadata(facts, "seat0", expected), accepted)
        with (
            patch.object(helper, "check_device"),
            patch.object(helper.os, "fstat", return_value=SimpleNamespace(st_rdev=7)),
            patch.object(helper, "evdev_data", return_value=bytearray(b"fixture-two\0")),
            self.assertRaisesRegex(ValueError, "keyboard descriptors do not match"),
        ):
            helper.validate_keyboard_fds(3, 4, expected)

    def test_recycled_uid_with_a_different_login_cannot_inherit_enrollment(self):
        fingerprint = hashlib.sha256(b"enrolled").hexdigest()
        with patch.object(helper.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="enrolled")):
            self.assertTrue(helper.account_matches(60000, fingerprint))
        with patch.object(helper.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="replacement")):
            self.assertFalse(helper.account_matches(60000, fingerprint))
        with patch.object(helper.pwd, "getpwuid", side_effect=KeyError):
            self.assertFalse(helper.account_matches(60000, fingerprint))

    def test_wrong_peer_gets_no_ready_or_events(self):
        server, client = socket.socketpair()
        with server, client:
            uid = helper.peer_uid(server)
            self.assertIsNone(helper.session_for_peer(server, uid + 1, lambda: self.fail("queried login1")))
            self.assertFalse(select.select([client], [], [], 0)[0])

    def test_login_seat_understands_dbus_variants_and_keeps_session_identity(self):
        try:
            from gi import PyGIDeprecationWarning

            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore",
                    r"GLib\.unix_signal_add_full is deprecated;",
                    PyGIDeprecationWarning,
                    r"gi\.overrides",
                )
                from gi.repository import Gio, GLib
        except ImportError:
            self.skipTest("PyGObject unavailable in this interpreter")

        seat = helper.LoginSeat.__new__(helper.LoginSeat)
        seat.uid, seat.seat, seat.gio, seat.active_session = 500, "seat0", Gio, None
        seat.generation = 0
        seat.context = GLib.MainContext.default()
        props = {
            "Id": GLib.Variant("s", "session"),
            "Active": GLib.Variant("b", True),
            "Remote": GLib.Variant("b", False),
            "LockedHint": GLib.Variant("b", False),
            "Type": GLib.Variant("s", "wayland"),
            "Class": GLib.Variant("s", "user"),
            "Service": GLib.Variant("s", "gdm-password"),
            "User": GLib.Variant("(uo)", (500, "/user")),
            "Seat": GLib.Variant("(so)", ("seat0", "/seat")),
        }

        def response(_name, _path, _interface, method, *_args):
            if method == "Get":
                return GLib.Variant("(v)", (GLib.Variant("(so)", ("session", "/session")),))
            return GLib.Variant("(a{sv})", (props,))

        with patch.object(seat, "bus", create=True) as bus:
            bus.call_sync.side_effect = response
            self.assertEqual(seat.session(), helper.Session("session", True))
            props["LockedHint"] = GLib.Variant("b", True)
            self.assertEqual(seat.session(), helper.Session("session", False))
            seat.changed(
                None,
                None,
                None,
                None,
                None,
                GLib.Variant(
                    "(sa{sv}as)",
                    ("org.freedesktop.login1.Session", {"LockedHint": GLib.Variant("b", True)}, []),
                ),
            )
            props["LockedHint"] = GLib.Variant("b", False)
            self.assertEqual(seat.session(), helper.Session("session", True, 1))
            props["Active"] = GLib.Variant("b", False)
            self.assertIsNone(seat.session())
            props["Active"] = GLib.Variant("b", True)
            props["Id"] = GLib.Variant("s", "replacement")
            self.assertIsNone(seat.session())

    def test_release_or_repeat_during_authorization_is_classified(self):
        for value in (None, 0, 2):
            with self.subTest(event_value=value):
                hold = helper.Hold(set())
                hold.key(29, 1, 0)
                hold.key(56, 1, 0)
                keyboard, writer = os.pipe()
                with os.fdopen(keyboard, "rb"), os.fdopen(writer, "wb"):
                    os.set_blocking(keyboard, False)
                    frames = []

                    def authorize():
                        if value is not None:
                            os.write(writer, helper.EVENT.pack(0, 0, helper.EV_KEY, 29, value))
                        return True

                    helper.begin_after_authorization(authorize, frames.append, keyboard, hold)
                    self.assertEqual(frames, [] if value == 0 else [b"begin\n"])

    def test_third_key_during_separate_snapshot_is_drained_before_begin(self):
        hold = helper.Hold(set())
        hold.key(29, 1, 0)
        hold.key(56, 1, 0)
        events, writer = os.pipe()
        with os.fdopen(events, "rb"), os.fdopen(writer, "wb"):
            os.set_blocking(events, False)
            frames = []

            def state_snapshot():
                for value in (1, 0):
                    os.write(writer, helper.EVENT.pack(0, 0, helper.EV_KEY, 57, value))
                return {29, 56}

            helper.begin_after_authorization(lambda: True, frames.append, events, hold, state_snapshot)
            self.assertEqual(frames, [])
            self.assertTrue(hold.blocked)

    def test_release_bitmap_change_during_final_drain_vetoes_begin(self):
        physical = {29, 56}
        hold = helper.Hold(set())
        hold.key(29, 1, 0)
        hold.key(56, 1, 0)
        frames = []

        def unreadable_release(*args):
            physical.remove(29)
            raise BlockingIOError

        with patch.object(helper.os, "read", side_effect=unreadable_release):
            helper.begin_after_authorization(lambda: True, frames.append, -1, hold, physical.copy)
        self.assertEqual(frames, [])

    def test_grab_that_hides_a_complete_cycle_is_indistinguishable(self):
        results = []
        for hidden_cycle in (False, True):
            hold = helper.Hold(set())
            hold.key(29, 1, 0)
            hold.key(56, 1, 0)
            physical = {29, 56}
            events, writer = os.pipe()
            with os.fdopen(events, "rb"), os.fdopen(writer, "wb"):
                os.set_blocking(events, False)

                def authorize():
                    if hidden_cycle:
                        physical.remove(56)
                        physical.add(56)
                    return True

                frames = []
                helper.begin_after_authorization(authorize, frames.append, events, hold, physical.copy)
                results.append(frames)
        self.assertEqual(results, [[b"begin\n"], [b"begin\n"]])

    def test_hidden_release_rearms_next_fresh_chord_without_reconnect(self):
        keyboard, writer = os.pipe()
        server, client = socket.socketpair()
        saw_blocked_key = threading.Event()
        rearmed = threading.Event()
        errors = []
        kernel_keys = {30}

        class PressedKeys(set):
            def clear(self):
                super().clear()
                rearmed.set()

        def keys():
            current = kernel_keys.copy()
            if current == {30}:
                saw_blocked_key.set()
            return current

        def run():
            with server, os.fdopen(keyboard, "rb"):
                try:
                    helper.serve(
                        server,
                        keyboard,
                        os.getuid(),
                        lambda: helper.Session("fixture", True),
                        lambda: True,
                        keys_current=keys,
                        baseline_keys=PressedKeys,
                    )
                except Exception as error:
                    errors.append(error)

        def send(*events):
            packet = b"".join(helper.EVENT.pack(0, 0, helper.EV_KEY, *event) for event in events)
            os.write(writer, packet + helper.EVENT.pack(0, 0, helper.EV_SYN, 0, 0))

        with (
            client,
            os.fdopen(writer, "wb"),
            patch.object(helper, "check_device", lambda fd: os.set_blocking(fd, False)),
        ):
            service = threading.Thread(target=run)
            service.start()
            try:
                client.settimeout(2)
                with client.makefile("rb") as frames:
                    self.assertEqual(frames.readline(), b"ready\n")
                    send((30, 1))
                    self.assertTrue(saw_blocked_key.wait(1), "blocked key never checked on the state descriptor")
                    kernel_keys = set()
                    self.assertTrue(rearmed.wait(1), "hidden release never rearmed the next chord")
                    kernel_keys = {29, 56}
                    send((29, 1), (56, 1))
                    self.assertEqual(frames.readline(), b"begin\n")
                    kernel_keys = {56}
                    send((29, 0))
                    self.assertEqual(frames.readline(), b"end\n")
            finally:
                client.shutdown(socket.SHUT_RDWR)
                service.join(timeout=2)
        self.assertFalse(service.is_alive())
        self.assertEqual(errors, [])

    def test_release_and_third_key_in_one_report_cancel_in_either_order(self):
        self.check_connection_loss("release-first")
        self.check_connection_loss("third-first")

    def test_state_leading_release_report_does_not_cancel(self):
        self.check_connection_loss("late-release-report")

    def test_lock_and_device_loss_cancel_without_emitting_input(self):
        losses = (
            "lock",
            "lock-race",
            "lock-cycle",
            "lock-at-begin",
            "lock-at-end",
            "grab",
            "grab-with-visible-release",
            "grab-before-begin",
            "device-seat",
            "revoked",
            "revoked-during-end-auth",
            "drop-during-end-auth",
            "drop",
            "unplug",
            "peer",
        )
        for loss in losses:
            with self.subTest(loss=loss):
                self.check_connection_loss(loss)

    def test_replug_uses_a_fresh_input_and_disarms_held_keys(self):
        self.check_connection_loss("unplug")
        self.check_connection_loss("replug")

    def test_blocked_modifier_swap_requires_an_all_up_report(self):
        self.check_connection_loss("swap-release-first")
        self.check_connection_loss("swap-press-first")

    def check_connection_loss(self, loss):
        keyboard, writer = os.pipe()
        server, client = socket.socketpair()
        unlocked = threading.Event()
        unlocked.set()
        device_current = threading.Event()
        device_current.set()
        enrolled = threading.Event()
        enrolled.set()
        generation = 0
        snapshots = []
        resumed = threading.Event()
        kernel_keys = set() if loss == "grab-before-begin" else {29, 56}
        final_lock = threading.Event()
        ending = threading.Event()

        def session():
            if loss == "revoked-during-end-auth" and ending.is_set():
                enrolled.clear()
            if loss == "drop-during-end-auth" and ending.is_set():
                ending.clear()
                os.write(writer, helper.EVENT.pack(0, 0, helper.EV_SYN, helper.SYN_DROPPED, 0))
            return helper.Session("fixture", unlocked.is_set(), generation)

        lag_seen = threading.Event()
        lag_samples = 0

        def keys_current():
            nonlocal lag_samples
            current = kernel_keys.copy()
            if loss == "late-release-report" and current == {56}:
                lag_samples += 1
                if lag_samples == 2:
                    lag_seen.set()
            return current

        def snapshot():
            with self.assertRaises(BlockingIOError):
                while os.read(keyboard, helper.EVENT.size * 32):
                    pass
            if loss == "grab":
                snapshots.append(None)
                return kernel_keys.copy() if len(snapshots) > 1 else set()
            snapshots.append(None)
            if len(snapshots) == 1:
                return {29, 56} if loss == "replug" or loss.startswith("swap-") else set()
            resumed.set()
            return {29, 56}

        results = []
        uid = os.getuid()

        sync = helper.EVENT.pack(0, 0, helper.EV_SYN, 0, 0)

        def key_frame(code, value=1):
            return helper.EVENT.pack(0, 0, helper.EV_KEY, code, value)

        def encode_key(code, value=1):
            return key_frame(code, value) + sync

        real_read = os.read
        release = encode_key(29, 0)
        remainder = b""
        report = {
            "release-first": key_frame(29, 0) + key_frame(30),
            "third-first": key_frame(30) + key_frame(29, 0),
        }.get(loss)

        def read_reports(fd, size):
            nonlocal remainder
            if fd == keyboard and remainder:
                data, remainder = remainder, b""
                return data
            data = real_read(fd, size)
            if fd == keyboard and report is not None and data == report + sync:
                data, remainder = data[: helper.EVENT.size], data[helper.EVENT.size :]
            if loss == "lock-race" and fd == keyboard and data == release:
                unlocked.clear()
            if fd == keyboard and data == release:
                ending.set()
            return data

        def run():
            with server, os.fdopen(keyboard, "rb"):
                try:
                    helper.serve(
                        server,
                        keyboard,
                        uid,
                        session,
                        device_current.is_set,
                        lambda: 1 if loss == "lock-at-begin" or final_lock.is_set() else generation,
                        keys_current if loss.startswith("grab") or loss == "late-release-report" else None,
                        baseline_keys=snapshot,
                        enrolled=enrolled.is_set,
                    )
                except Exception as error:
                    results.append(error)

        with (
            client,
            patch.object(helper, "check_device", lambda fd: os.set_blocking(fd, False)),
            patch.object(helper.os, "read", side_effect=read_reports),
        ):
            service = threading.Thread(target=run)
            service.start()
            try:
                client.settimeout(2)
                with client.makefile("rb") as frames:
                    self.assertEqual(frames.readline(), b"ready\n")
                    if loss.startswith("swap-"):
                        old = key_frame(29, 0) + key_frame(56, 0)
                        new = key_frame(97) + key_frame(100)
                        packet = old + new if loss == "swap-release-first" else new + old
                        os.write(writer, packet + sync)
                        self.assertFalse(select.select([client], [], [], helper.DWELL * 2)[0])
                        os.write(writer, key_frame(97, 0) + key_frame(100, 0) + sync)
                        os.write(writer, new + sync)
                        self.assertEqual(frames.readline(), b"begin\n")
                        return
                    if loss == "replug":
                        os.write(writer, encode_key(29, 0) + encode_key(29))
                        self.assertFalse(select.select([client], [], [], helper.DWELL * 2)[0])
                        os.write(writer, encode_key(29, 0) + encode_key(56, 0))
                    os.write(writer, encode_key(29) + encode_key(56))
                    if loss in ("lock-at-begin", "grab-before-begin"):
                        self.assertFalse(select.select([client], [], [], helper.DWELL * 3)[0])
                        return
                    self.assertEqual(frames.readline(), b"begin\n")
                    if loss == "lock":
                        unlocked.clear()
                        self.assertEqual(frames.readline(), b"cancel\n")
                        os.write(writer, encode_key(29) + encode_key(56) + encode_key(57))
                        self.assertFalse(select.select([client], [], [], helper.DWELL * 2)[0])
                        unlocked.set()
                        self.assertTrue(resumed.wait(1))
                        os.write(writer, encode_key(29, 0) + encode_key(56, 0))
                        self.assertFalse(select.select([client], [], [], helper.DWELL * 2)[0])
                        os.write(writer, encode_key(56) + encode_key(29))
                        self.assertEqual(frames.readline(), b"begin\n")
                        os.write(writer, encode_key(97))
                        self.assertEqual(frames.readline(), b"cancel\n")
                        os.write(writer, encode_key(97, 0))
                        self.assertFalse(select.select([client], [], [], helper.DWELL * 2)[0])
                    elif loss in ("lock-race", "revoked-during-end-auth", "drop-during-end-auth"):
                        os.write(writer, release)
                        self.assertEqual(frames.readline(), b"cancel\n")
                    elif loss == "lock-at-end":
                        final_lock.set()
                        os.write(writer, release)
                        self.assertEqual(frames.readline(), b"cancel\n")
                    elif loss == "grab":
                        kernel_keys.clear()
                        self.assertEqual(frames.readline(), b"cancel\n")
                    elif loss == "grab-with-visible-release":
                        kernel_keys.clear()
                        os.write(writer, encode_key(56, 0))
                        self.assertEqual(frames.readline(), b"cancel\n")
                    elif loss == "lock-cycle":
                        generation += 1
                        self.assertEqual(frames.readline(), b"cancel\n")
                        self.assertTrue(resumed.wait(1))
                        self.assertFalse(select.select([client], [], [], helper.DWELL * 2)[0])
                    elif loss == "device-seat":
                        device_current.clear()
                    elif loss == "revoked":
                        enrolled.clear()
                    elif loss == "drop":
                        os.write(writer, helper.EVENT.pack(0, 0, helper.EV_SYN, helper.SYN_DROPPED, 0))
                    elif loss == "peer":
                        client.shutdown(socket.SHUT_RDWR)
                        self.assertEqual(frames.read(), b"")
                    elif loss == "replug":
                        os.write(writer, encode_key(56, 0))
                        self.assertEqual(frames.readline(), b"end\n")
                        os.write(writer, encode_key(29, 0))
                        self.assertFalse(select.select([client], [], [], helper.DWELL * 2)[0])
                    elif report is not None:
                        os.write(writer, report + sync)
                        self.assertEqual(frames.readline(), b"cancel\n")
                    elif loss == "late-release-report":
                        kernel_keys.remove(29)
                        self.assertTrue(lag_seen.wait(1), "kernel state did not lead the event report")
                        os.write(writer, release)
                        self.assertEqual(frames.readline(), b"end\n")
                    else:
                        os.close(writer)
                        writer = -1
                    if loss in ("drop", "unplug", "device-seat", "revoked"):
                        self.assertEqual(frames.readline(), b"cancel\n")
                        self.assertEqual(frames.read(), b"")
            finally:
                if writer >= 0:
                    os.close(writer)
                service.join(timeout=2)
        self.assertFalse(service.is_alive())
        self.assertEqual(results, [])


if __name__ == "__main__":
    unittest.main()
