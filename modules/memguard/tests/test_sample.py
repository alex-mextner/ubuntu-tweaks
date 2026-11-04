"""memguard_sample: meminfo/PSI readers, cgroup footprint, process trees, unit enumeration,
rings, fall rate and swap-drain detection, driven against a fake /proc + cgroup tree.

Run: python3 -B -m unittest discover -s modules/memguard/tests
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [MODULE, os.path.join(MODULE, "tests")]
from fakebox import FIXTURE, GB, KB, MB, Box  # noqa: E402
from memguard_config import DEFAULTS  # noqa: E402
from memguard_policy import load_policy  # noqa: E402
from memguard_sample import Sampler, cgroup_footprint, proc_snapshot  # noqa: E402

APP = "user.slice/user-1000.slice/user@1000.service/app.slice/"
LIMITED = "docker.slice/docker-limited.slice"  # a dashed slice nests under its parent slice

OMP = """
[[class]]
name = "omp"
match = { comm = "^omp$" }
actions = [{ stage = "warn", do = "notify" }]
"""


class Footprint(unittest.TestCase):
    def test_footprint_from_fixture_excludes_page_cache(self):
        m = cgroup_footprint(FIXTURE)
        self.assertEqual((m["anon"], m["shmem"], m["swap"]), (536870912, 2097152, 0))
        self.assertEqual(m["footprint"], 538968064)
        self.assertEqual(m["cache"], 11489037107 - 2097152)
        with open(os.path.join(FIXTURE, "memory.current")) as f:
            self.assertGreater(int(f.read()), 20 * m["footprint"])

    def test_swap_counts_toward_footprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copytree(FIXTURE, os.path.join(tmp, "s"))
            with open(os.path.join(tmp, "s", "memory.swap.current"), "w") as f:
                f.write(str(3 * GB))
            self.assertEqual(cgroup_footprint(os.path.join(tmp, "s"))["footprint"], 536870912 + 2097152 + 3 * GB)

    def test_missing_cgroup_is_empty(self):
        self.assertEqual(cgroup_footprint("/nonexistent/cg")["footprint"], 0)


class Sampling(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Box(self.tmp.name)
        self.state_dir = os.path.join(self.tmp.name, "run")
        self.pol_dir = os.path.join(self.tmp.name, "policy.d")
        os.makedirs(self.pol_dir)

    def policy(self, *extra, shipped=True):
        for i, text in enumerate(extra):
            with open(os.path.join(self.pol_dir, f"5{i}-extra.toml"), "w") as f:
                f.write(text)
        dirs = [os.path.join(MODULE, "policy.d")] if shipped else []
        return load_policy(dirs + [self.pol_dir])

    def sampler(self, *extra, shipped=True):
        return Sampler(
            DEFAULTS,
            self.policy(*extra, shipped=shipped),
            cg_root=self.box.cg,
            proc_root=self.box.proc,
            state_dir=self.state_dir,
        )

    def omp_tree(self):
        """launcher 90 -> omp 100 -> (bun 201, rg 202), unscoped."""
        self.box.add_proc(90, 1, "bash", anon=8 * MB)
        self.box.add_proc(100, 90, "omp", anon=1 * GB, cache=256 * MB, swap=512 * MB)
        self.box.add_proc(201, 100, "bun", anon=256 * MB)
        self.box.add_proc(202, 100, "rg", anon=8 * MB)

    def test_proc_snapshot_reads_statm_vmswap_and_uid(self):
        self.box.add_proc(7, 1, "x", anon=4 * KB * 100, cache=4 * KB * 10, swap=3 * GB, uid=42)
        p = proc_snapshot(self.box.proc)[7]
        self.assertEqual((p.ppid, p.comm, p.uid, p.swap), (1, "x", 42, 3 * GB))
        self.assertEqual((p.anon, p.cache), (4 * KB * 100, 4 * KB * 10))

    def test_tree_counts_vmswap_and_pss(self):
        self.omp_tree()
        s = self.sampler(OMP).sample(1000.0)
        unit = s.units["pid-100"]
        self.assertEqual(
            (unit.kind, unit.leader, unit.cgroup, unit.uid, unit.cls.name), ("tree", 100, None, 1000, "omp")
        )
        self.assertEqual(set(unit.pids), {100, 201, 202})
        self.assertEqual(unit.swap, 512 * MB)
        pss = sum(p.anon + p.cache for pid, p in s.procs.items() if pid in unit.pids)
        self.assertEqual(unit.anon, pss)
        self.assertEqual(unit.footprint, pss + 512 * MB)

    def test_tree_falls_back_to_anon_without_smaps_rollup(self):
        self.omp_tree()
        for pid in (100, 201, 202):
            os.remove(os.path.join(self.box.proc, str(pid), "smaps_rollup"))
        unit = self.sampler(OMP).sample(1000.0).units["pid-100"]
        self.assertEqual(unit.anon, 1 * GB + 256 * MB + 8 * MB)

    def test_nested_tree_is_not_counted_by_its_parent(self):
        self.omp_tree()
        self.box.add_proc(200, 100, "omp", anon=2 * GB)
        self.box.add_proc(301, 200, "pytest", anon=1 * GB)
        s = self.sampler(OMP).sample(1000.0)
        self.assertEqual(set(s.units["pid-100"].pids), {100, 201, 202})
        self.assertEqual(set(s.units["pid-200"].pids), {200, 301})

    def test_cgroup_unit_from_app_scope(self):
        scope = self.box.scope(APP + "app-gnome-firefox-123.scope")
        self.box.add_proc(300, 1, "firefox", anon=1 * GB)
        self.box.add_proc(301, 300, "Web Content", anon=1 * GB)
        self.box.write_procs(scope, [301, 300])
        s = self.sampler().sample(1000.0)
        unit = s.units[APP + "app-gnome-firefox-123.scope"]
        self.assertEqual(
            (unit.kind, unit.cgroup, unit.leader, unit.pids, unit.uid, unit.cls.name),
            ("cgroup", APP + "app-gnome-firefox-123.scope", 300, [301, 300], 1000, "desktop-app"),
        )
        self.assertEqual((unit.anon, unit.shmem, unit.swap, unit.footprint), (536870912, 2097152, 0, 538968064))
        self.assertIsNone(s.procs)
        self.assertEqual(s.protected_pids, set())

    def test_terminal_doublestar_enumerates_the_slice_itself(self):
        slice_ = self.box.scope("work.slice")
        self.box.add_proc(700, 1, "worker", anon=1 * GB)
        self.box.write_procs(slice_, [700])
        pol = '[[class]]\nname = "work"\nmatch = { cgroup = "work.slice/**" }\n'
        s = self.sampler(pol).sample(1000.0)
        self.assertEqual(list(s.units), ["work.slice"])
        self.assertEqual(s.units["work.slice"].cls.name, "work")

    def test_cgroup_symlinked_outside_the_root_is_not_a_unit(self):
        # P1-1: a matched directory whose real path leaves the cgroup root is nobody's
        # unit: the daemon would otherwise freeze (write "1") through it
        outside = self.box.scope("work.slice/real.scope")
        self.box.add_proc(700, 1, "worker", anon=1 * GB)
        self.box.write_procs(outside, [700])
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        shutil.move(outside, elsewhere)
        os.symlink(elsewhere, os.path.join(self.box.cg, "work.slice/link.scope"))
        pol = '[[class]]\nname = "work"\nmatch = { cgroup = "work.slice/*.scope" }\n'
        sampler = self.sampler(pol)
        self.assertEqual(sampler._matched_cgroups(), [])
        self.assertEqual(list(sampler.sample(1000.0).units), [])

    def test_deepest_leaf_wins(self):
        parent = self.box.scope(LIMITED)
        child = self.box.scope(LIMITED + "/docker-abc.scope")
        self.box.add_proc(400, 1, "containerd-shim", anon=0.1 * GB, uid=0)
        self.box.add_proc(401, 400, "python3", anon=2 * GB, uid=0)
        self.box.write_procs(parent, [400])
        self.box.write_procs(child, [401])
        pol = f'[[class]]\nname = "docker-slice"\nmatch = {{ cgroup = "{LIMITED}" }}\n'
        s = self.sampler(pol).sample(1000.0)
        self.assertEqual(list(s.units), [LIMITED + "/docker-abc.scope"])
        self.assertEqual(s.units[LIMITED + "/docker-abc.scope"].cls.name, "docker-limited")

    def test_nested_cgroup_pids_count_toward_the_unit(self):
        # memory.stat is hierarchical: a pid in a child cgroup belongs to the matched scope,
        # not to a tree unit of its own, even when the scope's cgroup.procs is empty
        scope = self.box.scope("system.slice/docker-abc.scope")
        child = self.box.scope("system.slice/docker-abc.scope/nested")
        self.box.add_proc(100, 1, "containerd-shim", anon=0.1 * GB, uid=0)
        self.box.add_proc(200, 100, "omp", anon=2 * GB, uid=0)
        self.box.write_procs(scope, [100])
        self.box.write_procs(child, [200])
        s = self.sampler(OMP).sample(1000.0)
        self.assertEqual(list(s.units), ["system.slice/docker-abc.scope"])
        self.assertEqual(s.units["system.slice/docker-abc.scope"].pids, [100, 200])
        self.box.write_procs(scope, [])
        s = self.sampler(OMP).sample(1002.0)
        self.assertEqual(list(s.units), ["system.slice/docker-abc.scope"])
        self.assertEqual(s.units["system.slice/docker-abc.scope"].pids, [200])

    def test_parent_survives_when_child_fails_its_class(self):
        parent = self.box.scope("work.slice")
        child = self.box.scope("work.slice/worker.scope")
        self.box.add_proc(800, 1, "ordinary", anon=1 * GB)
        self.box.write_procs(child, [800])
        pol = (
            '[[class]]\nname = "special"\nmatch = { cgroup = "work.slice/*.scope", comm = "^special$" }\n'
            '[[class]]\nname = "work"\nmatch = { cgroup = "work.slice" }\n'
        )
        s = self.sampler(pol).sample(1000.0)
        self.assertEqual(list(s.units), ["work.slice"])
        self.assertEqual(s.units["work.slice"].pids, [800])
        self.box.add_proc(801, 1, "special", anon=1 * GB)
        self.box.write_procs(child, [801])
        self.box.write_procs(parent, [])
        s = self.sampler(pol).sample(1002.0)
        self.assertEqual(list(s.units), ["work.slice/worker.scope"])

    def test_protected_parent_covers_an_actionable_child(self):
        self.box.scope("work.slice")
        child = self.box.scope("work.slice/worker.scope")
        self.box.add_proc(810, 1, "worker", anon=1 * GB)
        self.box.write_procs(child, [810])
        pol = (
            '[[class]]\nname = "worker"\nmatch = { cgroup = "work.slice/*.scope" }\n'
            '[[class]]\nname = "keep"\nmatch = { cgroup = "work.slice" }\nprotect = true\n'
        )
        s = self.sampler(pol).sample(1000.0)
        self.assertEqual(list(s.units), [])
        self.assertEqual(s.protected_pids, {810})

    def test_leading_slash_glob_enumerates_under_the_root(self):
        scope = self.box.scope("work.slice/worker.scope")
        self.box.add_proc(820, 1, "worker", anon=1 * GB)
        self.box.write_procs(scope, [820])
        pol = '[[class]]\nname = "worker"\nmatch = { cgroup = "/work.slice/*.scope" }\n'
        s = self.sampler(pol).sample(1000.0)
        self.assertEqual(list(s.units), ["work.slice/worker.scope"])

    def test_protected_child_turns_its_parent_into_a_per_pid_unit(self):
        parent = self.box.scope("work.slice")
        child = self.box.scope("work.slice/keep.scope")
        self.box.add_proc(830, 1, "worker", anon=1 * GB, swap=64 * MB)
        self.box.add_proc(831, 1, "keeper", anon=1 * GB)
        self.box.write_procs(parent, [830])
        self.box.write_procs(child, [831])
        pol = (
            '[[class]]\nname = "work"\nmatch = { cgroup = "work.slice" }\n'
            '[[class]]\nname = "keep"\nmatch = { cgroup = "work.slice/keep.scope" }\nprotect = true\n'
        )
        s = self.sampler(pol).sample(1000.0)
        unit = s.units["work.slice"]
        self.assertEqual((unit.kind, unit.cgroup, unit.pids, unit.leader), ("tree", "work.slice", [830], 830))
        self.assertEqual((unit.anon, unit.swap, unit.footprint), (1 * GB, 64 * MB, 1 * GB + 64 * MB))
        self.assertEqual(s.protected_pids, {831})

    def test_dropped_parent_members_never_fall_through_to_a_tree(self):
        parent = self.box.scope("work.slice")
        child = self.box.scope("work.slice/child.scope")
        self.omp_tree()
        self.box.add_proc(840, 1, "worker", anon=1 * GB)
        self.box.write_procs(parent, [100])
        self.box.write_procs(child, [840])
        pol = (
            '[[class]]\nname = "work"\nmatch = { cgroup = "work.slice" }\n'
            '[[class]]\nname = "child"\nmatch = { cgroup = "work.slice/*.scope" }\n'
        )
        s = self.sampler(pol, OMP).sample(1000.0)
        self.assertEqual(list(s.units), ["work.slice/child.scope"])

    def test_non_utf8_comm_and_cmdline_do_not_abort_the_tick(self):
        scope = self.box.scope(APP + "app-gnome-odd-1.scope")
        self.box.add_proc(850, 1, "worker", anon=1 * GB)
        self.box.write_procs(scope, [850])
        for name, text in (("stat", "850 (worker\xff) S 1 850 850 0 -1 0\n"), ("cmdline", "worker\xff\0--x\0")):
            with open(os.path.join(self.box.proc, "850", name), "wb") as f:
                f.write(text.encode("latin-1"))
        pol = '[[class]]\nname = "odd"\nmatch = { cmdline = "--x" }\n'
        s = self.sampler(pol).sample(1000.0)
        self.assertEqual(list(s.units), [APP + "app-gnome-odd-1.scope"])
        self.assertEqual(s.procs[850].comm, "worker\ufffd")

    def test_cgroup_named_like_a_tree_key_keeps_both_units(self):
        scope = self.box.scope("pid-100")
        self.box.add_proc(200, 1, "worker", anon=1 * GB)
        self.box.write_procs(scope, [200])
        self.omp_tree()
        pol = '[[class]]\nname = "odd"\nmatch = { cgroup = "pid-*" }\n'
        s = self.sampler(pol, OMP).sample(1000.0)
        self.assertEqual(sorted(s.units), ["pid-100", "pid-100/tree"])
        self.assertEqual((s.units["pid-100"].pids, s.units["pid-100/tree"].key), ([200], "pid-100/tree"))
        self.assertEqual(set(s.units["pid-100/tree"].pids), {100, 201, 202})

    def test_child_of_a_protected_cgroup_is_excluded_by_ancestry(self):
        # a fork between the parent's and the child's cgroup.procs reads must not surface
        # as an actionable unit inside a protected cgroup: ancestry decides, not pid sets
        self.box.scope("work.slice")
        child = self.box.scope("work.slice/job.scope")
        self.box.add_proc(860, 1, "worker", anon=1 * GB)
        self.box.add_proc(861, 860, "worker", anon=1 * GB)
        self.box.write_procs(child, [860, 861])
        pol = (
            '[[class]]\nname = "job"\nmatch = { cgroup = "work.slice/*.scope" }\n'
            '[[class]]\nname = "keep"\nmatch = { cgroup = "work.slice" }\nprotect = true\n'
        )
        s = self.sampler(pol)
        real = s._cgroup_pids
        s._cgroup_pids = lambda path: [p for p in real(path) if not (path.endswith("work.slice") and p == 861)]
        sample = s.sample(1000.0)
        self.assertEqual(list(sample.units), [])
        self.assertEqual(sample.protected_pids, {860})

    def test_pid_seen_in_parent_and_child_reads_is_counted_once(self):
        parent = self.box.scope("work.slice")
        child = self.box.scope("work.slice/job.scope")
        keep = self.box.scope("work.slice/keep.scope")
        self.box.add_proc(870, 1, "worker", anon=1 * GB)
        self.box.add_proc(871, 1, "keeper", anon=1 * GB)
        self.box.write_procs(parent, [870])
        self.box.write_procs(child, [870])  # migrated between the two reads
        self.box.write_procs(keep, [871])
        pol = (
            '[[class]]\nname = "work"\nmatch = { cgroup = "work.slice" }\n'
            '[[class]]\nname = "keep"\nmatch = { cgroup = "work.slice/keep.scope" }\nprotect = true\n'
        )
        unit = self.sampler(pol).sample(1000.0).units["work.slice"]
        self.assertEqual((unit.kind, unit.pids, unit.footprint), ("tree", [870], 1 * GB))

    def test_fork_inside_a_protected_cgroup_after_its_read_is_not_a_tree(self):
        keep = self.box.scope("work.slice/keep.scope")
        self.box.add_proc(880, 1, "worker", anon=1 * GB)
        self.box.add_proc(881, 880, "omp", anon=1 * GB)
        self.box.write_procs(keep, [880, 881])
        self.box.write_procs(keep, [880])  # 881 forked after cgroup.procs was read; its own cgroup says keep.scope
        with open(os.path.join(self.box.proc, "881", "cgroup"), "w") as f:
            f.write("0::/work.slice/keep.scope\n")
        pol = '[[class]]\nname = "keep"\nmatch = { cgroup = "work.slice/keep.scope" }\nprotect = true\n'
        s = self.sampler(pol, OMP).sample(1000.0)
        self.assertEqual(list(s.units), [])
        self.assertEqual(s.protected_pids, {880})
        # the same for a descendant of a legitimate tree root
        self.omp_tree()
        with open(os.path.join(self.box.proc, "201", "cgroup"), "w") as f:
            f.write("0::/work.slice/keep.scope/sub\n")
        s = self.sampler(pol, OMP).sample(1002.0)
        self.assertEqual(set(s.units["pid-100"].pids), {100, 202})

    def test_pid_in_matched_scope_is_not_in_a_tree(self):
        scope = self.box.scope(APP + "app-gnome-ptyxis-5.scope")
        self.omp_tree()
        self.box.write_procs(scope, [90, 100, 201, 202])
        s = self.sampler(OMP).sample(1000.0)
        self.assertEqual(list(s.units), [APP + "app-gnome-ptyxis-5.scope"])
        self.assertIsNotNone(s.procs)

    def test_protected_pids_are_excluded_and_collected(self):
        scope = self.box.scope(APP + "app-gnome-shell-1.scope")
        self.box.add_proc(500, 1, "gnome-shell", anon=1 * GB)
        self.box.add_proc(501, 500, "helper", anon=0.1 * GB)
        self.box.write_procs(scope, [500, 501])
        self.box.add_proc(600, 1, "sshd", anon=0.01 * GB, uid=0)
        self.omp_tree()
        s = self.sampler(OMP).sample(1000.0)
        self.assertEqual(list(s.units), ["pid-100"])
        self.assertEqual(s.protected_pids, {500, 501, 600})

    def test_ignore_class_unit_is_dropped(self):
        scope = self.box.scope(APP + "app-gnome-firefox-123.scope")
        self.box.add_proc(300, 1, "firefox", anon=1 * GB)
        self.box.write_procs(scope, [300])
        self.omp_tree()
        ignore = '[[class]]\nname = "no-firefox"\nmatch = { comm = "^firefox$" }\nignore = true\n'
        s = self.sampler(OMP, ignore).sample(1000.0)
        self.assertEqual(list(s.units), ["pid-100"])
        self.assertEqual(s.protected_pids, set())
        # an ignored pid stays out of the tree path too
        self.assertNotIn(300, s.units["pid-100"].pids)

    def test_scoped_only_sample_skips_the_proc_scan(self):
        scope = self.box.scope(APP + "app-gnome-firefox-123.scope")
        self.box.add_proc(300, 1, "firefox", anon=1 * GB)
        self.box.write_procs(scope, [300])
        s = self.sampler()
        for i in range(0, 20, 2):
            sample = s.sample(1000.0 + i)
        self.assertIsNone(sample.procs)
        self.assertEqual(list(sample.units), [APP + "app-gnome-firefox-123.scope"])

    def test_rings_track_growth_and_forget_gone_units(self):
        scope = self.box.scope(APP + "app-gnome-firefox-123.scope")
        self.box.add_proc(300, 1, "firefox", anon=1 * GB)
        self.box.write_procs(scope, [300])
        s = self.sampler()
        key = APP + "app-gnome-firefox-123.scope"
        s.sample(1000.0)
        self.box.set_anon(scope, 536870912 + 4 * GB)
        s.sample(1020.0)
        self.assertEqual(s.growth(key, 1020.0, 30), 4 * GB)
        self.assertEqual(s.growth(key, 1020.0, 10), 0)
        for i in range(2, 200, 2):
            s.sample(1020.0 + i)
        self.assertLessEqual(1218.0 - s.rings[key][0][0], DEFAULTS["daemon"]["ring_s"])
        self.assertGreater(len(s.rings[key]), 20)
        shutil.rmtree(scope)
        s.sample(1222.0)
        self.assertEqual(s.rings, {})

    def test_machine_fields(self):
        self.box.set_mem(avail=30 * GB, swap_free_pct=50.0)
        self.box.set_psi(12.5)
        m = self.sampler().sample(1000.0).machine
        self.assertEqual((m.total, m.avail, m.swap_total, m.swap_free), (46 * GB, 30 * GB, 16 * GB, 8 * GB))
        self.assertEqual((m.psi_full_avg10, m.fall_gb_per_min, m.draining, m.drain), (12.5, 0.0, False, None))

    def test_fall_rate_dead_band(self):
        s = self.sampler()
        self.box.set_mem(avail=36.4 * GB)
        s.sample(1000.0)
        self.box.set_mem(avail=36.6 * GB)
        self.assertEqual(s.sample(1060.0).machine.fall_gb_per_min, 0.0)
        s = self.sampler()
        self.box.set_mem(avail=30 * GB)
        s.sample(1000.0)
        self.box.set_mem(avail=24 * GB)
        self.assertAlmostEqual(s.sample(1030.0).machine.fall_gb_per_min, 12.0)
        self.assertAlmostEqual(s.fall_rate(1030.0), 12.0)

    def test_fall_rate_needs_eight_seconds(self):
        s = self.sampler()
        self.box.set_mem(avail=30 * GB)
        s.sample(1000.0)
        self.box.set_mem(avail=24 * GB)
        self.assertEqual(s.sample(1004.0).machine.fall_gb_per_min, 0.0)

    def test_sampler_marks_draining_from_shrinking_swaptotal(self):
        s = self.sampler()
        self.box.set_mem(avail=30 * GB, swap_free_pct=50.0, swap_total=16 * GB)
        self.assertFalse(s.sample(1000.0).machine.draining)
        self.box.set_mem(avail=25 * GB, swap_free_pct=0.0, swap_total=9 * GB)
        m = s.sample(1002.0).machine
        self.assertTrue(m.draining)
        self.assertIsNone(m.drain)
        self.assertEqual(s.swap_total_seen, 16 * GB)
        self.box.set_mem(avail=30 * GB, swap_free_pct=100.0, swap_total=16 * GB)
        self.assertFalse(s.sample(1004.0).machine.draining)
        # a smaller swap that is merely full is not a drain once it has been the largest seen
        s = self.sampler()
        self.box.set_mem(avail=30 * GB, swap_free_pct=0.0, swap_total=9 * GB)
        self.assertFalse(s.sample(1000.0).machine.draining)

    def test_state_file_drain_marks_draining(self):
        os.makedirs(self.state_dir)
        now = time.time()
        live = {"state": "draining", "pid": os.getpid(), "updated": now, "left_kb": 6 * GB // KB}
        with open(os.path.join(self.state_dir, "swap-drain.json"), "w") as f:
            json.dump(live, f)
        s = self.sampler()
        m = s.sample(1000.0, wall=now).machine
        self.assertTrue(m.draining)
        self.assertEqual(m.drain, live)
        with open(os.path.join(self.state_dir, "swap-drain.json"), "w") as f:
            json.dump({**live, "updated": now - 40}, f)
        m = s.sample(1002.0, wall=now).machine
        self.assertFalse(m.draining)
        self.assertIsNone(m.drain)

    def test_drain_swap_in_is_not_a_fall(self):
        os.makedirs(self.state_dir)
        now = time.time()
        state = os.path.join(self.state_dir, "swap-drain.json")
        s = self.sampler()
        self.box.set_mem(avail=30 * GB, swap_free_pct=0.0, swap_total=6 * GB)
        with open(state, "w") as f:
            json.dump({"state": "draining", "pid": os.getpid(), "updated": now, "left_kb": 6 * GB // KB}, f)
        s.sample(1000.0, wall=now)
        self.box.set_mem(avail=24 * GB, swap_free_pct=0.0, swap_total=0)
        with open(state, "w") as f:
            json.dump({"state": "draining", "pid": os.getpid(), "updated": now + 30, "left_kb": 0}, f)
        m = s.sample(1030.0, wall=now + 30).machine
        self.assertTrue(m.draining)
        self.assertEqual(m.fall_gb_per_min, 0.0)
        # the ring restarts when the drain ends: the drop during the drain never reads as a fall
        with open(state, "w") as f:
            json.dump({"state": "idle", "pid": None, "updated": now + 32}, f)
        self.box.set_mem(avail=24 * GB, swap_free_pct=100.0, swap_total=16 * GB)
        m = s.sample(1032.0, wall=now + 32).machine
        self.assertFalse(m.draining)
        self.assertEqual(m.fall_gb_per_min, 0.0)
        self.assertEqual(len(s.sys_ring), 1)

    def test_shrinking_swaptotal_drain_keys_the_ring_on_pages_left(self):
        s = self.sampler()
        self.box.set_mem(avail=30 * GB, swap_free_pct=50.0, swap_total=16 * GB)
        s.sample(1000.0)
        self.box.set_mem(avail=30 * GB, swap_free_pct=0.0, swap_total=6 * GB)
        s.sample(1002.0)
        self.box.set_mem(avail=25 * GB, swap_free_pct=0.0, swap_total=1 * GB)
        m = s.sample(1032.0).machine
        self.assertTrue(m.draining)
        self.assertEqual(m.fall_gb_per_min, 0.0)
        # SwapTotal 0 is a finished swapoff: nothing left to swap in, not "draining" for good
        self.box.set_mem(avail=24 * GB, swap_free_pct=0.0, swap_total=0)
        self.assertFalse(s.sample(1034.0).machine.draining)


if __name__ == "__main__":
    unittest.main()
