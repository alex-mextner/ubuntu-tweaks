#!/usr/bin/env python3
# installed by ubuntu-tweaks/memguard -> /usr/local/lib/memguard/memguard_proto.py
"""memguard socket protocol: the client half the CLI and the dialog share.

The daemon listens on `SOCK` (0660, group memguard). Lines are JSON objects (NDJSON).
A client sends one request and reads one reply (`request`); a `subscribe` request keeps
the connection and the daemon then writes every event it emits (`events`): `state` (the
full snapshot: stage, machine, countdown, units), `frozen`, `thawed`, `countdown`.
Requests: `status`, `resume` + `unit`, `resume-all`, `kill` + `unit`, `cancel-countdown`,
`test` (docs/specs/memguard.md § Dialog). An unreachable daemon is a `ConnectionError`
whatever the socket error was; a daemon that accepted the request but did not answer in
time is its subclass `ReplyTimeout` (the request may still be applied). `unit_line` is
the one-line rendering of a `state` unit the CLI prints and the dialog uses as
accessible text. Stdlib only.
"""

import json
import socket

SOCK = "/run/memguard/sock"
GB = 1024**3


class ReplyTimeout(ConnectionError):
    """The daemon took the request but no reply arrived within the timeout."""


def _connect(sock, timeout):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(sock)
    except OSError as e:
        s.close()
        raise ConnectionError(f"memguard daemon unreachable at {sock}: {e}") from None
    return s


def _send(s, req):
    s.sendall((json.dumps(req) + "\n").encode())


def request(req, sock=SOCK, timeout=5):
    """One request, its reply; `ConnectionError` when the daemon cannot be reached,
    `ReplyTimeout` when it was reached but did not answer within `timeout`."""
    s = _connect(sock, timeout)
    with s, s.makefile("rb") as f:
        try:
            _send(s, req)
            line = f.readline()
        except TimeoutError:
            raise ReplyTimeout(f"memguard daemon at {sock} did not answer within {timeout} s") from None
        except OSError as e:
            raise ConnectionError(f"memguard daemon at {sock}: {e}") from None
    if not line:
        raise ConnectionError(f"memguard daemon at {sock} closed the connection")
    return json.loads(line)


def events(sock=SOCK, timeout=None):
    """Subscribe and yield every line the daemon writes (the first is the acknowledgement)."""
    s = _connect(sock, timeout)
    with s, s.makefile("rb") as f:
        _send(s, {"req": "subscribe"})
        for line in f:
            if line.strip():
                yield json.loads(line)


def unit_line(u):
    """`<name> — <detail>  <X.X GB>  <class> <stage>` for a `state` unit; the detail and
    its dash are left out when the display has none."""
    display = u.get("display") or {}
    name = display.get("name") or u.get("key", "?")
    detail = display.get("detail") or ""
    head = f"{name} — {detail}" if detail else name
    return f"{head}  {u.get('bytes', 0) / GB:.1f} GB  {u.get('class') or '?'} {u.get('stage') or 'ok'}"
