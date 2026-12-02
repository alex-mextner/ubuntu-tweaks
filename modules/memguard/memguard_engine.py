#!/usr/bin/env python3
# installed by ubuntu-tweaks/memguard -> /usr/local/lib/memguard/memguard_engine.py
"""memguard engine: the decisions a tick makes from a Sample, with no side effects.

Part 1 (heuristics, cooldowns) and part 2 (`Stages`, the critical/recovered machine and the
persisted frozen set) share this file; nothing here freezes, signals or logs — the daemon
(Task 8) performs the `Event`s `Stages.step` returns through the actions module.

Heuristics (a)-(e) are mem-sentinel's `session_reasons` (agent-tools#888) applied to
memguard units with the `[warn]` config section; (f) is `is_critical` from `[critical]`.
The pressure gate comes first: nothing is said about any unit unless MemAvailable is below
`low_avail_pct` or falling at `fall_gb_per_min` or more. The level reasons (a)/(d)/(e)
blame whoever is largest, so they need low headroom; a fast fall alone only implicates a
unit whose own footprint is growing, (b)/(c).

R1 (swap drain): while a swapoff runs the kernel swaps pages back in, MemAvailable falls
and SwapFree reads 0, none of it a leak. `unit_reasons` then skips (b), (c) and (d) and
appends DRAIN_NOTE to every reason list that survives the gate, so a hook or notice that
fires on (a)/(e) says so.

`Cooldown` is the per-unit notice bookkeeping (ticket #143, replacing mem-sentinel's
`Sentinel.steer` repeats): a finding (the set of reason codes of a unit) is told once however
long it lasts, a code not told yet is news after `notify_cooldown_s`, a unit with no reason
for `resolve_after_s` (or one that left) has resolved its finding and the counter restarts at
#1, and a recipient change (a session id that appears or changes) starts over: what was sent
before never reached this recipient. `expire` reports the resolved and gone units so their
old notices are cleared. Stdlib only.

`Stages` (spec § Stages): critical = (f) → `freeze_set` picks non-protected, non-frozen units
until the *projected* avail — MemAvailable plus the footprint of everything frozen or about
to be — reaches `freeze_until_avail_pct` (freezing frees nothing, it stops the growth);
R4 orders the candidates culprits-first (units with a live reason this tick, largest of
those first), then the rest largest-first. Recovered = avail ≥ that percentage for one full
tick while units are frozen → a `resume_countdown_s` countdown → thaw smallest-first
(largest-last); a new critical cancels the countdown. The frozen set lives in frozen.json
(atomic rename) so a daemon crash never silently thaws a hog; `load()` drops entries whose
cgroup is gone (its inode changed) or whose pids no longer carry their recorded start time
(a recycled pid is not ours). The only I/O is that file and the injected
`cgroup_id`/`pid_start`.
"""

import json
import os
from dataclasses import asdict, dataclass

from memguard_sample import GB, ancestors

DRAIN_NOTE = "swapoff in progress — not a leak"


# ----------------------------------------------------------------------------- heuristics
def _unmeasured(machine):
    """An unreadable /proc/meminfo samples as total 0 (and a bogus fall rate against the
    last good sample): no heuristic has evidence of pressure, none may fire."""
    return machine.total <= 0


def unit_reasons(units, growths, machine, warn):
    """key -> [reason] for every unit that should be notified; {} while the machine is not
    short. `growths[key]` is the footprint growth over `growth_window_s` in bytes,
    `machine.fall_gb_per_min` the MemAvailable fall rate (positive = falling)."""
    if _unmeasured(machine):
        return {}
    avail_pct = machine.avail * 100 / machine.total
    low = avail_pct < warn["low_avail_pct"]
    fall = machine.fall_gb_per_min
    if not low and fall < warn["fall_gb_per_min"]:
        return {}
    draining = machine.draining
    used = max(machine.total - machine.avail, 1)
    swap_pct = machine.swap_free * 100 / machine.swap_total if machine.swap_total else 100.0
    reasons = {}

    def flag(key, why):
        reasons.setdefault(key, []).append(why)

    ranked = sorted(units.items(), key=lambda kv: kv[1].footprint, reverse=True)
    if ranked and low:
        top_key, top = ranked[0]
        share = top.footprint * 100 / used
        if share >= warn["top_share_pct"] or top.footprint >= warn["top_abs_gb"] * GB:
            flag(
                top_key,
                f"(a) avail {avail_pct:.0f}% < {warn['low_avail_pct']:.0f}% and largest unit holds "
                f"{share:.0f}% of used",
            )
    if low and swap_pct < warn["swapfree_pct"] and units and not draining:
        swapper_key, swapper = max(units.items(), key=lambda kv: kv[1].swap)
        if swapper.swap >= warn["swap_blame_gb"] * GB:
            flag(
                swapper_key,
                f"(d) SwapFree {swap_pct:.0f}% < {warn['swapfree_pct']:.0f}% and this unit "
                f"holds {swapper.swap / GB:.1f} GB of swap, the most",
            )
    if not draining:
        for key, g in growths.items():
            if g >= warn["growth_gb"] * GB:
                flag(key, f"(b) grew {g / GB:.1f} GB in {warn['growth_window_s']:.0f} s")
        # (c) only when headroom is actually shrinking: with 30+ GB free the 30 s slope is noise
        if fall >= warn["fall_gb_per_min"] and growths and avail_pct < 2 * warn["low_avail_pct"]:
            fastest = max(growths, key=growths.get)
            if growths[fastest] >= GB:
                flag(fastest, f"(c) MemAvailable falling {fall:.1f} GB/min, fastest-growing unit")
    for key, u in units.items():
        if low and u.footprint >= warn["class_max_gb"] * GB:
            flag(key, f"(e) unit uses {u.footprint / GB:.1f} GB > {warn['class_max_gb']:.0f} GB")
    if draining:
        for why in reasons.values():
            why.append(DRAIN_NOTE)
    return reasons


def high_keys(units, machine, warn):
    """Units at the `high` stage: footprint >= class_max_gb while MemAvailable is low."""
    if _unmeasured(machine) or machine.avail * 100 / machine.total >= warn["low_avail_pct"]:
        return set()
    return {key for key, u in units.items() if u.footprint >= warn["class_max_gb"] * GB}


def is_critical(machine, critical):
    """(f): MemAvailable under `avail_pct` of total or PSI memory full avg10 over `psi_full_avg10`."""
    if _unmeasured(machine):
        return False
    avail_pct = machine.avail * 100 / machine.total
    return avail_pct < critical["avail_pct"] or machine.psi_full_avg10 > critical["psi_full_avg10"]


def steer_text(reasons, draining):
    """The human "Why:" line of a notice; names the drain when one is running."""
    why = list(reasons)
    if draining and (not why or why[-1] != DRAIN_NOTE):
        why.append(DRAIN_NOTE)
    return "Why: " + "; ".join(why)


def heavy_children(unit, procs, protected_pids, n=3):
    """Top-n (pid, comm, anon) of the unit's processes that are not its leader, above it, or
    protected. Killing the leader (or the launcher that owns it) ends the whole unit and
    loses its work; the notice must point at the command the unit started."""
    excluded = set(protected_pids)
    excluded.add(unit.leader)
    excluded.update(ancestors(unit.leader, procs))
    rows = sorted(
        ((procs[p].anon, procs[p].comm, p) for p in unit.pids if p in procs and p not in excluded), reverse=True
    )
    return [(pid, comm, anon) for anon, comm, pid in rows if anon > 0][:n]


# ----------------------------------------------------------------------------- cooldowns
class Cooldown:
    """Per-unit notice bookkeeping (ticket #143). A *finding* is the set of heuristic codes a
    unit is flagged for; it is told once per unit, however long it lasts or grows. A code not told
    yet in the current run is news (after `notify_cooldown_s`); a unit with no reason for
    `resolve_after_s` has resolved its finding, and the next one starts at #1 again."""

    def __init__(self, warn):
        self.notify_s = warn["notify_cooldown_s"]
        self.resolve_s = max(
            warn["resolve_after_s"], warn["notify_cooldown_s"]
        )  # a flapping unit is not re-told sooner than the cooldown
        self.last = {}  # key -> (now, codes, recipient) of the last notice sent
        self.announced = {}  # key -> the codes told in the current run
        self.count = {}  # key -> notices sent in the current run
        self.flagged = {}  # key -> the last tick the unit had reasons (told or not)
        self.since = {}  # key -> first tick of the unbroken run of ticks with a reason: the grace period counts from it

    @staticmethod
    def codes(reasons):
        """The sorted `(a)`..`(e)` prefixes of a reason list; the drain note has none."""
        return tuple(sorted(r.split(")", 1)[0] + ")" for r in reasons if r.startswith("(")))

    def nth(self, key, codes, recipient, now):
        """The ordinal of the notice to send now (1 = the unit's first), None to hold it."""
        last = self.last.get(key)
        if last and last[2] != recipient:
            # the recipient changed (typically: a session id discovered after a tick with no
            # one to deliver to): what went out before never reached this one, start over
            last = None
            self.announced.pop(key, None)
            self.count.pop(key, None)
        if last:
            if now - last[0] < self.notify_s:
                return None
            if set(codes) <= self.announced[key]:
                return None  # the same finding, told already
        self.last[key] = (now, codes, recipient)
        self.announced.setdefault(key, set()).update(codes)
        self.flagged[key] = now
        self.count[key] = self.count.get(key, 0) + 1
        return self.count[key]

    def expire(self, live_keys, reason_keys, now):
        """`(resolved, gone)`: the keys of live units that have had no reason for
        `resolve_after_s` (counted from the last flagged tick, not the last notice), and of
        units that left. Both are forgotten: whatever flags next is a new finding at #1."""
        for key in reason_keys:
            self.flagged[key] = now
            self.since.setdefault(key, now)
        for key in [k for k in self.since if k not in reason_keys]:
            del self.since[key]  # a tick without a reason ends the run: a finding that stopped is not unheeded
        resolved, gone = [], []
        for key in list(self.flagged):
            if key not in live_keys:
                gone.append(key)
            elif key not in reason_keys and now - self.flagged[key] >= self.resolve_s:
                resolved.append(key)
        for key in resolved + gone:
            self.forget(key)
        return resolved, gone

    def forget(self, key):
        """The unit under `key` is gone (its scope exited): whatever takes the key next is a
        new unit and starts at #1 with no held repeat."""
        for table in (self.last, self.announced, self.count, self.flagged, self.since):
            table.pop(key, None)


# ----------------------------------------------------------------------------- stages
FROZEN_SCHEMA = 1


@dataclass
class Frozen:
    key: str
    cgroup: str | None  # relative to the cgroup root; None for a tree unit
    cgroup_id: int | None  # the cgroup's inode: a scope recreated at the same path is not ours
    pids: list  # the pids at freeze time: the tree action path, and load()'s liveness check
    starts: list  # a tree's process start times, one per pid: a reused pid is not ours
    cls: str
    bytes: int  # the footprint, refreshed from each sample while frozen
    since: float
    reason: str  # the unit's first live reason, or "largest" for a fallback pick


@dataclass
class Event:
    kind: str  # freeze | thaw | critical | recovered | countdown | cancel
    key: str | None = None
    remaining: float | None = None
    reason: str = ""
    frozen: Frozen | None = None  # thaw events: the record (cgroup + pids) the daemon acts on


class Loaded(list):
    """`Stages.load()` result: the Frozen entries to re-apply (freeze again), with the
    thaws the daemon had been handed but had not committed in `thaw` (finish them, then
    `commit()`), the dropped ones in `stale`, and, when the file could not be read as a
    frozen set, why in `error`."""

    def __init__(self, live=(), thaw=(), stale=(), error=None):
        super().__init__(live)
        self.thaw = list(thaw)
        self.stale = list(stale)
        self.error = error


def _pid_start(pid, proc_root="/proc"):
    """The process start time (clock ticks since boot) from /proc/<pid>/stat field 22,
    None when the pid is gone. Together with the pid it identifies one process: a pid
    that was recycled while the daemon was down gets a different start time."""
    try:
        # bytes: a comm may hold any byte, and the start time sits after its closing paren
        with open(f"{proc_root}/{pid}/stat", "rb") as fh:  # pid is a literal from the sample / frozen.json
            tail = fh.read().rsplit(b")", 1)[1].split()
        return int(tail[19])
    except (OSError, ValueError, IndexError):
        return None


def _cgroup_id(path):
    """A cgroup's identity: its directory inode (cgroup v2's cgroup id); None when gone."""
    try:
        return os.stat(path).st_ino
    except OSError:
        return None


def _protected(unit):
    return bool(getattr(unit.cls, "protect", False))


class Stages:
    """The critical / recovered machine over the frozen set; see the module docstring."""

    def __init__(
        self,
        critical,
        interval_s,
        state_path="/run/memguard/frozen.json",
        cg_root="/sys/fs/cgroup",
        cgroup_id=_cgroup_id,
        pid_start=_pid_start,
    ):
        self.critical = critical
        self.interval_s = interval_s
        self.state_path = state_path
        self.cg_root = cg_root
        self.cgroup_id = cgroup_id
        self.pid_start = pid_start
        self.frozen = {}  # key -> Frozen
        self.countdown_until = None
        self.last_critical = None  # when the last `critical` event went out
        self.above_since = None  # first tick with avail >= target while frozen (recovery needs two)
        self.unreachable = False  # "cannot reach" was reported for the current frozen set
        self.held = False  # the user cancelled a countdown: no automatic thaw until the next critical
        self.pending = []  # thaw records handed to the daemon and not yet committed: still on disk
        self.prunes = 0  # prune() calls so far: picks which member the per-tick identity probe hits

    # ----------------------------------------------------------------- persistence
    def _surviving(self, f):
        """The (pid, start) pairs of a tree record that still name the same processes."""
        return [(p, s) for p, s in zip(f.pids, f.starts) if self.pid_start(p) == s]

    def _same_cgroup(self, f):
        return f.cgroup_id is not None and self.cgroup_id(os.path.join(self.cg_root, f.cgroup)) == f.cgroup_id

    def _alive(self, f):
        if f.cgroup is not None:
            return self._same_cgroup(f)
        return bool(self._surviving(f))

    def _check(self, entries):
        for f in entries:
            if not isinstance(f.key, str) or not isinstance(f.cgroup, str | None):
                raise ValueError(f"record {f.key!r}: key and cgroup must be strings")
            if f.cgroup is not None and not isinstance(f.cgroup_id, int):
                raise ValueError(f"record {f.key!r}: cgroup_id must be an integer")
            f.pids = [int(p) for p in f.pids]
            f.starts = [int(s) for s in f.starts]
            if f.cgroup is None and len(f.pids) != len(f.starts):
                raise ValueError(f"record {f.key!r}: pids and starts differ in length")
        return entries

    def _still_there(self, f):
        """Whether a record from disk still names something; a tree record keeps only the
        pids that still carry their recorded start time."""
        if f.cgroup is not None:
            return self._same_cgroup(f)
        survivors = self._surviving(f)
        f.pids, f.starts = [p for p, _ in survivors], [s for _, s in survivors]
        return bool(survivors)

    def load(self, save=True):
        """Read frozen.json into `frozen` (and the operator's `held`, and the uncommitted
        thaws into `pending`): the entries to re-apply, with those whose cgroup (or every
        process) is gone in `.stale` and removed from the file. A missing file is an empty
        set; an unreadable one is an empty set with `.error` set and the file left alone,
        so the daemon can log it and an operator can still read what was frozen.
        `save=False` reads without touching the file (an observing `--once` run next to a
        live daemon)."""
        error, held, frozen, pending = None, False, [], []
        try:
            with open(self.state_path) as fh:
                data = json.load(fh)
            if data.get("schema") != FROZEN_SCHEMA:
                raise ValueError(f"schema {data.get('schema')!r}, expected {FROZEN_SCHEMA}")
            held = bool(data.get("held", False))
            frozen = self._check([Frozen(**e) for e in data["frozen"]])
            pending = self._check([Frozen(**e) for e in data.get("pending", [])])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            error = f"{self.state_path}: {exc}"
        live = [f for f in frozen if self._still_there(f)]
        thaw = [f for f in pending if self._still_there(f)]
        stale = [f for f in frozen + pending if f not in live and f not in thaw]
        self.frozen = {f.key: f for f in live}
        self.pending = thaw
        self.held = held and bool(live)
        if stale and save:
            self.save()
        return Loaded(live, thaw, stale, error)

    @property
    def dirty(self):
        """Thaw records handed out and not yet committed."""
        return bool(self.pending)

    def save(self):
        """Atomic: the file is either the previous or the current set, never a prefix.
        Freezes are saved before the daemon acts (a crash in between re-applies them on
        restart). Thaw records leave memory but stay on disk (`pending`) until the daemon
        has done `cgroup.freeze = 0` / `SIGCONT` and calls `commit()`, so a crash in between
        finishes the thaw at restart instead of losing the stopped unit — whatever else is
        saved in the meantime."""
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        tmp = self.state_path + ".tmp"
        data = {
            "schema": FROZEN_SCHEMA,
            "held": self.held,
            "frozen": [asdict(f) for f in self.frozen.values()],
            "pending": [asdict(f) for f in self.pending],
        }
        with open(tmp, "w") as fh:
            json.dump(data, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.state_path)

    def commit(self):
        """The daemon has acted on every thaw event handed out so far: forget those records."""
        if self.pending:
            self.pending = []
            self.save()

    def restore(self, f, save=True):
        """A thaw the daemon could not perform (the cgroup write failed): the unit is still
        stopped, so its record goes back into the frozen set instead of being committed
        away — the dialog keeps the row, a resume can be retried, the countdown thaws again."""
        self.pending = [p for p in self.pending if p is not f]
        self.frozen[f.key] = f
        if save:
            self.save()

    def discard(self, key, save=True):
        """A freeze the daemon could not perform (the cgroup write failed while the cgroup is
        alive): the unit still runs, so its record leaves the frozen set — nothing to thaw,
        no memory credited to the projection — and the next critical tick picks it again."""
        if self.frozen.pop(key, None) is not None and save:
            self.save()

    # ----------------------------------------------------------------- selection
    def projected_avail_pct(self, machine, chosen=()):
        """Avail after the frozen units and `chosen` (Units) stop growing, as % of total."""
        held = sum(f.bytes for f in self.frozen.values()) + sum(u.footprint for u in chosen)
        return (machine.avail + held) * 100 / machine.total

    def freeze_set(self, units, machine, reasons):
        """Keys to freeze now, in order, until the projection reaches the target. R4: units
        with a live reason this tick come first (largest of those first), then largest-first."""
        target = self.critical["freeze_until_avail_pct"] * machine.total / 100
        candidates = [u for u in units.values() if u.key not in self.frozen and not _protected(u) and u.footprint > 0]
        candidates.sort(key=lambda u: (not reasons.get(u.key), -u.footprint, u.key))
        projected = machine.avail + sum(f.bytes for f in self.frozen.values())
        chosen = []
        for u in candidates:
            if projected >= target:
                break
            chosen.append(u.key)
            projected += u.footprint
        return chosen

    def _record(self, now, u, reason):
        """Put a sampled Unit into the frozen set as a `Frozen` record (not yet saved); None
        when its cgroup, or every one of a tree's processes, went away since the sample."""
        cgroup_id = self.cgroup_id(os.path.join(self.cg_root, u.cgroup)) if u.kind == "cgroup" else None
        if u.kind == "cgroup" and cgroup_id is None:
            return None
        pids, starts = list(u.pids), []
        if u.kind != "cgroup":
            identified = [(p, self.pid_start(p)) for p in u.pids]
            pids = [p for p, s in identified if s is not None]
            starts = [s for _, s in identified if s is not None]
            if not pids:
                return None
        f = Frozen(
            key=u.key,
            cgroup=u.cgroup if u.kind == "cgroup" else None,
            cgroup_id=cgroup_id,
            pids=pids,
            starts=starts,
            cls=getattr(u.cls, "name", ""),
            bytes=u.footprint,
            since=now,
            reason=reason,
        )
        self.frozen[u.key] = f
        return f

    def freeze_unit(self, now, u, reason, save=True):
        """Freeze one unit outside the critical selection (a `high` unit with no notify
        channel, spec 2026-10-13; the `test` scope): the `freeze` event to act on, or None
        when the unit is protected, already frozen, or gone. `save=False` lets a caller
        freezing several units in one tick write the file once, with `save()`."""
        if _protected(u) or u.key in self.frozen or self._record(now, u, reason) is None:
            return None
        self.unreachable = False
        if save:
            self.save()
        return Event("freeze", key=u.key, reason=reason)

    # ----------------------------------------------------------------- the machine
    def step(self, now, machine, units, reasons):
        """One tick: the events the daemon must act on, in order."""
        if is_critical(machine, self.critical):
            return self._critical(now, machine, units, reasons)
        return self._calm(now, machine)

    def _critical(self, now, machine, units, reasons):
        events = []
        self.above_since = None
        if self.held:
            self.held = False  # the operator's hold ends with the next critical, on disk too
            self.save()
        if self.countdown_until is not None:
            self.countdown_until = None
            events.append(Event("cancel", reason="critical again"))
        if self.last_critical is None or now - self.last_critical >= self.critical["cooldown_s"]:
            self.last_critical = now
            self.unreachable = False  # "cannot reach" is rate-limited with the critical event
            events.append(Event("critical", reason=self._why_critical(machine)))
        chosen = self.freeze_set(units, machine, reasons)
        frozen_now = 0
        for key in chosen:
            reason = reasons[key][0] if reasons.get(key) else "largest"
            if self._record(now, units[key], reason) is not None:
                events.append(Event("freeze", key=key, reason=reason))
                frozen_now += 1
        if frozen_now:
            self.unreachable = False
            self.save()
        elif self.projected_avail_pct(machine) < self.critical["freeze_until_avail_pct"] and not self.unreachable:
            # every freezable unit is frozen and the projection is still short: say so once,
            # then stop trying until the frozen set or the candidates change
            self.unreachable = True
            events.append(Event("critical", reason=f"cannot reach {self.critical['freeze_until_avail_pct']} %"))
        return events

    def _calm(self, now, machine):
        events = []
        target = self.critical["freeze_until_avail_pct"]
        if _unmeasured(machine):
            # no evidence either way: the countdown waits for a measured tick
            self.above_since = None
            return events
        if self.countdown_until is not None:
            remaining = self.countdown_until - now
            if remaining > 0:
                events.append(Event("countdown", remaining=remaining))
                return events
            self.countdown_until = None
            self.last_critical = None  # a full recovery: the next critical is a new episode
            events.extend(self._drop(self.frozen.values(), "recovered"))
            return events
        if self.held or not self.frozen or machine.avail * 100 / machine.total < target:
            self.above_since = None
            return events
        if self.above_since is None:
            self.above_since = now  # one full tick above the target is needed
            return events
        if now - self.above_since < self.interval_s:
            return events
        countdown = self.critical["resume_countdown_s"]
        self.countdown_until = now + countdown
        self.above_since = None
        events.append(Event("recovered", reason=f"avail >= {target} % for one tick"))
        events.append(Event("countdown", remaining=countdown))
        return events

    def _why_critical(self, machine):
        avail_pct = machine.avail * 100 / machine.total
        if avail_pct < self.critical["avail_pct"]:
            return f"avail {avail_pct:.0f} % < {self.critical['avail_pct']} %"
        return f"psi full avg10 {machine.psi_full_avg10:.1f} > {self.critical['psi_full_avg10']}"

    # ----------------------------------------------------------------- requests
    def cancel_countdown(self):
        """True when a countdown was running. The frozen set stays, and no new countdown
        starts on its own until the next critical (or a resume) — across a restart too."""
        if self.countdown_until is None:
            return False
        self.countdown_until = None
        self.held = True
        self.save()
        return True

    def resume(self, key):
        """Drop one unit from the frozen set (the daemon thaws it, then saves); None when
        not frozen."""
        f = self.frozen.get(key)
        if f is not None:
            self._drop([f], "resumed")
        return f

    def resume_all(self):
        out = sorted(self.frozen.values(), key=lambda f: (f.bytes, f.key))
        self._drop(out, "resumed")
        return out

    def prune(self, units):
        """Reconcile the frozen set with this tick's sampled units. A record the sampler no
        longer lists leaves with a `thaw` of reason "exited" when its cgroup and processes
        are all gone (closed, oomd-killed: nothing to thaw, but the dialog and log must
        hear) or "untracked" when something is still there (a tree whose root died while a
        stopped child lives on, a unit a policy reload stopped matching). A listed cgroup
        that is not the one we froze (a scope killed and recreated at the same path) is
        "exited" too: the newcomer runs unfrozen and must be a candidate again. A record
        whose unit is still listed but no longer matches it — another action path (a
        cgroup re-sampled as a per-pid tree because a reload protected a child, or the
        reverse), protected now, or a tree whose membership changed (`_tree_change`) —
        leaves with reason "reclassified": the daemon thaws it from the event's record and
        the next critical tick freezes what still qualifies, the right way. Records that
        stay take the sample's footprint (a killed child shrinks a frozen unit)."""
        self.prunes += 1
        exited, untracked, reclassified = [], [], []
        for f in self.frozen.values():
            u = units.get(f.key)
            if u is None:
                (untracked if self._alive(f) else exited).append(f)
                continue
            if _protected(u) or (u.kind == "cgroup") != (f.cgroup is not None):
                reclassified.append(f)
                continue
            change = self._tree_change(f, u) if f.cgroup is None else (None if self._same_cgroup(f) else "exited")
            if change == "exited":
                exited.append(f)
            elif change == "reclassified":
                reclassified.append(f)
            else:
                f.bytes = u.footprint
        return (
            self._drop(exited, "exited") + self._drop(untracked, "untracked") + self._drop(reclassified, "reclassified")
        )

    def _tree_change(self, f, u):
        """What a still-listed tree record needs, from its sampled membership. A stopped
        tree cannot fork or reap, so the common case is an identical pid set: one syscall,
        a start-time probe of one member, rotating so a member recycled under the same
        pid is caught within len(pids) ticks. Otherwise the start times decide: no recorded
        process left → "exited" (whatever the sampler lists under the key now is a
        recycled pid, not ours); a surviving member no longer listed (a reload protected
        it) or a listed pid we never stopped (forked in the sample-to-signal window, or a
        recycled pid) → "reclassified"; members that merely died → None."""
        live = set(u.pids)
        if live == set(f.pids) and f.pids:
            i = self.prunes % len(f.pids)  # rotate: every member is re-verified within len(pids) ticks
            if self.pid_start(f.pids[i]) == f.starts[i]:
                return None
        surviving = self._surviving(f)
        survivors = {p for p, _ in surviving}
        if not survivors:
            return "exited"
        if survivors - live or live - survivors:
            return "reclassified"
        # members merely died: trim them so the next tick is back on the one-probe path
        f.pids, f.starts = [p for p, _ in surviving], [s for _, s in surviving]
        return None

    def _drop(self, records, reason):
        """Remove `records` from the frozen set, smallest-first, with their thaw events.
        They stay on disk as `pending` until the daemon commits."""
        records = sorted(records, key=lambda f: (f.bytes, f.key))
        for f in records:
            del self.frozen[f.key]
        if records:
            self.pending.extend(records)
            self.unreachable = False
        if not self.frozen:
            self.countdown_until = None
            self.above_since = None
            self.held = False
        return [Event("thaw", key=f.key, reason=reason, frozen=f) for f in records]
