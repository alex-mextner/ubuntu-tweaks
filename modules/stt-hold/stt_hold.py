"""Serve one dictation peer from systemd's inherited socket and keyboard FD.

Accessed on a connection to the system socket. The runtime never opens an input
path. Systemd gives it separate read-only event and state handles to one keyboard.
"""

import ctypes
import errno
import fcntl
import hashlib
import os
import pwd
import re
import select
import socket
import stat
import struct
import subprocess
import sys
import time
from contextlib import suppress
from functools import cache
from typing import NamedTuple


CTRL = frozenset({29, 97})
ALT = frozenset({56, 100})
MODIFIERS = CTRL | ALT
KEY_A = 30
KEY_BYTES = 96  # Linux KEY_CNT (0x300) bits
EV_SYN = 0
EV_KEY = 1
SYN_REPORT = 0
SYN_DROPPED = 3
DWELL = 0.12
POLL_MS = 60
RELEASE_REPORT_GRACE = 0.025
EVENT = struct.Struct("@llHHi")
PEERCRED = struct.Struct("=iII")
LOGIN1 = "org.freedesktop.login1"
SEAT = re.compile(r"seat[0-9]+", re.ASCII)


@cache
def udev_api():
    udev = ctypes.CDLL("libudev.so.1")
    pointer = ctypes.c_void_p
    signatures = (
        ("udev_new", pointer, ()),
        ("udev_unref", pointer, (pointer,)),
        ("udev_device_new_from_devnum", pointer, (pointer, ctypes.c_char, ctypes.c_ulong)),
        ("udev_device_unref", pointer, (pointer,)),
        ("udev_device_get_property_value", ctypes.c_char_p, (pointer, ctypes.c_char_p)),
    )
    for name, result, args in signatures:
        function = getattr(udev, name)
        function.restype, function.argtypes = result, args
    return udev


def device_facts(fd):
    """Query udev about the inherited FD without opening a device path."""
    devnum = os.fstat(fd).st_rdev
    udev = udev_api()
    context = udev.udev_new()
    if not context:
        raise ValueError("udev context unavailable")
    try:
        device = udev.udev_device_new_from_devnum(context, b"c", devnum)
        if not device:
            raise ValueError("no udev entry for the inherited descriptor")
        try:
            keys = (b"ID_INPUT_KEYBOARD", b"ID_SERIAL_SHORT", b"ID_SEAT")
            return {key: udev.udev_device_get_property_value(device, key) for key in keys}
        finally:
            udev.udev_device_unref(device)
    finally:
        udev.udev_unref(context)


def matches_device_metadata(facts, seat, fingerprint):
    serial = facts.get(b"ID_SERIAL_SHORT")
    return (
        facts.get(b"ID_INPUT_KEYBOARD") == b"1"
        and (facts.get(b"ID_SEAT") or b"seat0") == seat.encode("ascii")
        and bool(serial)
        and hashlib.sha256(serial).hexdigest() == fingerprint
    )


def evdev_data(fd, request, size):
    # Linux _IOR('E', request, size), on Ubuntu's amd64 and arm64 ABIs.
    data = bytearray(size)
    fcntl.ioctl(fd, (2 << 30) | (size << 16) | (ord("E") << 8) | request, data)
    return data


def device_fingerprint(fd):
    serial, separator, _ = evdev_data(fd, 0x08, 256).partition(b"\0")  # EVIOCGUNIQ
    if not serial or not separator:
        raise ValueError("inherited device lacks an unambiguous kernel serial")
    return hashlib.sha256(serial).hexdigest()


def evdev_bits(fd, request):
    data = evdev_data(fd, request, KEY_BYTES)
    return {key for key in range(KEY_BYTES * 8) if data[key // 8] & (1 << (key % 8))}


def check_device(fd):
    info = os.fstat(fd)
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    if not stat.S_ISCHR(info.st_mode) or os.major(info.st_rdev) != 13 or flags & os.O_ACCMODE != os.O_RDONLY:
        raise ValueError("not a read-only evdev descriptor")
    # SYNC: provisioning verifies the same A, Ctrl and Alt capabilities in sysfs.
    supported = evdev_bits(fd, 0x20 + EV_KEY)
    if KEY_A not in supported or not supported & CTRL or not supported & ALT:
        raise ValueError("unsupported keyboard")
    os.set_blocking(fd, False)


class Hold:
    def __init__(self, pressed):
        self.pressed = pressed
        self.blocked = bool(pressed)
        self.deadline = None
        self.held = False
        self.release_in_report = False

    def chord(self):
        return bool(self.pressed & CTRL and self.pressed & ALT)

    def key(self, code, value, now):
        if value not in (0, 1, 2) or not 0 <= code < KEY_BYTES * 8:
            raise ValueError("invalid input event")
        if value == 2:
            return None
        if value == 1:
            if code in self.pressed:
                return self.cancel()
            self.pressed.add(code)
            if code not in MODIFIERS or len(self.pressed) > 2:
                return self.cancel()
            if self.chord() and not self.blocked and not self.held and self.deadline is None:
                self.deadline = now + DWELL
            return None

        self.pressed.discard(code)
        event = None
        if not self.chord():
            self.deadline = None
            if self.held:
                self.held = False
                self.blocked = True
                event = b"end\n"
        return event

    def report(self):
        if not self.pressed:
            self.blocked = False

    def due(self, now):
        return self.deadline is not None and now >= self.deadline

    def tick(self, now):
        if self.due(now):
            self.deadline = None
            self.held = True
            return b"begin\n"
        return None

    def cancel(self):
        self.deadline = None
        self.blocked = True
        if self.held:
            self.held = False
            return b"cancel\n"
        return None


class Session(NamedTuple):
    identifier: str
    unlocked: bool
    generation: int = 0


class LoginSeat:
    def __init__(self, uid, seat):
        from gi.repository import Gio, GLib

        self.uid = uid
        self.seat = seat
        self.gio = Gio
        self.active_session = None
        self.generation = 0
        self.context = GLib.MainContext.default()
        self.bus = Gio.DBusConnection.new_for_address_sync(
            "unix:path=/run/dbus/system_bus_socket",
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None,
            None,
        )

    def _call(self, path, method, args):
        return self.bus.call_sync(
            LOGIN1,
            path,
            "org.freedesktop.DBus.Properties",
            method,
            args,
            None,
            self.gio.DBusCallFlags.NO_AUTO_START,
            POLL_MS,
            None,
        ).unpack()[0]

    def changed(self, _bus, _sender, _path, _interface, _signal, parameters, *_user_data):
        _, changed, invalidated = parameters.unpack()
        if (
            changed.get("LockedHint") is True
            or changed.get("Active") is False
            or ({"LockedHint", "Active"} & set(invalidated))
        ):
            self.generation += 1

    def current_generation(self):
        while self.context.pending():
            self.context.iteration(False)
        return self.generation

    def session(self):
        from gi.repository import GLib

        try:
            if self.active_session is None:
                flags = ("org.freedesktop.login1.Seat", "ActiveSession")
                self.active_session = self._call(
                    "/org/freedesktop/login1/seat/" + self.seat,
                    "Get",
                    GLib.Variant("(ss)", flags),
                )
                self.bus.signal_subscribe(
                    LOGIN1,
                    "org.freedesktop.DBus.Properties",
                    "PropertiesChanged",
                    self.active_session[1],
                    "org.freedesktop.login1.Session",
                    self.gio.DBusSignalFlags.NONE,
                    self.changed,
                )
            session_id, path = self.active_session
            if not session_id or path == "/":
                return None
            generation = self.generation
            props = self._call(path, "GetAll", GLib.Variant("(s)", ("org.freedesktop.login1.Session",)))
        except GLib.Error:
            return None
        current = self.current_generation()
        lock = props.get("LockedHint")
        if (
            props.get("Id") == session_id
            and props.get("Active") is True
            and props.get("Remote") is False
            and isinstance(lock, bool)
            and props.get("Type") == "wayland"
            and props.get("Class") == "user"
            and props.get("Service") in ("gdm-password", "gdm-autologin")
            and props.get("User", (None,))[0] == self.uid
            and props.get("Seat", (None,))[0] == self.seat
        ):
            return Session(session_id, not lock and current == generation, current)
        return None


def peer_uid(peer):
    if peer.family != socket.AF_UNIX or peer.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
        raise ValueError("not a local stream")
    pid, uid, _ = PEERCRED.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEERCRED.size))
    if pid <= 0:
        raise ValueError("no peer credentials")
    return uid


def session_for_peer(peer, uid, session):
    return session() if peer_uid(peer) == uid else None


def drain_keyboard(publish, fd, hold):
    for _ in range(16):
        try:
            batch = os.read(fd, EVENT.size * 32)
        except BlockingIOError:
            return True
        except OSError as error:
            if error.errno == errno.ENODEV:
                return False
            raise
        if not batch or len(batch) % EVENT.size:
            return False
        for _, _, kind, code, value in EVENT.iter_unpack(batch):
            if kind == EV_SYN:
                if code == SYN_DROPPED:
                    return False
                if code == SYN_REPORT:
                    hold.report()
                if code == SYN_REPORT and hold.release_in_report:
                    hold.release_in_report = False
                    if not publish(b"end\n"):
                        return None
            if kind == EV_KEY:
                edge = hold.key(code, value, time.monotonic())
                if edge == b"end\n":
                    # Other transitions in this kernel report are simultaneous.
                    hold.release_in_report = True
                elif hold.release_in_report and value == 1:
                    hold.release_in_report = False
                    hold.cancel()
                    if not publish(b"cancel\n"):
                        return None
                elif edge and not publish(edge):
                    return None
    return False


def begin_after_authorization(permitted, publish, fd, hold, keys_current=None):
    if not permitted() or (keys_current is not None and keys_current() != hold.pressed):
        return None
    # A key may have arrived during the D-Bus round trip.
    drained = drain_keyboard(publish, fd, hold)
    if drained is True and hold.due(time.monotonic()):
        if keys_current is not None and keys_current() != hold.pressed:
            return None
        edge = hold.tick(time.monotonic())
        return True if publish(edge) else None
    return drained


class HoldReports:
    def __init__(self):
        self.reported = False
        self.lag_deadline = None
        self.rearm_deadline = None
        self.retry_ms = None

    def drain(self, publish, fd, hold, keys_current, end_pending, cancel_reported):
        self.retry_ms = None
        drained = drain_keyboard(publish, fd, hold)
        state_lag = drained is True and self.reported and keys_current is not None
        if state_lag and keys_current() != hold.pressed:
            drained = drain_keyboard(publish, fd, hold)
            state_lag = drained is True and self.reported and keys_current() != hold.pressed
        else:
            state_lag = False
        if state_lag:
            now = time.monotonic()
            if self.lag_deadline is None:
                # EVIOCGKEY may reflect a key before SYN_REPORT queues it.
                self.lag_deadline = now + RELEASE_REPORT_GRACE
            remaining_ms = (self.lag_deadline - now) * 1000
            if remaining_ms > 0:
                self.retry_ms = max(1, int(remaining_ms))
                return drained
            cancel_reported()
            drained = None
        elif drained is True and self.lag_deadline is not None and not end_pending():
            # The state changed and returned without a verifiable release.
            cancel_reported()
            drained = None
        self.lag_deadline = None
        return drained

    def rearm(self, drained, hold, keys_current, timeout):
        if drained is True and hold.blocked and hold.pressed and keys_current is not None and not keys_current():
            # An empty bitmap preceding SYN_REPORT is not an observed all-up report.
            now = time.monotonic()
            if self.rearm_deadline is None:
                self.rearm_deadline = now + RELEASE_REPORT_GRACE
            remaining_ms = (self.rearm_deadline - now) * 1000
            if remaining_ms > 0:
                return min(timeout, max(1, int(remaining_ms)))
            # Recover a lost release without flushing any queued presses.
            hold.pressed.clear()
            hold.blocked = False
        self.rearm_deadline = None
        return timeout


def serve(
    peer,
    fd,
    uid,
    session,
    device_current,
    generation_current=None,
    keys_current=None,
    *,
    baseline_keys,
    enrolled=lambda: True,
):
    authorized = session_for_peer(peer, uid, session) if enrolled() else None
    if authorized is None or not device_current():
        return
    check_device(fd)
    hold = Hold(baseline_keys()) if authorized.unlocked else None
    peer.settimeout(POLL_MS / 1000)
    poll = select.poll()
    poll.register(peer, select.POLLIN)
    poll.register(fd, select.POLLIN if hold is not None else 0)
    reports = HoldReports()
    end_pending = False
    generation = authorized.generation

    def permitted():
        fresh = session()
        return (
            fresh is not None
            and fresh.identifier == authorized.identifier
            and fresh.unlocked
            and fresh.generation == generation
            and device_current()
        )

    def pending_end():
        return end_pending

    def cancel_reported():
        if reports.reported:
            peer.sendall(b"cancel\n")
            reports.reported = False

    def emit(edge):
        if edge == b"end\n":
            if (
                not permitted()
                or drain_keyboard(publish, fd, hold) is not True
                or not reports.reported
                or (keys_current is not None and keys_current() != hold.pressed)
            ):
                cancel_reported()
                return False
        if edge != b"cancel\n" and (
            (generation_current is not None and generation_current() != generation) or not enrolled()
        ):
            cancel_reported()
            return False
        peer.sendall(edge)
        reports.reported = edge == b"begin\n"
        return True

    def publish(edge):
        nonlocal end_pending
        if edge == b"end\n":
            end_pending = True
            return True
        if edge == b"cancel\n":
            end_pending = False
            reports.lag_deadline = None
        return emit(edge)

    try:
        peer.sendall(b"ready\n")
        events = {}
        while True:
            # Never interpret bytes from the client, or reuse an old device FD.
            if peer.fileno() in events or events.get(fd, 0) & ~select.POLLIN or not enrolled():
                return
            active = session()
            if active is None or active.identifier != authorized.identifier:
                return
            timeout = POLL_MS
            if not active.unlocked or active.generation != generation:
                poll.modify(fd, 0)
                cancel_reported()
                hold = None
                end_pending = False
                reports.lag_deadline = None
                reports.rearm_deadline = None
                generation = active.generation
            if active.unlocked:
                need_input = (
                    fd in events or hold is None or hold.blocked or reports.reported or hold.deadline is not None
                )
                if need_input:
                    if not device_current():
                        return
                    if hold is None:
                        hold = Hold(baseline_keys())
                        poll.modify(fd, select.POLLIN)
                    drained = reports.drain(publish, fd, hold, keys_current, pending_end, cancel_reported)
                    if reports.retry_ms is not None:
                        events = dict(poll.poll(min(timeout, reports.retry_ms)))
                        continue
                    if drained is True and end_pending:
                        end_pending = False
                        if not emit(b"end\n"):
                            drained = None
                    timeout = reports.rearm(drained, hold, keys_current, timeout)
                    if drained is True and hold.due(time.monotonic()):
                        drained = begin_after_authorization(permitted, publish, fd, hold, keys_current)
                    if drained is False:
                        return
                    if drained is None:
                        poll.modify(fd, 0)
                        hold = None
                        end_pending = False
                    elif hold.deadline is not None:
                        timeout = min(timeout, max(1, int((hold.deadline - time.monotonic()) * 1000)))
            events = dict(poll.poll(timeout))
    except (ConnectionError, TimeoutError):
        return
    finally:
        if reports.reported:
            with suppress(ConnectionError, TimeoutError):
                peer.sendall(b"cancel\n")


def account_matches(uid, fingerprint):
    try:
        return hashlib.sha256(pwd.getpwuid(uid).pw_name.encode()).hexdigest() == fingerprint
    except KeyError:
        return False


def named_keyboard_fds(listen_pid, count, names, pid):
    parts = names.split(":")
    if listen_pid != str(pid) or count != "2" or len(parts) != 2 or set(parts) != {"keyboard", "state"}:
        raise ValueError("incorrect systemd keyboard descriptors")
    return 3 + parts.index("keyboard"), 3 + parts.index("state")


def validate_keyboard_fds(events, state, expected):
    check_device(events)
    check_device(state)
    if os.fstat(events).st_rdev != os.fstat(state).st_rdev or any(
        device_fingerprint(fd) != expected for fd in (events, state)
    ):
        raise ValueError("keyboard descriptors do not match the enrollment")


def static_identity_absent(*keys):
    # Ignore systemd's own transient NSS entries, not files/SSSD or other accounts.
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "SYSTEMD_NSS_DYNAMIC_BYPASS": "1"}
    return all(
        subprocess.run(
            ["/usr/bin/getent", "passwd", key],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1,
            check=False,
        ).returncode
        == 2
        for key in keys
    )


def main(argv):
    try:
        if len(argv) == 2 and argv[0] == "--account-free":
            return 0 if static_identity_absent(argv[1]) else 1
        if len(argv) == 2 and argv[0] == "--dynamic-user":
            uid = os.geteuid()
            return 0 if 61184 <= uid <= 65519 and static_identity_absent(argv[1], str(uid)) else 1
        if (
            len(argv) != 4
            or not re.fullmatch(r"[1-9][0-9]{0,9}", argv[0])
            or not SEAT.fullmatch(argv[1])
            or not re.fullmatch(r"[0-9a-f]{64}", argv[2])
            or not re.fullmatch(r"[0-9a-f]{64}", argv[3])
        ):
            return 1
        if os.geteuid() == 0:
            return 1
        uid = int(argv[0])
        # The manager owns this descriptor contract; there is no path or user
        # configuration in the environment.
        events, state = named_keyboard_fds(
            os.environ.get("LISTEN_PID"),
            os.environ.get("LISTEN_FDS"),
            os.environ.get("LISTEN_FDNAMES", ""),
            os.getpid(),
        )
        with socket.socket(fileno=0) as peer:
            if peer_uid(peer) != uid or not account_matches(uid, argv[3]):
                return 1
            validate_keyboard_fds(events, state, argv[2])

            def device_current():
                return matches_device_metadata(device_facts(events), argv[1], argv[2])

            login = LoginSeat(uid, argv[1])

            def snapshot():
                # EVIOCGKEY flushes queued EV_KEYs on the calling client.
                return evdev_bits(state, 0x18)

            def baseline():
                # Only while disarmed: EVIOCGKEY aligns state with the event queue.
                return evdev_bits(events, 0x18)

            serve(
                peer,
                events,
                uid,
                login.session,
                device_current,
                login.current_generation,
                snapshot,
                baseline_keys=baseline,
                enrolled=lambda: os.path.isfile(f"/etc/stt/hold-modifiers/{uid}"),
            )
    except Exception:
        print("stt-hold: activation or input validation failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
