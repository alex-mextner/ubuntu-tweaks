#!/usr/bin/env python3
# installed by ubuntu-tweaks/memguard -> /usr/local/lib/memguard/memguard_actions.py
"""memguard actions: what the daemon does once the engine has decided.

Freeze, thaw and kill go through `Cgroup`. A cgroup unit is frozen by writing `1` to its
`cgroup.freeze` and killed through literal pids; a tree unit gets SIGSTOP/SIGCONT per pid.
R5: no process is ever found by name or pattern — the only pids that reach `os.kill` are the
unit's own list (read from `cgroup.procs` or the /proc snapshot by the sampler) or the heavy
child `heavy_children` picked out of that list; `_signal` is the single call site. R4: the
automatic `critical → kill` policy action (`kill`) targets the unit's heaviest non-leader,
non-protected child (killing the leader loses the whole unit's work); `cgroup.kill` is used
only for an orphan scope, one with no leader started from outside and no protected pid,
where there is nothing to spare. A user's Quit / `memguard kill <unit>` (`kill_unit`) is
the whole unit, leader included, behind the same membership and identity checks.

`Runner` runs hooks off the sampling thread (mem-sentinel `run_bg`, agent-tools#889: output
captured bounded to `cap` bytes, a wedged hook is killed at `timeout_s`), as the unit's user
with its PATH and HOME when the daemon runs as root (`user_argv`, mem-sentinel 329-332).
`hook_payload` is the schema-1 JSON of docs/specs/memguard.md § Policy model, the public
interface of `notify.exec` hooks; `Notifier.notify` delivers it (or `notify-send` with the
desktop env borrowed from a user process, `find_desktop_env`) and records whether the hook
had a channel (rc 0). `resolve_display` names a unit for the dialog: builtin `desktop-app`
(scope name → app id → `.desktop` Name/Icon), `cgroup-name`, or an `exec` command fed the
unit JSON; both lookups run off-thread through `DisplayCache` (the command with a 2 s
timeout, results cached 15 s per unit, a failure keeps the cached name), so a wedged
resolver or a stalled home directory never holds a tick. Stdlib only.
"""

import json
import os
import pwd
import random
import re
import selectors
import shlex
import signal
import subprocess
import syslog
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass

from memguard_config import DEFAULTS
from memguard_engine import DRAIN_NOTE, _cgroup_id, _pid_start, heavy_children, steer_text
from memguard_sample import GB, read_file, read_proc

SCHEMA = 1
DISPLAY_TIMEOUT_S = 2.0
DISPLAY_CACHE_S = 15.0
DISPLAY_JITTER_S = 5.0  # an entry lives 15-20 s, so names resolved together do not all expire together
DISPLAY_PARALLEL = 4  # resolvers running at once across all units
REAP_TIMEOUT_S = 5.0  # how long a killed hook may take to be reaped before the runner gives up on it
TRUNCATED = "…[truncated]"
FALLBACK_ICON = "application-x-executable"
TRUSTED_EXEC_DIR = "/usr/local/libexec/memguard/"  # the module's own resolvers: run as the daemon


def trusted_exec(command):
    """Whether a policy `exec` (a string or argv) is one of the module's shipped commands:
    an absolute, normalised path under TRUSTED_EXEC_DIR. Only those may run as root."""
    if isinstance(command, str):
        try:
            command = shlex.split(command)
        except ValueError:
            return False
    if not command:
        return False
    path = command[0]
    return path.startswith(TRUSTED_EXEC_DIR) and os.path.normpath(path) == path


APP_SCOPE_RES = (re.compile(r"^app-gnome-(.+)-\d+\.scope$"), re.compile(r"^app-flatpak-(.+)-\d+\.scope$"))
SNAP_SCOPE_RE = re.compile(r"^snap\.([^.]+)\.")
SYSTEMD_ESCAPE_RE = re.compile(r"\\x([0-9a-fA-F]{2})")


class ProtectedUnit(Exception):
    """An action was asked of a unit whose class is `protect = true`."""


# ----------------------------------------------------------------------------- freeze / kill
def _protected(unit):
    return bool(getattr(getattr(unit, "cls", None), "protect", False))


def _signal(pids, sig):
    """Deliver `sig` to each literal pid; one that exited meanwhile is not an error."""
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def _write(path, value):
    """Write `value` to a cgroup control file as root, without following a symlink at the
    last step and only when the opened file is the one `path` names (st_dev/st_ino of an
    lstat): a policy-steered path cannot be turned into a write anywhere else."""
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        opened, expected = os.fstat(fd), os.lstat(path)
        if (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino):
            raise OSError(f"{path}: not the file it names (replaced while opening)")
        os.ftruncate(fd, 0)
        os.write(fd, value.encode())
    finally:
        os.close(fd)


class Cgroup:
    """The action paths. `freeze`/`thaw` take a sampled Unit or a persisted `Frozen` record
    and act only on what the record still names: a tree's `starts` are checked per pid (a
    pid recycled since the record was written is never signalled), a cgroup's `cgroup_id`
    against the directory's inode (a scope recreated at the same path is not ours). `kill`
    picks the child from the Proc snapshot, or from the unit's own /proc entries when the
    tick took no snapshot (`unit_procs`)."""

    def __init__(
        self,
        cg_root="/sys/fs/cgroup",
        kill_min_gb=DEFAULTS["warn"]["kill_min_gb"],
        proc_root="/proc",
        pid_start=None,
        cgroup_id=_cgroup_id,
    ):
        self.cg_root = cg_root
        self.kill_min = int(kill_min_gb * GB)
        self.proc_root = proc_root
        self.pid_start = pid_start or (lambda pid: _pid_start(pid, proc_root))
        self.cgroup_id = cgroup_id

    def _is_cgroup(self, target):
        kind = getattr(target, "kind", None)
        if kind is not None:
            return kind == "cgroup"
        return target.cgroup is not None

    def _live_pids(self, target):
        """The pids of a tree target that still are the processes it names: those whose
        start time equals the one recorded at freeze time. A tree is only ever stopped or
        resumed from a `Frozen` record (the engine records `starts` for exactly this); a
        sampled Unit carries none and is refused, since a pid recycled since the sample
        would get the signal and never match the record on thaw."""
        starts = getattr(target, "starts", None)
        if not starts:
            raise ValueError(f"{target.key}: a tree is frozen and thawed from its Frozen record (starts), not a Unit")
        return [pid for pid, start in zip(target.pids, starts) if self.pid_start(pid) == start]

    def _same_cgroup(self, target):
        """Whether the directory at the target's path is the cgroup the target names: a
        `Frozen` record carries the inode it saw, a sampled Unit is this tick's truth."""
        recorded = getattr(target, "cgroup_id", None)
        return recorded is None or self.cgroup_id(os.path.join(self.cg_root, target.cgroup)) == recorded

    def _apply(self, target, value, sig):
        """True when something was acted on; False when the record's cgroup is gone or
        replaced (nothing of ours to freeze or thaw)."""
        if _protected(target):
            raise ProtectedUnit(target.key)
        if self._is_cgroup(target):
            if not self._same_cgroup(target):
                return False
            _write(os.path.join(self.cg_root, target.cgroup, "cgroup.freeze"), value)
            return True
        pids = self._live_pids(target)
        _signal(pids, sig)
        return bool(pids)

    def freeze(self, target):
        return self._apply(target, "1", signal.SIGSTOP)

    def thaw(self, target):
        return self._apply(target, "0", signal.SIGCONT)

    def _orphan(self, unit, procs, protected_pids):
        """A cgroup with no leader to spare: every pid is known, none protected, and each is
        parented inside the cgroup — or, in a `.scope` only, by pid 1: a scope is created
        around a process something else started, so pid 1 as parent means that launcher
        is gone and the process was reparented. A `.service` main process is started by
        pid 1 by design and keeps its leader protection."""
        inside = set(unit.pids)
        if not self._is_cgroup(unit) or not unit.pids or inside & set(protected_pids):
            return False
        known = [procs[p] for p in unit.pids if p in procs]
        reparented_ok = unit.cgroup.endswith(".scope")
        return len(known) == len(unit.pids) and all(p.ppid in inside or (reparented_ok and p.ppid == 1) for p in known)

    def _pid_cgroup(self, pid):
        text = read_file(f"{self.proc_root}/{pid}/cgroup") or ""
        return next((line.partition("::/")[2].strip() for line in text.splitlines() if "::/" in line), None)

    def _still_member(self, unit, pid, seen):
        """Whether `pid` is still the process the sample saw in this unit: the snapshot can
        be a tick old and a pid can be recycled meanwhile. A cgroup unit's pid must still
        sit in the unit's cgroup or a descendant (its `/proc/<pid>/cgroup`, as the sampler
        enumerates them; whatever runs there belongs to the unit being acted on). A tree's
        must still carry the sampled parent and comm, and — for a tree the sampler made out
        of a cgroup because a protected descendant lives inside it — still sit in the unit's
        cgroup itself: a pid that moved into a descendant may now be the protected one."""
        if self._is_cgroup(unit):
            path = self._pid_cgroup(pid)
            return path is not None and (path == unit.cgroup or path.startswith(unit.cgroup + "/"))
        now = read_proc(self.proc_root, pid)
        if now is None or (now.ppid, now.comm) != (seen.ppid, seen.comm):
            return False
        return unit.cgroup is None or self._pid_cgroup(pid) == unit.cgroup

    def still_sampled(self, unit, pid, procs):
        """Whether `pid` of a sampled `unit` is still the process the sample saw (same parent
        and command, same cgroup where one is named): the guard before a never-frozen tree is
        signalled from start times read now, which cannot tell a recycled pid by themselves."""
        seen = unit_procs(unit, procs, self.proc_root).get(pid)
        return seen is not None and self._still_member(unit, pid, seen)

    def kill(self, unit, procs, protected_pids=frozenset()):
        """SIGKILL the heaviest non-leader, non-protected child and return `[pid]`; `[]` when
        nothing below the leader is worth killing, or when that child is no longer the
        process the sample saw (gone or recycled: nothing of this unit's to kill now). An
        orphan scope (`_orphan`) has no leader to spare: `cgroup.kill`, every pid returned —
        but only while every sampled pid is still a member (a scope recreated at the same
        path since the sample is somebody else's) and something in it is worth killing."""
        if _protected(unit):
            raise ProtectedUnit(unit.key)
        procs = unit_procs(unit, procs, self.proc_root)
        if self._orphan(unit, procs, protected_pids):
            if max(procs[p].anon for p in unit.pids) < self.kill_min:
                return []
            if not all(self._still_member(unit, p, procs[p]) for p in unit.pids):
                return []
            _write(os.path.join(self.cg_root, unit.cgroup, "cgroup.kill"), "1")
            return list(unit.pids)
        rows = heavy_children(unit, procs, protected_pids, n=1)
        if not rows or rows[0][2] < self.kill_min:
            return []
        pid = rows[0][0]
        if not self._still_member(unit, pid, procs[pid]):
            return []
        _signal([pid], signal.SIGKILL)
        return [pid]

    def kill_unit(self, unit, procs, protected_pids=frozenset(), starts=None):
        """The user's Quit / `memguard kill <unit>` or an unheeded finding: SIGKILL the whole unit,
        leader included, and return the pids it covered. A cgroup unit goes through `cgroup.kill`
        when the directory is still the sampled cgroup and its sampled pids that still exist all
        still sit in it (a pid that left the cgroup is not ours: `[]`); a pid that exited since the
        sample is no reason to refuse — a busy scope always loses some — but a unit none of whose
        pids is left there is `[]`, nothing of ours is in that directory now. One holding a
        protected pid is never `cgroup.kill`ed: every other member is signalled by literal pid. A
        tree is signalled pid by pid against `starts` (its Frozen record's start times: a recycled
        pid is not ours); without them it is refused, as freeze/thaw are."""
        if _protected(unit):
            raise ProtectedUnit(unit.key)
        if not self._is_cgroup(unit):
            if not starts:
                raise ValueError(f"{unit.key}: a tree is killed from its Frozen record (starts), not a Unit")
            pids = [pid for pid, start in zip(unit.pids, starts) if self.pid_start(pid) == start]
            _signal(pids, signal.SIGKILL)
            return pids
        if not unit.pids or not self._same_cgroup(unit):
            return []
        procs = unit_procs(unit, procs, self.proc_root)
        members = []
        for p in unit.pids:
            path = self._pid_cgroup(p)
            if path is None:  # exited since the sample
                continue
            if not self._still_member(unit, p, procs.get(p)):
                return []
            members.append(p)
        if not members:
            return []
        if set(members) & set(protected_pids):
            pids = [p for p in members if p not in protected_pids]
            _signal(pids, signal.SIGKILL)
            return pids
        _write(os.path.join(self.cg_root, unit.cgroup, "cgroup.kill"), "1")
        return members


# ----------------------------------------------------------------------------- hook JSON
def unit_procs(unit, procs, proc_root="/proc"):
    """The Proc map a unit's actions work from: the tick's snapshot, or — when the sampler
    took none (`procs` None: no tree class asked for one) — the unit's own pids read from
    /proc, never all of it."""
    if procs is not None:
        return procs
    out = {}
    for pid in unit.pids:
        p = read_proc(proc_root, pid)
        if p is not None:
            out[pid] = p
    return out


def unit_top(unit, procs, protected_pids, kill_min_gb, proc_root="/proc", n=3):
    """The unit's top-n (pid, comm, anon) kill candidates: heavy non-leader children at or
    above `kill_min_gb` (below that a child is not worth naming)."""
    floor = int(kill_min_gb * GB)
    return [
        row for row in heavy_children(unit, unit_procs(unit, procs, proc_root), protected_pids, n) if row[2] >= floor
    ]


def unit_json(unit, cg_root="/sys/fs/cgroup"):
    """The unit half of the hook JSON: what a display `exec` command gets on stdin."""
    return {
        "schema": SCHEMA,
        "class": unit.cls.name,
        "unit": unit.key,
        "cgroup": os.path.join(cg_root, unit.cgroup) if unit.cgroup else None,
        "pids": list(unit.pids),
        "leader": unit.leader,
        "footprint": unit.footprint,
    }


def hook_payload(stage, unit, growth, top, machine, reasons, nth, cg_root="/sys/fs/cgroup", extra=None):
    """The schema-1 hook JSON (spec § Policy model). `top` is `unit_top`'s list; `reasons` the
    engine's list for the unit — while a swap drain runs it ends with DRAIN_NOTE (R1). `extra`
    adds the keys of one stage (`killed`: `killed_pids`, `grace_s`)."""
    reasons = list(reasons)
    if machine.draining and (not reasons or reasons[-1] != DRAIN_NOTE):
        reasons.append(DRAIN_NOTE)
    swap_pct = round(100.0 * machine.swap_free / machine.swap_total, 1) if machine.swap_total > 0 else 0.0
    payload = unit_json(unit, cg_root)
    payload.update(
        {
            "stage": stage,
            "growth_30s": int(growth),
            "top": [{"pid": pid, "comm": comm, "anon": anon} for pid, comm, anon in top],
            "machine": {
                "total": machine.total,
                "avail": machine.avail,
                "fall_per_min": int(machine.fall_gb_per_min * GB),
                "swap_free_pct": swap_pct,
                "psi_full_avg10": machine.psi_full_avg10,
            },
            "draining": bool(machine.draining),
            "reasons": reasons,
            "nth": nth,
        }
    )
    payload.update(extra or {})
    return payload


# ----------------------------------------------------------------------------- running hooks
@dataclass
class RunResult:
    rc: int  # the exit status; -1 when the command could not run or was killed at the timeout
    out: str  # stdout ⧺ stderr for the log, each stream at most `cap` bytes plus the truncation mark
    stdout: str = ""  # stdout alone, for a command whose output is parsed (the display resolvers)


def user_argv(uid, argv, extra_env=None):
    """`argv` run as `uid` with that user's PATH and HOME (mem-sentinel 329-332); `extra_env`
    (the borrowed desktop env) goes into the same `env` so `runuser` cannot drop it."""
    pw = pwd.getpwuid(uid)
    home = pw.pw_dir
    env = [f"PATH={home}/.local/bin:{home}/.bun/bin:/usr/local/bin:/usr/bin:/bin", f"HOME={home}"]
    env += [f"{k}={v}" for k, v in (extra_env or {}).items()]
    return ["runuser", "-u", pw.pw_name, "--", "env", *env, *argv]


def find_desktop_env(uid, proc_root="/proc", run_dir="/run/user", pids=()):
    """The env `notify-send` needs to reach the user's session (mem-sentinel 564-587): the
    session bus at /run/user/<uid>/bus, DISPLAY / WAYLAND_DISPLAY / XDG_RUNTIME_DIR borrowed
    from a process of the user — the unit's own `pids` first (an app scope's processes carry
    the display), the rest of /proc only when they do not. {} when the user has no session
    bus."""
    bus = os.path.join(run_dir, str(uid), "bus")
    if not os.path.exists(bus):
        return {}
    env = {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus}"}

    def candidates():
        yield from map(str, pids)
        yield from (name for name in os.listdir(proc_root) if name.isdigit())

    for name in candidates():
        try:
            if os.stat(os.path.join(proc_root, name)).st_uid != uid:
                continue
            with open(os.path.join(proc_root, name, "environ"), "rb") as f:
                for kv in f.read().split(b"\0"):
                    if kv.startswith((b"DISPLAY=", b"WAYLAND_DISPLAY=", b"XDG_RUNTIME_DIR=")):
                        k, _, v = kv.decode(errors="replace").partition("=")
                        env.setdefault(k, v)
            if "DISPLAY" in env or "WAYLAND_DISPLAY" in env:
                break
        except OSError:
            continue
    return env


class DesktopEnvCache:
    """`find_desktop_env` per uid, remembered for `ttl_s` (a session's display does not move;
    a user who logs in later is seen at the next expiry), so a tick that notifies many units
    of one user walks /proc once at most."""

    def __init__(self, proc_root="/proc", run_dir="/run/user", ttl_s=60.0):
        self.proc_root = proc_root
        self.run_dir = run_dir
        self.ttl_s = ttl_s
        self.entries = {}  # uid -> (stamp, env)

    def get(self, uid, pids=(), now=None):
        now = time.monotonic() if now is None else now
        entry = self.entries.get(uid)
        if entry is not None and now - entry[0] < self.ttl_s:
            return entry[1]
        env = find_desktop_env(uid, self.proc_root, self.run_dir, pids)
        self.entries[uid] = (now, env)
        return env


def _feed(stream, data):
    try:
        stream.write(data)
        stream.close()
    except (BrokenPipeError, OSError):
        pass


class _Bounded:
    """The first `cap` (+1, to tell truncation) bytes of a stream and how many went by."""

    def __init__(self, cap):
        self.cap = cap
        self.buf = bytearray()
        self.total = 0

    def add(self, chunk):
        self.total += len(chunk)
        if len(self.buf) <= self.cap:
            self.buf += chunk[: self.cap + 1 - len(self.buf)]

    @property
    def text(self):
        if self.total > self.cap:
            return self.buf[: self.cap].decode(errors="replace") + TRUNCATED
        return self.buf.decode(errors="replace")


def _read_bounded(streams, cap, deadline):
    """({stream: _Bounded}, timed out): what the child wrote to each stream until EOF or
    `deadline`; a wedged child never holds the reader."""
    out = {s: _Bounded(cap) for s in streams}
    with selectors.DefaultSelector() as sel:
        for s in streams:
            sel.register(s, selectors.EVENT_READ)
        open_streams = set(streams)
        while open_streams:
            left = deadline - time.monotonic()
            ready = sel.select(left) if left > 0 else []
            if not ready:
                return out, True
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if chunk:
                    out[key.fileobj].add(chunk)
                else:
                    sel.unregister(key.fileobj)
                    open_streams.discard(key.fileobj)
    return out, False


class Runner:
    """Runs hooks and commands. `root` says whether commands for a uid are wrapped with
    `runuser` (the daemon runs as root; tests and a dev run do not). A notify hook runs as
    the unit's uid (`uid`); a display resolver runs as the daemon (`uid=None`): it is the
    policy's own command, and a container's uid has neither a host account nor the docker
    socket."""

    def __init__(self, log, timeout_s=40, cap=4096, root=None):
        self.log = log
        self.timeout_s = timeout_s
        self.cap = cap
        self.root = os.geteuid() == 0 if root is None else root

    def command(self, argv, uid, extra_env):
        if self.root and uid is not None:
            return user_argv(uid, argv, extra_env)
        return list(argv)

    def run(self, argv, what, stdin, uid, extra_env=None, timeout_s=None, cls=None):
        """Synchronous: the result, never an exception (a command that cannot start, a uid
        with no account, or a command that outlives the timeout and is killed is a result
        with rc -1). `argv` may be a policy `exec` string, split like a shell would. `cls`
        is the policy class the command comes from: a user-tier class (~/.config) runs
        only as the uid that owns its file, since it can match any user's unit."""
        timeout_s = self.timeout_s if timeout_s is None else timeout_s
        if isinstance(argv, str):
            try:
                argv = shlex.split(argv)
            except ValueError as e:
                return RunResult(-1, f"bad command {argv!r}: {e}")
        if not argv:
            return RunResult(-1, "bad command: empty")
        if uid == 0 and not trusted_exec(argv):
            # a policy class may match a root-owned unit (a vanished leader samples as uid 0,
            # too); a user-writable policy's command must never gain root through it
            return RunResult(-1, f"refusing to run {argv[0]!r} as root: not a shipped memguard command")
        if cls is not None and getattr(cls, "tier", "system") == "user" and uid is not None and uid != cls.owner_uid:
            # a ~/.config policy can match any user's unit; its command is the owner's alone
            return RunResult(
                -1,
                f"refusing to run {argv[0]!r} as uid {uid}: user policy class {cls.name!r} is owned by uid {cls.owner_uid}",
            )
        try:
            cmd = self.command(argv, uid, extra_env)
        except KeyError:
            return RunResult(-1, f"uid {uid} has no account on this host")
        env = {**os.environ, **extra_env} if extra_env and not self.root else None
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                start_new_session=True,  # the timeout kills the hook's whole session, runuser's child included
            )
        except (OSError, ValueError) as e:  # ValueError: a NUL byte in an argument
            return RunResult(-1, f"{e.__class__.__name__}: {e}")
        if stdin is not None:
            threading.Thread(target=_feed, args=(proc.stdin, stdin), daemon=True).start()
        deadline = time.monotonic() + timeout_s
        stdout = stderr = ""
        try:
            streams, timed_out = _read_bounded((proc.stdout, proc.stderr), self.cap, deadline)
            stdout, stderr = streams[proc.stdout].text, streams[proc.stderr].text
            if not timed_out:
                rc = proc.wait(timeout=max(deadline - time.monotonic(), 0.0))
                return RunResult(rc, stdout + stderr, stdout)
        except (subprocess.TimeoutExpired, OSError):  # OSError: a pipe read failed; treat as wedged
            pass
        finally:
            proc.stdout.close()
            proc.stderr.close()
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # the session we started, never a pid found by name
        except ProcessLookupError:
            pass
        note = f"timeout after {timeout_s:g} s (killed)"
        try:
            proc.wait(timeout=REAP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            note += " — still not reaped (uninterruptible?)"
        text = stdout + stderr
        return RunResult(-1, f"{text}\n{note}" if text else note, stdout)

    def run_logged(self, argv, what, stdin, uid, extra_env=None, timeout_s=None, cls=None):
        """`run`, with the result written to the log as `<what>: rc=N <output>`."""
        r = self.run(argv, what, stdin, uid, extra_env, timeout_s, cls=cls)
        text = r.out.strip().replace("\n", " | ")
        if len(text) > self.cap:  # stdout and stderr are each bounded; the log line is too
            text = text[: self.cap] + TRUNCATED
        self.log(f"{what}: rc={r.rc} {text}", syslog.LOG_INFO if r.rc == 0 else syslog.LOG_WARNING)
        return r

    def run_bg(self, argv, what, stdin, uid, on_done, extra_env=None, timeout_s=None, cls=None):
        """Off-thread: the sampling loop never waits on a hook. `on_done(RunResult)` runs on
        the worker thread after the result is logged; returns the thread."""

        def work():
            on_done(self.run_logged(argv, what, stdin, uid, extra_env, timeout_s, cls=cls))

        t = threading.Thread(target=work, name=f"memguard-{what}", daemon=True)
        t.start()
        return t


# ----------------------------------------------------------------------------- notify
@dataclass
class NotifyResult:
    rc: int
    channel: bool  # the hook reached someone (rc 0); False is "no channel" (spec 2026-10-13)
    out: str


def _drop_gone(mapping, live_keys):
    for key in [k for k in mapping if k not in live_keys]:
        del mapping[key]


class Notifier:
    """Delivers a stage's `notify` action: the class's `exec` hook with the payload on stdin,
    or `notify-send` to the unit user's desktop. `results[unit key]` is the last delivery
    the daemon asked for, written by the hook's thread under `lock`; a hook whose unit left
    (`drop_gone(sample.units)`, each tick) or was superseded by a newer delivery for the
    same key publishes nothing, so a key reused by a new unit never shows an old hook's
    channel."""

    def __init__(self, runner):
        self.runner = runner
        self.results = {}
        self.pending = {}  # key -> token of the delivery whose result is wanted
        self.ids = {}  # key -> (id, session) of the unit's live default notice; session = _session(env)
        self.lock = threading.Lock()

    def result(self, key):
        with self.lock:
            return self.results.get(key)

    def drop_gone(self, live_keys):
        with self.lock:
            _drop_gone(self.results, live_keys)
            _drop_gone(self.pending, live_keys)

    def forget(self, key):
        """The unit under `key` exited: a hook still running for it publishes nothing, and a
        new unit at the same key never sees its channel result or notice id."""
        with self.lock:
            self.results.pop(key, None)
            self.pending.pop(key, None)
            self.ids.pop(key, None)

    def notify(self, unit, payload, action, desktop_env, name=None):
        """Delivers one stage's notice. `warn`/`high` deliveries publish a channel result (no
        channel at `high` freezes the unit); `killed` and `resolved` only tell, whatever the hook
        answers. The default (no `exec`) desktop notice carries `-p` so its id is kept, and a later
        one for the same unit replaces it (`-r <id>`) instead of stacking."""
        key = unit.key
        token = object()
        stage = payload.get("stage")
        records = stage not in ("killed", "resolved")
        default = not action.exec
        session = _session(desktop_env)

        def on_done(r):
            with self.lock:
                if records and self.pending.get(key) is token:
                    shown = r.stdout.strip()
                    if default and r.rc == 0 and shown.isdigit() and stage in ("warn", "high"):
                        self.ids[key] = (int(shown), session)
                    self.results[key] = NotifyResult(r.rc, r.rc == 0, r.out)
                    del self.pending[key]

        if action.exec:
            argv, stdin, extra_env = action.exec, json.dumps(payload).encode(), None
        else:
            title = name or scope_name(unit.key)
            urgency = "normal"
            if stage == "killed":
                title, urgency = f"{title} — stopped", "critical"
                body = (
                    f"Still over its limits after {_duration(payload.get('grace_s', 0))}: "
                    f"{'; '.join(payload['reasons'])}. {len(payload.get('killed_pids', []))} processes stopped."
                )
            else:
                if payload.get("nth", 1) > 1:
                    title = f"{title} — warning #{payload['nth']}"
                body = steer_text(payload["reasons"], payload["draining"])
            argv = ["notify-send", "-p", "-u", urgency, "-a", "memguard"]
            with self.lock:
                shown = self.ids.pop(key, None) if stage == "killed" else self.ids.get(key)
            if shown is not None and shown[1] == session:  # an id from another session is another app's
                argv += ["-r", str(shown[0])]
            argv += [title, body]
            stdin, extra_env = None, desktop_env
        if records:
            with self.lock:
                self.pending[key] = token
        return self.runner.run_bg(argv, f"notify {key}", stdin, unit.uid, on_done, extra_env=extra_env, cls=unit.cls)

    def clear(self, unit, desktop_env):
        """Closes the unit's live default desktop notice (its finding resolved or the unit left);
        the thread, or None when there is none."""
        with self.lock:
            shown = self.ids.pop(unit.key, None)
        if shown is None or shown[1] != _session(desktop_env):
            return None
        argv = [
            "gdbus", "call", "--session", "--dest", "org.freedesktop.Notifications",
            "--object-path", "/org/freedesktop/Notifications",
            "--method", "org.freedesktop.Notifications.CloseNotification", str(shown[0]),
        ]  # fmt: skip
        return self.runner.run_bg(
            argv, f"close notice {unit.key}", None, unit.uid, lambda r: None, extra_env=desktop_env, cls=unit.cls
        )


def _session(desktop_env):
    """Which desktop session a notice id belongs to: the borrowed display env. The server numbers
    its notices afresh when a session restarts, so an id kept from another one could replace or
    close an unrelated application's notice."""
    return tuple(sorted((desktop_env or {}).items()))


def _duration(seconds):
    return f"{seconds / 60:g} min" if seconds >= 60 else f"{seconds:g} s"


# ----------------------------------------------------------------------------- display
def scope_name(key):
    name = key.rsplit("/", 1)[-1]
    return name[: -len(".scope")] if name.endswith(".scope") else name


def desktop_app_id(scope):
    """The app id of a desktop scope name: `app-gnome-<id>-<pid>.scope`,
    `app-flatpak-<id>-<pid>.scope` or `snap.<name>.<app>…`; None for any other scope, and
    for an id that unescapes to something no `.desktop` file name can be (a `/`, a control
    character): a user can name a delegated sub-cgroup anything, and that name must not
    become a path."""
    app_id = None
    for rx in APP_SCOPE_RES:
        m = rx.match(scope)
        if m:
            app_id = SYSTEMD_ESCAPE_RE.sub(lambda e: chr(int(e.group(1), 16)), m.group(1))
    if app_id is None:
        m = SNAP_SCOPE_RE.match(scope)
        app_id = m.group(1) if m else None
    if app_id is None or "/" in app_id or any(ord(c) < 0x20 or c == "\x7f" for c in app_id):
        return None
    return app_id


def _desktop_entry(app_id, desktop_dirs):
    """(Name, Icon) of the first `<id>.desktop` (or snap `<id>_<id>.desktop`) found."""
    for d in desktop_dirs:
        for file in (f"{app_id}.desktop", f"{app_id}_{app_id}.desktop"):
            try:
                with open(os.path.join(d, file), encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
            except (OSError, ValueError):  # ValueError: a name no file system accepts
                continue
            name = icon = None
            in_entry = False
            for line in lines:
                if line.startswith("["):
                    in_entry = line.strip() == "[Desktop Entry]"
                elif in_entry and name is None and line.startswith("Name="):
                    name = line[5:].strip()
                elif in_entry and icon is None and line.startswith("Icon="):
                    icon = line[5:].strip()
            return name, icon
    return None, None


def default_desktop_dirs(uid):
    try:
        home = pwd.getpwuid(uid).pw_dir
    except KeyError:
        home = None
    dirs = [os.path.join(home, ".local/share/applications")] if home else []
    return dirs + [
        "/var/lib/flatpak/exports/share/applications",
        "/var/lib/snapd/desktop/applications",
        "/usr/local/share/applications",
        "/usr/share/applications",
    ]


def _display_desktop_app(unit, desktop_dirs):
    scope = unit.key.rsplit("/", 1)[-1]
    app_id = desktop_app_id(scope)
    if app_id is None:
        return _display_cgroup_name(unit)
    name, icon = _desktop_entry(app_id, desktop_dirs if desktop_dirs is not None else default_desktop_dirs(unit.uid))
    return {"name": name or app_id, "detail": app_id, "icon": icon or FALLBACK_ICON}


def _display_cgroup_name(unit):
    return {"name": scope_name(unit.key), "detail": unit.key if unit.cgroup else "", "icon": ""}


def _parse_display(r):
    """The {name, detail, icon} a display command printed, None when it failed or printed
    anything but a JSON object with a string name."""
    if r.rc != 0:
        return None
    try:
        got = json.loads(r.stdout)
    except ValueError:
        return None
    if not isinstance(got, dict) or not isinstance(got.get("name"), str):
        return None
    return {"name": got["name"], "detail": str(got.get("detail", "")), "icon": str(got.get("icon", ""))}


class DisplayCache:
    """Per-unit display names, computed off the sampling thread on a pool of
    `DISPLAY_PARALLEL` workers (a hundred containers behind a wedged docker queue up as
    closures, never as a hundred threads or forks). A resolver (an `exec` command through
    `runner.run`, 2 s timeout; a `.desktop` lookup, which may touch a user's home) runs at
    most once per `DISPLAY_CACHE_S` per unit and never twice at once; entries expire spread
    over `DISPLAY_JITTER_S` so units named in the same tick do not all refresh in the same
    tick again. `resolve_display` answers from the cache at once (the scope name until the
    first result lands) and a failed run keeps the last good name. A job whose key was
    pruned (`drop_gone`) or superseded publishes nothing: a key reused by a new unit never
    shows the old unit's name. `join()` waits for the jobs in flight (tests)."""

    def __init__(self, runner):
        self.runner = runner
        self.entries = {}  # key -> (stamp, value)
        self.inflight = {}  # key -> token of the job whose result is wanted
        self.futures = {}  # key -> Future of that job
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=DISPLAY_PARALLEL, thread_name_prefix="memguard-display")

    def get(self, key, now):
        with self.lock:
            entry = self.entries.get(key)
        if entry is None:
            return None, False
        return entry[1], now - entry[0] < DISPLAY_CACHE_S

    def put(self, key, value, now):
        with self.lock:
            self.entries[key] = (now, value)

    def drop_gone(self, live_keys):
        with self.lock:
            _drop_gone(self.entries, live_keys)
            _drop_gone(self.inflight, live_keys)
            _drop_gone(self.futures, live_keys)

    def join(self, timeout=None):
        with self.lock:
            futures = list(self.futures.values())
        for f in futures:
            try:
                f.result(timeout)
            except FuturesTimeout:
                pass

    def refresh(self, unit, compute, now):
        """Queue one `compute() -> dict | None` job for the unit unless one is queued or
        running; None (or an exception, logged) keeps the cached name or the scope name."""
        key = unit.key
        stamp = now + random.uniform(0, DISPLAY_JITTER_S)
        token = object()

        def work():
            with self.lock:
                if self.inflight.get(key) is not token:
                    return  # pruned or superseded while queued
            value = None
            try:
                try:
                    value = compute()
                except Exception as e:  # a resolver must never take the daemon down
                    self.runner.log(f"display {key}: {e.__class__.__name__}: {e}", syslog.LOG_WARNING)
                with self.lock:
                    if self.inflight.get(key) is not token:
                        return  # the unit left (or a new one took its key) while we ran: not ours to publish
                    if value is None:
                        cached = self.entries.get(key)
                        kept = "the cached name" if cached else "the scope name"
                        self.runner.log(f"display {key}: no usable name; keeping {kept}", syslog.LOG_WARNING)
                        value = cached[1] if cached else _display_cgroup_name(unit)
                    self.entries[key] = (stamp, value)
            finally:
                with self.lock:
                    if self.inflight.get(key) is token:  # whatever happened, this job is over
                        del self.inflight[key]
                        self.futures.pop(key, None)

        with self.lock:
            if key in self.inflight:
                return
            self.inflight[key] = token
            self.futures[key] = self.pool.submit(work)


def resolve_display(unit, cache, desktop_dirs=None, now=None, cg_root="/sys/fs/cgroup"):
    """{name, detail, icon} of a unit per its class `display`, never blocking the caller:
    `cgroup-name` is computed in place; `desktop-app` and `exec` answer from `cache` (a
    `DisplayCache` over the runner) and schedule a refresh when the entry is stale or
    missing — the scope name until the first one lands."""
    display = getattr(unit.cls, "display", None) or {}
    resolver = display.get("resolver")
    now = time.monotonic() if now is None else now
    if resolver == "desktop-app":

        def compute():
            return _display_desktop_app(unit, desktop_dirs)

    elif resolver == "exec" and display.get("exec"):

        def compute():
            # the shipped resolvers (under TRUSTED_EXEC_DIR, root-owned) run as the daemon: a
            # container's uid has neither a host account nor the docker socket; anything else
            # may come from a user's ~/.config policy and runs as the unit's uid
            stdin = json.dumps(unit_json(unit, cg_root)).encode()
            uid = None if trusted_exec(display["exec"]) else unit.uid
            r = cache.runner.run_logged(
                display["exec"], f"display {unit.key}", stdin, uid, timeout_s=DISPLAY_TIMEOUT_S, cls=unit.cls
            )
            return _parse_display(r)

    else:
        return _display_cgroup_name(unit)
    value, fresh = cache.get(unit.key, now)
    if not fresh:
        cache.refresh(unit, compute, now)
    return value or _display_cgroup_name(unit)
