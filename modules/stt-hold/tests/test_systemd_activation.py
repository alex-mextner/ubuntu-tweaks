"""Test rendered activation on a disposable user systemd socket when explicitly enabled.

The probe uses a regular file in place of the enrolled device and the helper's
real peer/descriptor parser. No production units or device paths are opened.
"""

import os
import runpy
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]


@unittest.skipUnless(
    os.environ.get("STT_HOLD_TEST_SYSTEMD") == "1", "requires an authorized disposable user systemd fixture"
)
class SystemdActivationTests(unittest.TestCase):
    def test_accepted_stream_and_independent_read_only_open_files(self):
        def control(*args, check=True):
            return subprocess.run(
                ["/usr/bin/systemctl", "--user", "--no-ask-password", "--quiet", *args],
                check=check,
                capture_output=True,
                text=True,
                timeout=4,
            )

        uid = os.getuid()
        manager = subprocess.check_output(
            [
                "/usr/bin/busctl",
                "--user",
                "call",
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                "GetConnectionUnixProcessID",
                "s",
                "org.freedesktop.systemd1",
            ],
            text=True,
            timeout=4,
        )
        manager_pid = int(manager.split()[1])
        provider = runpy.run_path(str(MODULE / "provision"))
        enrollment = provider["Enrollment"]("seat0", "usb-FIXTURE-event-kbd", "a" * 64)
        units = provider["render_units"](uid, enrollment)
        with tempfile.TemporaryDirectory(prefix="stt-activation-test-") as scratch:
            root = Path(scratch)
            tag = root.name
            address, fixture, probe = root / "fixture.sock", root / "keyboard", root / "probe.py"
            fixture.write_bytes(b"fixture\n")
            fixture.chmod(0o400)
            condition = root / "condition.py"
            condition.write_text(f"""import os, runpy
expected = os.stat({str(fixture)!r})
def assert_no_keyboard_handles():
    for fd in (3, 4):
        try:
            actual = os.fstat(fd)
        except OSError:
            continue
        assert (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino)
assert_no_keyboard_handles()
helper = runpy.run_path({str(MODULE / "stt_hold.py")!r})
assert_no_keyboard_handles()
assert helper['main'](['--account-free', 'root']) == 1
assert helper['main'](['--dynamic-user', 'root']) == 1
""")
            probe.write_text(f"""import errno, fcntl, os, runpy, socket
helper = runpy.run_path({str(MODULE / "stt_hold.py")!r})
with socket.socket(fileno=0) as peer:
    assert helper['peer_uid'](peer) == os.getuid()
    events, state = helper['named_keyboard_fds'](os.environ['LISTEN_PID'], os.environ['LISTEN_FDS'],
                                               os.environ['LISTEN_FDNAMES'], os.getpid())
    expected = os.stat({str(fixture)!r})
    for fd in (events, state):
        info = os.fstat(fd)
        assert (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino)
        assert fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
        try:
            os.write(fd, b'x')
        except OSError as error:
            assert error.errno == errno.EBADF
        else:
            raise AssertionError('fixture descriptor allowed writes')
    assert os.read(events, 1) == b'f' and os.read(state, 2) == b'fi'
    assert os.read(events, 1) == b'i', 'event and state handles share an open file description'
    peer.sendall(b'fd-contract-verified\\n')
    assert peer.recv(1) == b'x'
""")
            sock_unit, template = root / f"{tag}.socket", root / f"{tag}@.service"
            socket_lines = units[provider["SOCKET"]].decode().splitlines()
            sock_unit.write_text(
                "\n".join(
                    f"ListenStream={address}" if line.startswith("ListenStream=") else line
                    for line in socket_lines
                    if not line.startswith(("SocketUser=", "SocketGroup="))
                )
                + "\n"
            )
            service_lines = units[provider["SERVICE"]].decode().splitlines()
            (collect,) = (line for line in service_lines if line.startswith("CollectMode="))
            inherited = [
                line.replace("/dev/input/by-id/usb-FIXTURE-event-kbd", str(fixture))
                for line in service_lines
                if line.startswith(("OpenFile=", "StandardInput=", "StandardOutput="))
            ]
            (guard,) = (line for line in service_lines if line.startswith("ExecCondition="))
            self.assertTrue(guard.endswith(f"--dynamic-user {provider['HELPER_USER']}"))
            launch = guard.split(maxsplit=3)[:3]
            template.write_text(
                "\n".join(
                    (
                        "[Unit]",
                        collect,
                        "[Service]",
                        "StandardError=journal",
                        " ".join((*launch, str(condition))),
                        f"ExecStart=/usr/bin/python3 -IB {probe}",
                        *inherited,
                        "",
                    )
                )
            )
            runtime = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd/user"
            targets = (sock_unit.name, f"{tag}@*.service")
            try:
                control("link", "--runtime", str(sock_unit), str(template))
                control("start", sock_unit.name)
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(2)
                    client.connect(str(address))
                    matches = provider["listener_credentials_match"]
                    self.assertTrue(matches(client, manager_pid, uid))
                    self.assertFalse(matches(client, os.getpid(), uid))
                    with client.makefile("rb") as frames:
                        self.assertEqual(frames.readline(), b"fd-contract-verified\n")
                    client.sendall(b"x")
                address.unlink()
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as replacement:
                    replacement.bind(str(address))
                    replacement.listen()
                    self.assertEqual(control("is-active", sock_unit.name).returncode, 0)
                    self.assertFalse(provider["expected_listener"](address, pid=manager_pid, uid=uid))
                    self.assertTrue(provider["expected_listener"](address, pid=os.getpid(), uid=uid))
                address.unlink()
            finally:
                control("stop", *targets, check=False)
                for generated in (sock_unit, template):
                    link = runtime / generated.name
                    if link.is_symlink() and link.readlink() == generated:
                        link.unlink()
                    self.assertFalse(os.path.lexists(link))
                control("daemon-reload")
                self.assertFalse(os.path.lexists(address))
                self.assertEqual(control("list-units", "--all", "--plain", "--no-legend", *targets).stdout.strip(), "")
                self.assertNotEqual(control("cat", template.name, check=False).returncode, 0)
        self.assertFalse(root.exists())
