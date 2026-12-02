#!/usr/bin/env python3
# installed by ubuntu-tweaks/memguard -> /usr/local/sbin/memguard
"""memguard daemon: the tick that ties sampling, heuristics, stages and actions together,
plus the log writer, sd_notify, policy reload and the NDJSON socket server.

One tick (`Daemon.tick`): `Sampler.sample` → `unit_reasons` (a)-(e) over the growth rings →
`Cooldown.expire` with the full reason-key set → for every unit with reasons its class's
`warn` actions (or `high` when `high_keys` says the unit alone is over `class_max_gb`; a
class with no `high` actions notifies again with `nth`), each `notify` gated by
`Cooldown.nth` and delivered off-thread by `Notifier`; a `high` unit whose last notify had
no channel (hook rc != 0, spec 2026-10-13) is frozen through `Stages.freeze_unit` as soon
as that result is in (the next tick with the real off-thread Runner). Then `Stages.prune`
reconciles the frozen set with the sample,
`Stages.step` runs the critical/recovered machine, and the daemon performs its events: a
freeze through `Cgroup.freeze` on the `Frozen` record Stages wrote (a tree needs the
record's `starts`, never the sampled Unit), a thaw on the event's record followed by
`Stages.commit()` (two-phase, so a crash mid-thaw finishes it at restart), a `critical`
to the journal (`logger -p user.crit`), to `notify-send -u critical` when no dialog is
subscribed, and to the culprit's heaviest child when the class says `critical → kill`
(R4: the unit with a live reason first, largest only as the fallback; a cgroup unit with
no /proc snapshot gets a scoped read of its own pids, ledger #9). Every freeze/thaw/
countdown is logged and broadcast; a `state` snapshot follows any tick with events or a
frozen set. R1: the swap-drain seam `swap_drain_trigger` hands each tick's readings to
`memguard_swap.DrainTrigger` when that exists and starts `swap-drain.service` through the
Runner — never `swapoff` itself.

`Stages` and the sampler are touched by the tick thread only: socket requests are queued
by `request` (any thread) and served by `serve_requests` between ticks, each reply sent
once applied. `Log` writes lines (+ `fdatasync`, the line must survive the reset that ends
a thrash) and syslog on its own thread (agent-tools#889). `SdNotify` is mem-sentinel's.
Reload: SIGHUP or an inotify event on a policy dir (ctypes `inotify_init1`, polled
non-blocking each tick); a `PolicyError` keeps the old policy and logs. R5: nothing here
signals a process; every action goes through `memguard_actions.Cgroup`. Stdlib only.
"""

import argparse
import ctypes
import fcntl
import grp
import json
import os
import queue
import select
import signal
import socket
import sys
import syslog
import threading
import time
from dataclasses import replace

# Side by side in the repo, /usr/local/lib/memguard once installed (entry: /usr/local/sbin/memguard).
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.path.append("/usr/local/lib/memguard")  # PYTHONPATH wins over the installed copy (tests)
import memguard_swap  # noqa: E402
from memguard_actions import (  # noqa: E402
    Cgroup,
    DesktopEnvCache,
    DisplayCache,
    Notifier,
    ProtectedUnit,
    Runner,
    hook_payload,
    resolve_display,
    scope_name,
    unit_top,
)
from memguard_config import CONFIG_PATH, ConfigError, load_config  # noqa: E402
from memguard_engine import (  # noqa: E402
    Cooldown,
    Event,
    Stages,
    _pid_start,
    high_keys,
    is_critical,
    steer_text,
    unit_reasons,
)
from memguard_policy import Action, Match, PolicyClass, PolicyError, load_policy  # noqa: E402
from memguard_proto import SOCK  # noqa: E402
from memguard_sample import GB, Sampler, read_file  # noqa: E402

KILL_RETRY_S = 60  # a failed unheeded-finding kill is tried again after this long
STATE_DIR = "/run/memguard"
LOCK_NAME = "daemon.lock"  # under the state dir; flocked by the running daemon


class DaemonLockHeld(RuntimeError):
    """Another daemon holds the state dir's lock."""

    def __init__(self, path):
        super().__init__(f"another daemon holds {path}")
        self.path = path


def daemon_lock(state_dir):
    """A non-blocking exclusive flock on `<state_dir>/daemon.lock`: the fd, kept open for the
    daemon's lifetime (the lock goes with it, crash included). DaemonLockHeld when another
    process holds it."""
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, LOCK_NAME)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise DaemonLockHeld(path) from None
    return fd


POLICY_DIRS = ["/etc/memguard/policy.d"]  # the user's ~/.config/memguard/policy.d is passed by the unit
TEST_SLICE = "memguard-test.slice"  # a hyphenated slice nests: systemd places it under memguard.slice/
TEST_SLICE_PATH = "memguard.slice/memguard-test.slice"
TEST_PROGRAM = "import time; b = bytearray(64 << 20); time.sleep(600)"
TEST_CLASS = PolicyClass(
    name="test",
    match=Match(cgroup=f"{TEST_SLICE_PATH}/*.scope"),
    display={"resolver": "cgroup-name"},
    actions=[Action(stage="critical", do="freeze")],
)
LOG_QUEUE_MAX = 10000
REQUEST_TIMEOUT_S = 30.0  # how long a client waits for the tick thread to serve its request
MAX_LINE = 1 << 16
MAX_CLIENTS = 64  # connections served at once (a thread each); the dialog and a few CLIs need a handful


# ----------------------------------------------------------------------------- log
class Log:
    """Append-only log + syslog, written by one thread: the tick enqueues and never waits on
    the disk (agent-tools#889). Each line is `fdatasync`ed so the last lines before a hard
    reset survive. Falls back to $XDG_RUNTIME_DIR (then /tmp) when the path is unwritable."""

    def __init__(self, path, echo=None):
        self.path = path
        self.fh = None
        runtime = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
        for candidate in (path, os.path.join(runtime, "memguard.log"), "/tmp/memguard.log"):
            try:
                os.makedirs(os.path.dirname(candidate), exist_ok=True)
                self.fh = open(candidate, "a")
                self.path = candidate
                break
            except OSError:
                continue
        self.echo = sys.stderr.isatty() if echo is None else echo
        self.dropped = 0
        self.q = queue.Queue(maxsize=LOG_QUEUE_MAX)
        syslog.openlog("memguard", syslog.LOG_PID, syslog.LOG_DAEMON)
        self.thread = threading.Thread(target=self._writer, name="memguard-log", daemon=True)
        self.thread.start()

    def __call__(self, msg, prio=syslog.LOG_INFO):
        try:
            self.q.put_nowait((time.strftime("%Y-%m-%dT%H:%M:%S"), msg, prio))
        except queue.Full:  # the disk is wedged: the tick must not be
            self.dropped += 1

    def _write(self, stamp, msg, prio):
        line = f"{stamp} {msg}\n"
        if self.fh:
            try:
                self.fh.write(line)
                self.fh.flush()
                os.fdatasync(self.fh.fileno())
            except OSError:
                pass
        if self.echo:
            sys.stderr.write(line)
        try:
            syslog.syslog(prio, msg)
        except OSError:
            pass

    def _writer(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            self._write(*item)

    def close(self, timeout=10.0):
        """Drain what is queued, then stop the writer — within `timeout`: a writer wedged in
        `fdatasync` behind a full queue must not hold shutdown (it is a daemon thread)."""
        try:
            self.q.put(None, timeout=min(timeout, 1.0))
        except queue.Full:
            pass
        self.thread.join(timeout)
        if self.fh and not self.thread.is_alive():
            self.fh.close()
            self.fh = None


# ----------------------------------------------------------------------------- systemd
class SdNotify:
    """sd_notify(3) over $NOTIFY_SOCKET, stdlib only; a no-op outside systemd. One socket for
    the daemon's lifetime: nothing to allocate per tick while the box thrashes."""

    def __init__(self):
        addr = os.environ.get("NOTIFY_SOCKET", "")
        self.sock = None
        if not addr:
            return
        self.addr = "\0" + addr[1:] if addr.startswith("@") else addr
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC)

    def __call__(self, msg):
        if self.sock is None:
            return
        try:
            self.sock.sendto(msg.encode(), self.addr)
        except OSError:
            pass


def lock_memory(log):
    """Pin our pages so the daemon keeps sampling while everything else is being swapped (needs root)."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.mlockall(1 | 2) != 0:  # MCL_CURRENT | MCL_FUTURE
            log(f"mlockall unavailable (errno {ctypes.get_errno()}); continuing unpinned")
    except (OSError, AttributeError) as e:
        log(f"mlockall unavailable ({e}); continuing unpinned")


# ----------------------------------------------------------------------------- inotify
IN_CLOEXEC, IN_NONBLOCK = 0o2000000, 0o4000
IN_CLOSE_WRITE, IN_MOVED_FROM, IN_MOVED_TO, IN_CREATE, IN_DELETE, IN_ATTRIB = 0x8, 0x40, 0x80, 0x100, 0x200, 0x4
POLICY_MASK = IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE | IN_ATTRIB


class PolicyWatch:
    """A non-blocking inotify fd over the policy dirs that exist; `changed()` drains it."""

    def __init__(self, dirs, log):
        self.fd = None
        self.watched = []
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
            if fd < 0:
                raise OSError(ctypes.get_errno(), "inotify_init1")
            for d in dirs:
                if not os.path.isdir(d):
                    continue
                if libc.inotify_add_watch(fd, d.encode(), POLICY_MASK) < 0:
                    log(f"inotify: cannot watch {d} (errno {ctypes.get_errno()})", syslog.LOG_WARNING)
                    continue
                self.watched.append(d)
        except (OSError, AttributeError) as e:
            log(f"inotify unavailable ({e}); reload by SIGHUP only", syslog.LOG_WARNING)
            return
        self.fd = fd

    def changed(self):
        if self.fd is None:
            return False
        got = False
        while True:
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                return got
            except OSError:
                return got
            if not data:
                return got
            got = True

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


# ----------------------------------------------------------------------------- socket server
class _Client:
    """One connection: replies and broadcasts are whole lines, serialised per socket; a
    line that cannot be delivered within `send_timeout` in total (a peer that stopped
    reading, or trickles) fails and the caller drops the peer, so the tick never waits on
    a dialog. `alive()` tells a long-running request whether its client is still there."""

    def __init__(self, conn, send_timeout=0.25):
        self.conn = conn
        self.lock = threading.Lock()
        self.send_timeout = send_timeout

    def send(self, obj):
        return self.send_line((json.dumps(obj) + "\n").encode())

    def send_line(self, data, deadline=None):
        """False when the peer is gone or did not take the whole line by `deadline`
        (default: `send_timeout` from now). The send is non-blocking per call: a blocking
        stream send would queue the whole line, waiting as long as the peer takes,
        whatever `select` said before it."""
        deadline = time.monotonic() + self.send_timeout if deadline is None else deadline
        with self.lock:
            while data:
                try:
                    _, ready, _ = select.select([], [self.conn], [], max(deadline - time.monotonic(), 0.0))
                except (OSError, ValueError):  # ValueError: the serving thread closed the socket meanwhile
                    return False
                if not ready:
                    return False
                try:
                    n = self.conn.send(data, socket.MSG_DONTWAIT)
                except BlockingIOError:
                    continue  # the buffer filled between select and send: wait again, same deadline
                except (OSError, ValueError):
                    return False
                data = data[n:]
        return True

    def alive(self):
        """Whether the peer is still connected: a readable socket with nothing to read is
        EOF. Only called while the serving thread is inside the handler, so nobody else
        is receiving; a peeked byte (a pipelined request) is left in place."""
        try:
            readable, _, _ = select.select([self.conn], [], [], 0)
            if not readable:
                return True
            return bool(self.conn.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT))
        except BlockingIOError:
            return True
        except (OSError, ValueError):  # ValueError: the socket was closed meanwhile (fd -1)
            return False

    def close(self):
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.conn.close()


class Server:
    """The NDJSON socket: a thread per client (at most `max_clients`); `handler(req, alive)
    -> dict` answers requests (`alive()` tells a slow one whether its client is still
    there; a `subscribe` is answered here and keeps the client on `subscribers`);
    `broadcast(event)` writes one line to every subscriber. Bad JSON is `{"ok": false,
    "error": "bad request"}` and the client stays connected; a client that drops mid-line
    just leaves."""

    def __init__(self, path, group="memguard", handler=None, subscribers=None, log=None, max_clients=MAX_CLIENTS):
        self.path = path
        self.group = group
        self.handler = handler
        self.subscribers = set() if subscribers is None else subscribers
        self.log = log if log is not None else (lambda msg, prio=None: None)
        self.max_clients = max_clients
        self.clients = 0  # connections being served, under `lock`
        self.lock = threading.Lock()
        self.sock = None
        self.thread = None

    def start(self):
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o117)  # the node is 0660 from its first instant: no world-readable window
        try:
            self.sock.bind(self.path)
        finally:
            os.umask(old)
        os.chmod(self.path, 0o660)
        if self.group:
            try:
                os.chown(self.path, -1, grp.getgrnam(self.group).gr_gid)
            except (KeyError, OSError) as e:
                self.log(f"socket {self.path}: group {self.group} not applied ({e})", syslog.LOG_WARNING)
        self.sock.listen(16)
        self.thread = threading.Thread(target=self._accept, args=(self.sock,), name="memguard-sock", daemon=True)
        self.thread.start()

    def _accept(self, sock):
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            client = _Client(conn)
            with self.lock:
                full = self.clients >= self.max_clients
                if not full:
                    self.clients += 1
            if full:  # a thread per client needs a ceiling: refuse, never queue
                client.send({"ok": False, "error": "too many clients"})
                client.close()
                continue
            threading.Thread(target=self._serve, args=(client,), name="memguard-client", daemon=True).start()

    def _reply(self, req, client):
        if not isinstance(req, dict):
            return {"ok": False, "error": "bad request"}
        try:
            return self.handler(req, client.alive)
        except Exception as e:  # a request must never take the server down
            self.log(f"request {req!r}: {e.__class__.__name__}: {e}", syslog.LOG_ERR)
            return {"ok": False, "error": "internal error"}

    def _serve(self, client):
        buf = b""
        try:
            while True:
                try:
                    chunk = client.conn.recv(4096)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if len(line) > MAX_LINE:
                        client.send({"ok": False, "error": "bad request"})
                        return
                    try:
                        req = json.loads(line)
                    except ValueError:
                        req = None
                    if isinstance(req, dict) and req.get("req") == "subscribe":
                        # the acknowledgement goes out before the client can receive a
                        # broadcast: both happen under the server lock
                        with self.lock:
                            if not client.send({"ok": True}):
                                return
                            self.subscribers.add(client)
                    elif not client.send(self._reply(req, client)):
                        return
                if len(buf) > MAX_LINE:
                    client.send({"ok": False, "error": "bad request"})
                    return
        finally:
            with self.lock:
                self.subscribers.discard(client)
                self.clients -= 1
            client.close()

    def broadcast(self, event):
        """One line to every subscriber, serialised once, under one deadline for the whole
        round: however many peers stopped reading, the tick waits at most `send_timeout`.
        A peer that did not take the line is dropped."""
        data = (json.dumps(event) + "\n").encode()
        with self.lock:
            clients = list(self.subscribers)
        deadline = time.monotonic() + (clients[0].send_timeout if clients else 0.0)
        for c in clients:
            if not c.send_line(data, deadline):
                with self.lock:
                    self.subscribers.discard(c)
                c.close()

    def close(self):
        """Stop serving and remove the socket node — only one this server bound: a server
        that never started leaves the path alone (it may be another daemon's live socket)."""
        if self.thread is None:
            return
        sock, self.sock = self.sock, None  # the accept thread keeps its own reference until it exits
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)  # wakes the accept thread so it exits
            except OSError:
                pass
            sock.close()
            if self.thread is not None:
                self.thread.join(2)
        with self.lock:
            clients = list(self.subscribers)
            self.subscribers.clear()
        for c in clients:
            c.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


# ----------------------------------------------------------------------------- daemon
class _Request:
    """A socket request on its way to the tick thread. `lock` arbitrates between the client
    giving up and the tick thread starting it: whichever comes first wins, so an abandoned
    kill or resume is never applied after its client was told "busy"."""

    def __init__(self, req):
        self.req = req
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.started = False
        self.abandoned = False
        self.reply = None


def _actions(cls, stage):
    return [a for a in getattr(cls, "actions", ()) if a.stage == stage]


def _unit_stage(key, reasons, high):
    return "high" if key in high else ("warn" if key in reasons else "ok")


class Daemon:
    def __init__(
        self,
        cfg,
        policy_dirs,
        cg_root="/sys/fs/cgroup",
        proc_root="/proc",
        log=None,
        runner=None,
        cgroup=None,
        server=None,
        state_dir=STATE_DIR,
        sock=None,
    ):
        self.cfg = cfg
        self.warn = cfg["warn"]
        self.critical = cfg["critical"]
        self.interval_s = cfg["daemon"]["interval_s"]
        self.heartbeat_s = cfg["daemon"]["heartbeat_s"]
        self.policy_dirs = [os.path.expanduser(d) for d in policy_dirs]
        self.cg_root = cg_root
        self.proc_root = proc_root
        self.state_dir = state_dir
        self.own_log = log is None
        self.log = Log(cfg["daemon"]["log"]) if log is None else log
        self.runner = runner or Runner(self.log)
        self.cgroup = cgroup or Cgroup(cg_root, self.warn["kill_min_gb"], proc_root)
        if server is None and sock:
            server = Server(sock, handler=self.request, log=self.log)
        self.server = server
        self.subscribers = server.subscribers if server is not None else set()
        self.policy = self._load_policy(initial=True)
        self.sampler = Sampler(cfg, self.policy, cg_root, proc_root, state_dir)
        self.cooldown = Cooldown(self.warn)
        self.stages = Stages(
            self.critical,
            self.interval_s,
            os.path.join(state_dir, "frozen.json"),
            cg_root,
            pid_start=lambda pid: _pid_start(pid, proc_root),
        )
        self.notifier = Notifier(self.runner)
        self.display = DisplayCache(self.runner)
        self.desktop_env = DesktopEnvCache(proc_root)
        trigger = getattr(memguard_swap, "DrainTrigger", None)
        self.drain_trigger = trigger(cfg["swap"]) if trigger is not None else None
        self.sd_notify = SdNotify()
        self.requests = queue.Queue()
        self.reload_wanted = False
        self.watch = None
        self.stop = threading.Event()
        self.old_handlers = {}
        self.lock_fd = None  # daemon.lock, held from start() to close()
        self.wait_s = 2.0  # how long `test` waits for its scope to appear
        # the last tick, for `state()` and requests between ticks
        self.last = None
        self.now = None
        self.reasons = {}
        self.high = set()
        self.names = {}
        self.critical_now = False
        self.last_heartbeat = None
        self.notices = {}  # key -> (unit, display name) of the unit's live finding, to clear it later
        self.killed = set()  # keys of units killed for an unheeded finding (until they leave)
        self.kill_retry = {}  # key -> when a failed kill may be tried again

    # -- policy -------------------------------------------------------------------------
    def _load_policy(self, initial=False):
        try:
            policy = load_policy(self.policy_dirs)
        except PolicyError as e:
            if not initial:
                raise
            # a typo in a user file must not leave the machine unguarded: start empty, the
            # inotify reload picks up the fix
            self.log(f"policy unusable at start, running with no classes: {e}", syslog.LOG_ERR)
            policy = load_policy([])
        policy.classes.append(TEST_CLASS)
        return policy

    def reload(self):
        """Re-read the policy dirs; a PolicyError keeps the old policy."""
        self.reload_wanted = False
        try:
            policy = self._load_policy()
        except PolicyError as e:
            self.log(f"policy reload failed, keeping the old one: {e}", syslog.LOG_ERR)
            return False
        self.policy = policy
        self.sampler.policy = policy
        self.log(f"policy reloaded: {len(policy.classes) - 1} classes from {', '.join(self.policy_dirs)}")
        return True

    def watch_policy(self):
        self.watch = PolicyWatch(self.policy_dirs, self.log)
        if self.watch.watched:
            self.log(f"watching {', '.join(self.watch.watched)} for policy changes")

    def _poll_reload(self):
        if (self.watch is not None and self.watch.changed()) or self.reload_wanted:
            self.reload()

    # -- the tick -----------------------------------------------------------------------
    def tick(self, now=None, wall=None):
        now = time.monotonic() if now is None else now
        wall = time.time() if wall is None else wall
        self._poll_reload()
        sample = self.sampler.sample(now, wall)
        units, machine = sample.units, sample.machine
        self.last, self.now = sample, now
        self.notifier.drop_gone(units)
        self.display.drop_gone(units)
        growths = {k: self.sampler.growth(k, now, self.warn["growth_window_s"]) for k in units}
        reasons = unit_reasons(units, growths, machine, self.warn)
        resolved, gone = self.cooldown.expire(units.keys(), reasons.keys(), now)
        self._clear_notices(resolved, gone, sample, now)
        self.names = {k: resolve_display(u, self.display, now=now, cg_root=self.cg_root) for k, u in units.items()}
        high = high_keys(units, machine, self.warn)
        self.reasons, self.high = reasons, high
        self.critical_now = is_critical(machine, self.critical)
        self.swap_drain_trigger(sample, now, wall)

        # prune's thaws are acted on (or restored) before anything can record a replacement
        # under the same key: a scope recreated at its path, a cgroup re-sampled as a tree
        thaws = self.stages.prune(units)
        self._act(thaws, sample, reasons)
        events = self._stage_actions(sample, growths, reasons, high, now)
        self._unheeded(sample, reasons, now)
        # the critical selection sees only units whose class asks for the freeze: a class
        # that says `critical -> kill` (or only notifies) is never stopped by it
        freezable = {k: u for k, u in units.items() if self._freezes_at_critical(u.cls)}
        events += self.stages.step(now, machine, freezable, reasons)
        self._act(events, sample, reasons)
        events += thaws
        if events or self.stages.frozen:
            self._broadcast_state()
        if self.last_heartbeat is None or now - self.last_heartbeat >= self.heartbeat_s:
            self.last_heartbeat = now
            self.log(self._status_line(sample))

    def observe(self, now=None, wall=None):
        """`--once`: one sample and the heuristics for `state()`, nothing acted on — no
        freeze, hook, broadcast or file write; the persisted frozen set is read as is."""
        now = time.monotonic() if now is None else now
        self.stages.load(save=False)
        sample = self.sampler.sample(now, time.time() if wall is None else wall)
        units, machine = sample.units, sample.machine
        self.last, self.now = sample, now
        growths = {k: self.sampler.growth(k, now, self.warn["growth_window_s"]) for k in units}
        self.reasons = unit_reasons(units, growths, machine, self.warn)
        self.high = high_keys(units, machine, self.warn)
        self.critical_now = is_critical(machine, self.critical)
        # never a display resolver: an `exec` display is a policy command, and this run acts on nothing
        self.names = {k: {"name": scope_name(k), "detail": k if u.cgroup else "", "icon": ""} for k, u in units.items()}
        return self.state()

    def _stage_actions(self, sample, growths, reasons, high, now):
        """warn / high: the class's actions for every unit with a live reason, on that unit
        (R4). Returns the freeze events it caused (a `freeze` action, or no channel at `high`)."""
        events = []
        units = sample.units
        for key, why in reasons.items():
            u = units[key]
            if key in self.stages.frozen:
                continue  # already stopped: nothing more to say or do
            stage = _unit_stage(key, reasons, high)
            actions = _actions(u.cls, stage) or (_actions(u.cls, "warn") if stage == "high" else [])
            nth = None  # one cooldown decision per unit and round, shared by every notify action
            for a in actions:
                if a.do == "notify":
                    if nth is None:
                        nth = self.cooldown.nth(key, Cooldown.codes(why), u.uid, now)
                    if nth is not None:
                        self._notify(u, a, stage, why, growths[key], sample, now, nth)
                elif a.do == "freeze":
                    ev = self.stages.freeze_unit(now, u, why[0], save=False)
                    if ev is not None:
                        events.append(ev)
                elif a.do == "kill":
                    self._kill(u, sample, f"{stage}: {why[0]}")
            if stage == "high" and key not in self.stages.frozen and self._no_channel(key) and self._freezes(u.cls):
                ev = self.stages.freeze_unit(now, u, f"no channel: {why[0]}", save=False)
                if ev is not None:
                    self.log(f"high {key}: notify has no channel, freezing (spec 2026-10-13)", syslog.LOG_WARNING)
                    events.append(ev)
        if events:
            self.stages.save()  # one write for every unit frozen by this pass
        return events

    @staticmethod
    def _freezes(cls):
        return any(a.do == "freeze" for a in getattr(cls, "actions", ()))

    @staticmethod
    def _freezes_at_critical(cls):
        return any(a.do == "freeze" for a in _actions(cls, "critical"))

    def _no_channel(self, key):
        r = self.notifier.result(key)
        return r is not None and not r.channel

    def _notify(self, u, action, stage, why, growth, sample, now, nth):
        machine = sample.machine
        top = unit_top(u, sample.procs, sample.protected_pids, self.warn["kill_min_gb"], self.proc_root)
        payload = hook_payload(stage, u, growth, top, machine, why, nth, self.cg_root)
        env = None if action.exec else self.desktop_env.get(u.uid, u.pids, now)
        name = (self.names.get(u.key) or {}).get("name")
        self.notifier.notify(u, payload, action, env, name=name)
        if stage in ("warn", "high"):  # a critical notice is no finding of the unit: nothing to clear later
            self.notices[u.key] = (u, name)
        self.log(f"{stage} {u.key} #{nth} {u.footprint / GB:.1f}G {steer_text(why, machine.draining)}")

    def _clear_notices(self, resolved, gone, sample, now):
        """The units whose finding resolved (`resolved`, still running) or that left (`gone`):
        close the default desktop notice and tell the class's `resolved` hooks, so a notice of a
        finding that no longer holds does not stay behind. A unit killed for an unheeded finding
        was told by its `killed` report; its old notice is closed all the same."""
        for key in [*resolved, *gone]:
            stored = self.notices.pop(key, None)
            was_killed = key in self.killed
            self.killed.discard(key)
            self.kill_retry.pop(key, None)
            if stored is None:
                continue
            # a unit that left may have a successor at its key (a scope recreated at its path): the
            # notice and the hooks are the old unit's, never the newcomer's
            u = stored[0] if key in gone else sample.units.get(key) or stored[0]
            self.notifier.clear(u, self.desktop_env.get(u.uid, u.pids, now))
            if was_killed:
                continue
            for a in _actions(u.cls, "resolved"):
                payload = hook_payload("resolved", u, 0, [], sample.machine, [], 0, self.cg_root)
                self.notifier.notify(u, payload, a, None, name=stored[1])
            self.log(
                f"resolved {key}: {'left' if key in gone else 'no reason for ' + str(self.cooldown.resolve_s) + ' s'}"
            )

    def _unheeded(self, sample, reasons, now):
        """`unheeded -> kill_unit`: a finding still live `grace_s` after it began (the first
        warning went out then) takes the whole unit, leader and children, with it. Only time
        the unit ran counts: a frozen unit's grace period starts over when it thaws. Once per
        unit: it is not tried again after a stop, nor after the policy refused it (protected, or
        a user-tier class naming another account's unit); a stop that failed is retried a
        minute later, and one that found a sampled process gone (nothing was signalled) on the
        next tick, from a fresh sample."""
        for key, why in reasons.items():
            if key in self.stages.frozen:
                self.cooldown.since[key] = now
                continue
            if key in self.killed or now < self.kill_retry.get(key, 0):
                continue
            u = sample.units[key]
            for a in _actions(u.cls, "unheeded"):
                if now - self.cooldown.since.get(key, now) < a.grace_s:
                    continue
                if u.cls.tier == "user" and u.uid != u.cls.owner_uid:
                    self.killed.add(key)  # a user's policy may only stop that user's own units
                    self.log(
                        f"unheeded {key}: refused, class {u.cls.name} is a user policy of uid {u.cls.owner_uid} "
                        f"and the unit is uid {u.uid}",
                        syslog.LOG_WARNING,
                    )
                    break
                top = unit_top(u, sample.procs, sample.protected_pids, self.warn["kill_min_gb"], self.proc_root)
                pids, error = self._kill_unit(u)
                if error is not None:
                    if "protected" in error:
                        self.killed.add(key)  # a protected unit is never killed: no retry, no report
                    else:
                        self.kill_retry[key] = now + KILL_RETRY_S
                    break
                if not pids:  # a sampled process left, or the scope was replaced: nothing was stopped
                    self.kill_retry[key] = now
                    break
                self.killed.add(key)
                self.log(
                    f"unheeded {key} class={u.cls.name} grace={a.grace_s:g} pids={pids} "
                    f"{u.footprint / GB:.1f}G {steer_text(why, sample.machine.draining)}",
                    syslog.LOG_WARNING,
                )
                self._report_kill(u, a, top, why, pids, sample, now)
                break

    def _report_kill(self, u, unheeded, top, why, pids, sample, now):
        """Tell the class's `killed` hooks what happened (the default is a critical desktop
        notice) — the stage agent policies turn into their own report."""
        payload = hook_payload(
            "killed", u, 0, top, sample.machine, why, self.cooldown.count.get(u.key, 0), self.cg_root,
            extra={"killed_pids": pids, "grace_s": unheeded.grace_s},
        )  # fmt: skip
        name = (self.names.get(u.key) or {}).get("name")
        for a in _actions(u.cls, "killed") or [Action(stage="killed", do="notify")]:
            env = None if a.exec else self.desktop_env.get(u.uid, u.pids, now)
            self.notifier.notify(u, payload, a, env, name=name)

    def _kill(self, u, sample, reason):
        """`Cgroup.kill` on the unit: the heaviest non-leader child (R4), from the tick's
        snapshot or a scoped read of the unit's own pids (ledger #9). The pids signalled."""
        try:
            pids = self.cgroup.kill(u, sample.procs, sample.protected_pids)
        except ProtectedUnit:
            self.log(f"kill {u.key}: protected, refused", syslog.LOG_WARNING)
            return []
        except OSError as e:
            self.log(f"kill {u.key}: {e}", syslog.LOG_ERR)
            return []
        if pids:
            self.log(f"kill {u.key} class={u.cls.name} pids={pids} reason={reason}", syslog.LOG_WARNING)
        else:
            self.log(f"kill {u.key}: nothing to kill below the leader ({reason})")
        return pids

    def _kill_unit(self, u):
        """A user's Quit / `memguard kill <unit>` or an unheeded finding: the whole unit through
        `Cgroup.kill_unit` — a frozen tree from its `Frozen` record (pids and start times
        aligned, as `_thaw` does; the sample's pid list may differ by now), a tree never frozen
        from start times read now, as freezing one does. `(pids, error)`: the pids covered, or
        why the kill was refused."""
        record = self.stages.frozen.get(u.key)
        target, starts = u, None
        if record is not None and record.cgroup is None:
            target, starts = record, record.starts
        elif u.kind != "cgroup":
            identified = [
                (p, self.stages.pid_start(p)) for p in u.pids if self.cgroup.still_sampled(u, p, self.last.procs)
            ]
            live = [(p, s) for p, s in identified if s is not None]
            if not live:
                self.log(f"kill {u.key}: nothing of it left to kill (requested)")
                return [], None
            target, starts = replace(u, pids=[p for p, _ in live]), [s for _, s in live]
        try:
            pids = self.cgroup.kill_unit(target, self.last.procs, self.last.protected_pids, starts=starts)
        except ProtectedUnit:
            self.log(f"kill {u.key}: protected, refused", syslog.LOG_WARNING)
            return [], f"{u.key}: protected, refused"
        except (OSError, ValueError) as e:
            self.log(f"kill {u.key}: {e}", syslog.LOG_ERR)
            return [], str(e)
        if pids:
            self.log(f"kill {u.key} class={u.cls.name} pids={pids} reason=requested (whole unit)", syslog.LOG_WARNING)
        else:
            self.log(f"kill {u.key}: nothing of it left to kill (requested)")
        return pids, None

    # -- events -------------------------------------------------------------------------
    def _act(self, events, sample, reasons):
        thawed, failed, discarded = False, False, False
        critical = []
        for e in events:
            if e.kind == "freeze":
                discarded |= self._freeze(e) is None
            elif e.kind == "thaw":
                if not self._thaw(e, save=False):
                    failed = True
                thawed = True
                if e.reason == "exited":
                    # the frozen unit is gone, though its key may be in the sample again (a scope
                    # recreated at its path): its notice is closed while the id is still known
                    self._clear_notices([], [e.key], sample, self.now)
                    # whatever reappears under this key is a new unit: no inherited hook result
                    # (no-channel -> freeze) and no inherited cooldown
                    self.notifier.forget(e.key)
                    self.cooldown.forget(e.key)
            elif e.kind == "critical":
                self.log(f"critical: {e.reason}", syslog.LOG_CRIT)
                critical.append(e)
            elif e.kind == "recovered":
                self.log(f"recovered: {e.reason}; countdown {self.critical['resume_countdown_s']} s")
            elif e.kind == "countdown":
                self.broadcast({"event": "countdown", "remaining": round(e.remaining, 1)})
            elif e.kind == "cancel":
                self.log(f"countdown cancelled: {e.reason}")
        if failed or discarded:
            self.stages.save()  # the restored / discarded records, once
        if thawed:
            self.stages.commit()
        if critical:
            self._critical_actions(critical, sample, reasons)

    def _freeze(self, e):
        """True when the record now describes a stopped unit (frozen; gone since the sample,
        which prune drops next tick; or a tree partly stopped whose rollback failed — kept so
        a resume, the countdown or a restart can still SIGCONT it); None when the cgroup
        write failed while the cgroup lives: the record is discarded, unsaved (the caller
        saves once per pass) — the unit runs, must not be credited to the projection, and
        is a candidate again at the next critical tick."""
        f = self.stages.frozen.get(e.key)
        if f is None:
            return None
        try:
            acted = self.cgroup.freeze(f)
        except (OSError, ProtectedUnit, ValueError) as exc:
            if f.cgroup is None:
                # a tree is stopped pid by pid: members signalled before the failure must
                # not stay stopped with no record to thaw them from
                try:
                    self.cgroup.thaw(f)
                except (OSError, ProtectedUnit, ValueError) as back:
                    self.log(
                        f"freeze {e.key} failed ({exc.__class__.__name__}: {exc}) and its rollback too "
                        f"({back.__class__.__name__}: {back}): record kept, members may be stopped — resume it",
                        syslog.LOG_ERR,
                    )
                    self.broadcast(self._unit_event("frozen", f, e.reason))
                    return True
            self.stages.discard(e.key, save=False)
            self.log(f"freeze {e.key} failed, still running: {exc.__class__.__name__}: {exc}", syslog.LOG_ERR)
            return None
        note = "" if acted else " (nothing to freeze: gone)"
        self.log(f"freeze {e.key} class={f.cls} bytes={f.bytes / GB:.1f}G reason={e.reason}{note}", syslog.LOG_WARNING)
        self.broadcast(self._unit_event("frozen", f, e.reason))
        return True

    def _thaw(self, e, save=True):
        """True when the unit is no longer stopped by us (thawed, or gone); False when the
        cgroup write failed — the record then goes back into the frozen set (`restore`)
        instead of being committed away: the unit is still stopped. `save=False` lets a
        batch write the file once."""
        f = e.frozen
        try:
            acted = self.cgroup.thaw(f)
        except (OSError, ProtectedUnit, ValueError) as exc:
            self.stages.restore(f, save=save)
            self.log(f"thaw {e.key} failed, still frozen: {exc.__class__.__name__}: {exc}", syslog.LOG_ERR)
            return False
        note = "" if acted else " (nothing to thaw: gone)"
        self.log(f"thaw {e.key} class={f.cls} bytes={f.bytes / GB:.1f}G reason={e.reason}{note}")
        self.broadcast(self._unit_event("thawed", f, e.reason))
        return True

    def _unit_event(self, kind, f, reason):
        return {
            "event": kind,
            "unit": f.key,
            "class": f.cls,
            "bytes": f.bytes,
            "reason": reason,
            "display": self.names.get(f.key) or {"name": f.key, "detail": "", "icon": ""},
        }

    def _critical_actions(self, events, sample, reasons):
        why = "; ".join(e.reason for e in events)
        names = [self.names[k]["name"] for k in self.stages.frozen if k in self.names]
        msg = f"memguard: critical memory pressure ({why}); paused: {', '.join(names) or 'nothing'}"
        self.runner.run_bg(["logger", "-p", "user.crit", "-t", "memguard", msg], "logger", None, None, lambda r: None)
        if not self.subscribers:
            self._notify_send_critical(sample, names)
        # a class's own `critical -> notify` hooks, once per critical event (rate-limited by
        # the engine's cooldown_s); a unit without a live reason gets the machine condition (f)
        for u in sample.units.values():
            for a in _actions(u.cls, "critical"):
                if a.do == "notify":
                    unit_why = reasons.get(u.key) or [f"(f) {events[0].reason}"]
                    self._notify(u, a, "critical", unit_why, 0, sample, self.now, 1)
        self._kill_culprit(sample, reasons)

    def _notify_send_critical(self, sample, names):
        """No dialog listening (no session, tty login): a GNOME notification to every user
        whose units were paused, else to every user with a unit."""
        units = sample.units
        uids = {units[k].uid for k in self.stages.frozen if k in units}
        if not uids:
            uids = {u.uid for u in units.values()}
        uids.discard(0)  # root has no desktop, and notify-send may not run as root
        body = (
            f"Memory was recovered by pausing: {', '.join(names)}. " if names else "Nothing could be paused. "
        ) + "Run `memguard resume all` to continue them."
        for uid in sorted(uids):
            pids = [p for u in units.values() if u.uid == uid for p in u.pids]
            env = self.desktop_env.get(uid, pids, self.now)
            argv = ["notify-send", "-u", "critical", "-a", "memguard", "Your system has run out of memory", body]
            self.runner.run_bg(argv, f"notify-send critical uid {uid}", None, uid, lambda r: None, extra_env=env)

    def _kill_culprit(self, sample, reasons):
        """R4: one `critical → kill` per critical event, on the unit with a live reason
        (largest of those), the largest such unit only when none has one."""
        candidates = [
            u
            for u in sample.units.values()
            if any(a.do == "kill" for a in _actions(u.cls, "critical")) and not getattr(u.cls, "protect", False)
        ]
        if not candidates:
            return
        candidates.sort(key=lambda u: (not reasons.get(u.key), -u.footprint, u.key))
        u = candidates[0]
        reason = reasons[u.key][0] if reasons.get(u.key) else "largest"
        self._kill(u, sample, f"critical: {reason}")

    # -- swap drain (R2) ----------------------------------------------------------------
    def swap_drain_trigger(self, sample, now=None, wall=None):
        """Hand the tick's readings to `memguard_swap.DrainTrigger` (absent until Task 11:
        False); a `why` starts swap-drain.service through the Runner, never swapoff."""
        if self.drain_trigger is None:
            return False
        now = (time.monotonic() if self.now is None else self.now) if now is None else now
        wall = time.time() if wall is None else wall
        m = sample.machine
        # the drain decision needs PSI some avg60 too (the sampler keeps only full avg10) and the
        # swap devices: both are one small read, taken only while a trigger is configured
        try:
            psi = memguard_swap.parse_psi(memguard_swap.read_text(os.path.join(self.proc_root, "pressure", "memory")))
        except OSError:
            psi = {"full": {"avg10": m.psi_full_avg10}}
        try:
            devices = memguard_swap.parse_swaps(memguard_swap.read_text(os.path.join(self.proc_root, "swaps")))
        except OSError:
            devices = []
        snap = memguard_swap.Snapshot(
            mem_total_kb=m.total // 1024,
            avail_kb=m.avail // 1024,
            swap_total_kb=m.swap_total // 1024,
            swap_free_kb=m.swap_free // 1024,
            psi=psi,
            devices=devices,
        )
        state = memguard_swap.read_state(self.state_dir)
        why = self.drain_trigger.update(now, wall, snap, m.fall_gb_per_min, state, m.draining)
        if why is None:
            return False
        self.log(f"swap-drain trigger: {why}")
        self.runner.run_bg(
            ["systemctl", "start", "--no-block", "swap-drain.service"], "swap-drain start", None, None, lambda r: None
        )
        return True

    # -- state ---------------------------------------------------------------------------
    def broadcast(self, event):
        """Nothing on the server path may abort the act/commit sequence: a failure to reach
        a client is logged and the tick goes on."""
        if self.server is None:
            return
        try:
            self.server.broadcast(event)
        except Exception as e:  # a client-side race must never leave Stages persisted-but-unacted
            self.log(f"broadcast {event.get('event')}: {e.__class__.__name__}: {e}", syslog.LOG_WARNING)

    def _broadcast_state(self):
        """The full snapshot is built only when someone listens: it is O(units) per tick
        while anything is frozen."""
        if self.subscribers:
            self.broadcast(self.state())

    def _stage(self):
        if self.critical_now:
            return "critical"
        if self.stages.countdown_until is not None:
            return "countdown"
        if self.stages.frozen:
            return "frozen"
        if self.high:
            return "high"
        return "warn" if self.reasons else "ok"

    def state(self):
        """The `state` event: the machine line, the countdown and every sampled unit, largest first."""
        if self.last is None:
            return {"event": "state", "stage": "starting", "machine": {}, "countdown_remaining": None, "units": []}
        m = self.last.machine
        remaining = None
        if self.stages.countdown_until is not None:
            remaining = round(max(self.stages.countdown_until - self.now, 0.0), 1)
        units = []
        for key, u in sorted(self.last.units.items(), key=lambda kv: (-kv[1].footprint, kv[0])):
            f = self.stages.frozen.get(key)
            units.append(
                {
                    "key": key,
                    "class": getattr(u.cls, "name", ""),
                    "display": self.names.get(key) or {"name": key, "detail": "", "icon": ""},
                    "bytes": u.footprint,
                    "frozen": f is not None,
                    "frozen_age": round(self.now - f.since, 1) if f else None,
                    "frozen_reason": f.reason if f else None,
                    "stage": _unit_stage(key, self.reasons, self.high),
                    "reasons": list(self.reasons.get(key, [])),
                }
            )
        return {
            "event": "state",
            "stage": self._stage(),
            "machine": {
                "total": m.total,
                "avail": m.avail,
                "swap_total": m.swap_total,
                "swap_free": m.swap_free,
                "psi_full_avg10": m.psi_full_avg10,
                "fall_gb_per_min": m.fall_gb_per_min,
                "draining": m.draining,
            },
            "countdown_remaining": remaining,
            "units": units,
        }

    def _status_line(self, sample):
        m = sample.machine
        pct = m.avail * 100 / m.total if m.total else 0.0
        swap_pct = m.swap_free * 100 / m.swap_total if m.swap_total else 100.0
        ranked = sorted(sample.units.values(), key=lambda u: -u.footprint)[:4]
        tops = " ".join(f"{u.key.rsplit('/', 1)[-1]}={u.footprint / GB:.1f}G" for u in ranked)
        return (
            f"status avail={m.avail / GB:.1f}G ({pct:.0f}%) swapfree={m.swap_free / GB:.1f}G ({swap_pct:.0f}%) "
            f"psi_full10={m.psi_full_avg10:.1f} fall={m.fall_gb_per_min:.1f}G/min draining={'yes' if m.draining else 'no'} "
            f"units={len(sample.units)} frozen={len(self.stages.frozen)} stage={self._stage()} {tops}"
        )

    # -- requests ------------------------------------------------------------------------
    def request(self, req, alive=lambda: True):
        """Any thread: queue the request for the tick thread and return its reply. A client
        that gives up, or whose connection is gone (`alive()` False — the CLI's own timeout
        is shorter than ours), abandons the item, so it is never applied later."""
        item = _Request(req)
        self.requests.put(item)
        deadline = time.monotonic() + REQUEST_TIMEOUT_S
        while not item.done.wait(0.25):
            if time.monotonic() < deadline and alive():
                continue
            with item.lock:
                if item.started:  # the tick thread is on it right now: its reply is the truth
                    break
                item.abandoned = True
                return {"ok": False, "error": "daemon busy"}
        item.done.wait()
        return item.reply

    def serve_requests(self, timeout):
        """Tick thread: serve queued requests for up to `timeout` s (the gap between ticks)."""
        deadline = time.monotonic() + timeout
        while not self.stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                item = self.requests.get(timeout=remaining)
            except queue.Empty:
                return
            with item.lock:
                if item.abandoned:
                    self.log(f"request {item.req!r}: abandoned by its client, not applied", syslog.LOG_WARNING)
                    continue
                item.started = True
            try:
                item.reply = self.handle(item.req)
            except Exception as e:  # a request must never stop the loop
                self.log(f"request {item.req!r}: {e.__class__.__name__}: {e}", syslog.LOG_ERR)
                item.reply = {"ok": False, "error": "internal error"}
            finally:
                if item.reply is None:  # a BaseException: the waiting client must still wake
                    item.reply = {"ok": False, "error": "internal error"}
                item.done.set()

    def handle(self, req):
        """Tick thread only (Stages is single-threaded): apply one request, reply."""
        if not isinstance(req, dict):
            return {"ok": False, "error": "bad request"}
        kind = req.get("req")
        units = self.last.units if self.last is not None else {}
        if kind == "status":
            return {"ok": True, **self.state()}
        if kind == "resume":
            key = req.get("unit")
            f = self.stages.resume(key)
            if f is None:
                return {"ok": False, "error": "not frozen" if key in units else "unknown unit"}
            ok = self._thaw(Event("thaw", key=key, reason="resumed", frozen=f))
            self.stages.commit()
            self._broadcast_state()
            if not ok:
                return {"ok": False, "unit": key, "error": f"thaw failed: {key} is still frozen"}
            return {"ok": True, "unit": key}
        if kind == "resume-all":
            records = self.stages.resume_all()
            thawed, failed = [], []
            for f in records:
                ok = self._thaw(Event("thaw", key=f.key, reason="resumed", frozen=f), save=False)
                (thawed if ok else failed).append(f.key)
            if failed:
                self.stages.save()
            self.stages.commit()
            self._broadcast_state()
            if failed:
                return {"ok": False, "units": thawed, "failed": failed, "error": f"thaw failed: {', '.join(failed)}"}
            return {"ok": True, "units": thawed}
        if kind == "kill":
            key = req.get("unit")
            u = units.get(key)
            if u is None:
                return {"ok": False, "error": "unknown unit"}
            pids, error = self._kill_unit(u)
            if error is not None:
                return {"ok": False, "unit": key, "error": error}
            return {"ok": True, "unit": key, "pids": pids}
        if kind == "cancel-countdown":
            cancelled = self.stages.cancel_countdown()
            if cancelled:
                self.log("countdown cancelled by request: frozen units stay until resumed")
                self._broadcast_state()
            return {"ok": True, "cancelled": cancelled}
        if kind == "test":
            return self._test()
        return {"ok": False, "error": "unknown request"}

    def _test(self):
        """A 64 MB scope the daemon starts, samples as class `test`, freezes and lists: the
        dialog path with no memory pressure."""
        unit = f"memguard-test-{int(time.time())}"
        argv = ["systemd-run", "--scope", "--unit", unit, "--slice", TEST_SLICE, "python3", "-c", TEST_PROGRAM]
        self.runner.run_bg(argv, f"test scope {unit}", None, None, lambda r: None, timeout_s=700)
        rel = f"{TEST_SLICE_PATH}/{unit}.scope"
        path = os.path.join(self.cg_root, rel)
        deadline = time.monotonic() + self.wait_s
        while not (read_file(os.path.join(path, "cgroup.procs")) or "").strip():
            if time.monotonic() > deadline:
                return {"ok": False, "error": f"test scope {rel} did not appear (is systemd-run available?)"}
            time.sleep(0.05)
        now = time.monotonic()  # the tick thread's clock: the record's `since` is fresh, not the last tick's
        sample = self.sampler.sample(now)
        self.last, self.now = sample, now
        self.names.update(
            {k: resolve_display(u, self.display, now=now, cg_root=self.cg_root) for k, u in sample.units.items()}
        )
        u = sample.units.get(rel)
        if u is None:
            return {"ok": False, "error": f"test scope {rel} is not matched by the policy"}
        ev = self.stages.freeze_unit(now, u, "memguard test")
        if ev is None:
            return {"ok": False, "error": f"test scope {rel} could not be frozen"}
        if self._freeze(ev) is None:
            self.stages.save()
            return {"ok": False, "error": f"test scope {rel} could not be frozen (see the log)"}
        self._broadcast_state()
        return {"ok": True, "unit": rel}

    # -- main loop -----------------------------------------------------------------------
    def _signals(self):
        if threading.current_thread() is not threading.main_thread():
            return

        def hup(signum, frame):
            self.reload_wanted = True

        def term(signum, frame):
            self.stop.set()

        for sig, handler in ((signal.SIGHUP, hup), (signal.SIGTERM, term), (signal.SIGINT, term)):
            self.old_handlers[sig] = signal.signal(sig, handler)

    def start(self):
        """Take the single-instance lock, pin memory, re-apply the persisted frozen set, watch
        the policy, open the socket."""
        self.lock_fd = daemon_lock(self.state_dir)
        if os.geteuid() == 0:
            lock_memory(self.log)
        self.log(
            f"start uid={os.geteuid()} interval={self.interval_s}s log={getattr(self.log, 'path', '-')} "
            f"policy={', '.join(self.policy_dirs)} classes={len(self.policy.classes) - 1} state={self.state_dir}"
        )
        loaded = self.stages.load()
        if loaded.error:
            self.log(f"frozen set unreadable: {loaded.error}", syslog.LOG_ERR)
        for f in loaded.stale:
            self.log(f"frozen set: {f.key} is gone, dropped")
        for f in loaded:
            self.names.setdefault(f.key, {"name": f.key, "detail": "", "icon": ""})
            if self._freeze(Event("freeze", key=f.key, reason=f"re-applied: {f.reason}")) is None:
                self.stages.save()
        failed = False
        for f in loaded.thaw:
            e = Event("thaw", key=f.key, reason="resumed (finishing after restart)", frozen=f)
            failed |= not self._thaw(e, save=False)
        if failed:
            self.stages.save()
        self.stages.commit()
        self._signals()
        self.watch_policy()
        if self.server is not None:
            self.server.start()

    def run(self, ticks=None):
        self.start()
        ready = False
        n = 0
        while not self.stop.is_set():
            t0 = time.monotonic()
            ok = True
            try:
                self.tick()
            except Exception as e:  # a sampling bug must never stop the watchdog
                ok = False
                self.log(f"tick error {e.__class__.__name__}: {e}", syslog.LOG_ERR)
            if ok and not ready:
                ready = True
                self.sd_notify("READY=1")
            self.sd_notify("WATCHDOG=1")
            n += 1
            if ticks is not None and n >= ticks:
                return
            self.serve_requests(max(0.2, self.interval_s - (time.monotonic() - t0)))

    def close(self):
        self.stop.set()
        if self.server is not None and self.lock_fd is not None:
            # without the lock this daemon never bound the socket: it is another daemon's
            self.server.close()
        if self.watch is not None:
            self.watch.close()
        for sig, handler in self.old_handlers.items():
            signal.signal(sig, handler)
        self.old_handlers = {}
        self.display.pool.shutdown(wait=False)
        if self.lock_fd is not None:
            os.close(self.lock_fd)  # releases the flock
            self.lock_fd = None
        if self.own_log:
            self.log.close()


# ----------------------------------------------------------------------------- CLI
def cli_path():
    """The user CLI next to this daemon: /usr/local/sbin/memguard -> /usr/local/bin/memguard."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin", "memguard")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    # Ubuntu's PATH lists /usr/local/sbin before /usr/local/bin, so a shell's `memguard status`
    # reaches this daemon. The daemon takes flags only: a leading verb is the user's CLI call.
    cli = cli_path()
    if argv and not argv[0].startswith("-") and os.path.exists(cli):
        os.execv(cli, [cli, *argv])
    p = argparse.ArgumentParser(description="memguard daemon: memory-pressure guard (root)")
    p.add_argument("--config", default=CONFIG_PATH, help="memguard.toml (default: %(default)s)")
    p.add_argument(
        "--policy-dir",
        action="append",
        default=None,
        help="policy.d directory, repeatable (default: /etc/memguard/policy.d)",
    )
    p.add_argument("--sock", default=SOCK, help="socket path (default: %(default)s)")
    p.add_argument("--state-dir", default=STATE_DIR, help="frozen.json / swap-drain.json directory")
    p.add_argument("--cg-root", default="/sys/fs/cgroup")
    p.add_argument("--proc-root", default="/proc")
    p.add_argument("--log", default=None, help="log file (default: [daemon] log of the config)")
    p.add_argument("--once", action="store_true", help="one tick, print the state JSON, exit")
    if not argv and os.geteuid() != 0:
        # a bare `memguard` from a user shell is a CLI slip, not a daemon start
        p.print_usage(sys.stderr)
        print("memguard: the daemon runs as root (memguard.service); as a user: memguard status | frozen | "
              "resume <unit>|all | kill <unit> | test | swap drain", file=sys.stderr)  # fmt: skip
        return 2
    args = p.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        print(f"memguard: {e}", file=sys.stderr)
        return 2
    log = Log(args.log or cfg["daemon"]["log"], echo=None if not args.once else False)
    daemon = Daemon(
        cfg,
        args.policy_dir or POLICY_DIRS,
        cg_root=args.cg_root,
        proc_root=args.proc_root,
        log=log,
        state_dir=args.state_dir,
        sock=None if args.once else args.sock,
    )
    try:
        if args.once:
            daemon.observe()
            print(json.dumps(daemon.state(), indent=1))
            return 0
        daemon.run()
        log("stop")
        return 0
    except DaemonLockHeld as e:
        print(f"memguard: {e}", file=sys.stderr)
        return 1
    finally:
        daemon.close()
        log.close()


if __name__ == "__main__":
    sys.exit(main())
