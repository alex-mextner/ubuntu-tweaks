#!/usr/bin/env python3
# installed by ubuntu-tweaks/memguard -> /usr/local/lib/memguard/memguard_sample.py
"""memguard sampling: what the daemon measures each tick, from /proc and the cgroup tree only.

`Sampler.sample(now)` returns the machine line (MemAvailable, swap, PSI, fall rate, swap
drain), the accounting units and the pids policy protects. Units are cgroups matched by the
policy's `match.cgroup` globs (`glob.glob(recursive=True)` under the cgroup root, deepest
matched leaf wins) measured from `memory.stat` + `memory.swap.current` — anon + shmem + swap,
never page cache (docs/specs/memguard.md "Units of accounting"; the mem-sentinel #884 incident
read `memory.current` and steered sessions holding 10 GB of reclaimable cache). Process trees
are the fallback for classes with only `comm`/`cmdline`/`uid`: a matching pid outside every
matched cgroup owns its descendants (minus nested roots and scoped pids), measured as summed
`Pss` from `smaps_rollup` plus `VmSwap`. The /proc scan runs only when such a class exists.

Per-unit rings of (ts, footprint) over `daemon.ring_s` feed `growth`; the machine ring feeds
`fall_rate` (GB/min of MemAvailable, zero inside a 256 MB dead band — spec "Learned from
mem-sentinel"). A running swapoff makes the kernel report SwapTotal = pages still on the
device and SwapFree = 0 while it swaps them in; that is detected (R1) from the drain state
file written by swap-drain (`memguard_swap.active_drain`) or from a SwapTotal below the
largest seen with SwapFree 0, and while it lasts the machine ring is keyed on
MemAvailable minus the pages left so the swap-in never reads as a fall.

Reads only; stdlib only.
"""

import glob
import os
import time
from collections import deque
from dataclasses import dataclass

from memguard_policy import UnitFacts, classify

try:
    import memguard_swap
except ImportError:  # installed without the swap-drain half: the drain state file is unreadable
    memguard_swap = None

GB = 1024**3
STATE_DIR = "/run/memguard"
FALL_DEAD_BAND = 256 * 1024**2  # |delta MemAvailable| below this is noise, not a fall
FALL_MIN_S = 8  # a slope needs this much history


# ----------------------------------------------------------------------------- readers
def read_file(path):
    """Text of a /proc or cgroup file, None when unreadable. A comm or cmdline may hold any
    byte; undecodable ones become U+FFFD so a strange process name cannot abort a tick."""
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return None


def read_meminfo(proc_root="/proc"):
    """`/proc/meminfo` as {key: bytes}."""
    out = {}
    for line in (read_file(f"{proc_root}/meminfo") or "").splitlines():
        k, _, rest = line.partition(":")
        fields = rest.split()
        if fields and fields[0].isdigit():
            out[k] = int(fields[0]) * 1024
    return out


def read_psi_full_avg10(proc_root="/proc"):
    for line in (read_file(f"{proc_root}/pressure/memory") or "").splitlines():
        if line.startswith("full"):
            for tok in line.split():
                if tok.startswith("avg10="):
                    try:
                        return float(tok[6:])
                    except ValueError:
                        return 0.0
    return 0.0


def cgroup_footprint(path):
    """Footprint of one cgroup from memory.stat: anon + shmem + swap, never page cache.

    memory.current also counts file pages (cache), which the kernel reclaims under pressure;
    a session that read 10 GB of the tree is not using 10 GB. In memory.stat, shmem is part of
    `file`, so cache = file - shmem.
    """
    stat = {}
    for line in (read_file(f"{path}/memory.stat") or "").splitlines():
        k, _, v = line.partition(" ")
        if v.strip().isdigit():
            stat[k] = int(v)
    swap_txt = (read_file(f"{path}/memory.swap.current") or "").strip()
    anon, shmem = stat.get("anon", 0), stat.get("shmem", 0)
    swap = int(swap_txt) if swap_txt.isdigit() else 0
    return dict(
        anon=anon, shmem=shmem, swap=swap, cache=max(stat.get("file", 0) - shmem, 0), footprint=anon + shmem + swap
    )


# ----------------------------------------------------------------------------- processes
@dataclass
class Proc:
    ppid: int
    comm: str
    anon: int
    cache: int
    swap: int
    uid: int


def _stat(proc_root, pid):
    """(ppid, comm) from /proc/<pid>/stat, None when the pid is gone or unreadable."""
    stat = read_file(f"{proc_root}/{pid}/stat")
    if not stat:
        return None
    lp, rp = stat.find("("), stat.rfind(")")
    try:
        return int(stat[rp + 2 :].split()[1]), stat[lp + 1 : rp]
    except (IndexError, ValueError):
        return None


def _status(proc_root, pid):
    """(uid, VmSwap bytes) from /proc/<pid>/status; (0, 0) for kernel threads and gone pids."""
    uid, swap = 0, 0
    for line in (read_file(f"{proc_root}/{pid}/status") or "").splitlines():
        if line.startswith("Uid:"):
            fields = line.split()
            if len(fields) > 1 and fields[1].isdigit():
                uid = int(fields[1])
        elif line.startswith("VmSwap:"):
            fields = line.split()
            if len(fields) > 1 and fields[1].isdigit():
                swap = int(fields[1]) * 1024
    return uid, swap


def _cmdline(proc_root, pid):
    return (read_file(f"{proc_root}/{pid}/cmdline") or "").replace("\0", " ").strip()


def read_proc(proc_root, pid, page=None):
    """The Proc of one pid (stat + statm + status), None when it is gone or unreadable.

    anon = statm resident - shared; shared is file-backed (page cache) + shmem resident pages,
    reported as cache. swap is VmSwap from status.
    """
    page = page or os.sysconf("SC_PAGE_SIZE")
    head = _stat(proc_root, pid)
    statm = read_file(f"{proc_root}/{pid}/statm")
    if not head or not statm:
        return None
    try:
        resident, shared = (int(x) for x in statm.split()[1:3])
    except (IndexError, ValueError):
        return None
    uid, swap = _status(proc_root, pid)
    return Proc(
        ppid=head[0], comm=head[1], anon=max(resident - shared, 0) * page, cache=shared * page, swap=swap, uid=uid
    )


def proc_snapshot(proc_root="/proc", page=None):
    """pid -> Proc in one pass over /proc."""
    page = page or os.sysconf("SC_PAGE_SIZE")
    procs = {}
    for name in os.listdir(proc_root):
        if name.isdigit():
            p = read_proc(proc_root, name, page)
            if p is not None:
                procs[int(name)] = p
    return procs


def tree_pss(pids, proc_root, procs):
    """Summed `Pss:` of the pids' smaps_rollup (shared pages counted once per sharer); a pid
    whose rollup cannot be read (gone, or not ours) contributes its statm anon instead."""
    total = 0
    for pid in pids:
        pss = None
        for line in (read_file(f"{proc_root}/{pid}/smaps_rollup") or "").splitlines():
            if line.startswith("Pss:"):
                fields = line.split()
                if len(fields) > 1 and fields[1].isdigit():
                    pss = int(fields[1]) * 1024
                break
        total += procs[pid].anon if pss is None else pss
    return total


def descendants(root, children, stop=frozenset()):
    """root and its process subtree; a pid in `stop` (another unit's root) and its subtree
    are left out."""
    out, stack = [], [root]
    while stack:
        p = stack.pop()
        out.append(p)
        stack.extend(c for c in children.get(p, ()) if c not in stop)
    return out


def ancestors(pid, procs):
    out, seen = [], set()
    while pid in procs and pid not in seen:
        seen.add(pid)
        pid = procs[pid].ppid
        out.append(pid)
    return out


# ----------------------------------------------------------------------------- the sample
@dataclass
class Unit:
    key: str
    kind: str  # "cgroup" | "tree"
    cgroup: str | None  # path relative to the cgroup root
    pids: list
    leader: int
    anon: int
    shmem: int
    swap: int
    cache: int
    footprint: int
    uid: int
    cls: object  # memguard_policy.PolicyClass


@dataclass
class Machine:
    total: int
    avail: int
    swap_total: int
    swap_free: int
    psi_full_avg10: float
    fall_gb_per_min: float
    draining: bool
    drain: dict | None  # the swap-drain state file while its drain is live


@dataclass
class Sample:
    machine: Machine
    units: dict  # key -> Unit, cgroups first then trees
    procs: dict | None  # the /proc snapshot, None when no tree class needed one
    protected_pids: set


class Sampler:
    def __init__(self, cfg, policy, cg_root="/sys/fs/cgroup", proc_root="/proc", state_dir=STATE_DIR):
        self.policy = policy
        self.cg_root = cg_root
        self.proc_root = proc_root
        self.state_dir = state_dir
        self.ring_s = cfg["daemon"]["ring_s"]
        self.rings = {}  # unit key -> deque[(ts, footprint)]
        self.sys_ring = deque()  # (ts, MemAvailable minus pages still draining)
        self.swap_total_seen = 0  # the largest SwapTotal seen: boot-time swap
        self.draining = False

    # -- swap drain (R1) ------------------------------------------------------------------
    def active_drain(self, wall=None):
        if memguard_swap is None:
            return None
        return memguard_swap.active_drain(memguard_swap.read_state(self.state_dir), wall)

    def swapoff_in_progress(self, mi, drain=None):
        """A swapoff is swapping pages back in: the drain tool says so, or SwapTotal has
        shrunk below the largest seen while SwapFree reads 0 (what the kernel reports during
        any swapoff, including a manual one). SwapTotal 0 is a finished swapoff, nothing is
        in flight (a machine whose swap was removed for good must not stay "draining")."""
        if drain is not None:
            return True
        total, free = mi.get("SwapTotal", 0), mi.get("SwapFree", 0)
        return free == 0 and 0 < total < self.swap_total_seen

    # -- rings ----------------------------------------------------------------------------
    def growth(self, key, now, window):
        """Footprint change of a unit over the last `window` s (bytes, negative when shrinking)."""
        ring = self.rings.get(key)
        if not ring or len(ring) < 2:
            return 0
        cur = ring[-1][1]
        for ts, b in ring:
            if now - ts <= window:
                return cur - b
        return 0

    def fall_rate(self, now):
        """MemAvailable fall in GB/min over the ring (positive = falling); 0.0 inside the
        dead band or with under FALL_MIN_S of history."""
        if len(self.sys_ring) < 2:
            return 0.0
        oldest_ts, oldest = self.sys_ring[0]
        dt = now - oldest_ts
        delta = oldest - self.sys_ring[-1][1]
        if dt < FALL_MIN_S or abs(delta) < FALL_DEAD_BAND:
            return 0.0
        return delta / dt * 60 / GB

    def _trim(self, ring, now):
        while ring and now - ring[0][0] > self.ring_s:
            ring.popleft()

    # -- units ----------------------------------------------------------------------------
    def _matched_cgroups(self):
        """Every cgroup a policy glob names, relative to the root, sorted (parents first).
        A leading `/` in a glob is the root itself, as it is for the matcher. A match whose
        real path is not inside the root (a symlink leading out) is dropped: the daemon
        writes cgroup.freeze/cgroup.kill under these paths as root."""
        found = set()
        root = os.path.realpath(self.cg_root) + "/"
        for pattern in self.policy.cgroup_globs():
            for rel in glob.glob(pattern.lstrip("/"), root_dir=self.cg_root, recursive=True):
                rel = rel.rstrip("/")
                path = os.path.join(self.cg_root, rel)
                if rel and os.path.isdir(path) and os.path.realpath(path).startswith(root):
                    found.add(rel)
        return sorted(found)

    @staticmethod
    def _cgroup_pids(path):
        """Direct members first, then those of every descendant cgroup: memory.stat is
        hierarchical, so the pids a unit accounts for must be too."""
        pids = {}  # insertion-ordered set: a pid migrating between reads is listed once
        for d, _, _ in os.walk(path):
            for p in (read_file(f"{d}/cgroup.procs") or "").split():
                if p.isdigit():
                    pids[int(p)] = None
        return list(pids)

    def _classified_cgroup(self, rel, need_cmdline):
        """(rel, path, pids, leader, uid, cls) of a matched cgroup that has members and a class, else None."""
        path = os.path.join(self.cg_root, rel)
        pids = self._cgroup_pids(path)
        if not pids:
            return None
        heads = {pid: _stat(self.proc_root, pid) for pid in pids}
        inside = set(pids)
        leader = next((pid for pid in pids if heads[pid] and heads[pid][0] not in inside), pids[0])
        comms = [h[1] for h in heads.values() if h]
        cmdlines = [_cmdline(self.proc_root, pid) for pid in pids] if need_cmdline else []
        uid = _status(self.proc_root, leader)[0]
        cls = classify(self.policy, UnitFacts(cgroup=rel, comms=comms, cmdlines=cmdlines, uid=uid))
        return None if cls is None else (rel, path, pids, leader, uid, cls)

    def _cgroup_unit(self, rel, path, pids, leader, uid, cls, excluded):
        """The unit of an actionable classified cgroup over its pids not already taken, or None
        when none is left. With a protected/ignored cgroup inside, cgroup.freeze would take it
        too, so the unit is handled per pid and measured per pid (memory.stat covers the insider)."""
        leader = leader if leader in pids else pids[0]
        if not any(o.startswith(rel + "/") for o in excluded):
            return Unit(
                key=rel, kind="cgroup", cgroup=rel, pids=pids, leader=leader, uid=uid, cls=cls, **cgroup_footprint(path)
            )
        procs = {p: read_proc(self.proc_root, p) for p in pids}
        pids = [p for p in pids if procs[p] is not None]
        if not pids:
            return None
        pss = tree_pss(pids, self.proc_root, procs)
        swap = sum(procs[p].swap for p in pids)
        return Unit(
            key=rel,
            kind="tree",
            cgroup=rel,
            pids=pids,
            leader=leader,
            anon=pss,
            shmem=0,
            swap=swap,
            cache=sum(procs[p].cache for p in pids),
            footprint=pss + swap,
            uid=uid,
            cls=cls,
        )

    def _cgroup_units(self, need_cmdline):
        """(units, protected pids, every pid of a classified cgroup, the classified cgroups).
        Protect and ignore classes take their pids first, at any depth: a protected parent
        covers an actionable child's pids, and an actionable parent holding a
        protected/ignored child becomes a per-pid ("tree") unit of its other pids, since
        cgroup.freeze would take the child. Among the remaining classified cgroups the
        deepest wins: an ancestor is dropped only when a *classified* descendant exists, so
        a child that fails its class's extra conditions leaves its parent (and its pids) in
        place."""
        found = [f for f in (self._classified_cgroup(rel, need_cmdline) for rel in self._matched_cgroups()) if f]
        units, protected, scoped = {}, set(), set()
        for rel, path, pids, leader, uid, cls in found:
            scoped.update(pids)  # a classified cgroup's pids never fall through to a tree
            if cls.protect:
                protected.update(pids)
        taken = {p for f in found if f[5].protect or f[5].ignore for p in f[2]}
        rels = [f[0] for f in found if not (f[5].protect or f[5].ignore)]
        excluded = [f[0] for f in found if f[5].protect or f[5].ignore]
        for rel, path, pids, leader, uid, cls in found:
            if cls.protect or cls.ignore or any(o.startswith(rel + "/") for o in rels):
                continue
            if any(rel.startswith(o + "/") for o in excluded):
                continue  # inside a protected/ignored cgroup: its pids are that cgroup's, forks included
            pids = [p for p in pids if p not in taken]
            if not pids:
                continue
            unit = self._cgroup_unit(rel, path, pids, leader, uid, cls, excluded)
            if unit is not None:
                units[rel] = unit
        return units, protected, scoped, [f[0] for f in found]

    def _in_classified(self, pid, classified):
        """The pid's own /proc/<pid>/cgroup is a classified cgroup or inside one: a fork after
        that cgroup's membership was read still belongs to it, never to a tree."""
        for line in (read_file(f"{self.proc_root}/{pid}/cgroup") or "").splitlines():
            if line.startswith("0::"):
                rel = line[3:].strip().strip("/")
                return any(rel == o or rel.startswith(o + "/") for o in classified)
        return False

    def _tree_units(self, procs, scoped, protected, classified, need_cmdline):
        """Units for pids a cgroup-less class names, outside every classified cgroup; also
        collects the protected pids the scan sees."""
        children, roots, excluded = {}, [], set()
        for pid, p in procs.items():
            children.setdefault(p.ppid, []).append(pid)
        for pid in sorted(procs):
            if pid in scoped or self._in_classified(pid, classified):
                continue
            p = procs[pid]
            cmdlines = [_cmdline(self.proc_root, pid)] if need_cmdline else []
            cls = classify(self.policy, UnitFacts(cgroup=None, comms=[p.comm], cmdlines=cmdlines, uid=p.uid))
            if cls is None:
                continue
            if cls.protect:
                protected.add(pid)
                excluded.add(pid)
            elif cls.ignore:
                excluded.add(pid)
            else:
                roots.append((pid, cls))
        stop = excluded | {pid for pid, _ in roots}
        units = {}
        for pid, cls in roots:
            tree = [
                q
                for q in descendants(pid, children, stop - {pid})
                if q not in scoped and (q == pid or not self._in_classified(q, classified))
            ]
            pss = tree_pss(tree, self.proc_root, procs)
            swap = sum(procs[q].swap for q in tree)
            units[f"pid-{pid}"] = Unit(
                key=f"pid-{pid}",
                kind="tree",
                cgroup=None,
                pids=tree,
                leader=pid,
                anon=pss,
                shmem=0,
                swap=swap,
                cache=sum(procs[q].cache for q in tree),
                footprint=pss + swap,
                uid=procs[pid].uid,
                cls=cls,
            )
        return units

    def sample(self, now, wall=None):
        """The tick's Sample; `now` is the monotonic clock of the rings, `wall` the epoch
        time the drain state file's `updated` is judged against."""
        mi = read_meminfo(self.proc_root)
        total, avail = mi.get("MemTotal", 0), mi.get("MemAvailable", 0)
        swap_total, swap_free = mi.get("SwapTotal", 0), mi.get("SwapFree", 0)
        drain = self.active_drain(time.time() if wall is None else wall)
        draining = self.swapoff_in_progress(mi, drain)
        self.swap_total_seen = max(self.swap_total_seen, swap_total)
        if draining != self.draining:  # a drain starting or ending restarts the slope
            self.sys_ring.clear()
            self.draining = draining
        left = 0
        if draining:
            left_kb = drain.get("left_kb") if drain else None
            left = left_kb * 1024 if isinstance(left_kb, int) else swap_total
        self.sys_ring.append((now, avail - left))
        self._trim(self.sys_ring, now)
        machine = Machine(
            total=total,
            avail=avail,
            swap_total=swap_total,
            swap_free=swap_free,
            psi_full_avg10=read_psi_full_avg10(self.proc_root),
            fall_gb_per_min=self.fall_rate(now),
            draining=draining,
            drain=drain,
        )

        need_cmdline = any(c.match.cmdline is not None for c in self.policy.classes)
        units, protected, scoped, classified = self._cgroup_units(need_cmdline)
        procs = None
        if any(c.match.cgroup is None and not (c.protect or c.ignore) for c in self.policy.classes):
            procs = proc_snapshot(self.proc_root)
            for key, unit in self._tree_units(procs, scoped, protected, classified, need_cmdline).items():
                if key in units:  # a root cgroup literally named pid-N: keep both
                    key = unit.key = f"{key}/tree"
                units[key] = unit

        for key, unit in units.items():
            ring = self.rings.setdefault(key, deque())
            ring.append((now, unit.footprint))
            self._trim(ring, now)
        for key in list(self.rings):
            if key not in units:
                del self.rings[key]
        return Sample(machine=machine, units=units, procs=procs, protected_pids=protected)
