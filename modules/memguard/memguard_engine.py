#!/usr/bin/env python3
"""memguard engine, part 1: the decisions a tick makes from a Sample, with no side effects.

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

`Cooldown` is the per-unit notify rate limit of mem-sentinel's `Sentinel.steer`:
`notify_cooldown_s` between any two notices, `repeat_cooldown_s` for a notice that repeats
the same reason codes at the same footprint (± `repeat_delta_gb`), a counter that restarts
at #1 after the unit stayed quiet for `repeat_cooldown_s` (or left), and a recipient
change (a session id that appears or changes) that starts over: what was sent before never
reached this recipient. Stdlib only.
"""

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
    """Per-unit notify rate limit (mem-sentinel `Sentinel.steer` lines 513-529, 475-478)."""

    def __init__(self, warn):
        self.notify_s = warn["notify_cooldown_s"]
        self.repeat_s = warn["repeat_cooldown_s"]
        self.repeat_delta = warn["repeat_delta_gb"] * GB
        self.last = {}  # key -> (now, codes, footprint, recipient)
        self.count = {}  # key -> notices sent in the current run
        self.flagged = {}  # key -> the last tick the unit had reasons (sent or held)

    @staticmethod
    def codes(reasons):
        """The sorted `(a)`..`(e)` prefixes of a reason list; the drain note has none."""
        return tuple(sorted(r.split(")", 1)[0] + ")" for r in reasons if r.startswith("(")))

    def nth(self, key, codes, footprint, recipient, now):
        """The ordinal of the notice to send now (1 = the unit's first), None to hold it."""
        last = self.last.get(key)
        if last and last[3] != recipient:
            # the recipient changed (typically: a session id discovered after a tick with no
            # one to deliver to): what went out before never reached this one, start over
            last = None
            self.count.pop(key, None)
        if last:
            since, same_codes, same_size = now - last[0], last[1] == codes, abs(last[2] - footprint)
            if since < self.notify_s:
                return None
            if same_codes and same_size < self.repeat_delta and since < self.repeat_s:
                return None
        self.last[key] = (now, codes, footprint, recipient)
        self.flagged[key] = now
        self.count[key] = self.count.get(key, 0) + 1
        return self.count[key]

    def expire(self, live_keys, reason_keys, now):
        """A unit that is gone, or has had no reason for `repeat_cooldown_s` (counted from
        its last flagged tick, not its last notice: a held repeat keeps the run alive),
        starts again at #1."""
        for key in reason_keys:
            if key in self.last:
                self.flagged[key] = now
        for key in [
            k
            for k in self.last
            if k not in live_keys or (k not in reason_keys and now - self.flagged[k] >= self.repeat_s)
        ]:
            del self.last[key]
            del self.flagged[key]
            self.count.pop(key, None)
