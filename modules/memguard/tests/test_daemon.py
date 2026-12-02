"""memguard.py: the daemon tick over a fake /proc + cgroup tree (`fakebox.Box`), with a fake
Runner recording every argv/stdin, a fake Cgroup recording freeze/thaw/kill, and an in-memory
Server collecting broadcasts; the socket Server and the Log writer against real sockets and
files. Parity rows 139/149/344 of mem-sentinel's tests, the R1/R2/R4 rulings and Review
Focus 4 live here."""

import copy
import json
import os
import pathlib
import pwd
import shlex
import signal
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [MODULE, os.path.join(MODULE, "tests")]
import memguard  # noqa: E402
import memguard_actions as act  # noqa: E402
import memguard_sample  # noqa: E402
import memguard_swap  # noqa: E402
from fakebox import GB, MB, TOTAL, Box  # noqa: E402
from memguard_config import DEFAULTS  # noqa: E402

APP = "user.slice/user-1000.slice/user@1000.service/app.slice/"
UID = os.getuid()
USER = pwd.getpwuid(UID).pw_name

SHMEM = 2097152  # the fixture scope's shmem, part of every cgroup footprint
HOOKED = """
[[class]]
name = "hooked"
match = { cgroup = "apps/*.scope" }
display = { resolver = "cgroup-name" }
actions = [
  { stage = "warn", do = "notify", exec = "my-hook --memguard" },
  { stage = "critical", do = "freeze" },
]
"""

KILLER = """
[[class]]
name = "killer"
match = { cgroup = "apps/*.scope" }
actions = [
  { stage = "warn", do = "notify", exec = "my-hook" },
  { stage = "critical", do = "kill" },
]
"""


AGENTS = """
[[class]]
name = "agents"
match = { cgroup = "apps/*.scope" }
display = { resolver = "cgroup-name" }
actions = [
  { stage = "warn", do = "notify", exec = "warn-hook" },
  { stage = "unheeded", do = "kill_unit", grace_s = 300 },
  { stage = "resolved", do = "notify", exec = "resolved-hook" },
  { stage = "killed", do = "notify", exec = "killed-hook" },
]
"""

DESKTOP_ONLY = """
[[class]]
name = "plain"
match = { cgroup = "apps/*.scope" }
display = { resolver = "cgroup-name" }
actions = [
  { stage = "warn", do = "notify" },
  { stage = "unheeded", do = "kill_unit", grace_s = 300 },
]
"""

DESKTOP_FREEZE = """
[[class]]
name = "plain-freeze"
match = { cgroup = "apps/*.scope" }
display = { resolver = "cgroup-name" }
actions = [
  { stage = "warn", do = "notify" },
  { stage = "critical", do = "freeze" },
]
"""


class Collect(list):
    def __call__(self, msg, prio=None):
        self.append(msg)


class FakeRunner:
    """Records (argv, stdin) of every command; `rc` is every command's exit status; `on_run`
    sees the raw argv (the `test` request's systemd-run creates its scope through it)."""

    def __init__(self, log, rc=0):
        self.log = log
        self.rc = rc
        self.calls = []
        self.on_run = None
        self.notice_id = None  # what a `notify-send -p` prints: the desktop notification id

    def _record(self, argv, stdin, uid, extra_env):
        argv = shlex.split(argv) if isinstance(argv, str) else list(argv)
        cmd = act.user_argv(uid, argv, extra_env) if uid is not None else argv
        self.calls.append((cmd, stdin))
        if self.on_run:
            self.on_run(argv)
        shown = f"{self.notice_id}\n" if argv[0] == "notify-send" and self.notice_id is not None else ""
        return act.RunResult(self.rc, shown, shown)

    def run(self, argv, what, stdin, uid, extra_env=None, timeout_s=None, cls=None):
        return self._record(argv, stdin, uid, extra_env)

    def run_logged(self, argv, what, stdin, uid, extra_env=None, timeout_s=None, cls=None):
        return self._record(argv, stdin, uid, extra_env)

    def run_bg(self, argv, what, stdin, uid, on_done, extra_env=None, timeout_s=None, cls=None):
        on_done(self._record(argv, stdin, uid, extra_env))
        return None

    def argvs(self):
        return [c[0] for c in self.calls]


class FakeCgroup:
    def __init__(self, fail_thaw=(), fail_freeze=()):
        self.calls = []
        self.killed = []  # the pid list of every kill_unit target (the record's, for a frozen tree)
        self.fail_thaw = set(fail_thaw)  # keys whose thaw raises (an EBUSY/EACCES cgroup write)
        self.fail_freeze = set(fail_freeze)

    def freeze(self, target):
        self.calls.append(("freeze", target.key))
        if target.key in self.fail_freeze:
            raise OSError(13, "Permission denied")
        return True

    def thaw(self, target):
        self.calls.append(("thaw", target.key))
        if target.key in self.fail_thaw:
            raise OSError(16, "Device or resource busy")
        return True

    def kill(self, unit, procs, protected_pids=frozenset()):
        self.calls.append(("kill", unit.key))
        return [unit.pids[-1]]

    def still_sampled(self, unit, pid, procs):
        return True

    def kill_unit(self, unit, procs, protected_pids=frozenset(), starts=None):
        self.calls.append(("kill_unit", unit.key, list(starts or [])))
        self.killed.append(list(unit.pids))
        return list(unit.pids)


class FakeServer:
    def __init__(self, subscribed=True):
        self.subscribers = {object()} if subscribed else set()
        self.events = []

    def start(self):
        pass

    def close(self):
        pass

    def broadcast(self, event):
        self.events.append(event)

    def kinds(self):
        return [e["event"] for e in self.events]


class FakeTrigger:
    def __init__(self, why):
        self.why = why
        self.updates = []

    def update(self, now, wall, snap, fall_gb_per_min, state, draining):
        self.updates.append((now, wall, snap, fall_gb_per_min, state, draining))
        return self.why


class StubNotify:
    def __init__(self):
        self.calls = []

    def __call__(self, msg):
        self.calls.append(msg)


def cfg(**overrides):
    """A fresh DEFAULTS with `section__key=value` overrides."""
    c = copy.deepcopy(DEFAULTS)
    for k, v in overrides.items():
        section, key = k.split("__")
        c[section][key] = v
    c["daemon"]["interval_s"] = 0.2
    return c


class DaemonBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Box(self.tmp.name)
        self.state_dir = os.path.join(self.tmp.name, "run")
        self.pol_dir = os.path.join(self.tmp.name, "policy.d")
        os.makedirs(self.pol_dir)
        self.log = Collect()

    def policy_dirs(self, *extra, shipped=True):
        for i, text in enumerate(extra):
            with open(os.path.join(self.pol_dir, f"5{i}-extra.toml"), "w") as f:
                f.write(text)
        return ([os.path.join(MODULE, "policy.d")] if shipped else []) + [self.pol_dir]

    def daemon(self, *extra, shipped=True, config=None, rc=0, subscribed=True, cgroup=None, server=None):
        self.runner = FakeRunner(self.log, rc)
        self.cgroup = cgroup or FakeCgroup()
        self.server = server or FakeServer(subscribed)
        d = memguard.Daemon(
            config or cfg(),
            self.policy_dirs(*extra, shipped=shipped),
            cg_root=self.box.cg,
            proc_root=self.box.proc,
            log=self.log,
            runner=self.runner,
            cgroup=self.cgroup,
            server=self.server,
            state_dir=self.state_dir,
        )
        self.addCleanup(d.close)
        return d

    def app(self, name="app-gnome-firefox-123.scope", gb=1.0, leader=300, child=None, child_gb=6.0, rel=None):
        """A cgroup unit: `leader` (1 GB) and, when given, `child` (`child_gb`) in a scope
        under the desktop app slice (or `rel`), the scope's anon set to `gb`."""
        rel = rel or APP + name
        scope = self.box.scope(rel)
        self.box.add_proc(leader, 50, "firefox", anon=1 * GB, uid=UID)
        pids = [leader]
        if child:
            self.box.add_proc(child, leader, "bun", anon=child_gb * GB, uid=UID)
            pids.append(child)
        self.box.write_procs(scope, pids)
        self.box.set_anon(scope, gb * GB)
        return rel, scope

    def ticks(self, d, n, start=1000.0, step=2.0):
        for i in range(n):
            d.tick(now=start + i * step)


class TickTest(DaemonBase):
    def test_cache_heavy_unit_with_high_avail_never_warns(self):
        """Parity 139 (#884): 10.7 GB of cache, MemAvailable 21.6 of 46 GB, swap full, flat:
        30 minutes of ticks and nothing is said or frozen."""
        self.app()
        d = self.daemon()
        self.ticks(d, 900)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.cgroup.calls, [])
        self.assertEqual(self.server.events, [])
        self.assertFalse(any("critical" in line for line in self.log))

    def test_gate_closed_when_avail_high_and_flat(self):
        """Parity 149: avail >= low_avail_pct and no fall -> nothing, whatever the unit holds."""
        self.app(gb=20)
        self.box.set_mem(avail=0.30 * TOTAL, swap_free_pct=0.0)
        d = self.daemon()
        self.ticks(d, 60)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.cgroup.calls, [])

    def test_proc_scan_runs_only_when_a_payload_needs_it(self):
        """Parity 344 + ledger #9: a cgroup-only policy never scans /proc; the payload that
        needs the heavy child reads that unit's own pids and nothing else."""
        key, scope = self.app(gb=1, child=301, rel="apps/one.scope")
        scans, reads = [], []
        real_read = act.read_proc
        with (
            mock.patch.object(memguard_sample, "proc_snapshot", side_effect=lambda *a, **k: scans.append(1) or {}),
            mock.patch.object(
                act, "read_proc", side_effect=lambda root, pid: reads.append(pid) or real_read(root, pid)
            ),
        ):
            d = self.daemon(HOOKED, shipped=False)
            self.ticks(d, 10)
            self.assertEqual((scans, reads, self.runner.calls), ([], [], []))
            self.box.set_anon(scope, 9 * GB)
            self.box.set_mem(avail=0.15 * TOTAL, swap_free_pct=50.0)
            d.tick(now=1030.0)
        self.assertEqual(scans, [])
        self.assertEqual(set(reads), {300, 301})
        self.assertEqual(len(self.runner.calls), 1)
        payload = json.loads(self.runner.calls[0][1])
        self.assertEqual(payload["top"][0]["comm"], "bun")
        self.assertEqual(payload["top"][0]["pid"], 301)

    def test_warn_runs_class_notify_exec_as_unit_uid_with_schema_1(self):
        key, scope = self.app(gb=9, rel="apps/one.scope")
        self.box.set_mem(avail=0.15 * TOTAL, swap_free_pct=50.0)
        d = self.daemon(HOOKED, shipped=False)
        d.tick(now=1000.0)
        self.assertEqual(len(self.runner.calls), 1)
        argv, stdin = self.runner.calls[0]
        self.assertEqual(argv[:3], ["runuser", "-u", USER])
        self.assertEqual(argv[-2:], ["my-hook", "--memguard"])
        payload = json.loads(stdin)
        self.assertEqual((payload["schema"], payload["stage"], payload["unit"], payload["nth"]), (1, "warn", key, 1))
        self.assertTrue(payload["reasons"][0].startswith("(a) avail 15% < 25%"))
        self.assertEqual(self.cgroup.calls, [])
        # the cooldown holds the repeat
        d.tick(now=1002.0)
        self.assertEqual(len(self.runner.calls), 1)

    def test_high_with_no_channel_freezes_same_tick(self):
        """Spec 2026-10-13: at stage `high` a notify hook that exits non-zero is "no channel"
        and the unit is frozen on the same tick; a hook that reaches someone is not."""
        key, scope = self.app(gb=17, rel="apps/one.scope")
        self.box.set_mem(avail=0.20 * TOTAL, swap_free_pct=50.0)
        d = self.daemon(HOOKED, shipped=False, rc=1)
        d.tick(now=1000.0)
        self.assertEqual(self.runner.argvs()[0][-2:], ["my-hook", "--memguard"])
        self.assertEqual(json.loads(self.runner.calls[0][1])["stage"], "high")
        self.assertEqual(self.cgroup.calls, [("freeze", key)])
        self.assertEqual(self.server.kinds(), ["frozen", "state"])
        self.assertIn(key, d.stages.frozen)
        self.assertTrue(any("no channel" in line for line in self.log))

    def test_high_with_a_channel_is_not_frozen(self):
        key, scope = self.app(gb=17, rel="apps/one.scope")
        self.box.set_mem(avail=0.20 * TOTAL, swap_free_pct=50.0)
        d = self.daemon(HOOKED, shipped=False, rc=0)
        d.tick(now=1000.0)
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(self.cgroup.calls, [])

    def test_critical_freezes_and_broadcasts_frozen_event(self):
        key, scope = self.app(gb=12)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon()
        d.tick(now=1000.0)
        self.assertEqual(self.cgroup.calls, [("freeze", key)])
        self.assertEqual(self.server.kinds(), ["frozen", "state"])
        frozen, state = self.server.events
        self.assertEqual((frozen["unit"], frozen["class"], frozen["bytes"]), (key, "desktop-app", 12 * GB + SHMEM))
        self.assertEqual(state["stage"], "critical")
        self.assertEqual([u["key"] for u in state["units"] if u["frozen"]], [key])
        crit = [a for a in self.runner.argvs() if a[:4] == ["logger", "-p", "user.crit", "-t"]]
        self.assertEqual(len(crit), 1)
        self.assertIn("critical", crit[0][-1])
        self.assertFalse(any("notify-send" in a and "critical" in a for a in self.runner.argvs()))
        self.assertTrue(any(line.startswith("critical") for line in self.log))
        self.assertTrue(any(line.startswith("freeze ") and key in line for line in self.log))

    def test_critical_without_subscribers_sends_notify_send(self):
        key, scope = self.app(gb=12)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon(subscribed=False)
        d.tick(now=1000.0)
        sends = [a for a in self.runner.argvs() if "notify-send" in a and "critical" in a]
        self.assertEqual(len(sends), 1)
        argv = sends[0]
        self.assertEqual(argv[:3], ["runuser", "-u", USER])
        i = argv.index("notify-send")
        self.assertEqual(argv[i : i + 3], ["notify-send", "-u", "critical"])
        self.assertIn("memguard resume all", argv[-1])

    def test_critical_tick_with_nothing_to_freeze_is_still_reported(self):
        """A PSI-only critical with projected avail above the target freezes nothing: the
        event still goes to the log, the journal and the socket (Task 6 ruling)."""
        self.app(gb=1)
        self.box.set_psi(40.0)
        d = self.daemon()
        d.tick(now=1000.0)
        self.assertEqual(self.cgroup.calls, [])
        self.assertTrue(any(a[:3] == ["logger", "-p", "user.crit"] for a in self.runner.argvs()))
        self.assertEqual(self.server.kinds(), ["state"])
        self.assertEqual(self.server.events[0]["stage"], "critical")

    def test_resume_thaws_even_below_30_pct_and_may_refreeze(self):
        key, scope = self.app(gb=12)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon()
        d.tick(now=1000.0)
        self.assertEqual(d.handle({"req": "resume", "unit": key}), {"ok": True, "unit": key})
        self.assertEqual(self.cgroup.calls, [("freeze", key), ("thaw", key)])
        self.assertNotIn(key, d.stages.frozen)
        self.assertFalse(d.stages.dirty)  # the thaw was committed after the cgroup write
        self.assertEqual(self.server.kinds()[-2:], ["thawed", "state"])
        d.tick(now=1002.0)
        self.assertEqual(self.cgroup.calls, [("freeze", key), ("thaw", key), ("freeze", key)])
        self.assertEqual(d.handle({"req": "resume", "unit": "nope"}), {"ok": False, "error": "unknown unit"})

    def test_recovery_countdown_thaws_largest_last(self):
        a, _ = self.app(gb=12, rel=APP + "app-gnome-a-1.scope")
        b, _ = self.app(gb=5, leader=400, rel=APP + "app-gnome-b-2.scope")
        self.box.set_mem(avail=1 * GB, swap_free_pct=50.0)
        d = self.daemon()
        d.tick(now=1000.0)
        self.assertEqual(self.cgroup.calls, [("freeze", a), ("freeze", b)])
        self.box.set_mem(avail=0.35 * TOTAL, swap_free_pct=50.0)
        self.ticks(d, 2, start=1002.0)  # one full tick above the target
        self.assertIn("countdown", self.server.kinds())
        self.assertAlmostEqual(d.state()["countdown_remaining"], 30.0)
        d.tick(now=1004.0 + 31.0)
        self.assertEqual(self.cgroup.calls[2:], [("thaw", b), ("thaw", a)])
        self.assertEqual(d.state()["units"][0]["frozen"], False)
        self.assertEqual(d.handle({"req": "cancel-countdown"}), {"ok": True, "cancelled": False})

    def test_cancel_countdown_holds_the_frozen_set(self):
        key, _ = self.app(gb=12)
        self.box.set_mem(avail=1 * GB, swap_free_pct=50.0)
        d = self.daemon()
        d.tick(now=1000.0)
        self.box.set_mem(avail=0.35 * TOTAL, swap_free_pct=50.0)
        self.ticks(d, 2, start=1002.0)
        self.assertEqual(d.handle({"req": "cancel-countdown"}), {"ok": True, "cancelled": True})
        d.tick(now=1100.0)
        self.assertEqual(self.cgroup.calls, [("freeze", key)])
        self.assertIsNone(d.state()["countdown_remaining"])
        self.assertEqual(d.handle({"req": "resume-all"}), {"ok": True, "units": [key]})
        self.assertEqual(self.cgroup.calls[-1], ("thaw", key))

    def test_kill_request_takes_the_whole_unit_and_reports_pids(self):
        # P2-3: Quit / `memguard kill` is the user's call: the whole unit (R4's heaviest-child
        # rule is the automatic policy action's); a frozen tree is killed from its record's starts
        key, _ = self.app(gb=9, child=301, rel="apps/one.scope")
        d = self.daemon(HOOKED, shipped=False)
        d.tick(now=1000.0)
        self.assertEqual(d.handle({"req": "kill", "unit": key}), {"ok": True, "unit": key, "pids": [300, 301]})
        self.assertEqual(self.cgroup.calls, [("kill_unit", key, [])])
        self.assertTrue(any(line.startswith(f"kill {key} ") and "[300, 301]" in line for line in self.log))
        self.cgroup.calls.clear()
        self.box.add_proc(100, 1, "omp", anon=12 * GB, uid=UID)
        self.box.add_proc(201, 100, "bun", anon=1 * GB, uid=UID)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon(FailureOrderTest.OMP, shipped=False)
        d.stages.pid_start = lambda pid: 5000 + pid  # the fake box's stat has no field 22
        d.tick(now=1000.0)
        self.assertIn("pid-100", d.stages.frozen)
        starts = d.stages.frozen["pid-100"].starts
        self.assertEqual(starts, [5100, 5201])
        self.assertEqual(
            d.handle({"req": "kill", "unit": "pid-100"}), {"ok": True, "unit": "pid-100", "pids": [100, 201]}
        )
        self.assertEqual(self.cgroup.calls[-1], ("kill_unit", "pid-100", starts))
        self.assertEqual(d.handle({"req": "kill", "unit": "nope"}), {"ok": False, "error": "unknown unit"})
        self.assertEqual(d.handle({"req": "frobnicate"}), {"ok": False, "error": "unknown request"})
        self.assertEqual(d.handle("junk"), {"ok": False, "error": "bad request"})

    def test_status_request_is_the_state_event(self):
        key, _ = self.app(gb=9)
        d = self.daemon()
        d.tick(now=1000.0)
        reply = d.handle({"req": "status"})
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["event"], "state")
        self.assertEqual(reply["stage"], "ok")
        self.assertEqual(reply["machine"]["total"], TOTAL)
        self.assertFalse(reply["machine"]["draining"])
        self.assertIsNone(reply["countdown_remaining"])
        (u,) = reply["units"]
        self.assertEqual(
            {k: u[k] for k in ("key", "class", "bytes", "frozen", "stage", "reasons")},
            {
                "key": key,
                "class": "desktop-app",
                "bytes": 9 * GB + SHMEM,
                "frozen": False,
                "stage": "ok",
                "reasons": [],
            },
        )
        self.assertEqual(set(u["display"]), {"name", "detail", "icon"})

    def test_requests_from_the_socket_are_applied_on_the_tick_thread(self):
        """Stages is touched by one thread: a request from a client thread waits in the
        queue until the tick thread serves it, and gets that result."""
        key, _ = self.app(gb=12)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon()
        d.tick(now=1000.0)
        out = []
        t = threading.Thread(target=lambda: out.append(d.request({"req": "resume", "unit": key})))
        t.start()
        time.sleep(0.05)
        self.assertEqual(out, [])  # not served until the tick thread gets to it
        d.serve_requests(timeout=1.0)
        t.join(2)
        self.assertEqual(out, [{"ok": True, "unit": key}])
        self.assertEqual(self.cgroup.calls[-1], ("thaw", key))

    def test_request_that_timed_out_is_never_executed_later(self):
        """A client that gave up ("daemon busy") must not have its kill/resume run on a later
        tick: the tick thread drops what the client already abandoned."""
        key, _ = self.app(gb=12)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon()
        d.tick(now=1000.0)
        with mock.patch.object(memguard, "REQUEST_TIMEOUT_S", 0.05):
            self.assertEqual(d.request({"req": "resume", "unit": key}), {"ok": False, "error": "daemon busy"})
        d.serve_requests(timeout=0.2)
        self.assertEqual(self.cgroup.calls, [("freeze", key)])
        self.assertIn(key, d.stages.frozen)
        self.assertTrue(any("abandoned" in line for line in self.log))

    def test_request_whose_client_left_is_abandoned(self):
        """Astra: the CLI gives up after its own 5 s and closes; the daemon's 30 s wait must
        notice the peer is gone and drop the request rather than apply it later."""
        key, _ = self.app(gb=12)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon()
        d.tick(now=1000.0)
        t0 = time.monotonic()
        reply = d.request({"req": "resume", "unit": key}, alive=lambda: False)
        self.assertEqual(reply, {"ok": False, "error": "daemon busy"})
        self.assertLess(time.monotonic() - t0, 2.0)
        d.serve_requests(timeout=0.2)
        self.assertEqual(self.cgroup.calls, [("freeze", key)])
        self.assertIn(key, d.stages.frozen)

    def test_failed_freeze_drops_the_record(self):
        """Astra P1: a freeze whose cgroup write fails leaves the unit running — its record
        must not stay in the frozen set (it would credit memory the unit still grows into
        and hide it from the next freeze_set); the next critical tick retries."""
        a, _ = self.app(gb=12, rel=APP + "app-gnome-a-1.scope")
        b, _ = self.app(gb=5, leader=400, rel=APP + "app-gnome-b-2.scope")
        self.box.set_mem(avail=1 * GB, swap_free_pct=50.0)
        d = self.daemon(cgroup=FakeCgroup(fail_freeze={a}))
        d.tick(now=1000.0)
        self.assertEqual(self.cgroup.calls, [("freeze", a), ("freeze", b)])
        self.assertEqual(set(d.stages.frozen), {b})
        self.assertEqual([e["unit"] for e in self.server.events if e["event"] == "frozen"], [b])
        self.assertTrue(any(line.startswith("freeze " + a) and "failed" in line for line in self.log))
        with open(os.path.join(self.state_dir, "frozen.json")) as f:
            self.assertEqual([e["key"] for e in json.load(f)["frozen"]], [b])
        self.cgroup.fail_freeze.clear()
        d.tick(now=1002.0)  # still critical: a is a candidate again
        self.assertEqual(self.cgroup.calls[-1], ("freeze", a))
        self.assertEqual(set(d.stages.frozen), {a, b})

    def test_state_is_not_built_without_subscribers(self):
        key, _ = self.app(gb=12)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon(subscribed=False)
        with mock.patch.object(d, "state", wraps=d.state) as state:
            d.tick(now=1000.0)
            d.tick(now=1002.0)
        state.assert_not_called()
        self.assertEqual(self.server.kinds(), ["frozen"])  # the small per-unit event still goes out
        self.assertIn(key, d.stages.frozen)

    def test_failed_thaw_keeps_the_record(self):
        """Astra P1: a thaw whose cgroup write fails leaves the unit stopped — the record
        stays in the frozen set (not committed away), the reply says so, and a later
        resume can retry; a batch commits only the thaws that worked."""
        a, _ = self.app(gb=12, rel=APP + "app-gnome-a-1.scope")
        b, _ = self.app(gb=5, leader=400, rel=APP + "app-gnome-b-2.scope")
        self.box.set_mem(avail=1 * GB, swap_free_pct=50.0)
        d = self.daemon(cgroup=FakeCgroup(fail_thaw={a}))
        d.tick(now=1000.0)
        self.assertEqual(set(d.stages.frozen), {a, b})
        reply = d.handle({"req": "resume", "unit": a})
        self.assertFalse(reply["ok"])
        self.assertIn("thaw failed", reply["error"])
        self.assertIn(a, d.stages.frozen)
        self.assertFalse(d.stages.dirty)
        self.assertEqual(self.server.kinds().count("thawed"), 0)
        self.assertTrue(any(line.startswith("thaw " + a) and "failed" in line for line in self.log))
        reply = d.handle({"req": "resume-all"})
        self.assertEqual(reply, {"ok": False, "units": [b], "failed": [a], "error": f"thaw failed: {a}"})
        self.assertEqual(set(d.stages.frozen), {a})
        self.assertFalse(d.stages.dirty)
        self.assertEqual(self.server.kinds().count("thawed"), 1)
        # the file agrees: a frozen, nothing pending
        with open(os.path.join(self.state_dir, "frozen.json")) as f:
            saved = json.load(f)
        self.assertEqual(([e["key"] for e in saved["frozen"]], saved["pending"]), ([a], []))
        self.cgroup.fail_thaw.clear()
        self.assertEqual(d.handle({"req": "resume", "unit": a}), {"ok": True, "unit": a})
        self.assertEqual(d.stages.frozen, {})

    def test_reload_bad_policy_keeps_old(self):
        d = self.daemon()
        old = d.policy
        with open(os.path.join(self.pol_dir, "90-bad.toml"), "w") as f:
            f.write('[[class]]\nname = "x"\nmatch = { comm = "(" }\n')
        d.reload()
        self.assertIs(d.policy, old)
        self.assertIs(d.sampler.policy, old)
        self.assertTrue(any("90-bad.toml" in line and "policy" in line for line in self.log))
        with open(os.path.join(self.pol_dir, "90-bad.toml"), "w") as f:
            f.write('[[class]]\nname = "x"\nmatch = { comm = "^x$" }\n')
        d.reload()
        self.assertIsNot(d.policy, old)
        self.assertIn("x", [c.name for c in d.policy.classes])
        self.assertIs(d.sampler.policy, d.policy)

    def test_policy_dir_change_is_noticed_on_the_next_tick(self):
        d = self.daemon()
        d.watch_policy()
        with open(os.path.join(self.pol_dir, "60-new.toml"), "w") as f:
            f.write('[[class]]\nname = "newcomer"\nmatch = { comm = "^y$" }\n')
        d.tick(now=1000.0)
        self.assertIn("newcomer", [c.name for c in d.policy.classes])

    def test_sighup_sets_the_reload_flag(self):
        d = self.daemon()
        d.start()
        os.kill(os.getpid(), signal.SIGHUP)
        time.sleep(0.05)
        self.assertTrue(d.reload_wanted)

    def test_second_daemon_is_refused_by_the_lock(self):
        # P2-4: one daemon per state dir — a second `start` finds daemon.lock held and
        # raises; main() turns that into exit 1 with the lock path named
        d = self.daemon()
        d.start()
        lock = os.path.join(self.state_dir, "daemon.lock")
        self.assertTrue(os.path.exists(lock))
        second = self.daemon()
        with self.assertRaises(memguard.DaemonLockHeld) as cm:
            second.start()
        self.assertEqual(str(cm.exception), f"another daemon holds {lock}")
        d.close()  # the lock is released with the daemon
        third = self.daemon()
        third.start()
        third.close()
        # main(): the second daemon exits 1 with the message, never runs
        argv = [
            "--config", os.path.join(self.tmp.name, "none.toml"), "--policy-dir", self.pol_dir,
            "--cg-root", self.box.cg, "--proc-root", self.box.proc, "--state-dir", self.state_dir,
            "--log", os.path.join(self.tmp.name, "m.log"), "--sock", os.path.join(self.tmp.name, "s"),
        ]  # fmt: skip
        holder = self.daemon()
        holder.start()
        self.addCleanup(holder.close)
        import io

        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err), mock.patch.object(memguard.syslog, "syslog"):
            self.assertEqual(memguard.main(argv), 1)
        self.assertEqual(err.getvalue().strip(), f"memguard: another daemon holds {lock}")

    def test_no_verb_as_a_user_prints_usage(self):
        # P2-4: `memguard` alone from a user shell is a CLI mistake, not a daemon start
        import io

        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err), mock.patch.object(memguard.os, "geteuid", return_value=1000):
            self.assertEqual(memguard.main([]), 2)
        self.assertIn("usage:", err.getvalue())
        self.assertIn("memguard status", err.getvalue())

    def test_lock_refusal_leaves_the_live_daemons_socket_alone(self):
        # residual: main()'s finally ran Daemon.close() -> Server.close() on the refused
        # daemon, unlinking the socket the live one serves on
        sock = os.path.join(self.tmp.name, "live.sock")
        with open(sock, "w"):
            pass
        memguard.Server(sock, group="memguard", handler=lambda req, alive: {"ok": True}).close()
        self.assertTrue(os.path.exists(sock), "a never-started server unlinked a socket it did not bind")
        first = self.daemon(server=memguard.Server(sock, group="memguard", handler=lambda req, alive: {"ok": True}))
        first.start()
        self.addCleanup(first.close)
        self.assertTrue(os.path.exists(sock))
        second = self.daemon(server=memguard.Server(sock, group="memguard", handler=lambda req, alive: {"ok": True}))
        with self.assertRaises(memguard.DaemonLockHeld):
            second.start()
        second.close()
        self.assertTrue(os.path.exists(sock), "the refused daemon removed the live daemon's socket")

    def test_kill_of_an_unfrozen_tree_uses_start_times_read_now(self):
        # no Frozen record: the start times come from /proc at the moment of the stop, as freezing a tree does
        self.box.add_proc(100, 1, "omp", anon=1 * GB, uid=UID)
        self.box.add_proc(201, 100, "bun", anon=1 * GB, uid=UID)
        real = act.Cgroup(self.box.cg, kill_min_gb=0.5, proc_root=self.box.proc, pid_start=lambda pid: 5000 + pid)
        d = self.daemon(FailureOrderTest.OMP, shipped=False, cgroup=real)
        d.stages.pid_start = lambda pid: 5000 + pid
        d.tick(now=1000.0)
        self.assertIn("pid-100", d.last.units)
        with mock.patch.object(act.os, "kill") as sig:
            reply = d.handle({"req": "kill", "unit": "pid-100"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(sorted(c.args[0] for c in sig.call_args_list), [100, 201])

    def test_frozen_tree_is_killed_from_its_record_not_the_sample(self):
        # residual: the sampled unit lists the same members in another order (the sampler's
        # /proc order is not the record's); zipping sample pids with record starts would
        # check 100 against 201's start time and vice versa — under-kill. The record carries
        # pids and starts aligned (a changed membership is thawed by the tick's prune anyway)
        self.box.add_proc(100, 1, "omp", anon=12 * GB, uid=UID)
        self.box.add_proc(201, 100, "bun", anon=1 * GB, uid=UID)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon(FailureOrderTest.OMP, shipped=False)
        d.stages.pid_start = lambda pid: 5000 + pid
        d.tick(now=1000.0)
        record = d.stages.frozen["pid-100"]
        self.assertEqual((record.pids, record.starts), ([100, 201], [5100, 5201]))
        unit = d.last.units["pid-100"]
        unit.pids.reverse()
        self.assertEqual(unit.pids, [201, 100])
        reply = d.handle({"req": "kill", "unit": "pid-100"})
        self.assertEqual(reply, {"ok": True, "unit": "pid-100", "pids": [100, 201]})
        self.assertEqual(self.cgroup.calls[-1], ("kill_unit", "pid-100", [5100, 5201]))
        self.assertEqual(self.cgroup.killed[-1], [100, 201])  # the record's list, aligned with its starts

    def test_swap_drain_trigger_starts_unit_when_conditions_hold(self):
        """R2: the seam calls DrainTrigger.update with the tick's readings and starts the gated
        unit through the runner; without a trigger it does nothing."""
        self.app()
        d = self.daemon()
        sample = d.sampler.sample(1000.0)
        d.drain_trigger = None
        self.assertFalse(d.swap_drain_trigger(sample))
        self.assertEqual(self.runner.calls, [])
        with open(os.path.join(self.box.proc, "swaps"), "w") as f:
            f.write("Filename\tType\tSize\tUsed\tPriority\n/swap.img file 16777212 8000000 -1\n")
        with open(os.path.join(self.box.proc, "pressure", "memory"), "w") as f:
            f.write("some avg10=0.00 avg60=25.00 avg300=0.00 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=1\n")
        d.drain_trigger = FakeTrigger("swap 60 % used, headroom ok")
        self.assertTrue(d.swap_drain_trigger(sample, now=1000.0, wall=5000.0))
        self.assertEqual(self.runner.argvs(), [["systemctl", "start", "--no-block", "swap-drain.service"]])
        (now, wall, snap, fall, state, draining) = d.drain_trigger.updates[0]
        self.assertEqual((now, wall, draining, fall), (1000.0, 5000.0, False, 0.0))
        self.assertIsInstance(snap, memguard_swap.Snapshot)
        self.assertEqual((snap.mem_total_kb, snap.avail_kb), (TOTAL // 1024, int(21.6 * GB) // 1024))
        # the whole PSI file, not the sampler's full avg10 alone: the drain's psi gate reads some avg60
        self.assertEqual((snap.psi_val("full", "avg10"), snap.psi_val("some", "avg60")), (0.0, 25.0))
        # the devices of /proc/swaps: without them the trigger's headroom check has nothing to drain
        self.assertEqual([(dev.name, dev.used_kb) for dev in snap.devices], [("/swap.img", 8000000)])
        self.assertEqual(state, {})
        self.assertTrue(any("swap-drain trigger: swap 60 % used" in line for line in self.log))
        d.drain_trigger = FakeTrigger(None)
        self.assertFalse(d.swap_drain_trigger(sample))
        self.assertEqual(len(self.runner.calls), 1)

    def test_tick_while_draining_sends_no_growth_warn(self):
        """R1: a unit growing 2 GB in 30 s at avail 20 % is a (b) warn — unless a swap drain
        is running, when the growth is the swap-in and nothing is said."""
        for drain in (True, False):
            with self.subTest(drain=drain):
                self.setUp()
                key, scope = self.app(gb=1, rel="apps/one.scope")
                self.box.set_mem(avail=0.20 * TOTAL, swap_free_pct=50.0)
                if drain:
                    os.makedirs(self.state_dir, exist_ok=True)
                    memguard_swap.write_state(
                        {"state": "draining", "pid": os.getpid(), "updated": 5000.0, "left_kb": 1024},
                        self.state_dir,
                    )
                d = self.daemon(HOOKED, shipped=False, config=cfg(warn__growth_gb=2))
                d.tick(now=1000.0, wall=5000.0)
                self.box.set_anon(scope, 3 * GB)
                d.tick(now=1030.0, wall=5001.0)
                if drain:
                    self.assertEqual(self.runner.calls, [])
                    self.assertTrue(d.state()["machine"]["draining"])
                else:
                    self.assertEqual(len(self.runner.calls), 1)
                    reasons = json.loads(self.runner.calls[0][1])["reasons"]
                    self.assertTrue(reasons[0].startswith("(b) grew 2.0 GB in 30 s"), reasons)

    def test_critical_kill_action_hits_culprit_child_only(self):
        """R4: with `critical -> kill`, the unit whose reason fired loses its heaviest child;
        the larger unit without a reason is never signalled."""
        a, _ = self.app(gb=7, leader=400, child=401, child_gb=6, rel="apps/a.scope")
        c, c_scope = self.app(gb=1, leader=300, child=301, child_gb=5, rel="apps/c.scope")
        real = act.Cgroup(self.box.cg, kill_min_gb=0.5, proc_root=self.box.proc)
        d = self.daemon(KILLER, shipped=False, cgroup=real)
        d.tick(now=1000.0)
        self.box.set_anon(c_scope, 6 * GB)  # c grew 5 GB in 30 s
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        with mock.patch.object(act.os, "kill") as kill:
            d.tick(now=1030.0)
        kill.assert_called_once_with(301, signal.SIGKILL)
        self.assertTrue(any(line.startswith("kill ") and c in line and "301" in line for line in self.log))
        self.assertTrue(next(u for u in d.state()["units"] if u["key"] == c)["reasons"][0].startswith("(b)"))

    def test_heartbeat_status_line(self):
        self.app()
        d = self.daemon(config=cfg(daemon__heartbeat_s=10))
        self.ticks(d, 7)
        status = [line for line in self.log if line.startswith("status ")]
        self.assertEqual(len(status), 2)  # t=1000 and t=1010
        self.assertIn("draining=no", status[0])
        self.assertIn("units=1", status[0])

    def test_test_request_creates_freezes_and_lists_a_synthetic_scope(self):
        """`test`: a 64 MB scope under memguard-test.slice started through the runner, then
        sampled as class `test`, frozen and broadcast — no memory pressure needed."""
        self.app()
        d = self.daemon()

        def on_run(argv):
            if argv[0] != "systemd-run":
                return
            name = argv[argv.index("--unit") + 1]
            scope = self.box.scope(f"memguard.slice/memguard-test.slice/{name}.scope")
            self.box.add_proc(900, 1, "python3", anon=64 * MB, uid=0)
            self.box.write_procs(scope, [900])
            self.box.set_anon(scope, 64 * MB)

        self.runner.on_run = on_run
        d.tick(now=1000.0)
        reply = d.handle({"req": "test"})
        self.assertTrue(reply["ok"], reply)
        key = reply["unit"]
        self.assertTrue(
            key.startswith("memguard.slice/memguard-test.slice/memguard-test-") and key.endswith(".scope"), key
        )
        argv = self.runner.argvs()[0]
        self.assertEqual(argv[:3], ["systemd-run", "--scope", "--unit"])
        self.assertIn("--slice", argv)
        self.assertEqual(argv[argv.index("--slice") + 1], "memguard-test.slice")
        self.assertEqual(argv[argv.index("--slice") + 2 :][:2], ["python3", "-c"])
        self.assertEqual(self.cgroup.calls, [("freeze", key)])
        self.assertEqual(self.server.kinds()[-2:], ["frozen", "state"])
        unit = next(u for u in d.state()["units"] if u["key"] == key)
        self.assertEqual((unit["class"], unit["frozen"], unit["bytes"]), ("test", True, 64 * MB + SHMEM))
        self.assertEqual(d.stages.frozen[key].reason, "memguard test")
        # a reload keeps the synthetic class
        d.reload()
        self.assertIn("test", [c.name for c in d.policy.classes])

    def test_test_request_record_is_fresh(self):
        """`test` is served between ticks: its record's age is 0 at the reply, not the age of
        the last tick."""
        self.app()
        d = self.daemon()

        def on_run(argv):
            if argv[0] == "systemd-run":
                scope = self.box.scope(f"memguard.slice/memguard-test.slice/{argv[argv.index('--unit') + 1]}.scope")
                self.box.add_proc(900, 1, "python3", anon=64 * MB, uid=0)
                self.box.write_procs(scope, [900])

        self.runner.on_run = on_run
        d.tick(now=time.monotonic() - 500.0)
        reply = d.handle({"req": "test"})
        unit = next(u for u in d.state()["units"] if u["key"] == reply["unit"])
        self.assertLess(unit["frozen_age"], 1.0)

    def test_two_notify_actions_both_run(self):
        """One cooldown decision per unit and round: a class with two notify hooks runs both."""
        two = """
[[class]]
name = "two"
match = { cgroup = "apps/*.scope" }
actions = [
  { stage = "warn", do = "notify", exec = "hook-a" },
  { stage = "warn", do = "notify", exec = "hook-b" },
]
"""
        self.app(gb=9, rel="apps/one.scope")
        self.box.set_mem(avail=0.15 * TOTAL, swap_free_pct=50.0)
        d = self.daemon(two, shipped=False)
        with mock.patch.object(d.cooldown, "nth", wraps=d.cooldown.nth) as nth:
            d.tick(now=1000.0)
        self.assertEqual(nth.call_count, 1)
        self.assertEqual([a[-1] for a in self.runner.argvs()], ["hook-a", "hook-b"])
        d.tick(now=1002.0)  # held by the cooldown: neither runs again
        self.assertEqual(len(self.runner.calls), 2)

    def test_replacement_scope_inherits_no_channel_result_or_cooldown(self):
        """A scope recreated at the same path is a new unit: the old one's failed hook (no
        channel) must not freeze it, and its cooldown starts at #1."""
        key, scope = self.app(gb=17, rel="apps/one.scope")
        self.box.set_mem(avail=0.20 * TOTAL, swap_free_pct=50.0)
        d = self.daemon(HOOKED, shipped=False, rc=1)
        d.tick(now=1000.0)
        self.assertEqual(self.cgroup.calls, [("freeze", key)])
        shutil.rmtree(scope)
        self.app(gb=17, leader=310, rel="apps/one.scope")  # same path, new inode, new leader
        self.runner.rc = 0
        d.tick(now=1002.0)  # prune: exited -> thaw; forget; the newcomer is notified afresh (#1)
        self.assertEqual(self.cgroup.calls[1], ("thaw", key))
        self.assertEqual(json.loads(self.runner.calls[-1][1])["nth"], 1)
        self.assertEqual([c for c in self.cgroup.calls if c[0] == "freeze"], [("freeze", key)])

    def test_test_request_before_the_first_tick(self):
        d = self.daemon()

        def on_run(argv):
            if argv[0] == "systemd-run":
                scope = self.box.scope(f"memguard.slice/memguard-test.slice/{argv[argv.index('--unit') + 1]}.scope")
                self.box.add_proc(900, 1, "python3", anon=64 * MB, uid=0)
                self.box.write_procs(scope, [900])

        self.runner.on_run = on_run
        reply = d.handle({"req": "test"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(self.server.events[-1]["stage"], "frozen")
        self.assertEqual(self.server.events[-1]["units"][0]["frozen_age"], 0.0)

    def test_test_request_without_a_scope_is_an_error(self):
        d = self.daemon()
        d.tick(now=1000.0)
        d.wait_s = 0.05
        reply = d.handle({"req": "test"})
        self.assertFalse(reply["ok"])
        self.assertIn("scope", reply["error"])


class FailureOrderTest(DaemonBase):
    OMP = """
[[class]]
name = "omp"
match = { comm = "^omp$" }
actions = [{ stage = "critical", do = "freeze" }]
"""

    def test_partial_tree_freeze_is_rolled_back(self):
        """Astra P1: a tree freeze that fails after some members were already stopped must
        SIGCONT those members and drop the record — nothing stays stopped without a record."""
        self.box.add_proc(100, 1, "omp", anon=12 * GB, uid=UID)
        self.box.add_proc(201, 100, "bun", anon=1 * GB, uid=UID)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        starts = lambda pid: 5000 + pid  # noqa: E731  the fake box's stat has no field 22
        real = act.Cgroup(self.box.cg, kill_min_gb=0.5, proc_root=self.box.proc, pid_start=starts)
        d = self.daemon(self.OMP, shipped=False, cgroup=real)
        d.stages.pid_start = starts
        sent = []

        def kill(pid, sig):
            sent.append((pid, sig))
            if pid == 201 and sig == signal.SIGSTOP:
                raise PermissionError(1, "Operation not permitted")

        with mock.patch.object(act.os, "kill", side_effect=kill):
            d.tick(now=1000.0)
        self.assertEqual(sent[:2], [(100, signal.SIGSTOP), (201, signal.SIGSTOP)])
        self.assertIn((100, signal.SIGCONT), sent[2:])
        self.assertEqual(d.stages.frozen, {})
        self.assertEqual(self.server.kinds(), ["state"])  # no `frozen` event for a unit that runs
        self.assertTrue(any(line.startswith("freeze pid-100 failed") for line in self.log))

    def test_partial_tree_freeze_whose_rollback_fails_keeps_the_record(self):
        """Astra P1 (round 4): when the SIGCONT rollback fails too, a member is still stopped —
        the record must stay so a resume / the countdown / a restart can thaw it."""
        self.box.add_proc(100, 1, "omp", anon=12 * GB, uid=UID)
        self.box.add_proc(201, 100, "bun", anon=1 * GB, uid=UID)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        starts = lambda pid: 5000 + pid  # noqa: E731
        real = act.Cgroup(self.box.cg, kill_min_gb=0.5, proc_root=self.box.proc, pid_start=starts)
        d = self.daemon(self.OMP, shipped=False, cgroup=real)
        d.stages.pid_start = starts

        def kill(pid, sig):
            if pid == 201 or sig == signal.SIGCONT:
                raise PermissionError(1, "Operation not permitted")

        with mock.patch.object(act.os, "kill", side_effect=kill):
            d.tick(now=1000.0)
        self.assertIn("pid-100", d.stages.frozen)
        self.assertEqual(self.server.kinds(), ["frozen", "state"])
        self.assertTrue(any("kept" in line and "pid-100" in line for line in self.log))
        with open(os.path.join(self.state_dir, "frozen.json")) as f:
            self.assertEqual([e["key"] for e in json.load(f)["frozen"]], ["pid-100"])
        with mock.patch.object(act.os, "kill") as k:
            self.assertEqual(d.handle({"req": "resume", "unit": "pid-100"}), {"ok": True, "unit": "pid-100"})
        self.assertIn(mock.call(100, signal.SIGCONT), k.call_args_list)

    def test_critical_freezes_only_classes_with_a_critical_freeze_action(self):
        """Astra P1 (round 4): a class that says `critical -> kill` (or only notifies) is never
        frozen by the critical selection; the shipped classes, which declare the freeze, are."""
        killed, _ = self.app(gb=12, leader=300, child=301, child_gb=6, rel="apps/killed.scope")
        quiet, _ = self.app(gb=11, leader=400, rel="quiet/one.scope")
        desk, _ = self.app(gb=10, leader=500)
        self.box.set_mem(avail=1 * GB, swap_free_pct=50.0)
        notify_only = """
[[class]]
name = "quiet"
match = { cgroup = "quiet/*.scope" }
actions = [{ stage = "warn", do = "notify", exec = "my-hook" }]
"""
        d = self.daemon(KILLER, notify_only)
        d.tick(now=1000.0)
        self.assertEqual([c for c in self.cgroup.calls if c[0] == "freeze"], [("freeze", desk)])
        self.assertEqual([c for c in self.cgroup.calls if c[0] == "kill"], [("kill", killed)])
        self.assertEqual(set(d.stages.frozen), {desk})
        self.ticks(d, 3, start=1002.0)
        self.assertEqual(set(d.stages.frozen), {desk})
        self.assertTrue(any("cannot reach" in line for line in self.log))  # said once, honestly

    def test_failed_thaw_of_a_replaced_scope_does_not_resurrect_the_old_record(self):
        """Astra P1: a scope recreated at the same path is thawed as `exited` and the newcomer
        may be frozen in the same tick. The thaw is acted on (and, failing, restored) before
        any replacement record exists, so a restore can never overwrite the new one."""
        key, scope = self.app(gb=12)
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon(cgroup=FakeCgroup(fail_thaw={key}))
        d.tick(now=1000.0)
        old_id = d.stages.frozen[key].cgroup_id
        shutil.rmtree(scope)
        self.app(gb=12)  # same path, new inode
        d.tick(now=1002.0)
        self.assertEqual(self.cgroup.calls, [("freeze", key), ("thaw", key)])
        self.assertEqual(d.stages.frozen[key].cgroup_id, old_id)  # the old record, restored
        self.assertFalse(d.stages.dirty)
        self.cgroup.fail_thaw.clear()
        d.tick(now=1004.0)
        self.assertEqual(self.cgroup.calls[2:], [("thaw", key), ("freeze", key)])
        self.assertNotEqual(d.stages.frozen[key].cgroup_id, old_id)  # the newcomer, frozen after the thaw
        self.assertEqual(self.server.kinds().count("thawed"), 1)

    def test_high_no_channel_and_critical_same_tick_freezes_once(self):
        """Opus: a unit frozen by the no-channel rule is not frozen again by the critical
        selection of the same tick."""
        key, _ = self.app(gb=17, rel="apps/one.scope")
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon(HOOKED, shipped=False, rc=1)
        d.tick(now=1000.0)
        self.assertEqual(self.cgroup.calls, [("freeze", key)])
        self.assertEqual(self.server.kinds().count("frozen"), 1)
        self.assertEqual(d.stages.frozen[key].reason[:11], "no channel:")


class FindingLifecycleTest(DaemonBase):
    """Ticket #143: only the offending unit is told, once per finding; a finding nobody reacts to
    ends in the stop of the whole unit, reported to the class's hook; a resolved one is cleared."""

    def hog(self, gb=9, name="hog"):
        return self.app(gb=gb, leader=400, child=401, child_gb=6.0, rel=f"apps/{name}.scope")

    def low_memory(self):
        self.box.set_mem(avail=0.15 * TOTAL, swap_free_pct=50.0)

    def calls_of(self, hook):
        return [json.loads(stdin) for argv, stdin in self.runner.calls if argv[-1] == hook]

    def test_only_the_offending_unit_is_warned(self):
        self.app(gb=0.3, leader=300, rel="apps/idle-a.scope")
        self.app(gb=0.5, leader=310, rel="apps/idle-b.scope")
        key, _ = self.hog()
        self.low_memory()
        d = self.daemon(AGENTS, shipped=False)
        self.ticks(d, 25, step=10.0)  # inside the grace period of AGENTS
        warned = [p["unit"] for p in self.calls_of("warn-hook")]
        self.assertEqual(warned, [key])
        self.assertEqual(len(self.runner.calls), 1, self.runner.argvs())

    def test_a_finding_that_lasts_an_hour_is_told_once(self):
        key, scope = self.hog()
        self.low_memory()
        d = self.daemon(HOOKED, shipped=False)
        self.ticks(d, 360, step=10.0)  # an hour
        self.assertEqual([p["nth"] for p in self.calls_of("--memguard")], [1])
        self.box.set_anon(scope, 12 * GB)  # it only grows: still the same finding
        self.ticks(d, 360, start=4600.0, step=10.0)
        self.assertEqual(len(self.calls_of("--memguard")), 1)

    def test_a_finding_nobody_reacts_to_ends_in_the_stop_of_the_whole_unit_and_a_report(self):
        key, _ = self.hog()
        self.low_memory()
        d = self.daemon(AGENTS, shipped=False)
        d.tick(now=1000.0)
        self.assertEqual(len(self.calls_of("warn-hook")), 1)
        for t in range(1010, 1300, 10):  # inside the grace period of 300 s
            d.tick(now=float(t))
        self.assertEqual(self.cgroup.calls, [])
        d.tick(now=1301.0)
        self.assertEqual(self.cgroup.calls, [("kill_unit", key, [])])
        self.assertEqual(self.cgroup.killed, [[400, 401]])
        reports = self.calls_of("killed-hook")
        self.assertEqual(len(reports), 1)
        report = reports[0]
        self.assertEqual((report["schema"], report["stage"], report["unit"]), (1, "killed", key))
        self.assertEqual((report["killed_pids"], report["grace_s"]), ([400, 401], 300))
        self.assertTrue(report["reasons"][0].startswith("(a)"))
        stopped = [line for line in self.log if line.startswith(f"unheeded {key} ")]
        self.assertEqual(len(stopped), 1, self.log)
        self.assertIn("grace=300", stopped[0])
        for t in range(1310, 1500, 10):  # the unit is dead for good: nothing is stopped or told twice
            d.tick(now=float(t))
        self.assertEqual(len(self.cgroup.calls), 1)
        self.assertEqual(len(self.calls_of("killed-hook")), 1)

    def test_a_unit_that_resolves_inside_the_grace_period_is_cleared_and_left_alone(self):
        key, scope = self.hog()
        self.low_memory()
        d = self.daemon(AGENTS, shipped=False)
        d.tick(now=1000.0)
        self.box.set_anon(scope, 1 * GB)  # it reacted
        self.box.set_mem(avail=0.60 * TOTAL, swap_free_pct=90.0)
        for t in range(1010, 1500, 10):
            d.tick(now=float(t))
        self.assertEqual(self.cgroup.calls, [])
        resolved = self.calls_of("resolved-hook")
        self.assertEqual([(p["stage"], p["unit"]) for p in resolved], [("resolved", key)])
        self.assertEqual(self.calls_of("killed-hook"), [])
        # a later finding is a new one: told again, from #1
        self.box.set_anon(scope, 9 * GB)
        self.low_memory()
        d.tick(now=1600.0)
        self.assertEqual([p["nth"] for p in self.calls_of("warn-hook")], [1, 1])

    def test_the_default_desktop_notice_is_closed_when_the_finding_resolves(self):
        key, scope = self.hog()
        self.low_memory()
        d = self.daemon(DESKTOP_ONLY, shipped=False)
        self.runner.notice_id = 77
        d.tick(now=1000.0)
        self.assertIn("notify-send", self.runner.argvs()[0])
        self.box.set_anon(scope, 1 * GB)
        self.box.set_mem(avail=0.60 * TOTAL, swap_free_pct=90.0)
        for t in range(1010, 1400, 10):
            d.tick(now=float(t))
        closes = [a for a in self.runner.argvs() if "gdbus" in a]
        self.assertEqual(len(closes), 1, self.runner.argvs())
        self.assertEqual(closes[0][-1], "77")

    def test_a_unit_that_left_has_its_notice_closed_and_no_resolved_report_after_the_stop(self):
        key, scope = self.hog()
        self.low_memory()
        d = self.daemon(DESKTOP_ONLY, shipped=False)
        self.runner.notice_id = 5
        d.tick(now=1000.0)
        d.tick(now=1301.0)  # no reaction: stopped, the default report is a critical desktop notice
        self.assertEqual(self.cgroup.calls, [("kill_unit", key, [])])
        critical = [a for a in self.runner.argvs() if "notify-send" in a and "critical" in a]
        self.assertEqual(len(critical), 1, self.runner.argvs())
        shutil.rmtree(scope)  # the kernel removed the scope
        d.tick(now=1310.0)
        # the report replaced the warning under its id, then let go of it: nothing closes the report
        self.assertEqual([a for a in self.runner.argvs() if "gdbus" in a], [])
        self.assertEqual(len([a for a in critical if "-r" in a and a[a.index("-r") + 1] == "5"]), 1, critical)

    def test_a_frozen_unit_that_exits_has_its_notice_closed(self):
        key, scope = self.hog()
        self.box.set_mem(avail=3 * GB, swap_free_pct=50.0)  # critical: warned and frozen on one tick
        d = self.daemon(DESKTOP_FREEZE, shipped=False)
        self.runner.notice_id = 41
        d.tick(now=1000.0)
        self.assertIn(key, d.stages.frozen)
        self.assertEqual(len([a for a in self.runner.argvs() if "notify-send" in a]), 1)
        self.assertEqual([a for a in self.runner.argvs() if "gdbus" in a], [])
        shutil.rmtree(scope)  # the frozen scope's last process was killed by hand
        d.tick(now=1010.0)
        self.assertNotIn(key, d.stages.frozen)
        closes = [a for a in self.runner.argvs() if "gdbus" in a]
        self.assertEqual([c[-1] for c in closes], ["41"], self.runner.argvs())

    def test_a_frozen_scope_recreated_at_its_path_has_the_old_notice_closed(self):
        """The key never leaves the sample, so only the frozen record's `exited` thaw notices it."""
        key, scope = self.hog()
        self.box.set_mem(avail=3 * GB, swap_free_pct=50.0)
        d = self.daemon(DESKTOP_FREEZE, shipped=False)
        self.runner.notice_id = 41
        d.tick(now=1000.0)
        self.assertIn(key, d.stages.frozen)
        shutil.rmtree(scope)
        self.hog()  # a new scope, new cgroup id, same path
        self.box.set_mem(avail=0.6 * TOTAL, swap_free_pct=90.0)
        d.tick(now=1010.0)
        self.assertNotIn(key, d.stages.frozen)
        closes = [a for a in self.runner.argvs() if "gdbus" in a]
        self.assertEqual([c[-1] for c in closes], ["41"], self.runner.argvs())

    def test_a_protected_unit_is_never_stopped_and_the_refusal_is_logged_once(self):
        class Refusing(FakeCgroup):
            def kill_unit(self, unit, procs, protected_pids=frozenset(), starts=None):
                self.calls.append(("kill_unit", unit.key, []))
                raise act.ProtectedUnit(unit.key)

        key, _ = self.hog()
        self.low_memory()
        d = self.daemon(AGENTS, shipped=False, cgroup=Refusing())
        d.tick(now=1000.0)
        for t in range(1301, 1700, 10):
            d.tick(now=float(t))
        self.assertEqual(self.cgroup.calls, [("kill_unit", key, [])])
        self.assertEqual(self.calls_of("killed-hook"), [])
        self.assertEqual(len([line for line in self.log if "protected, refused" in line]), 1)

    def test_a_stop_that_found_a_process_gone_is_tried_again_next_tick(self):
        class Racy(FakeCgroup):
            def kill_unit(self, unit, procs, protected_pids=frozenset(), starts=None):
                self.calls.append(("kill_unit", unit.key, []))
                return [] if len(self.calls) == 1 else list(unit.pids)

        key, _ = self.hog()
        self.low_memory()
        d = self.daemon(AGENTS, shipped=False, cgroup=Racy())
        d.tick(now=1000.0)
        d.tick(now=1301.0)  # a sampled child exited first: nothing stopped, nothing reported
        self.assertEqual(self.calls_of("killed-hook"), [])
        d.tick(now=1303.0)
        self.assertEqual(len(self.cgroup.calls), 2)
        self.assertEqual(len(self.calls_of("killed-hook")), 1)

    def test_the_grace_period_does_not_run_while_the_unit_is_frozen(self):
        key, _ = self.hog()
        self.low_memory()
        d = self.daemon(AGENTS, shipped=False)
        d.tick(now=1000.0)
        ev = d.stages.freeze_unit(1010.0, d.last.units[key], "test")
        self.assertIsNotNone(ev)
        for t in range(1020, 1900, 20):
            d.tick(now=float(t))
        d.stages.discard(key)  # the user resumed it at t=1900
        d.tick(now=1902.0)
        self.assertEqual(self.cgroup.calls, [])
        d.tick(now=2250.0)  # grace_s (300) after the thaw
        self.assertEqual(len(self.cgroup.calls), 1)

    def test_a_finding_that_stopped_for_a_while_starts_its_grace_period_over(self):
        key, scope = self.hog()
        self.low_memory()
        d = self.daemon(AGENTS, shipped=False)
        d.tick(now=1000.0)
        self.box.set_anon(scope, 1 * GB)  # it reacted: no reason, yet not long enough to count as resolved
        self.box.set_mem(avail=0.60 * TOTAL, swap_free_pct=90.0)
        for t in range(1010, 1200, 10):
            d.tick(now=float(t))
        self.box.set_anon(scope, 9 * GB)
        self.low_memory()
        d.tick(now=1200.0)
        d.tick(now=1305.0)  # more than grace_s after the first warning, but only 105 s into this run
        self.assertEqual(self.cgroup.calls, [])
        self.assertEqual(self.calls_of("resolved-hook"), [])
        d.tick(now=1501.0)
        self.assertEqual(len(self.cgroup.calls), 1)

    def test_the_grace_period_after_a_thaw_counts_from_the_thaw_though_the_reasons_stopped_while_frozen(self):
        key, scope = self.hog()
        self.low_memory()
        d = self.daemon(AGENTS, shipped=False)
        d.tick(now=1000.0)
        self.assertIsNotNone(d.stages.freeze_unit(1010.0, d.last.units[key], "test"))
        self.box.set_anon(scope, 1 * GB)  # its reasons stop while it sits frozen
        self.box.set_mem(avail=0.60 * TOTAL, swap_free_pct=90.0)
        for t in range(1020, 1100, 20):
            d.tick(now=float(t))
        d.stages.discard(key)  # the user resumed it
        self.box.set_anon(scope, 9 * GB)
        self.low_memory()
        d.tick(now=1112.0)
        d.tick(now=1320.0)  # more than grace_s after the first warning, 208 s after the thaw
        self.assertEqual([c for c in self.cgroup.calls if c[0] == "kill_unit"], [])
        d.tick(now=1415.0)
        self.assertEqual(len([c for c in self.cgroup.calls if c[0] == "kill_unit"]), 1)

    def test_a_failed_stop_is_retried_after_a_minute(self):
        class Flaky(FakeCgroup):
            def kill_unit(self, unit, procs, protected_pids=frozenset(), starts=None):
                self.calls.append(("kill_unit", unit.key, []))
                if len(self.calls) == 1:
                    raise OSError(13, "Permission denied")
                return list(unit.pids)

        key, _ = self.hog()
        self.low_memory()
        d = self.daemon(AGENTS, shipped=False, cgroup=Flaky())
        d.tick(now=1000.0)
        d.tick(now=1301.0)
        d.tick(now=1330.0)  # inside the retry pause
        self.assertEqual(len(self.cgroup.calls), 1)
        d.tick(now=1365.0)
        self.assertEqual(len(self.cgroup.calls), 2)
        self.assertEqual(len(self.calls_of("killed-hook")), 1)


class CriticalNotifyTest(DaemonBase):
    CRIT = """
[[class]]
name = "crit"
match = { cgroup = "apps/*.scope" }
actions = [
  { stage = "critical", do = "notify", exec = "critical-hook" },
  { stage = "critical", do = "freeze" },
]
"""

    def test_critical_notify_action_runs_the_hook_with_stage_critical(self):
        """Astra P2: a `critical -> notify` action the policy accepts is dispatched on the
        critical event, with the hook payload at stage `critical`, once per event."""
        key, _ = self.app(gb=12, rel="apps/one.scope")
        self.box.set_mem(avail=4 * GB, swap_free_pct=50.0)
        d = self.daemon(self.CRIT, shipped=False)
        d.tick(now=1000.0)
        hooks = [(a, s) for a, s in self.runner.calls if a[-1] == "critical-hook"]
        self.assertEqual(len(hooks), 1)
        payload = json.loads(hooks[0][1])
        self.assertEqual((payload["stage"], payload["unit"], payload["schema"]), ("critical", key, 1))
        self.assertTrue(any(r.startswith("(a)") for r in payload["reasons"]), payload["reasons"])
        d.tick(now=1002.0)  # the critical event is rate-limited: no second hook
        self.assertEqual(len([a for a, _ in self.runner.calls if a[-1] == "critical-hook"]), 1)

    def test_critical_notify_without_a_reason_names_the_machine_condition(self):
        key, _ = self.app(gb=2, rel="apps/one.scope")
        self.box.set_psi(40.0)
        d = self.daemon(self.CRIT, shipped=False)
        d.tick(now=1000.0)
        hooks = [(a, s) for a, s in self.runner.calls if a[-1] == "critical-hook"]
        self.assertEqual(len(hooks), 1)
        payload = json.loads(hooks[0][1])
        self.assertEqual(payload["stage"], "critical")
        self.assertTrue(payload["reasons"][0].startswith("(f) psi full avg10"), payload["reasons"])

    def test_request_whose_handler_dies_still_wakes_the_client(self):
        """Opus: the client's wait after `started` is unbounded; `done` must be set whatever
        `handle` raises."""
        self.app()
        d = self.daemon()
        d.tick(now=1000.0)
        with mock.patch.object(d, "handle", side_effect=KeyboardInterrupt):
            out = []
            t = threading.Thread(target=lambda: out.append(d.request({"req": "status"})))
            t.start()
            with self.assertRaises(KeyboardInterrupt):
                d.serve_requests(timeout=1.0)
            t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual(out, [{"ok": False, "error": "internal error"}])


class RunTest(DaemonBase):
    def test_frozen_set_reapplied_on_start(self):
        """frozen.json from a previous run: the cgroups are frozen again before the first
        tick; an uncommitted thaw is finished."""
        a, a_scope = self.app(gb=9, rel=APP + "app-gnome-a-1.scope")
        b, b_scope = self.app(gb=2, leader=400, rel=APP + "app-gnome-b-2.scope")
        os.makedirs(self.state_dir)

        def record(key, scope):
            return {
                "key": key, "cgroup": key, "cgroup_id": os.stat(scope).st_ino, "pids": [], "starts": [],
                "cls": "desktop-app", "bytes": 1 * GB, "since": 1.0, "reason": "largest",
            }  # fmt: skip

        with open(os.path.join(self.state_dir, "frozen.json"), "w") as f:
            json.dump({"schema": 1, "held": False, "frozen": [record(a, a_scope)], "pending": [record(b, b_scope)]}, f)
        d = self.daemon()
        d.run(ticks=1)
        self.assertEqual(self.cgroup.calls, [("freeze", a), ("thaw", b)])
        self.assertIn(a, d.stages.frozen)
        self.assertFalse(d.stages.dirty)
        self.assertTrue(any("re-applied" in line and a in line for line in self.log))

    def test_watchdog_ping_per_tick_and_ready_after_first(self):
        self.app()
        d = self.daemon()
        d.sd_notify = StubNotify()
        d.run(ticks=2)
        self.assertEqual(d.sd_notify.calls, ["READY=1", "WATCHDOG=1", "WATCHDOG=1"])

    def test_tick_error_never_stops_the_loop(self):
        self.app()
        d = self.daemon()
        d.sd_notify = StubNotify()
        real = d.tick
        calls = []

        def flaky(now=None, wall=None):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")
            return real(now, wall)

        d.tick = flaky
        d.run(ticks=2)
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("tick error RuntimeError: boom" in line for line in self.log))
        self.assertEqual(d.sd_notify.calls, ["WATCHDOG=1", "READY=1", "WATCHDOG=1"])

    def test_once_prints_state_and_exits(self):
        self.app(gb=9)
        argv = [
            "--config", os.path.join(self.tmp.name, "none.toml"), "--policy-dir", os.path.join(MODULE, "policy.d"),
            "--policy-dir", self.pol_dir, "--cg-root", self.box.cg, "--proc-root", self.box.proc,
            "--state-dir", self.state_dir, "--log", os.path.join(self.tmp.name, "m.log"), "--once",
        ]  # fmt: skip
        import io

        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.object(memguard.syslog, "syslog"):
            rc = memguard.main(argv)
        self.assertEqual(rc, 0)
        state = json.loads(out.getvalue())
        self.assertEqual(state["event"], "state")
        self.assertEqual([u["bytes"] for u in state["units"]], [9 * GB + SHMEM])

    def test_once_is_observational(self):
        """Astra P1: `--once` must not act — no freeze on a critical box, no hook, and the
        persisted frozen set is neither re-applied nor overwritten; it is reported as is."""
        a, a_scope = self.app(gb=12, rel=APP + "app-gnome-a-1.scope")
        b, b_scope = self.app(gb=5, leader=400, rel=APP + "app-gnome-b-2.scope")
        self.app(gb=1, leader=500, rel="system.slice/docker-" + "ab" * 32 + ".scope")  # an exec resolver class
        self.box.set_mem(avail=1 * GB, swap_free_pct=50.0)
        os.makedirs(self.state_dir)
        record = {
            "key": b, "cgroup": b, "cgroup_id": os.stat(b_scope).st_ino, "pids": [], "starts": [],
            "cls": "desktop-app", "bytes": 5 * GB, "since": 1.0, "reason": "largest",
        }  # fmt: skip
        frozen_json = os.path.join(self.state_dir, "frozen.json")
        with open(frozen_json, "w") as f:
            json.dump({"schema": 1, "held": False, "frozen": [record], "pending": []}, f)
        before = pathlib.Path(frozen_json).read_text()
        argv = [
            "--config", os.path.join(self.tmp.name, "none.toml"), "--policy-dir", os.path.join(MODULE, "policy.d"),
            "--cg-root", self.box.cg, "--proc-root", self.box.proc, "--state-dir", self.state_dir,
            "--log", os.path.join(self.tmp.name, "m.log"), "--once",
        ]  # fmt: skip
        import io

        out = io.StringIO()
        with (
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(memguard.syslog, "syslog"),
            mock.patch.object(act.Cgroup, "freeze", side_effect=AssertionError("--once must not freeze")),
            mock.patch.object(act.Runner, "run_bg", side_effect=AssertionError("--once must not run hooks")),
            # DisplayCache.refresh is the synchronous entry of every resolver (desktop-app and
            # exec); a resolver on the pool thread would swallow a raising run_logged
            mock.patch.object(act.DisplayCache, "refresh") as refresh,
        ):
            self.assertEqual(memguard.main(argv), 0)
        refresh.assert_not_called()
        state = json.loads(out.getvalue())
        self.assertEqual(state["stage"], "critical")
        self.assertEqual({u["key"]: u["frozen"] for u in state["units"] if u["key"] in (a, b)}, {a: False, b: True})
        self.assertEqual(pathlib.Path(frozen_json).read_text(), before)
        with open(os.path.join(a_scope, "cgroup.freeze")) as f:
            self.assertEqual(f.read().strip(), "0")


class LogTest(unittest.TestCase):
    def test_log_writer_is_off_the_sampling_thread(self):
        """#889: the fdatasync per line runs on the writer thread, never on the tick."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "memguard.log")
            synced, logged = [], []
            with (
                mock.patch.object(
                    memguard.os, "fdatasync", side_effect=lambda fd: synced.append(threading.current_thread())
                ),
                mock.patch.object(memguard.syslog, "syslog", side_effect=lambda prio, msg: logged.append((prio, msg))),
            ):
                log = memguard.Log(path)
                log("hello", memguard.syslog.LOG_WARNING)
                log("world")
                log.close()
            self.assertEqual(len(synced), 2)
            self.assertTrue(all(t is not threading.main_thread() for t in synced))
            self.assertEqual(logged, [(memguard.syslog.LOG_WARNING, "hello"), (memguard.syslog.LOG_INFO, "world")])
            with open(path) as f:
                lines = f.read().splitlines()
            self.assertEqual([line.split(" ", 1)[1] for line in lines], ["hello", "world"])

    def test_log_falls_back_when_the_path_is_unwritable(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp}):
            with mock.patch.object(memguard.syslog, "syslog"):
                log = memguard.Log("/proc/nonexistent/dir/memguard.log")
                log("x")
                log.close()
            self.assertEqual(log.path, os.path.join(tmp, "memguard.log"))
            with open(log.path) as f:
                self.assertIn("x", f.read())

    def test_log_close_does_not_block_on_a_wedged_writer(self):
        """Terra P2: a writer stuck in fdatasync with a full queue must not hang shutdown."""
        release = threading.Event()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(memguard.syslog, "syslog"):
            with mock.patch.object(memguard.os, "fdatasync", side_effect=lambda fd: release.wait()):
                log = memguard.Log(os.path.join(tmp, "m.log"))
                for i in range(memguard.LOG_QUEUE_MAX + 5):
                    log(f"line {i}")
                self.assertGreater(log.dropped, 0)
                t0 = time.monotonic()
                log.close(timeout=0.2)
                self.assertLess(time.monotonic() - t0, 2.0)
            release.set()
            log.thread.join(5)


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "sock")
        self.log = Collect()
        self.seen = []

        def handler(req, alive=lambda: True):
            self.seen.append(req)
            self.alive = alive
            return {"ok": True, "got": req}

        self.server = memguard.Server(self.path, group="memguard", handler=handler, log=self.log)
        self.server.start()
        self.addCleanup(self.server.close)

    def client(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.path)
        s.settimeout(5)
        self.addCleanup(s.close)
        return s, s.makefile("rb")

    def test_garbage_client_does_not_stop_server(self):
        """Review Focus 4: bad JSON gets an error reply and the connection stays; a client that
        drops mid-line takes nothing down."""
        s, f = self.client()
        s.sendall(b"{{{\n")
        self.assertEqual(json.loads(f.readline()), {"ok": False, "error": "bad request"})
        s.sendall(b'"a string"\n')
        self.assertEqual(json.loads(f.readline()), {"ok": False, "error": "bad request"})
        s.sendall(b'{"req":"status"}\n')
        self.assertEqual(json.loads(f.readline()), {"ok": True, "got": {"req": "status"}})
        half, _ = self.client()
        half.sendall(b'{"req":')
        half.close()
        s2, f2 = self.client()
        s2.sendall(b'{"req":"status"}\n')
        self.assertTrue(json.loads(f2.readline())["ok"])
        self.assertEqual(self.seen, [{"req": "status"}, {"req": "status"}])
        self.assertEqual(oct(os.stat(self.path).st_mode & 0o777), oct(0o660))

    def test_subscribe_receives_broadcasts_and_leaves_on_close(self):
        s, f = self.client()
        s.sendall(b'{"req":"subscribe"}\n')
        self.assertEqual(json.loads(f.readline()), {"ok": True})
        for _ in range(100):
            if self.server.subscribers:
                break
            time.sleep(0.01)
        self.assertEqual(len(self.server.subscribers), 1)
        self.server.broadcast({"event": "frozen", "unit": "a"})
        self.assertEqual(json.loads(f.readline()), {"event": "frozen", "unit": "a"})
        s.sendall(b'{"req":"status"}\n')  # a subscriber can still ask
        self.assertTrue(json.loads(f.readline())["ok"])
        s.shutdown(socket.SHUT_RDWR)
        s.close()
        for _ in range(50):
            if not self.server.subscribers:
                break
            time.sleep(0.02)
        self.assertEqual(len(self.server.subscribers), 0)
        self.server.broadcast({"event": "state"})  # nobody left: no error

    def test_slow_subscriber_bounds_the_broadcast(self):
        """GLM: a peer that trickles (or stops) must not hold the tick: one broadcast costs at
        most the send timeout, then the subscriber is dropped."""
        s, f = self.client()
        s.sendall(b'{"req":"subscribe"}\n')
        self.assertEqual(json.loads(f.readline()), {"ok": True})
        big = {"event": "state", "units": [{"key": "k" * 1000, "reasons": ["x" * 1000]} for _ in range(400)]}
        t0 = time.monotonic()
        for _ in range(64):  # nobody reads: the socket buffers fill, then the send must give up
            self.server.broadcast(big)
            if not self.server.subscribers:
                break
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(len(self.server.subscribers), 0)

    def test_handler_sees_whether_the_client_is_still_there(self):
        s, f = self.client()
        s.sendall(b'{"req":"status"}\n')
        self.assertTrue(json.loads(f.readline())["ok"])
        self.assertTrue(self.alive())
        s.shutdown(socket.SHUT_RDWR)
        s.close()
        for _ in range(50):
            if not self.alive():
                break
            time.sleep(0.02)
        self.assertFalse(self.alive())

    def test_handler_exception_is_an_error_reply(self):
        self.server.handler = lambda req, alive: 1 / 0
        s, f = self.client()
        s.sendall(b'{"req":"status"}\n')
        self.assertEqual(json.loads(f.readline()), {"ok": False, "error": "internal error"})
        self.assertTrue(any("ZeroDivisionError" in line for line in self.log))

    def test_oversized_line_is_rejected_before_parsing(self):
        """Terra: a newline-terminated line over MAX_LINE is refused (never handed to the
        handler) and the connection closed."""
        s, f = self.client()
        s.sendall(b'{"req":"' + b"x" * (memguard.MAX_LINE + 10) + b'"}\n')
        self.assertEqual(json.loads(f.readline()), {"ok": False, "error": "bad request"})
        self.assertEqual(f.readline(), b"")  # and the connection is closed
        self.assertEqual(self.seen, [])

    def test_broadcast_time_is_bounded_across_subscribers(self):
        """Terra P1: many non-reading subscribers cost one deadline per broadcast, not one each."""
        clients = []
        for _ in range(8):
            s, f = self.client()
            s.sendall(b'{"req":"subscribe"}\n')
            self.assertEqual(json.loads(f.readline()), {"ok": True})
            clients.append(s)
        for _ in range(100):  # the ack precedes the add by a few µs on the serving thread
            if len(self.server.subscribers) == 8:
                break
            time.sleep(0.01)
        self.assertEqual(len(self.server.subscribers), 8)
        big = {"event": "state", "units": [{"key": "k" * 1000, "reasons": ["x" * 1000]} for _ in range(400)]}
        t0 = time.monotonic()
        for _ in range(64):
            self.server.broadcast(big)
            if not self.server.subscribers:
                break
        self.assertLess(time.monotonic() - t0, 1.0)  # one shared 0.25 s deadline, not 8 x 0.25 s
        self.assertEqual(len(self.server.subscribers), 0)

    def test_connections_are_capped(self):
        """GLM: a thread per client needs a ceiling; the one over it is refused and closed."""
        self.server.max_clients = 3
        kept = [self.client() for _ in range(3)]
        s, f = self.client()
        self.assertEqual(json.loads(f.readline()), {"ok": False, "error": "too many clients"})
        self.assertEqual(f.readline(), b"")
        kept[0][0].shutdown(socket.SHUT_RDWR)
        kept[0][0].close()
        time.sleep(0.05)
        s2, f2 = self.client()  # a slot freed: served again
        s2.sendall(b'{"req":"status"}\n')
        self.assertTrue(json.loads(f2.readline())["ok"])

    def test_close_stops_the_accept_thread(self):
        self.server.close()
        self.server.thread.join(2)
        self.assertFalse(self.server.thread.is_alive())

    def test_socket_node_is_0660_from_its_first_instant(self):
        """The node is bound under umask 0117: no window where it is world-connectable."""
        path = os.path.join(self.tmp.name, "sock2")
        modes = []
        real_bind = socket.socket.bind

        def bind(sock, addr):
            real_bind(sock, addr)
            modes.append(os.stat(addr).st_mode & 0o777)

        with mock.patch.object(socket.socket, "bind", bind):
            srv = memguard.Server(path, group="memguard", handler=lambda req, alive: {"ok": True})
            srv.start()
        self.addCleanup(srv.close)
        self.assertEqual([oct(m) for m in modes], [oct(0o660)])

    def test_subscriber_closed_between_snapshot_and_send_is_dropped_quietly(self):
        s, f = self.client()
        s.sendall(b'{"req":"subscribe"}\n')
        self.assertEqual(json.loads(f.readline()), {"ok": True})
        for _ in range(100):
            if self.server.subscribers:
                break
            time.sleep(0.01)
        (client,) = list(self.server.subscribers)
        client.conn.close()  # what the serving thread does on EOF, raced against the broadcast
        self.server.broadcast({"event": "state"})  # no exception
        self.assertEqual(self.server.subscribers, set())


class SdNotifyTest(unittest.TestCase):
    def test_no_socket_is_a_noop(self):
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": ""}):
            n = memguard.SdNotify()
        self.assertIsNone(n.sock)
        n("READY=1")

    def test_abstract_socket_receives_the_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "notify")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            srv.bind(path)
            srv.settimeout(2)
            with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": path}):
                n = memguard.SdNotify()
            n("WATCHDOG=1")
            self.assertEqual(srv.recv(64), b"WATCHDOG=1")
            srv.close()
            n.sock.close()


if __name__ == "__main__":
    unittest.main()
