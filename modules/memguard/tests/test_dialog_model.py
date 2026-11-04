"""memguard-dialog's GTK-free half: `DialogModel` turns the daemon's `state|frozen|thawed|
countdown` events into rows, the free-memory footer and the countdown; `Requester` sends
the button requests over the socket; `feed` holds the subscription and reconnects. No GTK
import here (the window needs a display)."""

import errno
import importlib.util
import os
import sys
import tempfile
import threading
import time
import unittest

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [MODULE]
from fake_daemon import GB, FakeDaemon, demo_state, unit, unit_event  # noqa: E402


def load_dialog():
    spec = importlib.util.spec_from_file_location("memguard_dialog", os.path.join(MODULE, "memguard-dialog.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dialog = load_dialog()


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.model = dialog.DialogModel(resume_countdown_s=30)

    def test_module_imports_without_gtk(self):
        self.assertNotIn("gi.repository.Gtk", sys.modules)
        self.assertNotIn("gi.repository.Adw", sys.modules)

    def test_state_event_builds_rows_largest_first_frozen_only(self):
        state = demo_state()
        state["units"].reverse()  # the model must not rely on the daemon's order
        self.model.apply(state)
        rows = self.model.rows
        self.assertEqual([r.key for r in rows], ["omp-CRYPT", "chrome", "docker-3f2a"])
        self.assertEqual(rows[0].name, "omp session: CRYPT")
        self.assertEqual(rows[0].detail, "~/xp/sme-archiving-gc")
        self.assertEqual(rows[0].icon, "utilities-terminal-symbolic")
        self.assertEqual(rows[0].bytes, int(9.1 * GB))
        self.assertAlmostEqual(rows[0].frozen_since, time.time() - 12.0, delta=2.0)
        self.assertTrue(self.model.visible)
        self.assertIsNone(self.model.countdown)

    def test_state_event_replaces_previous_rows(self):
        self.model.apply(demo_state())
        state = demo_state()
        state["units"] = [u for u in state["units"] if u["key"] == "chrome"]
        self.model.apply(state)
        self.assertEqual([r.key for r in self.model.rows], ["chrome"])

    def test_frozen_event_adds_row_and_sets_visible(self):
        self.assertFalse(self.model.visible)
        u = unit("node-1", "node: build", "~/xp/app", "application-x-executable-symbolic", 3.2)
        self.model.apply(unit_event("frozen", u))
        self.assertTrue(self.model.visible)
        (row,) = self.model.rows
        self.assertEqual(
            (row.key, row.name, row.detail, row.icon, row.bytes),
            ("node-1", "node: build", "~/xp/app", "application-x-executable-symbolic", int(3.2 * GB)),
        )
        self.assertAlmostEqual(row.frozen_since, time.time(), delta=2.0)
        # a second freeze of a bigger unit sorts first; refreezing the same key replaces its row
        self.model.apply(unit_event("frozen", unit("big", "Big", "", "", 8.0)))
        self.model.apply(unit_event("frozen", unit("node-1", "node: build", "~/xp/app", "", 3.5)))
        self.assertEqual([(r.key, r.bytes) for r in self.model.rows], [("big", 8 * GB), ("node-1", int(3.5 * GB))])

    def test_thawed_event_removes_row_and_hides_when_empty(self):
        self.model.apply(demo_state())
        self.model.apply({"event": "countdown", "remaining": 20.0})
        for key in ("docker-3f2a", "chrome"):
            self.model.apply({"event": "thawed", "unit": key, "reason": "resumed"})
            self.assertTrue(self.model.visible)
        self.model.apply({"event": "thawed", "unit": "nobody", "reason": "resumed"})  # unknown: ignored
        self.model.apply({"event": "thawed", "unit": "omp-CRYPT", "reason": "countdown"})
        self.assertEqual(self.model.rows, [])
        self.assertFalse(self.model.visible)
        self.assertIsNone(self.model.countdown)

    def test_countdown_event_sets_remaining(self):
        self.model.apply({"event": "countdown", "remaining": 27})
        self.assertEqual(self.model.countdown, 27)
        self.assertEqual(self.model.countdown_text, "auto-resume in 27 s")
        state = demo_state()
        state["countdown_remaining"] = 12.4
        self.model.apply(state)
        self.assertEqual(self.model.countdown, 12.4)
        self.assertEqual(self.model.countdown_text, "auto-resume in 12 s")
        state["countdown_remaining"] = None  # a new critical cancelled it
        self.model.apply(state)
        self.assertIsNone(self.model.countdown)
        self.assertIsNone(self.model.countdown_text)

    def test_free_text_and_fraction(self):
        self.assertEqual(self.model.free_text, "0.0 GB of 0 GB")
        self.assertEqual(self.model.free_fraction, 0.0)
        self.model.apply(demo_state())
        self.assertEqual(self.model.free_text, "7.9 GB of 48 GB")
        self.assertAlmostEqual(self.model.free_fraction, 0.1646, places=4)

    def test_unknown_and_ack_lines_are_ignored(self):
        self.model.apply({"ok": True})
        self.model.apply({"event": "something-new", "x": 1})
        self.assertFalse(self.model.visible)


class RequesterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sock = os.path.join(self.tmp.name, "sock")

    def test_cancel_countdown_and_resume_over_fake_daemon(self):
        d = FakeDaemon(self.sock, state=demo_state())
        self.addCleanup(d.close)
        replies = []
        rq = dialog.Requester(self.sock, on_reply=lambda req, reply, err: replies.append((req, reply, err)))
        rq.send({"req": "cancel-countdown"})
        rq.send({"req": "resume", "unit": "k"})
        rq.send({"req": "kill", "unit": "k"})
        rq.send({"req": "resume-all"})
        self.assertEqual(
            d.wait_request(4),
            [
                {"req": "cancel-countdown"},
                {"req": "resume", "unit": "k"},
                {"req": "kill", "unit": "k"},
                {"req": "resume-all"},
            ],
        )
        rq.join(5)
        self.assertEqual(sorted(r[0]["req"] for r in replies), ["cancel-countdown", "kill", "resume", "resume-all"])
        self.assertTrue(all(r[1] == {"ok": True, "got": r[0]} and r[2] is None for r in replies))

    def test_unreachable_daemon_reports_error_not_crash(self):
        replies = []
        rq = dialog.Requester(
            os.path.join(self.tmp.name, "missing"), on_reply=lambda req, reply, err: replies.append((req, reply, err))
        )
        rq.send({"req": "resume-all"})
        rq.join(5)
        self.assertEqual(len(replies), 1)
        self.assertIsNone(replies[0][1])
        self.assertIsInstance(replies[0][2], ConnectionError)

    def test_status_snapshot_on_subscribe(self):
        """`snapshot(sock)` is the `status` reply as a `state` event (a dialog restart shows
        what is already frozen without waiting for the daemon's next tick)."""
        d = FakeDaemon(self.sock, state=demo_state())
        self.addCleanup(d.close)
        snap = dialog.snapshot(self.sock)
        self.assertEqual(snap["event"], "state")
        self.assertEqual([u["key"] for u in snap["units"] if u["frozen"]], ["omp-CRYPT", "chrome", "docker-3f2a"])

    def test_garbled_reply_is_an_error_and_the_worker_survives(self):
        replies = []
        d = FakeDaemon(self.sock, on_request=lambda req: b"not json\n" if req["req"] == "resume" else {"ok": True})
        self.addCleanup(d.close)
        rq = dialog.Requester(self.sock, on_reply=lambda req, reply, err: replies.append((req, reply, err)))
        rq.send({"req": "resume", "unit": "k"})
        rq.send({"req": "resume-all"})
        self.assertTrue(rq.join(5))
        self.assertIsInstance(replies[0][2], ValueError)
        self.assertEqual(replies[1][1:], ({"ok": True}, None))

    def test_same_request_in_flight_is_dropped_until_answered(self):
        """Quit clicked twice behind a slow daemon sends one kill: the second `send` is
        refused while the first is in flight (`busy`), accepted again once answered."""
        gate = threading.Event()

        def slow(req):
            gate.wait(5)
            return {"ok": True, "got": req}

        d = FakeDaemon(self.sock, on_request=slow)
        self.addCleanup(d.close)
        replies = []
        rq = dialog.Requester(self.sock, on_reply=lambda req, reply, err: replies.append(req))
        kill = {"req": "kill", "unit": "k"}
        self.assertTrue(rq.send(kill))
        self.assertFalse(rq.send(dict(kill)))  # an equal dict, not the same object
        self.assertTrue(rq.send({"req": "resume", "unit": "k"}))  # a different request still queues
        self.assertTrue(rq.busy(kill))
        self.assertFalse(rq.busy({"req": "resume-all"}))
        gate.set()
        self.assertTrue(rq.join(5))
        self.assertFalse(rq.busy(kill))
        self.assertEqual(d.received, [kill, {"req": "resume", "unit": "k"}])
        self.assertEqual(replies, [kill, {"req": "resume", "unit": "k"}])
        self.assertTrue(rq.send(kill))
        self.assertTrue(rq.join(5))
        self.assertEqual(d.received[-1], kill)

    def test_reply_notice_covers_error_refusal_and_empty_kill(self):
        """The daemon's real reply shapes: a Quit (`kill`) that found nothing of the unit left
        is `ok` with `pids: []` and must be told (the CLI says 'nothing to kill: …gone')."""
        notice = dialog.reply_notice
        self.assertEqual(notice({"req": "resume-all"}, None, ConnectionError("gone")), "gone")
        self.assertEqual(
            notice({"req": "resume", "unit": "k"}, {"ok": False, "error": "unknown unit"}, None), "resume: unknown unit"
        )
        self.assertIsNone(notice({"req": "resume", "unit": "k"}, {"ok": True, "unit": "k"}, None))
        self.assertIsNone(notice({"req": "kill", "unit": "k"}, {"ok": True, "unit": "k", "pids": [4242]}, None))
        self.assertEqual(
            notice({"req": "kill", "unit": "k"}, {"ok": True, "unit": "k", "pids": []}, None, name="Chrome"),
            "Chrome: nothing to quit — its processes are already gone",
        )
        self.assertTrue(
            notice({"req": "kill", "unit": "k"}, {"ok": True, "unit": "k", "pids": []}, None).startswith("k: ")
        )
        self.assertEqual(
            notice(
                {"req": "kill", "unit": "k"},
                {"ok": False, "unit": "k", "error": "k: a tree is killed from its Frozen record"},
                None,
            ),
            "kill: k: a tree is killed from its Frozen record",
        )


class FeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sock = os.path.join(self.tmp.name, "sock")
        self.events, self.logs = [], []
        self.got = threading.Condition()
        self.stop = threading.Event()
        self.addCleanup(self.stop.set)
        self.backoff = dialog.RECONNECT_S
        dialog.RECONNECT_S = 0.05
        self.addCleanup(setattr, dialog, "RECONNECT_S", self.backoff)

    def deliver(self, event):
        with self.got:
            self.events.append(event)
            self.got.notify_all()

    def wait_events(self, n, timeout=5.0):
        with self.got:
            self.assertTrue(self.got.wait_for(lambda: len(self.events) >= n, timeout), f"only {self.events}")
        return list(self.events)

    def start_feed(self):
        threading.Thread(
            target=dialog.feed, args=(self.sock, self.deliver, self.logs.append, self.stop), daemon=True
        ).start()

    def wait_log(self, prefix, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not any(line.startswith(prefix) for line in self.logs) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(any(line.startswith(prefix) for line in self.logs), self.logs)

    @staticmethod
    def status_only(state):
        """A daemon that answers `status` with `state` and pushes nothing on subscribe."""
        return lambda req: {"ok": True, **state} if req["req"] == "status" else {"ok": True, "got": req}

    def test_reconnect_logs_once_per_error_and_backs_off(self):
        """P3-1: a daemon that stays away must not fill the journal every 2 s: the first
        failure is logged, then only when the error text changes or every 5 min; the wait
        doubles to 60 s while the same error repeats and resets once a subscription opens."""
        now = [1000.0]
        logs = []
        r = dialog.Reconnect(logs.append, clock=lambda: now[0])
        waits = []
        for _ in range(8):
            waits.append(r.failed("[Errno 2] No such file or directory"))
            now[0] += waits[-1]
        self.assertEqual(waits, [0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 6.4])  # RECONNECT_S is 0.05 here
        self.assertEqual(logs, ["[Errno 2] No such file or directory"])
        self.assertEqual(r.failed("[Errno 111] Connection refused"), 0.05)  # a new error: logged, wait restarts
        self.assertEqual(logs[-1], "[Errno 111] Connection refused")
        now[0] += 301
        self.assertEqual(r.failed("[Errno 111] Connection refused"), 0.1)  # the same, 5 min later: logged again
        self.assertEqual(logs, ["[Errno 2] No such file or directory"] + ["[Errno 111] Connection refused"] * 2)
        dialog.RECONNECT_S = 2.0
        for _ in range(7):
            wait = r.failed("[Errno 111] Connection refused")
        self.assertEqual(wait, 60.0)  # capped
        r.reset()
        self.assertEqual(r.failed("[Errno 111] Connection refused"), 2.0)
        self.assertEqual(logs[-1], "[Errno 111] Connection refused")
        self.assertEqual(len(logs), 4)
        r.repeats = 1024  # ~17 h offline at the cap: no OverflowError, the thread must live on
        self.assertEqual(r.failed("[Errno 111] Connection refused"), 60.0)

    def test_feed_snapshots_streams_and_reconnects(self):
        """Subscribe → the `status` snapshot (never the ack), then the stream; when the
        daemon goes away the loop logs, retries, and resyncs from the next daemon."""
        d = FakeDaemon(self.sock, on_request=self.status_only(demo_state()))
        self.start_feed()
        (snap,) = self.wait_events(1)[:1]
        self.assertEqual(snap["event"], "state")
        self.assertEqual([u["key"] for u in snap["units"] if u["frozen"]], ["omp-CRYPT", "chrome", "docker-3f2a"])
        self.assertEqual(d.received, [{"req": "status"}])
        d.push(unit_event("frozen", unit("x", "X", "", "", 1.0)))
        frozen = self.wait_events(2)[1]
        self.assertEqual((frozen["event"], frozen["unit"]), ("frozen", "x"))
        d.close()
        self.wait_log("daemon closed the subscription")
        state = demo_state()
        state["units"] = [u for u in state["units"] if u["key"] == "chrome"]
        d2 = FakeDaemon(self.sock, on_request=self.status_only(state))
        self.addCleanup(d2.close)
        resync = self.wait_events(3)[2]
        self.assertEqual(resync["event"], "state")
        self.assertEqual([u["key"] for u in resync["units"]], ["chrome"])

    def test_streamed_event_supersedes_the_snapshot(self):
        """Anything that came through the subscription first is newer than the `status`
        reply (a `frozen` the daemon did after answering `status`, say): the slower snapshot
        is dropped, never applied over it — the daemon's next `state` follows the event."""
        stale = demo_state()
        stale["units"] = []  # taken before the freeze: would erase the row and hide the window

        def slow_status(req):
            time.sleep(0.2)
            return {"ok": True, **stale}

        d = FakeDaemon(self.sock, events=[unit_event("frozen", unit("x", "X", "", "", 1.0))], on_request=slow_status)
        self.addCleanup(d.close)
        self.start_feed()
        (frozen,) = self.wait_events(1)[:1]
        self.assertEqual((frozen["event"], frozen["unit"]), ("frozen", "x"))
        d.wait_request(1)
        time.sleep(0.5)  # the slow reply has arrived by now
        self.assertEqual([e["event"] for e in self.events], ["frozen"])
        model = dialog.DialogModel()
        for e in self.events:
            model.apply(e)
        self.assertEqual([r.key for r in model.rows], ["x"])

    def test_unanswered_snapshot_neither_blocks_nor_drops_the_subscription(self):
        """A daemon too busy to answer `status`: the buffered `frozen` event still opens the
        dialog at once, the timeout is only logged, the subscription stays."""
        timeout = dialog.REQUEST_TIMEOUT_S
        dialog.REQUEST_TIMEOUT_S = 1.0
        self.addCleanup(setattr, dialog, "REQUEST_TIMEOUT_S", timeout)
        d = FakeDaemon(
            self.sock, events=[unit_event("frozen", unit("x", "X", "", "", 1.0))], on_request=lambda req: None
        )
        self.addCleanup(d.close)
        t0 = time.monotonic()
        self.start_feed()
        (frozen,) = self.wait_events(1)[:1]
        self.assertLess(time.monotonic() - t0, 0.5, "the frozen event waited for the snapshot")
        self.assertEqual((frozen["event"], frozen["unit"]), ("frozen", "x"))
        self.wait_log("no snapshot: ")
        self.assertEqual(d.received, [{"req": "status"}])
        d.push({"event": "countdown", "remaining": 3})
        self.assertEqual(self.wait_events(2)[1]["event"], "countdown")

    def test_garbled_snapshot_is_logged_and_the_stream_goes_on(self):
        d = FakeDaemon(self.sock, on_request=lambda req: b"not json\n")
        self.addCleanup(d.close)
        self.start_feed()
        self.wait_log("no snapshot: ")
        d.push({"event": "countdown", "remaining": 3})
        self.assertEqual([e["event"] for e in self.wait_events(1)], ["countdown"])

    def test_raw_socket_error_mid_stream_reconnects(self):
        """A read error that is an `OSError` but no `ConnectionError` (ENOMEM on recv under
        the very pressure the dialog exists for, EIO) must not end the only subscription
        thread: it is logged and the loop reconnects like after a lost daemon."""
        real_events = dialog.proto.events
        calls = []

        def events_then_enomem(sock, timeout=None):
            calls.append(sock)
            if len(calls) > 1:
                yield from real_events(sock, timeout)
                return
            yield {"ok": True}
            yield {"event": "countdown", "remaining": 9}
            raise OSError(errno.ENOMEM, "Cannot allocate memory")

        dialog.proto.events = events_then_enomem
        self.addCleanup(setattr, dialog.proto, "events", real_events)
        d = FakeDaemon(self.sock, on_request=self.status_only(demo_state()))
        self.addCleanup(d.close)
        self.start_feed()
        self.wait_log("[Errno 12]")

        def resynced():  # the `state` snapshot of the second, real subscription
            return len(calls) == 2 and bool(self.events) and self.events[-1]["event"] == "state"

        with self.got:
            self.assertTrue(self.got.wait_for(resynced, 5), self.events)
        kinds = [e["event"] for e in self.events]
        self.assertIn("countdown", kinds)
        self.assertEqual(d.received, [{"req": "status"}, {"req": "status"}])
        n = len(self.events)
        d.push({"event": "countdown", "remaining": 8})
        self.assertEqual(self.wait_events(n + 1)[-1]["remaining"], 8)


if __name__ == "__main__":
    unittest.main()
