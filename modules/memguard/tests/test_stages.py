"""memguard_engine part 2: the critical / recovered stage machine, the freeze-set selection
(largest-first, culprits first per R4) and the persisted frozen set. Pure: the only I/O is
frozen.json in a temp dir and the injected `exists` / `pid_start` callables.

Run: python3 -B -m unittest discover -s modules/memguard/tests
"""

import json
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [MODULE, os.path.join(MODULE, "tests")]
from memguard_config import DEFAULTS  # noqa: E402
from memguard_engine import Frozen, Stages, _cgroup_id, _pid_start  # noqa: E402
from memguard_sample import GB, Machine, Unit  # noqa: E402

TOTAL = 48 * GB
CRITICAL = DEFAULTS["critical"]
TICK = 2.0


def unit(key, gb, protected=False, kind="cgroup", pids=()):
    footprint = int(gb * GB)
    return Unit(
        key=key,
        kind=kind,
        cgroup=key if kind == "cgroup" else None,
        pids=list(pids),
        leader=pids[0] if pids else 0,
        anon=footprint,
        shmem=0,
        swap=0,
        cache=0,
        footprint=footprint,
        uid=1000,
        cls=SimpleNamespace(name="protected" if protected else "apps", protect=protected),
    )


def machine(avail_gb, psi=0.0):
    return Machine(
        total=TOTAL,
        avail=int(avail_gb * GB),
        swap_total=16 * GB,
        swap_free=8 * GB,
        psi_full_avg10=psi,
        fall_gb_per_min=0.0,
        draining=False,
        drain=None,
    )


def units(*keys):
    sizes = {"a": 9, "b": 5, "c": 2}
    out = {k: unit(k, sizes[k]) for k in keys if k in sizes}
    if "p" in keys:
        out["p"] = unit("p", 7, protected=True)
    return out


def kinds(events, kind):
    return [e for e in events if e.kind == kind]


class StagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "frozen.json")
        self.cg_root = os.path.join(self.tmp.name, "cgroup")
        # cgroup identity: relative path -> inode (None = gone); a fake, like `starts`
        self.cg_ids = {"a": 11, "b": 12, "c": 13, "p": 14}
        # process identity: pid -> start time (None = gone); a fake, so the host's own
        # pids 100/101 never leak into the tests
        self.starts = {100: 5000, 101: 5001, 200: 7000}
        self.stages = self.make()

    def make(self, **kw):
        kw.setdefault("pid_start", lambda p: self.starts.get(p))
        kw.setdefault("cgroup_id", lambda path: self.cg_ids.get(os.path.relpath(path, self.cg_root)))
        kw.setdefault("state_path", self.state)
        return Stages(CRITICAL, TICK, cg_root=self.cg_root, **kw)

    def freeze_all(self, keys=("a", "b")):
        """Run one critical tick that freezes exactly `keys` (avail 3 GB)."""
        events = self.stages.step(0.0, machine(3), units(*keys, "p"), {})
        self.assertEqual([e.key for e in kinds(events, "freeze")], list(keys))
        return events

    def on_disk(self):
        """Keys in frozen.json, in file order."""
        with open(self.state) as fh:
            return [f["key"] for f in json.load(fh)["frozen"]]

    # ----------------------------------------------------------------- freeze_set (R4)
    def test_freeze_largest_first_until_projected_30_pct(self):
        # avail 3 GB (6 %): a alone -> 12/48 = 25 %; a+b -> 17/48 = 35 % >= 30
        chosen = self.stages.freeze_set(units("a", "b", "c", "p"), machine(3), {})
        self.assertEqual(chosen, ["a", "b"])

    def test_freeze_prefers_unit_with_live_reason_over_largest(self):
        # R4: c (2 GB) has a live reason -> it goes first; then largest-first until
        # projected >= 30 %: c+a = 14/48 = 29 % (not yet), c+a+b = 19/48 = 40 %
        reasons = {"c": ["(b) grew 1.5 GB in 30 s"]}
        chosen = self.stages.freeze_set(units("a", "b", "c", "p"), machine(3), reasons)
        self.assertEqual(chosen[:2], ["c", "a"])
        self.assertEqual(chosen, ["c", "a", "b"])
        events = self.stages.step(0.0, machine(3), units("a", "b", "c", "p"), reasons)
        self.assertEqual([e.key for e in kinds(events, "freeze")], ["c", "a", "b"])
        self.assertTrue(self.stages.frozen["c"].reason.startswith("(b)"))
        self.assertEqual(self.stages.frozen["a"].reason, "largest")
        self.assertEqual(self.stages.frozen["c"].cls, "apps")
        self.assertEqual(self.stages.frozen["c"].bytes, 2 * GB)

    def test_culprit_alone_suffices_no_largest_added(self):
        # R4: avail 12 GB, b is the culprit: 12+5 = 17 GB = 35 % -> only b, a untouched
        chosen = self.stages.freeze_set(units("a", "b", "c", "p"), machine(12), {"b": ["(c) grew"]})
        self.assertEqual(chosen, ["b"])

    def test_protected_never_in_freeze_set(self):
        chosen = self.stages.freeze_set(units("c", "p"), machine(3), {"p": ["(a) largest"]})
        self.assertEqual(chosen, ["c"])
        self.assertNotIn("p", chosen)

    def test_already_frozen_units_count_toward_projection_and_are_not_repicked(self):
        self.freeze_all(("a", "b"))
        # a and b frozen: 3+9+5 = 17 GB = 35 % projected -> nothing more to freeze
        self.assertEqual(self.stages.freeze_set(units("a", "b", "c", "p"), machine(3), {}), [])
        events = self.stages.step(TICK, machine(3), units("a", "b", "c", "p"), {})
        self.assertEqual(kinds(events, "freeze"), [])
        self.assertEqual(set(self.stages.frozen), {"a", "b"})

    def test_freeze_records_cgroup_and_pids_for_either_action_path(self):
        us = {"t": unit("t", 9, kind="tree", pids=(100, 101)), "a": unit("a", 9, pids=(200,))}
        self.stages.step(0.0, machine(3), us, {})
        self.assertEqual(self.stages.frozen["t"].cgroup, None)
        self.assertEqual(self.stages.frozen["t"].pids, [100, 101])
        self.assertEqual(self.stages.frozen["a"].cgroup, "a")
        self.assertEqual(self.stages.frozen["a"].pids, [200])

    # ----------------------------------------------------------------- recovered / countdown
    def test_recovered_needs_one_full_tick_then_countdown_30(self):
        self.freeze_all()
        events = self.stages.step(TICK, machine(20), units("a", "b", "p"), {})
        self.assertEqual(events, [])
        self.assertIsNone(self.stages.countdown_until)
        now = 2 * TICK
        events = self.stages.step(now, machine(20), units("a", "b", "p"), {})
        self.assertEqual(len(kinds(events, "recovered")), 1)
        self.assertEqual(self.stages.countdown_until, now + CRITICAL["resume_countdown_s"])
        countdown = kinds(events, "countdown")
        self.assertEqual(len(countdown), 1)
        self.assertEqual(countdown[0].remaining, CRITICAL["resume_countdown_s"])

    def test_dip_below_30_before_the_full_tick_restarts_the_wait(self):
        self.freeze_all()
        self.stages.step(TICK, machine(20), units("a", "b", "p"), {})
        self.stages.step(2 * TICK, machine(12), units("a", "b", "p"), {})
        events = self.stages.step(3 * TICK, machine(20), units("a", "b", "p"), {})
        self.assertEqual(kinds(events, "recovered"), [])
        self.assertIsNone(self.stages.countdown_until)

    def test_countdown_expiry_thaws_largest_last(self):
        self.freeze_all()
        self.stages.step(TICK, machine(20), units("a", "b", "p"), {})
        self.stages.step(2 * TICK, machine(20), units("a", "b", "p"), {})
        mid = 2 * TICK + 10
        events = self.stages.step(mid, machine(20), units("a", "b", "p"), {})
        self.assertEqual(kinds(events, "thaw"), [])
        self.assertEqual(kinds(events, "countdown")[0].remaining, 20)
        end = 2 * TICK + CRITICAL["resume_countdown_s"]
        events = self.stages.step(end, machine(20), units("a", "b", "p"), {})
        thaws = kinds(events, "thaw")
        self.assertEqual([e.key for e in thaws], ["b", "a"])
        self.assertEqual([e.frozen.key for e in thaws], ["b", "a"])
        self.assertEqual(self.stages.frozen, {})
        self.assertIsNone(self.stages.countdown_until)
        # the file keeps the set until the daemon has thawed and saved: a crash in between
        # must not lose a stopped unit
        self.assertEqual(self.on_disk(), ["a", "b"])
        self.assertTrue(self.stages.dirty)
        self.stages.commit()
        self.assertFalse(self.stages.dirty)
        self.assertEqual(self.on_disk(), [])

    def test_unmeasured_tick_during_countdown_neither_expires_nor_advances_it(self):
        self.freeze_all()
        self.stages.step(TICK, machine(20), units("a", "b", "p"), {})
        self.stages.step(2 * TICK, machine(20), units("a", "b", "p"), {})
        end = 2 * TICK + CRITICAL["resume_countdown_s"]
        broken = Machine(0, 0, 0, 0, 0.0, 0.0, False, None)
        self.assertEqual(self.stages.step(end, broken, units("a", "b", "p"), {}), [])
        self.assertEqual(set(self.stages.frozen), {"a", "b"})
        events = self.stages.step(end + TICK, machine(20), units("a", "b", "p"), {})
        self.assertEqual([e.key for e in kinds(events, "thaw")], ["b", "a"])

    def test_full_recovery_makes_the_next_critical_a_new_episode(self):
        self.freeze_all()
        self.stages.step(TICK, machine(20), units("a", "b", "p"), {})
        self.stages.step(2 * TICK, machine(20), units("a", "b", "p"), {})
        end = 2 * TICK + CRITICAL["resume_countdown_s"]
        self.stages.step(end, machine(20), units("a", "b", "p"), {})
        self.assertLess(end + TICK, CRITICAL["cooldown_s"])
        events = self.stages.step(end + TICK, machine(3), units("a", "b", "p"), {})
        self.assertEqual(len(kinds(events, "critical")), 1)

    def test_critical_during_countdown_cancels(self):
        self.freeze_all()
        self.stages.step(TICK, machine(20), units("a", "b", "p"), {})
        self.stages.step(2 * TICK, machine(20), units("a", "b", "p"), {})
        self.assertIsNotNone(self.stages.countdown_until)
        before = dict(self.stages.frozen)
        events = self.stages.step(3 * TICK, machine(3), units("a", "b", "p"), {})
        self.assertEqual(len(kinds(events, "cancel")), 1)
        self.assertIsNone(self.stages.countdown_until)
        self.assertEqual(self.stages.frozen, before)

    def test_cancel_countdown_keeps_frozen_until_resume(self):
        self.freeze_all()
        self.stages.step(TICK, machine(20), units("a", "b", "p"), {})
        self.stages.step(2 * TICK, machine(20), units("a", "b", "p"), {})
        self.assertTrue(self.stages.cancel_countdown())
        self.assertFalse(self.stages.cancel_countdown())
        self.assertIsNone(self.stages.countdown_until)
        # the countdown does not restart by itself: avail stays high, nothing thaws
        for i in range(3, 30):
            events = self.stages.step(i * TICK, machine(20), units("a", "b", "p"), {})
            self.assertEqual(kinds(events, "thaw"), [])
        self.assertEqual(set(self.stages.frozen), {"a", "b"})
        # ... nor after a daemon restart: the hold is on disk
        restarted = self.make()
        self.assertEqual(sorted(f.key for f in restarted.load()), ["a", "b"])
        self.assertTrue(restarted.held)
        for i in range(30, 60):
            events = restarted.step(i * TICK, machine(20), units("a", "b", "p"), {})
            self.assertEqual(kinds(events, "thaw"), [])
        got = self.stages.resume("a")
        self.assertIsInstance(got, Frozen)
        self.assertEqual(got.key, "a")
        self.assertEqual(set(self.stages.frozen), {"b"})
        self.assertTrue(self.stages.dirty)
        self.assertEqual([f.key for f in self.stages.resume_all()], ["b"])
        self.assertEqual(self.stages.frozen, {})
        self.assertEqual(self.stages.resume_all(), [])

    def test_cancelled_countdown_restarts_after_the_next_critical(self):
        self.freeze_all()
        self.stages.step(TICK, machine(20), units("a", "b", "p"), {})
        self.stages.step(2 * TICK, machine(20), units("a", "b", "p"), {})
        self.stages.cancel_countdown()
        self.stages.step(3 * TICK, machine(3), units("a", "b", "p"), {})
        self.stages.step(4 * TICK, machine(20), units("a", "b", "p"), {})
        events = self.stages.step(5 * TICK, machine(20), units("a", "b", "p"), {})
        self.assertEqual(len(kinds(events, "recovered")), 1)

    def test_resume_unknown_returns_none(self):
        self.assertIsNone(self.stages.resume("nope"))

    # ----------------------------------------------------------------- persistence
    def test_frozen_json_round_trip_and_stale_entries(self):
        us = units("a", "b", "p")
        us["t"] = unit("t", 9, kind="tree", pids=(100, 101))
        events = self.stages.step(0.0, machine(3), us, {})
        self.assertEqual({e.key for e in kinds(events, "freeze")}, {"a", "t"})
        self.assertTrue(os.path.exists(self.state))
        self.assertEqual(os.listdir(self.tmp.name).count("frozen.json.tmp"), 0)
        self.assertEqual(self.stages.frozen["t"].starts, [5000, 5001])
        self.assertEqual(self.stages.frozen["a"].starts, [])

        fresh = self.make()
        loaded = fresh.load()
        self.assertEqual(sorted(f.key for f in loaded), ["a", "t"])
        self.assertEqual(loaded.stale, [])
        self.assertEqual(set(fresh.frozen), {"a", "t"})
        self.assertEqual(fresh.frozen["t"].pids, [100, 101])

        self.cg_ids["a"] = None
        del self.starts[100]
        gone = self.make()
        loaded = gone.load()
        self.assertEqual([f.key for f in loaded], ["t"])
        self.assertEqual([f.key for f in loaded.stale], ["a"])
        self.assertEqual(set(gone.frozen), {"t"})
        self.assertEqual(gone.frozen["t"].pids, [101])  # the dead root is not re-stopped
        # the stale entry is gone from disk too, the trimmed tree rewritten
        self.assertEqual(self.on_disk(), ["t"])

        self.starts.clear()
        dead = self.make()
        loaded = dead.load()
        self.assertEqual(loaded, [])
        self.assertEqual([f.key for f in loaded.stale], ["t"])

    def test_load_never_reapplies_to_a_reused_pid(self):
        us = {"t": unit("t", 9, kind="tree", pids=(100, 101))}
        self.stages.step(0.0, machine(3), us, {})
        # the tree died while the daemon was down; pid 101 now belongs to someone else
        self.starts = {101: 9999}
        loaded = self.make().load()
        self.assertEqual(loaded, [])
        self.assertEqual([f.key for f in loaded.stale], ["t"])

    def test_tree_pids_gone_at_freeze_time_are_not_recorded(self):
        del self.starts[101]
        us = {"t": unit("t", 9, kind="tree", pids=(100, 101))}
        self.stages.step(0.0, machine(3), us, {})
        self.assertEqual((self.stages.frozen["t"].pids, self.stages.frozen["t"].starts), ([100], [5000]))

    def test_load_without_file_is_empty_and_state_dir_is_created_on_save(self):
        loaded = self.stages.load()
        self.assertEqual((list(loaded), loaded.stale, loaded.error), ([], [], None))
        nested = self.make(state_path=os.path.join(self.tmp.name, "run", "memguard", "frozen.json"))
        nested.step(0.0, machine(3), units("a", "p"), {})
        self.assertTrue(os.path.exists(nested.state_path))

    def test_unreadable_file_is_empty_with_error_and_left_in_place(self):
        for text in (
            "{not json",
            "[]",
            '{"schema": 2, "frozen": []}',
            '{"schema": 1, "frozen": [{"key": "t"}]}',
            '{"schema": 1, "frozen": [{"key": "t", "cgroup": 42, "cgroup_id": 7, "pids": [], "starts": [], '
            '"cls": "x", "bytes": 1, "since": 0, "reason": "largest"}]}',
            '{"schema": 1, "frozen": [{"key": "t", "cgroup": "t", "cgroup_id": "7", "pids": [], "starts": [], '
            '"cls": "x", "bytes": 1, "since": 0, "reason": "largest"}]}',
            '{"schema": 1, "frozen": [{"key": "t", "cgroup": null, "cgroup_id": null, "pids": 1234, "starts": [], '
            '"cls": "x", "bytes": 1, "since": 0, "reason": "largest"}]}',
            '{"schema": 1, "frozen": [{"key": "t", "cgroup": null, "cgroup_id": null, "pids": [100], "starts": [], '
            '"cls": "x", "bytes": 1, "since": 0, "reason": "largest"}]}',
        ):
            with open(self.state, "w") as f:
                f.write(text)
            loaded = self.stages.load()
            self.assertEqual(loaded, [], text)
            self.assertIn(self.state, loaded.error or "", text)
            self.assertEqual(self.stages.frozen, {})
            with open(self.state) as f:
                self.assertEqual(f.read(), text)  # not overwritten: an operator can still read it

    def test_frozen_unit_that_exited_is_dropped(self):
        self.freeze_all()
        self.cg_ids["a"] = None
        events = self.stages.prune(units("b", "p"))
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0].kind, events[0].key, events[0].reason), ("thaw", "a", "exited"))
        self.assertEqual(events[0].frozen.key, "a")
        self.assertEqual(set(self.stages.frozen), {"b"})
        self.stages.commit()
        self.assertEqual(self.on_disk(), ["b"])
        self.assertEqual(self.stages.prune(units("b")), [])

    def test_untracked_but_live_unit_is_thawed_not_forgotten(self):
        # a tree whose root died while a stopped child lives on vanishes from the sample
        # but must still be thawed from the record
        us = {"t": unit("t", 9, kind="tree", pids=(100, 101)), "a": unit("a", 9, pids=(200,))}
        self.stages.step(0.0, machine(3), us, {})
        del self.starts[100]
        events = self.stages.prune({"a": us["a"]})
        self.assertEqual([(e.key, e.reason) for e in events], [("t", "untracked")])
        self.assertEqual(events[0].frozen.pids, [100, 101])
        self.assertEqual(set(self.stages.frozen), {"a"})
        self.assertTrue(self.stages.dirty)

    def test_reclassified_unit_is_thawed_and_refrozen_the_right_way(self):
        # a reload protects a child of frozen cgroup "a": the sampler now lists "a" as a
        # per-pid tree, so the whole-cgroup freeze (which holds the child) must go
        self.freeze_all()
        as_tree = {"a": unit("a", 9, kind="tree", pids=(200,)), "b": unit("b", 5), "p": unit("p", 7, protected=True)}
        events = self.stages.prune(as_tree)
        self.assertEqual([(e.key, e.reason) for e in events], [("a", "reclassified")])
        self.assertEqual(events[0].frozen.cgroup, "a")
        self.assertEqual(set(self.stages.frozen), {"b"})
        events = self.stages.step(TICK, machine(3), as_tree, {})
        self.assertEqual([e.key for e in kinds(events, "freeze")], ["a"])
        self.assertIsNone(self.stages.frozen["a"].cgroup)
        self.assertEqual(self.stages.frozen["a"].pids, [200])
        # the freeze saved, but the pending cgroup thaw is still on disk until the daemon
        # commits: a crash in between must not lose the cgroup.freeze to clear
        with open(self.state) as fh:
            data = json.load(fh)
        self.assertEqual(sorted(f["key"] for f in data["frozen"]), ["a", "b"])
        self.assertEqual([(f["key"], f["cgroup"]) for f in data["pending"]], [("a", "a")])
        # ... and a restart finishes that thaw while re-applying the tree freeze, no mix-up
        restarted = self.make()
        loaded = restarted.load()
        self.assertEqual(sorted(f.key for f in loaded), ["a", "b"])
        self.assertIsNone(restarted.frozen["a"].cgroup)
        self.assertEqual([(f.key, f.cgroup) for f in loaded.thaw], [("a", "a")])
        self.assertTrue(restarted.dirty)
        restarted.commit()
        self.assertFalse(restarted.dirty)
        self.assertEqual(self.make().load().thaw, [])
        self.stages.commit()
        self.assertEqual(sorted(self.on_disk()), ["a", "b"])
        self.assertFalse(self.stages.dirty)

    def test_pending_thaw_of_a_gone_unit_is_stale_at_restart(self):
        self.freeze_all()
        self.stages.resume("a")  # handed out, daemon crashes before commit; meanwhile a exits
        self.cg_ids["a"] = None
        loaded = self.make().load()
        self.assertEqual(([f.key for f in loaded], loaded.thaw, [f.key for f in loaded.stale]), (["b"], [], ["a"]))
        with open(self.state) as fh:
            self.assertEqual(json.load(fh)["pending"], [])

    def test_hold_cleared_by_a_critical_is_persisted(self):
        self.freeze_all()
        self.stages.step(TICK, machine(20), units("a", "b", "p"), {})
        self.stages.step(2 * TICK, machine(20), units("a", "b", "p"), {})
        self.stages.cancel_countdown()
        # critical again with the projection already met: no freeze, no freeze-path save
        events = self.stages.step(3 * TICK, machine(3), units("a", "b", "p"), {})
        self.assertEqual(kinds(events, "freeze"), [])
        self.assertFalse(self.stages.held)
        restarted = self.make()
        restarted.load()
        self.assertFalse(restarted.held)

    def test_cgroup_gone_between_sample_and_freeze_is_not_recorded(self):
        self.cg_ids["a"] = None
        events = self.stages.step(0.0, machine(3), units("a", "b", "c", "p"), {})
        self.assertEqual([e.key for e in kinds(events, "freeze")], ["b"])  # a was picked, then found gone
        self.assertNotIn("a", self.stages.frozen)
        # the next sample no longer lists a; selection carries on with what is there
        events = self.stages.step(TICK, machine(3), units("b", "c", "p"), {})
        self.assertEqual([e.key for e in kinds(events, "freeze")], ["c"])
        # nor does a record with no identity ever count as alive
        self.stages.frozen["x"] = Frozen("x", "x", None, [], [], "apps", GB, 0.0, "largest")
        self.cg_ids["x"] = None
        self.assertEqual([e.reason for e in self.stages.prune(units("b", "c", "p"))], ["exited"])

    def test_tree_with_a_dead_member_is_trimmed_back_to_the_fast_path(self):
        us = {"t": unit("t", 9, kind="tree", pids=(100, 101))}
        self.stages.step(0.0, machine(3), us, {})
        del self.starts[101]
        shrunk = {"t": unit("t", 9, kind="tree", pids=(100,))}
        self.assertEqual(self.stages.prune(shrunk), [])
        self.assertEqual((self.stages.frozen["t"].pids, self.stages.frozen["t"].starts), ([100], [5000]))
        probes = []
        self.stages.pid_start = lambda p: probes.append(p) or self.starts.get(p)
        self.assertEqual(self.stages.prune(shrunk), [])
        self.assertEqual(probes, [100])

    def test_now_protected_unit_is_thawed(self):
        self.freeze_all()
        now_protected = {"a": unit("a", 9, protected=True), "b": unit("b", 5)}
        events = self.stages.prune(now_protected)
        self.assertEqual([(e.key, e.reason) for e in events], [("a", "reclassified")])
        self.assertEqual(self.stages.freeze_set(now_protected, machine(3), {}), [])

    def test_tree_that_lost_a_live_member_is_thawed(self):
        # a reload protects child 101 of frozen tree "t": the sampler lists "t" with [100]
        # only, while 101 is still stopped by our SIGSTOP
        us = {"t": unit("t", 9, kind="tree", pids=(100, 101))}
        self.stages.step(0.0, machine(3), us, {})
        shrunk = {"t": unit("t", 9, kind="tree", pids=(100,))}
        events = self.stages.prune(shrunk)
        self.assertEqual([(e.key, e.reason) for e in events], [("t", "reclassified")])
        self.assertEqual(events[0].frozen.pids, [100, 101])
        # a member that merely exited is not a reclassification
        self.stages.step(TICK, machine(3), us, {})
        del self.starts[101]
        self.assertEqual(self.stages.prune(shrunk), [])

    def test_tree_whose_processes_all_died_under_a_reused_key_is_exited(self):
        # the tree died; a new matching process got pid 100 and the sampler lists it
        # under the same key "pid-100": not ours, nothing to thaw, and it must become
        # freezable again
        us = {"t": unit("t", 9, kind="tree", pids=(100, 101))}
        self.stages.step(0.0, machine(3), us, {})
        self.starts = {100: 9999}
        relisted = {"t": unit("t", 9, kind="tree", pids=(100,))}
        events = self.stages.prune(relisted)
        self.assertEqual([(e.key, e.reason) for e in events], [("t", "exited")])
        self.assertEqual(self.stages.freeze_set(relisted, machine(3), {}), ["t"])
        # same membership, recycled single pid: caught by the identity probe too
        self.stages.step(TICK, machine(3), relisted, {})
        self.starts = {100: 12345}
        self.assertEqual([e.reason for e in self.stages.prune(relisted)], ["exited"])

    def test_tree_with_a_member_we_never_stopped_is_thawed_for_refreeze(self):
        us = {"t": unit("t", 9, kind="tree", pids=(100, 101))}
        self.stages.step(0.0, machine(3), us, {})
        self.starts[102] = 5002  # forked between the sample and the SIGSTOP
        grown = {"t": unit("t", 9, kind="tree", pids=(100, 101, 102))}
        events = self.stages.prune(grown)
        self.assertEqual([(e.key, e.reason) for e in events], [("t", "reclassified")])
        events = self.stages.step(TICK, machine(3), grown, {})
        self.assertEqual([e.key for e in kinds(events, "freeze")], ["t"])
        self.assertEqual(self.stages.frozen["t"].pids, [100, 101, 102])

    def test_unchanged_tree_costs_one_rotating_identity_probe_per_tick(self):
        us = {"t": unit("t", 9, kind="tree", pids=(100, 101))}
        self.stages.step(0.0, machine(3), us, {})
        probes = []
        self.stages.pid_start = lambda p: probes.append(p) or self.starts.get(p)
        for _ in range(4):
            self.assertEqual(self.stages.prune(us), [])
        self.assertEqual(len(probes), 4)
        self.assertEqual(set(probes), {100, 101})  # every member gets re-verified in turn
        # a member recycled under the same pid with the membership unchanged is caught
        # within len(pids) ticks
        self.starts[101] = 4242
        reasons = [e.reason for _ in range(2) for e in self.stages.prune(us)]
        self.assertEqual(reasons, ["reclassified"])

    def test_pid_start_parses_stat_with_any_comm_bytes(self):
        # the default probe reads /proc/<pid>/stat; a comm may hold ")" and non-UTF-8 bytes
        proc_root = os.path.join(self.tmp.name, "proc")
        os.makedirs(os.path.join(proc_root, "4242"))
        fields = ["S", "1", "4242", "4242", "0", "-1", "4194560"] + ["0"] * 12 + ["777"] + ["0"] * 30
        with open(os.path.join(proc_root, "4242", "stat"), "wb") as f:
            f.write(b"4242 (we)ird\xff) " + " ".join(fields).encode() + b"\n")
        self.assertEqual(_pid_start(4242, proc_root), 777)
        self.assertIsNone(_pid_start(4243, proc_root))
        self.assertIsInstance(_pid_start(os.getpid()), int)  # the real /proc parses too

    def test_cgroup_recreated_at_the_same_path_is_exited_and_freezable_again(self):
        self.freeze_all()
        self.assertEqual(self.stages.frozen["a"].cgroup_id, 11)
        self.cg_ids["a"] = 99  # the scope was killed and a new one took its path
        events = self.stages.prune(units("a", "b", "p"))
        self.assertEqual([(e.key, e.reason) for e in events], [("a", "exited")])
        self.assertEqual(self.stages.freeze_set(units("a", "b", "p"), machine(3), {}), ["a"])
        self.stages.commit()  # the daemon acts on prune's events and commits before step
        # and at restart the stale record is dropped the same way
        self.stages.step(TICK, machine(3), units("a", "b", "p"), {})
        self.cg_ids["a"] = 100
        loaded = self.make().load()
        self.assertEqual(([f.key for f in loaded], [f.key for f in loaded.stale]), (["b"], ["a"]))

    def test_cgroup_id_is_the_directory_inode(self):
        path = os.path.join(self.cg_root, "a")
        os.makedirs(path)
        self.assertEqual(_cgroup_id(path), os.stat(path).st_ino)
        self.assertIsNone(_cgroup_id(os.path.join(self.cg_root, "nope")))

    def test_frozen_footprint_follows_the_sample(self):
        # a kill below the leader shrinks frozen "a" from 9 GB to 1 GB: the projection
        # must not keep crediting 9 GB, or nothing else gets frozen under pressure
        self.freeze_all()
        shrunk = {"a": unit("a", 1), "b": unit("b", 5), "c": unit("c", 2), "p": unit("p", 7, protected=True)}
        self.assertEqual(self.stages.prune(shrunk), [])
        self.assertEqual(self.stages.frozen["a"].bytes, 1 * GB)
        # 3 + 1 + 5 = 9 GB = 19 % < 30: c (2 GB) is next
        self.assertEqual(self.stages.freeze_set(shrunk, machine(3), {}), ["c"])

    # ----------------------------------------------------------------- critical events
    def test_freeze_set_cannot_reach_target_logs_once(self):
        # only a protected unit is left: 3 GB = 6 % and nothing to freeze
        events = self.stages.step(0.0, machine(3), units("p"), {})
        self.assertEqual(len(kinds(events, "critical")), 2)
        unreachable = [e for e in events if e.reason == "cannot reach 30 %"]
        self.assertEqual(len(unreachable), 1)
        self.assertEqual(self.stages.step(TICK, machine(3), units("p"), {}), [])
        self.assertEqual(self.stages.step(2 * TICK, machine(3), units("p"), {}), [])
        # a new freezable unit resets the "stop trying" latch
        events = self.stages.step(3 * TICK, machine(3), units("c", "p"), {})
        self.assertEqual([e.key for e in kinds(events, "freeze")], ["c"])

    def test_cannot_reach_is_said_again_with_the_next_critical_event(self):
        cooldown = CRITICAL["cooldown_s"]
        self.stages.step(0.0, machine(3), units("p"), {})
        self.stages.step(TICK, machine(20), units("p"), {})  # calm, nothing frozen
        self.assertEqual(self.stages.step(2 * TICK, machine(3), units("p"), {}), [])
        events = self.stages.step(cooldown, machine(3), units("p"), {})
        self.assertEqual([e.reason for e in events if "cannot" in e.reason], ["cannot reach 30 %"])

    def test_critical_event_rate_limited_by_cooldown_s(self):
        cooldown = CRITICAL["cooldown_s"]
        events = self.stages.step(0.0, machine(3), units("a", "b", "p"), {})
        crit = [e for e in kinds(events, "critical") if e.key is None and "cannot" not in e.reason]
        self.assertEqual(len(crit), 1)
        self.assertIn("6 %", crit[0].reason)
        for t in (TICK, 100.0, cooldown - TICK):
            events = self.stages.step(t, machine(3), units("a", "b", "p"), {})
            self.assertEqual(kinds(events, "critical"), [])
        events = self.stages.step(cooldown, machine(3), units("a", "b", "p"), {})
        self.assertEqual(len(kinds(events, "critical")), 1)

    def test_psi_critical_names_psi_in_the_reason(self):
        events = self.stages.step(0.0, machine(20, psi=35.0), units("a", "p"), {})
        crit = kinds(events, "critical")
        self.assertEqual(len(crit), 1)
        self.assertIn("psi", crit[0].reason)

    def test_unmeasured_machine_is_never_critical(self):
        self.freeze_all()
        broken = Machine(0, 0, 0, 0, 0.0, 0.0, False, None)
        self.assertEqual(self.stages.step(TICK, broken, units("a", "b", "p"), {}), [])
        self.assertEqual(set(self.stages.frozen), {"a", "b"})


if __name__ == "__main__":
    unittest.main()
