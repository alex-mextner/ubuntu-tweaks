"""memguard_proto: the NDJSON client helpers the CLI and the dialog share, against a fake
daemon on a temporary socket."""

import json
import os
import socket
import sys
import tempfile
import threading
import unittest

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [MODULE]
import memguard_proto as proto  # noqa: E402


class FakeDaemon:
    """Accepts one client at a time: replies `{"ok": true, "got": <req>}` to a request; a
    `subscribe` is acknowledged and followed by `events` lines."""

    def __init__(self, path, events=()):
        self.path = path
        self.events = list(events)
        self.received = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(4)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as f:
                line = f.readline()
                if not line:
                    continue
                req = json.loads(line)
                self.received.append(req)
                conn.sendall((json.dumps({"ok": True, "got": req}) + "\n").encode())
                if req.get("req") == "subscribe":
                    for e in self.events:
                        conn.sendall((json.dumps(e) + "\n").encode())

    def close(self):
        self.sock.close()


class ProtoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "sock")

    def daemon(self, events=()):
        d = FakeDaemon(self.path, events)
        self.addCleanup(d.close)
        return d

    def test_request_round_trip(self):
        d = self.daemon()
        reply = proto.request({"req": "status"}, sock=self.path)
        self.assertEqual(reply, {"ok": True, "got": {"req": "status"}})
        self.assertEqual(d.received, [{"req": "status"}])

    def test_events_yields_every_line(self):
        self.daemon(events=[{"event": "frozen", "unit": "a"}, {"event": "state", "units": []}])
        got = list(proto.events(sock=self.path))
        self.assertEqual(got[0], {"ok": True, "got": {"req": "subscribe"}})
        self.assertEqual([e.get("event") for e in got[1:]], ["frozen", "state"])

    def test_unreachable_is_connection_error(self):
        with self.assertRaises(ConnectionError):
            proto.request({"req": "status"}, sock=os.path.join(self.tmp.name, "missing"))
        with self.assertRaises(ConnectionError):
            next(proto.events(sock=os.path.join(self.tmp.name, "missing")))

    def test_silent_daemon_is_reply_timeout(self):
        """Reached but unanswered: `ReplyTimeout`, a `ConnectionError` the caller can tell apart."""
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.path)
        srv.listen(1)
        self.addCleanup(srv.close)
        held = []
        threading.Thread(target=lambda: held.append(srv.accept()[0]), daemon=True).start()
        with self.assertRaises(proto.ReplyTimeout) as cm:
            proto.request({"req": "status"}, sock=self.path, timeout=0.3)
        self.assertIsInstance(cm.exception, ConnectionError)
        self.assertIn("did not answer within 0.3 s", str(cm.exception))
        for c in held:
            c.close()

    def test_unit_line(self):
        u = {
            "key": "user.slice/app-gnome-firefox-1.scope",
            "class": "desktop-app",
            "display": {"name": "Firefox", "detail": "firefox", "icon": "firefox"},
            "bytes": int(9.1 * 1024**3),
            "frozen": True,
            "stage": "critical",
            "reasons": [],
        }
        self.assertEqual(proto.unit_line(u), "Firefox — firefox  9.1 GB  desktop-app critical")
        u["display"]["detail"] = ""
        self.assertEqual(proto.unit_line(u), "Firefox  9.1 GB  desktop-app critical")
        self.assertEqual(proto.unit_line({"key": "k", "bytes": 0}), "k  0.0 GB  ? ok")

    def test_sock_default(self):
        self.assertEqual(proto.SOCK, "/run/memguard/sock")


if __name__ == "__main__":
    unittest.main()
