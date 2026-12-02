"""memguard_engine part 1: heuristics (a)-(e) per unit, (f) critical, heavy_children, the
notify cooldowns and the R1 swap-drain gate. Parity rows with agent-tools
tests/test_mem_sentinel.py are named in the Task 5 brief; the numbers are the baseline's
(TOTAL = 46 GB).

Run: python3 -B -m unittest discover -s modules/memguard/tests
"""

import os
import sys
import tempfile
import unittest

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [MODULE, os.path.join(MODULE, "tests")]
from fakebox import GB, TOTAL, Box  # noqa: E402
from memguard_config import DEFAULTS  # noqa: E402
from memguard_engine import (  # noqa: E402
    DRAIN_NOTE,
    Cooldown,
    heavy_children,
    high_keys,
    is_critical,
    steer_text,
    unit_reasons,
)
from memguard_policy import load_policy  # noqa: E402
from memguard_sample import Machine, Proc, Sampler, Unit  # noqa: E402

WARN = DEFAULTS["warn"]
CRITICAL = DEFAULTS["critical"]
APP = "user.slice/user-1000.slice/user@1000.service/app.slice/"


def unit(key, footprint, swap=0, pids=(), leader=0):
    anon = footprint - swap
    return Unit(
        key=key,
        kind="cgroup",
        cgroup=key,
        pids=list(pids),
        leader=leader,
        anon=anon,
        shmem=0,
        swap=swap,
        cache=0,
        footprint=footprint,
        uid=1000,
        cls=None,
    )


def machine(avail, fall=0.0, swap_free=0, swap_total=16 * GB, psi=0.0, draining=False):
    return Machine(
        total=TOTAL,
        avail=int(avail),
        swap_total=swap_total,
        swap_free=swap_free,
        psi_full_avg10=psi,
        fall_gb_per_min=fall,
        draining=draining,
        drain=None,
    )


def codes_of(reasons, key):
    return [r.split(")", 1)[0] + ")" for r in reasons.get(key, []) if r.startswith("(")]


class Reasons(unittest.TestCase):
    def test_gate_closed_when_avail_high_and_flat(self):
        units = {"k": unit("k", 20 * GB)}
        self.assertEqual(unit_reasons(units, {"k": 0}, machine(0.30 * TOTAL), WARN), {})

    def test_unit_reasons_gate(self):
        units = {"k": unit("k", 20 * GB)}
        growths = {"k": 5 * GB}
        self.assertEqual(unit_reasons(units, growths, machine(0.30 * TOTAL, fall=0.0), WARN), {})
        self.assertEqual(unit_reasons(units, growths, machine(0.30 * TOTAL, fall=-3.0), WARN), {})
        # a fast fall with headroom never blames a unit that is not itself growing (swap full,
        # 20 GB footprint: the level reasons (a)/(d)/(e) need low MemAvailable)
        self.assertEqual(unit_reasons(units, {"k": 0}, machine(0.30 * TOTAL, fall=8.0), WARN), {})
        fast = unit_reasons(units, growths, machine(0.30 * TOTAL, fall=8.0), WARN)
        self.assertIn("(b)", codes_of(fast, "k"))
        self.assertEqual(fast["k"][0], "(b) grew 5.0 GB in 30 s")
        low = unit_reasons(units, growths, machine(0.20 * TOTAL), WARN)
        self.assertIn("(a)", codes_of(low, "k"))
        self.assertTrue(low["k"][0].startswith("(a) avail 20% < 25% and largest unit holds "))

    def test_swap_reason_blames_the_unit_holding_swap(self):
        big = unit("big", 9 * GB)
        swapper = unit("swapper", 2 * GB, swap=int(1.5 * GB))
        low = machine(0.20 * TOTAL, swap_free=0, swap_total=16 * GB)
        reasons = unit_reasons({"big": big, "swapper": swapper}, {"big": 0, "swapper": 0}, low, WARN)
        self.assertNotIn("(d)", codes_of(reasons, "big"))
        self.assertIn("(d)", codes_of(reasons, "swapper"))
        self.assertIn("holds 1.5 GB of swap, the most", reasons["swapper"][0])
        # nobody holds meaningful swap (swap filled by something outside the units): no (d) at all
        tiny = unit("tiny", 2 * GB, swap=int(0.1 * GB))
        reasons = unit_reasons({"big": big, "tiny": tiny}, {"big": 0, "tiny": 0}, low, WARN)
        self.assertFalse(any(r.startswith("(d)") for rs in reasons.values() for r in rs))

    def test_no_swap_device_never_fires_d(self):
        units = {"k": unit("k", 9 * GB, swap=0)}
        reasons = unit_reasons(units, {"k": 0}, machine(0.15 * TOTAL, swap_free=0, swap_total=0), WARN)
        self.assertIn("(a)", codes_of(reasons, "k"))
        self.assertNotIn("(d)", codes_of(reasons, "k"))

    def test_c_needs_grower_and_headroom_below_50(self):
        units = {"k": unit("k", 5 * GB)}
        growths = {"k": int(1.5 * GB)}
        self.assertEqual(unit_reasons(units, growths, machine(0.60 * TOTAL, fall=8.0), WARN), {})
        reasons = unit_reasons(units, growths, machine(0.40 * TOTAL, fall=8.0), WARN)
        self.assertEqual(codes_of(reasons, "k"), ["(c)"])
        self.assertEqual(reasons["k"][0], "(c) MemAvailable falling 8.0 GB/min, fastest-growing unit")

    def test_e_fires_at_class_max_footprint_when_low(self):
        units = {"k": unit("k", 17 * GB)}
        reasons = unit_reasons(units, {"k": 0}, machine(0.20 * TOTAL), WARN)
        self.assertEqual(codes_of(reasons, "k"), ["(a)", "(e)"])
        self.assertEqual(reasons["k"][1], "(e) unit uses 17.0 GB > 16 GB")

    def test_swapoff_in_progress_suppresses_fall_and_d(self):
        units = {"k": unit("k", 9 * GB, swap=2 * GB)}
        m = machine(0.20 * TOTAL, fall=8.0, swap_free=0, swap_total=9 * GB, draining=True)
        reasons = unit_reasons(units, {"k": 5 * GB}, m, WARN)
        codes = codes_of(reasons, "k")
        self.assertIn("(a)", codes)
        for code in ("(b)", "(c)", "(d)"):
            self.assertNotIn(code, codes)
        self.assertEqual(reasons["k"][-1], DRAIN_NOTE)
        # a unit the gate does not reach has no reason list at all, not a lone drain note
        self.assertEqual(unit_reasons({"k": unit("k", 1 * GB)}, {"k": 5 * GB}, m, WARN), {})
        # (e) by footprint still fires during a drain
        big = unit_reasons({"k": unit("k", 17 * GB)}, {"k": 0}, m, WARN)
        self.assertEqual(codes_of(big, "k"), ["(a)", "(e)"])
        self.assertEqual(big["k"][-1], DRAIN_NOTE)

    def test_swapoff_detected_from_shrinking_swaptotal(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = Box(tmp)
            scope = box.scope(APP + "app-gnome-firefox-123.scope")
            box.add_proc(300, 1, "firefox", anon=1 * GB)
            box.write_procs(scope, [300])
            box.set_anon(scope, 9 * GB)
            s = Sampler(
                DEFAULTS,
                load_policy([os.path.join(MODULE, "policy.d")]),
                cg_root=box.cg,
                proc_root=box.proc,
                state_dir=os.path.join(tmp, "run"),
            )
            box.set_mem(avail=0.20 * TOTAL, swap_free_pct=50.0, swap_total=16 * GB)
            first = s.sample(1000.0)
            self.assertFalse(first.machine.draining)
            box.set_mem(avail=0.20 * TOTAL, swap_free_pct=0.0, swap_total=9 * GB)
            second = s.sample(1002.0)
            self.assertTrue(second.machine.draining)
            growths = {k: s.growth(k, 1002.0, WARN["growth_window_s"]) for k in second.units}
            reasons = unit_reasons(second.units, growths, second.machine, WARN)
            [why] = reasons.values()
            self.assertEqual(why[-1], DRAIN_NOTE)
            self.assertIn("(a)", codes_of(reasons, next(iter(reasons))))
            # SwapTotal growing back: the swapoff is over
            box.set_mem(avail=0.20 * TOTAL, swap_free_pct=50.0, swap_total=16 * GB)
            third = s.sample(1004.0)
            self.assertFalse(third.machine.draining)
            reasons = unit_reasons(third.units, growths, third.machine, WARN)
            self.assertNotIn(DRAIN_NOTE, next(iter(reasons.values())))

    def test_steer_text_mentions_drain_when_draining(self):
        why = ["(a) avail 20% < 25% and largest unit holds 40% of used"]
        self.assertIn(DRAIN_NOTE, steer_text(why, draining=True))
        self.assertNotIn(DRAIN_NOTE, steer_text(why, draining=False))
        self.assertIn("(a) avail 20% < 25%", steer_text(why, draining=False))
        # a reason list that already ends with the note is not told twice
        self.assertEqual(steer_text(why + [DRAIN_NOTE], draining=True).count(DRAIN_NOTE), 1)


class HeavyChildren(unittest.TestCase):
    def procs(self):
        return {
            1: Proc(ppid=0, comm="systemd", anon=0, cache=0, swap=0, uid=0),
            90: Proc(ppid=1, comm="bash", anon=3 * GB, cache=0, swap=0, uid=1000),
            100: Proc(ppid=90, comm="omp", anon=5 * GB, cache=0, swap=0, uid=1000),
            201: Proc(ppid=100, comm="bun", anon=2 * GB, cache=0, swap=0, uid=1000),
            202: Proc(ppid=100, comm="rg", anon=GB // 10, cache=0, swap=0, uid=1000),
        }

    def test_heavy_children_excludes_leader_and_ancestors(self):
        u = unit("k", 10 * GB, pids=[90, 100, 201, 202], leader=100)
        rows = heavy_children(u, self.procs(), set())
        self.assertEqual([pid for pid, _, _ in rows], [201, 202])
        self.assertEqual(rows[0], (201, "bun", 2 * GB))

    def test_top_is_empty_when_only_leader_is_heavy(self):
        u = unit("k", 9 * GB, pids=[100], leader=100)
        self.assertEqual(heavy_children(u, self.procs(), set()), [])

    def test_protected_pids_and_gone_pids_are_skipped(self):
        u = unit("k", 10 * GB, pids=[100, 201, 202, 999], leader=100)
        self.assertEqual([pid for pid, _, _ in heavy_children(u, self.procs(), {201})], [202])
        self.assertEqual([pid for pid, _, _ in heavy_children(u, self.procs(), set(), n=1)], [201])


class Critical(unittest.TestCase):
    def test_critical_at_8_pct_avail(self):
        self.assertTrue(is_critical(machine(0.08 * TOTAL), CRITICAL))
        self.assertFalse(is_critical(machine(0.12 * TOTAL), CRITICAL))

    def test_critical_on_psi_35_with_headroom(self):
        m = machine(21.6 * GB, psi=35.0)
        self.assertTrue(is_critical(m, CRITICAL))
        self.assertEqual(unit_reasons({"k": unit("k", 538968064)}, {"k": 0}, m, WARN), {})

    def test_high_keys_need_class_max_footprint_and_low_avail(self):
        units = {"big": unit("big", 17 * GB), "small": unit("small", 9 * GB)}
        self.assertEqual(high_keys(units, machine(0.20 * TOTAL), WARN), {"big"})
        self.assertEqual(high_keys(units, machine(0.30 * TOTAL), WARN), set())

    def test_unknown_total_is_never_low(self):
        m = Machine(
            total=0,
            avail=0,
            swap_total=0,
            swap_free=0,
            psi_full_avg10=0.0,
            fall_gb_per_min=0.0,
            draining=False,
            drain=None,
        )
        units = {"big": unit("big", 17 * GB)}
        self.assertEqual(high_keys(units, m, WARN), set())
        self.assertEqual(unit_reasons(units, {"big": 0}, m, WARN), {})
        self.assertFalse(is_critical(m, CRITICAL))

    def test_unreadable_meminfo_after_a_good_sample_fires_nothing(self):
        """meminfo gone mid-run: the sampler reports total 0 and a huge fall against the
        last good sample; with a unit that grew 5 GB no (b)/(c) may fire on that."""
        with tempfile.TemporaryDirectory() as tmp:
            box = Box(tmp)
            scope = box.scope(APP + "app-gnome-firefox-123.scope")
            box.add_proc(300, 1, "firefox", anon=1 * GB)
            box.write_procs(scope, [300])
            s = Sampler(
                DEFAULTS,
                load_policy([os.path.join(MODULE, "policy.d")]),
                cg_root=box.cg,
                proc_root=box.proc,
                state_dir=os.path.join(tmp, "run"),
            )
            box.set_mem(avail=30 * GB)
            s.sample(1000.0)
            box.set_anon(scope, 6 * GB)
            os.remove(os.path.join(box.proc, "meminfo"))
            sample = s.sample(1010.0)
            growths = {k: s.growth(k, 1010.0, WARN["growth_window_s"]) for k in sample.units}
            self.assertEqual(sample.machine.total, 0)
            self.assertGreaterEqual(max(growths.values()), 5 * GB)
            self.assertEqual(unit_reasons(sample.units, growths, sample.machine, WARN), {})
            self.assertEqual(high_keys(sample.units, sample.machine, WARN), set())
            self.assertFalse(is_critical(sample.machine, CRITICAL))


class Cooldowns(unittest.TestCase):
    def setUp(self):
        self.cd = Cooldown(WARN)
        self.codes = Cooldown.codes(["(a) avail 15% < 25% and largest unit holds 60% of used"])

    def test_codes_are_sorted_prefixes(self):
        self.assertEqual(Cooldown.codes(["(e) unit uses 17.0 GB > 16 GB", "(a) avail", DRAIN_NOTE]), ("(a)", "(e)"))

    def test_a_finding_is_told_once_however_long_it_lasts_and_grows(self):
        """Ticket #143: one warning per unit and finding, not one per interval."""
        r = ("k", 100)
        self.assertEqual(self.cd.nth("k", self.codes, r, 1000.0), 1)
        for t in range(1002, 6000, 2):  # more than an hour, flagged on every tick
            self.cd.expire({"k"}, {"k"}, float(t))
            self.assertIsNone(self.cd.nth("k", self.codes, r, float(t)))

    def test_a_new_code_is_news_after_the_notify_cooldown_and_an_old_one_never_again(self):
        r = ("k", 100)
        self.assertEqual(self.cd.nth("k", self.codes, r, 1000.0), 1)
        self.assertIsNone(self.cd.nth("k", ("(a)", "(b)"), r, 1100.0))  # news, but inside the cooldown
        self.assertEqual(self.cd.nth("k", ("(a)", "(b)"), r, 1181.0), 2)
        self.assertIsNone(self.cd.nth("k", ("(a)",), r, 2000.0))  # (a) was told, (b) was told
        self.assertIsNone(self.cd.nth("k", ("(a)", "(b)"), r, 3000.0))
        self.assertEqual(self.cd.nth("k", ("(a)", "(e)"), r, 3100.0), 3)

    def test_a_quiet_unit_resolves_its_finding_and_the_next_one_is_number_1(self):
        r = ("k", 100)
        self.assertEqual(self.cd.nth("k", self.codes, r, 1000.0), 1)
        t, resolved = 1000.0, []
        while t < 1000.0 + WARN["resolve_after_s"] + 10:
            t += 2
            resolved += self.cd.expire({"k"}, set(), t)[0]
        self.assertEqual(resolved, ["k"])  # reported once, when the quiet period was reached
        self.assertEqual(self.cd.nth("k", self.codes, r, t + 2), 1)

    def test_quiet_counts_from_the_last_flagged_tick_not_the_last_notice(self):
        r = ("k", 100)
        self.assertEqual(self.cd.nth("k", self.codes, r, 1000.0), 1)
        for t in range(1002, 1900, 2):  # flagged on every tick
            self.assertEqual(self.cd.expire({"k"}, {"k"}, float(t)), ([], []))
        self.assertEqual(self.cd.expire({"k"}, set(), 1900.0), ([], []))  # one quiet tick is not a quiet period
        self.assertIsNone(self.cd.nth("k", self.codes, r, 1902.0))

    def test_a_gone_unit_is_reported_and_forgotten(self):
        r = ("k", 100)
        self.cd.nth("k", self.codes, r, 1000.0)
        self.assertEqual(self.cd.expire({"k"}, {"k"}, 1500.0), ([], []))
        self.assertEqual(self.cd.expire(set(), set(), 1502.0), ([], ["k"]))
        self.assertEqual(self.cd.nth("k", self.codes, r, 1504.0), 1)

    def test_since_is_the_first_flagged_tick_of_the_run(self):
        self.cd.expire({"k"}, {"k"}, 1000.0)
        self.cd.expire({"k"}, {"k"}, 1060.0)
        self.assertEqual(self.cd.since["k"], 1000.0)
        self.cd.expire({"k"}, set(), 1062.0 + WARN["resolve_after_s"])
        self.assertNotIn("k", self.cd.since)
        self.cd.expire({"k"}, {"k"}, 2000.0)
        self.assertEqual(self.cd.since["k"], 2000.0)

    def test_recipient_change_resets_cooldown(self):
        self.assertEqual(self.cd.nth("k", self.codes, None, 1000.0), 1)
        self.assertEqual(self.cd.nth("k", self.codes, ("k", 100), 1002.0), 1)
        self.assertIsNone(self.cd.nth("k", self.codes, ("k", 100), 1004.0))
        self.assertEqual(self.cd.nth("k", self.codes, ("k", 100, "b"), 1200.0), 1)


if __name__ == "__main__":
    unittest.main()
