#!/usr/bin/env python3
"""A fake memguard daemon on a unix socket, speaking the NDJSON protocol the dialog
consumes: `subscribe` is acknowledged, then the canned `state` and the scripted `events`
(a `(delay_s, event)` pair waits first) go out and the connection stays open; `push()`
sends one more event to every live subscriber; `status` answers with the canned state;
any other request is recorded on `received` and answered `{"ok": true, "got": <req>}`.
Serves clients concurrently (the dialog holds a subscription while it sends requests).

Used by tests/test_dialog_model.py and, as a script, by the dialog's manual smoke:

  python3 tests/fake_daemon.py --sock /tmp/memguard-fake

runs a demo (three frozen units, a countdown ticking down, one unit thawed) and keeps
serving until interrupted; `--step` waits for Enter between the scripted events.
"""

import argparse
import json
import os
import socket
import sys
import threading
import time

GB = 1024**3


def demo_state():
    """A machine at 48 GB with three frozen hogs and one running unit."""
    return {
        "event": "state",
        "stage": "frozen",
        "machine": {
            "total": 48 * GB,
            "avail": int(7.9 * GB),
            "swap_total": 32 * GB,
            "swap_free": 2 * GB,
            "psi_full_avg10": 12.5,
            "fall_gb_per_min": 0.0,
            "draining": False,
        },
        "countdown_remaining": None,
        "units": [
            unit(
                "omp-CRYPT",
                "omp session: CRYPT",
                "~/xp/sme-archiving-gc",
                "utilities-terminal-symbolic",
                9.1,
                frozen_age=12.0,
            ),
            unit("chrome", "Chrome", "37 windows", "web-browser-symbolic", 5.8, frozen_age=12.0),
            unit(
                "docker-3f2a", "Docker: fake-gcs", "container 3f2a…", "package-x-generic-symbolic", 2.4, frozen_age=12.0
            ),
            unit("gnome-shell", "GNOME Shell", "", "preferences-desktop-symbolic", 1.1, frozen_age=None, cls="shell"),
        ],
    }


def unit(key, name, detail, icon, gb, frozen_age=None, cls="agent"):
    frozen = frozen_age is not None
    return {
        "key": key,
        "class": cls,
        "display": {"name": name, "detail": detail, "icon": icon},
        "bytes": int(gb * GB),
        "frozen": frozen,
        "frozen_age": frozen_age,
        "frozen_reason": "critical" if frozen else None,
        "stage": "critical" if frozen else "ok",
        "reasons": [],
    }


def unit_event(kind, u, reason="critical"):
    return {
        "event": kind,
        "unit": u["key"],
        "class": u["class"],
        "bytes": u["bytes"],
        "reason": reason,
        "display": u["display"],
    }


class FakeDaemon:
    def __init__(self, path, state=None, events=(), on_request=None):
        self.path = path
        self.state = state
        self.events = list(events)
        self.on_request = on_request  # optional: req -> reply (a dict, bytes sent verbatim, or None = no answer)
        self.received = []
        self.subscribers = []
        self.lock = threading.Lock()
        self.requested = threading.Event()  # set after each recorded request
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(8)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        with conn, conn.makefile("rb") as f:
            for line in f:
                if not line.strip():
                    continue
                req = json.loads(line)
                if req.get("req") == "subscribe":
                    _send(conn, {"ok": True})
                    with self.lock:
                        self.subscribers.append(conn)
                    if self.state is not None:
                        _send(conn, self.state)
                    for e in self.events:
                        delay, event = e if isinstance(e, tuple) else (0.0, e)
                        if delay:
                            time.sleep(delay)
                        if not _send(conn, event):
                            break
                    continue  # the subscription stays open until the client leaves
                self.received.append(req)
                self.requested.set()
                if self.on_request is not None:
                    reply = self.on_request(req)
                elif req.get("req") == "status" and self.state is not None:
                    reply = {"ok": True, **self.state}
                else:
                    reply = {"ok": True, "got": req}
                if reply is not None and not _send(conn, reply):  # None: never answer (a busy daemon)
                    break
        with self.lock:
            if conn in self.subscribers:
                self.subscribers.remove(conn)

    def push(self, event):
        """One more event to every live subscriber."""
        with self.lock:
            conns = list(self.subscribers)
        for c in conns:
            _send(c, event)

    def wait_request(self, n, timeout=5.0):
        """Block until `n` requests were recorded (or the timeout passes); returns them."""
        deadline = time.monotonic() + timeout
        while len(self.received) < n and time.monotonic() < deadline:
            self.requested.wait(0.05)
            self.requested.clear()
        return list(self.received)

    def close(self):
        self.sock.close()
        with self.lock:
            conns, self.subscribers = list(self.subscribers), []
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        try:
            os.unlink(self.path)
        except OSError:
            pass


def _send(conn, obj):
    try:
        conn.sendall(obj if isinstance(obj, bytes) else (json.dumps(obj) + "\n").encode())
        return True
    except OSError:
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description="fake memguard daemon for the dialog smoke")
    ap.add_argument("--sock", required=True, help="unix socket path to listen on (removed first)")
    ap.add_argument("--step", action="store_true", help="wait for Enter between the demo events")
    args = ap.parse_args(argv)
    try:
        os.unlink(args.sock)
    except OSError:
        pass
    state = demo_state()
    d = FakeDaemon(args.sock, state=state)
    print(f"fake daemon on {args.sock}; demo: countdown 30→25 s, then thaw docker-3f2a (Ctrl-C to stop)", flush=True)
    frozen = [u for u in state["units"] if u["frozen"]]
    script = [(2.0, {"event": "countdown", "remaining": float(r)}) for r in (30, 29, 28, 27, 26, 25)]
    script.append((2.0, unit_event("thawed", frozen[-1], reason="resumed")))
    try:
        for delay, event in script:
            if args.step:
                input(f"Enter to send {event['event']}… ")
            else:
                time.sleep(delay)
            d.push(event)
            print(f"sent {event}", flush=True)
            if event["event"] == "thawed":
                state["units"] = [u for u in state["units"] if u["key"] != event["unit"]]
                state["countdown_remaining"] = None
                d.push(state)
        while True:
            time.sleep(1)
            if d.received:
                print(f"requests so far: {d.received}", flush=True)
                d.received.clear()
    except KeyboardInterrupt:
        pass
    finally:
        d.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
