"""memguard_actions: freeze/thaw/kill through cgroup files or literal pids (R4/R5), the
bounded off-thread hook runner, the schema-1 hook JSON, notify delivery and the display
resolvers. `os.kill` is patched everywhere a pid would be signalled; cgroup files live in a
temp tree; the display `exec` tests run small shell commands.

Run: python3 -B -m unittest discover -s modules/memguard/tests
"""

import ast
import json
import os
import pwd
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [MODULE, os.path.join(MODULE, "tests")]
import memguard_actions as act  # noqa: E402
from fakebox import Box  # noqa: E402
from memguard_engine import DRAIN_NOTE  # noqa: E402
from memguard_policy import Action  # noqa: E402
from memguard_sample import GB, Machine, Proc, Unit  # noqa: E402

TOTAL = 48 * GB
FIXTURES = os.path.join(MODULE, "tests", "fixtures")
APPS = os.path.join(FIXTURES, "applications")
SCOPE = "user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-org.gnome.Nautilus-4242.scope"
HOOK_KEYS = {
    "schema", "stage", "class", "unit", "cgroup", "pids", "leader", "footprint", "growth_30s",
    "top", "machine", "draining", "reasons", "nth",
}  # fmt: skip


def unit(key=SCOPE, kind="cgroup", pids=(100, 201, 202), leader=100, gb=9.0, protected=False, display=None):
    footprint = int(gb * GB)
    return Unit(
        key=key,
        kind=kind,
        cgroup=key if kind == "cgroup" else None,
        pids=list(pids),
        leader=leader,
        anon=footprint,
        shmem=0,
        swap=0,
        cache=0,
        footprint=footprint,
        uid=os.getuid(),
        cls=SimpleNamespace(name="protected" if protected else "apps", protect=protected, display=display or {}),
    )


LAUNCHER = 50  # the shell / gnome-shell / containerd-shim that started a scope's leader: alive, outside


def procs_with_children():
    """leader 100 (started by the launcher outside), bun 201 at 6 GB, node 202 at 1 GB."""
    return {
        100: Proc(ppid=LAUNCHER, comm="omp", anon=1 * GB, cache=0, swap=0, uid=1000),
        201: Proc(ppid=100, comm="bun", anon=6 * GB, cache=0, swap=0, uid=1000),
        202: Proc(ppid=100, comm="node", anon=1 * GB, cache=0, swap=0, uid=1000),
    }


def machine(avail_gb=7.0, draining=False, fall=0.0):
    return Machine(
        total=TOTAL,
        avail=int(avail_gb * GB),
        swap_total=16 * GB,
        swap_free=2 * GB,
        psi_full_avg10=4.0,
        fall_gb_per_min=fall,
        draining=draining,
        drain=None,
    )


class Collect(list):
    def __call__(self, msg, prio=None):
        self.append(msg)


class CgroupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Box(self.tmp.name)
        self.cg_root = self.box.cg
        self.scope = os.path.join(self.cg_root, SCOPE)
        os.makedirs(self.scope)
        for name, text in (("cgroup.freeze", "0\n"), ("cgroup.kill", "")):
            with open(os.path.join(self.scope, name), "w") as f:
                f.write(text)
        for pid, ppid, comm in ((100, LAUNCHER, "omp"), (201, 100, "bun"), (202, 100, "node")):
            self.box.add_proc(pid, ppid, comm, anon=1 * GB)
        self.box.write_procs(self.scope, [100, 201, 202])
        self.cg = act.Cgroup(self.cg_root, proc_root=self.box.proc)

    def test_kill_reaches_a_child_in_a_nested_cgroup(self):
        """Review: the sampler enumerates descendants; a worker in `<scope>/nested` is a
        member too and must be killable."""
        nested = os.path.join(self.scope, "nested")
        os.makedirs(nested)
        self.box.write_procs(nested, [201])
        self.box.write_procs(self.scope, [100, 202])
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), procs_with_children())
        self.assertEqual((kill.call_args_list, got), ([mock.call(201, signal.SIGKILL)], [201]))

    def read(self, name):
        with open(os.path.join(self.scope, name)) as f:
            return f.read()

    def test_cgroup_file_writes_never_follow_a_symlink(self):
        # P1-1: a policy-steered path must not let the root daemon write through a
        # symlinked cgroup.freeze / cgroup.kill into some other file
        victim = os.path.join(self.tmp.name, "victim")
        with open(victim, "w") as f:
            f.write("untouched")
        for name in ("cgroup.freeze", "cgroup.kill"):
            os.remove(os.path.join(self.scope, name))
            os.symlink(victim, os.path.join(self.scope, name))
        with mock.patch("os.kill") as kill:
            with self.assertRaises(OSError):
                self.cg.freeze(unit())
            orphan = {p: Proc(ppid=1, comm="w", anon=9 * GB, cache=0, swap=0, uid=1000) for p in (100, 201, 202)}
            with self.assertRaises(OSError):
                self.cg.kill(unit(), orphan)
        kill.assert_not_called()
        with open(victim) as f:
            self.assertEqual(f.read(), "untouched")
        # the opened file must be the one lstat names: an identity mismatch is refused
        os.remove(os.path.join(self.scope, "cgroup.freeze"))
        with open(os.path.join(self.scope, "cgroup.freeze"), "w") as f:
            f.write("0\n")
        real_lstat = os.lstat
        with mock.patch(
            "os.lstat",
            side_effect=lambda p, **kw: os.stat(self.cg_root) if p.endswith("cgroup.freeze") else real_lstat(p, **kw),
        ):
            with self.assertRaises(OSError):
                self.cg.freeze(unit())
        self.assertEqual(self.read("cgroup.freeze"), "0\n")

    def test_freeze_writes_cgroup_freeze_1_and_thaw_0(self):
        with mock.patch("os.kill") as kill:
            self.cg.freeze(unit())
            self.assertEqual(self.read("cgroup.freeze"), "1")
            self.cg.thaw(unit())
            self.assertEqual(self.read("cgroup.freeze"), "0")
        kill.assert_not_called()

    def test_thaw_accepts_a_frozen_record(self):
        """The countdown thaws from the persisted record (cgroup + pids), not a live Unit."""
        record = SimpleNamespace(key=SCOPE, cgroup=SCOPE, pids=[100, 201, 202])
        with mock.patch("os.kill") as kill:
            self.cg.freeze(unit())
            self.cg.thaw(record)
        self.assertEqual(self.read("cgroup.freeze"), "0")
        kill.assert_not_called()
        tree = SimpleNamespace(key="pid-100", cgroup=None, pids=[100, 201], starts=[10, 20])
        cg = act.Cgroup(self.cg_root, pid_start={100: 10, 201: 20}.get)
        with mock.patch("os.kill") as kill:
            cg.thaw(tree)
        self.assertEqual(kill.call_args_list, [mock.call(100, signal.SIGCONT), mock.call(201, signal.SIGCONT)])

    def test_tree_record_thaw_skips_a_recycled_pid(self):
        """Review: a `Frozen` tree record carries the start time it saw per pid; a pid reused
        by another process since (its start time differs) is not ours and gets no SIGCONT."""
        tree = SimpleNamespace(key="pid-100", cgroup=None, pids=[100, 201], starts=[10, 20])
        cg = act.Cgroup(self.cg_root, pid_start={100: 10, 201: 99}.get)
        with mock.patch("os.kill") as kill:
            cg.thaw(tree)
        self.assertEqual(kill.call_args_list, [mock.call(100, signal.SIGCONT)])
        # the default identity check reads /proc/<pid>/stat field 22 of the literal pid
        proc = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "proc")
        os.makedirs(os.path.join(proc, "100"))
        with open(os.path.join(proc, "100", "stat"), "w") as f:  # a real stat line: start time is field 22
            f.write("100 (omp) S 1 100 100 0 -1 4194560 1 0 0 0 5 3 0 0 20 0 1 0 777777 1 1 18446744073709551615 0\n")
        start = act._pid_start(100, proc)
        self.assertEqual(start, 777777)
        tree = SimpleNamespace(key="pid-100", cgroup=None, pids=[100, 201], starts=[start, 5])
        with mock.patch("os.kill") as kill:
            act.Cgroup(self.cg_root, proc_root=proc).thaw(tree)
        self.assertEqual(kill.call_args_list, [mock.call(100, signal.SIGCONT)])

    def test_cgroup_record_action_checks_the_cgroup_identity(self):
        """Review: a `Frozen` cgroup record names a directory inode; a scope recreated at the
        same path between the engine's check and the action is not ours to freeze or thaw."""
        record = SimpleNamespace(key=SCOPE, cgroup=SCOPE, cgroup_id=123, pids=[100])
        ours = act.Cgroup(self.cg_root, cgroup_id=lambda path: 123)
        theirs = act.Cgroup(self.cg_root, cgroup_id=lambda path: 999)
        self.assertTrue(ours.freeze(record))
        self.assertEqual(self.read("cgroup.freeze"), "1")
        self.assertFalse(theirs.thaw(record))
        self.assertEqual(self.read("cgroup.freeze"), "1")  # untouched: the replacement runs on
        self.assertTrue(ours.thaw(record))
        self.assertEqual(self.read("cgroup.freeze"), "0")
        # the default identity is the directory's inode, as the engine records it
        real = SimpleNamespace(key=SCOPE, cgroup=SCOPE, cgroup_id=os.stat(self.scope).st_ino, pids=[100])
        self.assertTrue(self.cg.freeze(real))
        self.assertEqual(self.read("cgroup.freeze"), "1")
        gone = SimpleNamespace(key="x.scope", cgroup="x.scope", cgroup_id=5, pids=[100])
        self.assertFalse(self.cg.thaw(gone))  # the directory no longer exists: nothing to thaw

    def test_service_leader_parented_by_pid_1_keeps_leader_protection(self):
        """Review: a `.service` main process is started by pid 1 by design; only in a scope is
        a pid-1 parent evidence of a lost launcher."""
        svc = unit(key="system.slice/work.service", pids=(100, 201), leader=100)
        procs = {
            100: Proc(ppid=1, comm="work", anon=1 * GB, cache=0, swap=0, uid=0),
            201: Proc(ppid=100, comm="worker", anon=2 * GB, cache=0, swap=0, uid=0),
        }
        os.makedirs(os.path.join(self.cg_root, "system.slice/work.service"))
        with open(os.path.join(self.cg_root, "system.slice/work.service/cgroup.kill"), "w"):
            pass
        self.box.write_procs(os.path.join(self.cg_root, "system.slice/work.service"), [100, 201])
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(svc, procs)
        self.assertEqual((kill.call_args_list, got), ([mock.call(201, signal.SIGKILL)], [201]))
        with open(os.path.join(self.cg_root, "system.slice/work.service/cgroup.kill")) as f:
            self.assertEqual(f.read(), "")

    def test_kill_targets_heaviest_non_leader_child_first(self):
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), procs_with_children())
        self.assertEqual(kill.call_args_list, [mock.call(201, signal.SIGKILL)])
        self.assertEqual(self.read("cgroup.kill"), "")
        self.assertEqual(got, [201])

    def test_kill_uses_cgroup_kill_only_for_leaderless_scope(self):
        """An orphan scope: its launcher is gone, the survivors were reparented to pid 1 (or
        are children of those). There is no leader to spare, so the scope goes as a whole."""
        procs = {
            100: Proc(ppid=1, comm="omp", anon=1 * GB, cache=0, swap=0, uid=1000),
            201: Proc(ppid=100, comm="bun", anon=6 * GB, cache=0, swap=0, uid=1000),
            202: Proc(ppid=1, comm="node", anon=1 * GB, cache=0, swap=0, uid=1000),
        }
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), procs)
        kill.assert_not_called()
        self.assertEqual(self.read("cgroup.kill"), "1")
        self.assertEqual(got, [100, 201, 202])
        # a sole reparented worker is killable too: the leader rule spares a launcher's
        # process, not an orphan (review round 3)
        with open(os.path.join(self.scope, "cgroup.kill"), "w") as f:
            f.write("")
        lone = {201: Proc(ppid=1, comm="worker", anon=9 * GB, cache=0, swap=0, uid=1000)}
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(pids=(201,), leader=201), lone)
        kill.assert_not_called()
        self.assertEqual((self.read("cgroup.kill"), got), ("1", [201]))
        # a pid missing from the snapshot: not provably orphaned, never cgroup.kill
        with open(os.path.join(self.scope, "cgroup.kill"), "w") as f:
            f.write("")
        partial = {100: procs[100], 201: procs[201]}
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), partial)
        self.assertEqual(self.read("cgroup.kill"), "")
        self.assertEqual((kill.call_args_list, got), ([mock.call(201, signal.SIGKILL)], [201]))
        # a protected pid inside: never cgroup.kill; the heaviest unprotected child goes
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), procs, protected_pids={201})
        self.assertEqual(self.read("cgroup.kill"), "")
        self.assertEqual((kill.call_args_list, got), ([mock.call(202, signal.SIGKILL)], [202]))
        # a scope with a leader from outside and a protected child: the other child is the target
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), procs_with_children(), protected_pids={201})
        self.assertEqual(self.read("cgroup.kill"), "")
        self.assertEqual(kill.call_args_list, [mock.call(202, signal.SIGKILL)])
        self.assertEqual(got, [202])

    def test_kill_unit_takes_the_whole_unit_on_request(self):
        """Quit / `memguard kill <unit>` is the user's decision: the whole unit goes, leader
        included — cgroup.kill after the orphan path's membership check, or every pid by
        literal pid when a protected pid lives inside; a tree by start-time-checked pids."""
        with mock.patch("os.kill") as kill:
            got = self.cg.kill_unit(unit(), procs_with_children())
        kill.assert_not_called()
        self.assertEqual((self.read("cgroup.kill"), got), ("1", [100, 201, 202]))
        # a protected pid inside: never cgroup.kill; every other member by literal pid
        with open(os.path.join(self.scope, "cgroup.kill"), "w") as f:
            f.write("")
        with mock.patch("os.kill") as kill:
            got = self.cg.kill_unit(unit(), procs_with_children(), protected_pids={201})
        self.assertEqual(self.read("cgroup.kill"), "")
        self.assertEqual(kill.call_args_list, [mock.call(100, signal.SIGKILL), mock.call(202, signal.SIGKILL)])
        self.assertEqual(got, [100, 202])
        # a sampled pid that left the cgroup (recycled, or a scope recreated at the path): nothing
        self.box.write_procs(self.scope, [100, 202])
        self.box.add_proc(201, 1, "bun", anon=1 * GB)  # pid 201 now lives outside the scope
        with mock.patch("os.kill") as kill:
            got = self.cg.kill_unit(unit(), procs_with_children())
        kill.assert_not_called()
        self.assertEqual((self.read("cgroup.kill"), got), ("", []))
        # a pid that exited since the sample (a busy scope always loses some) is no reason to refuse:
        # the members that remain go; and a unit none of whose sampled pids is left is not ours
        self.box.add_proc(201, 100, "bun", anon=6 * GB)
        self.box.write_procs(self.scope, [100, 201, 202])
        shutil.rmtree(os.path.join(self.box.proc, "202"))
        with mock.patch("os.kill") as kill:
            got = self.cg.kill_unit(unit(), procs_with_children())
        kill.assert_not_called()
        self.assertEqual((self.read("cgroup.kill"), got), ("1", [100, 201]))
        with open(os.path.join(self.scope, "cgroup.kill"), "w") as f:
            f.write("")
        for pid in ("100", "201"):
            shutil.rmtree(os.path.join(self.box.proc, pid))
        with mock.patch("os.kill") as kill:
            got = self.cg.kill_unit(unit(), procs_with_children())
        kill.assert_not_called()
        self.assertEqual((self.read("cgroup.kill"), got), ("", []))
        # a scope replaced since the record was written is not ours
        record = SimpleNamespace(key=SCOPE, cgroup=SCOPE, cgroup_id=5, pids=[100], cls=None)
        with mock.patch("os.kill") as kill:
            self.assertEqual(self.cg.kill_unit(record, {}), [])
        kill.assert_not_called()
        self.assertEqual(self.read("cgroup.kill"), "")
        # a tree: every pid whose start time still matches the frozen record's
        tree = SimpleNamespace(key="pid-100", kind="tree", cgroup=None, pids=[100, 201, 202], leader=100, cls=None)
        cg = act.Cgroup(self.cg_root, pid_start={100: 10, 201: 20, 202: 99}.get)
        with mock.patch("os.kill") as kill:
            got = cg.kill_unit(tree, procs_with_children(), starts=[10, 20, 30])
        self.assertEqual(kill.call_args_list, [mock.call(100, signal.SIGKILL), mock.call(201, signal.SIGKILL)])
        self.assertEqual(got, [100, 201])
        # a tree with no record to check against is refused, like freeze/thaw
        with self.assertRaises(ValueError):
            cg.kill_unit(tree, procs_with_children())
        with self.assertRaises(act.ProtectedUnit):
            self.cg.kill_unit(unit(protected=True), procs_with_children())

    def test_kill_never_signals_protected_or_leader(self):
        procs = {100: Proc(ppid=LAUNCHER, comm="omp", anon=8 * GB, cache=0, swap=0, uid=1000)}
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(pids=(100,)), procs)
        kill.assert_not_called()
        self.assertEqual(self.read("cgroup.kill"), "")
        self.assertEqual(got, [])
        # the only child is protected: nothing below the leader to kill
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), procs_with_children(), protected_pids={201, 202})
        kill.assert_not_called()
        self.assertEqual(got, [])

    def test_kill_skips_a_child_below_kill_min_gb(self):
        procs = procs_with_children()
        procs[201].anon = 256 * 1024**2
        procs[202].anon = 128 * 1024**2
        with mock.patch("os.kill") as kill:
            got = act.Cgroup(self.cg_root, kill_min_gb=0.5).kill(unit(), procs)
        kill.assert_not_called()
        self.assertEqual(got, [])

    def test_tree_kill_signals_heaviest_child_never_cgroup_kill(self):
        box = Box(self.enterContext(tempfile.TemporaryDirectory()))
        box.add_proc(100, LAUNCHER, "omp", anon=1 * GB)
        box.add_proc(201, 100, "bun", anon=6 * GB)
        box.add_proc(202, 100, "node", anon=1 * GB)
        tree = unit(key="pid-100", kind="tree")
        with mock.patch("os.kill") as kill:
            got = act.Cgroup(self.cg_root, proc_root=box.proc).kill(tree, procs_with_children())
        self.assertEqual(kill.call_args_list, [mock.call(201, signal.SIGKILL)])
        self.assertEqual(got, [201])
        self.assertEqual(self.read("cgroup.kill"), "")

    def test_kill_skips_a_target_that_is_no_longer_the_sampled_process(self):
        """Review: the snapshot is up to a tick old. A cgroup child that left `cgroup.procs`
        (gone, or its pid recycled elsewhere) and a tree child whose pid now belongs to
        another process (parent or comm differ) get no signal; the next tick re-evaluates."""
        with open(os.path.join(self.box.proc, "201", "cgroup"), "w") as f:
            f.write("0::/user.slice/elsewhere.scope\n")  # 201 exited; its pid lives elsewhere now
        with open(os.path.join(self.scope, "cgroup.procs"), "w") as f:
            f.write("100\n202\n")
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), procs_with_children())
        kill.assert_not_called()
        self.assertEqual(got, [])
        box = Box(self.enterContext(tempfile.TemporaryDirectory()))
        box.add_proc(100, LAUNCHER, "omp", anon=1 * GB)
        box.add_proc(201, 1, "unrelated", anon=6 * GB)  # pid 201 recycled by another process
        box.add_proc(202, 100, "node", anon=1 * GB)
        with mock.patch("os.kill") as kill:
            got = act.Cgroup(self.cg_root, proc_root=box.proc).kill(
                unit(key="pid-100", kind="tree"), procs_with_children()
            )
        kill.assert_not_called()
        self.assertEqual(got, [])

    def test_no_pid_comes_from_a_pattern(self):
        """R5: nothing is signalled by name; `os.kill` has exactly one call site, whose pid is
        the loop variable of `_signal(pids, sig)`, and every `_signal` caller passes the
        target's own pid list (cgroup.procs / the Proc snapshot) or the heavy child."""
        forbidden = ("pgrep", "pkill", "killall", "pstree", "$(")
        for name in ("memguard_actions.py", "memguard_engine.py", "memguard_sample.py", "memguard.py", "docker-name"):
            path = os.path.join(MODULE, name)
            if not os.path.exists(path):
                continue
            with open(path) as f:
                src = f.read()
            for token in forbidden:
                self.assertNotIn(token, src, f"{name} mentions {token!r}")
        with open(os.path.join(MODULE, "memguard_actions.py")) as f:
            tree = ast.parse(f.read())
        kill_sites, killpg_sites, signal_sites, assigned = [], [], [], {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assign) and len(sub.targets) == 1 and isinstance(sub.targets[0], ast.Name):
                        assigned.setdefault((node.name, sub.targets[0].id), []).append(ast.unparse(sub.value))
                    if not isinstance(sub, ast.Call):
                        continue
                    target = ast.unparse(sub.func)
                    if target == "os.kill":
                        kill_sites.append((node.name, ast.unparse(sub.args[0])))
                    elif target == "os.killpg":
                        killpg_sites.append((node.name, ast.unparse(sub.args[0])))
                    elif target == "_signal":
                        signal_sites.append((node.name, ast.unparse(sub.args[0])))
        self.assertEqual(kill_sites, [("_signal", "pid")])
        self.assertEqual(
            sorted(signal_sites), [("_apply", "pids"), ("kill", "[pid]"), ("kill_unit", "pids"), ("kill_unit", "pids")]
        )
        # and those names come from the record's own identity-checked pids / the heavy child
        # / the unit's own members (start-time checked for a tree, protected ones left out)
        self.assertEqual(assigned[("_apply", "pids")], ["self._live_pids(target)"])
        self.assertEqual(assigned[("kill", "pid")], ["rows[0][0]"])
        self.assertEqual(assigned[("kill", "rows")], ["heavy_children(unit, procs, protected_pids, n=1)"])
        self.assertEqual(
            assigned[("kill_unit", "pids")],
            [
                "[pid for pid, start in zip(unit.pids, starts) if self.pid_start(pid) == start]",
                "[p for p in members if p not in protected_pids]",
            ],
        )
        # the only other signal: the hook session the runner itself started, at its timeout
        self.assertEqual(killpg_sites, [("run", "proc.pid")])

    def test_still_sampled_refuses_a_pid_recycled_since_the_sample(self):
        """A never-frozen tree is killed from start times read at the kill; this check is what
        tells the sampled process from a stranger that took its pid number meanwhile."""
        tree = SimpleNamespace(key="pid-100", kind="tree", cgroup=None, pids=[100, 201, 202])
        self.box.add_proc(100, LAUNCHER, "omp", anon=1 * GB)
        self.box.add_proc(201, 100, "bun", anon=6 * GB)
        self.box.add_proc(202, 100, "node", anon=1 * GB)
        procs = procs_with_children()
        self.assertEqual([self.cg.still_sampled(tree, p, procs) for p in tree.pids], [True, True, True])
        self.box.add_proc(201, 1, "sshd", anon=1 * GB)  # recycled: another parent and command
        shutil.rmtree(os.path.join(self.box.proc, "202"))  # gone
        self.assertEqual([self.cg.still_sampled(tree, p, procs) for p in tree.pids], [True, False, False])
        self.assertFalse(self.cg.still_sampled(tree, 300, procs))  # never in the sample

    def test_tree_freeze_sends_sigstop_to_every_pid(self):
        """A tree is stopped and resumed from its Frozen record: pids plus the start times
        the engine recorded, so a pid recycled since the sample is never signalled."""
        starts = [10, 20]
        cg = act.Cgroup(self.cg_root, proc_root=self.box.proc, pid_start={100: 10, 201: 20}.get)
        record = SimpleNamespace(key="pid-100", cgroup=None, pids=[100, 201], starts=starts)
        with mock.patch("os.kill") as kill:
            self.assertTrue(cg.freeze(record))
        self.assertEqual(kill.call_args_list, [mock.call(100, signal.SIGSTOP), mock.call(201, signal.SIGSTOP)])
        with mock.patch("os.kill", side_effect=[ProcessLookupError, None]) as kill:
            cg.thaw(record)  # a pid that exited meanwhile is skipped, the rest still thaws
        self.assertEqual(kill.call_args_list, [mock.call(100, signal.SIGCONT), mock.call(201, signal.SIGCONT)])
        self.assertEqual(self.read("cgroup.freeze"), "0\n")  # a tree never touches cgroup files
        # fix round 1 #2: a start time that no longer matches (pid recycled) is skipped
        recycled = SimpleNamespace(key="pid-100", cgroup=None, pids=[100, 201], starts=[starts[0], starts[1] + 1])
        with mock.patch("os.kill") as kill:
            self.assertTrue(cg.freeze(recycled))
        self.assertEqual(kill.call_args_list, [mock.call(100, signal.SIGSTOP)])
        # a sampled tree Unit carries no starts and is refused: nothing is signalled
        with mock.patch("os.kill") as kill:
            with self.assertRaises(ValueError):
                cg.freeze(unit(key="pid-100", kind="tree", pids=(100, 201)))
        kill.assert_not_called()

    def test_orphan_cgroup_kill_requires_every_pid_still_a_member(self):
        """Fix round 1 #1: a scope recreated at the same path between the sample and the kill
        belongs to someone else; cgroup.kill is written only while every sampled pid still
        sits in the scope."""
        procs = {
            100: Proc(ppid=1, comm="omp", anon=1 * GB, cache=0, swap=0, uid=1000),
            201: Proc(ppid=100, comm="bun", anon=6 * GB, cache=0, swap=0, uid=1000),
            202: Proc(ppid=1, comm="node", anon=1 * GB, cache=0, swap=0, uid=1000),
        }
        shutil.rmtree(self.scope)
        os.makedirs(self.scope)
        for name in ("cgroup.kill", "cgroup.freeze"):
            with open(os.path.join(self.scope, name), "w"):
                pass
        self.box.add_proc(900, 1, "newcomer", anon=1 * GB)
        self.box.write_procs(self.scope, [900])  # the replacement scope; 100/201/202 moved elsewhere
        for pid in (100, 201, 202):
            with open(os.path.join(self.box.proc, str(pid), "cgroup"), "w") as f:
                f.write("0::/user.slice/elsewhere.scope\n")
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), procs)
        kill.assert_not_called()
        self.assertEqual((self.read("cgroup.kill"), got), ("", []))
        # fix round 1 #5: an orphan scope whose processes are all below kill_min_gb is left alone
        self.box.write_procs(self.scope, [100, 201, 202])
        small = {
            p: Proc(ppid=1 if p != 201 else 100, comm="x", anon=100 * 1024**2, cache=0, swap=0, uid=1000)
            for p in (100, 201, 202)
        }
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(unit(), small)
        kill.assert_not_called()
        self.assertEqual((self.read("cgroup.kill"), got), ("", []))

    def test_tree_with_cgroup_never_kills_a_pid_moved_into_a_protected_descendant(self):
        """Fix round 1 #3: a cgroup sampled as a tree (a protected descendant lives inside)
        may only kill a pid that still sits in the unit's cgroup itself."""
        tree = unit(key=SCOPE, kind="tree")
        tree.cgroup = SCOPE
        with open(os.path.join(self.box.proc, "201", "cgroup"), "w") as f:
            f.write(f"0::/{SCOPE}/protected-child\n")
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(tree, procs_with_children())
        kill.assert_not_called()
        self.assertEqual(got, [])
        self.box.write_procs(self.scope, [100, 201, 202])  # back in the cgroup itself: killable
        with mock.patch("os.kill") as kill:
            got = self.cg.kill(tree, procs_with_children())
        self.assertEqual((kill.call_args_list, got), ([mock.call(201, signal.SIGKILL)], [201]))

    def test_protected_unit_raises(self):
        with mock.patch("os.kill") as kill:
            for fn in (self.cg.freeze, self.cg.thaw):
                with self.assertRaises(act.ProtectedUnit):
                    fn(unit(protected=True))
            with self.assertRaises(act.ProtectedUnit):
                self.cg.kill(unit(protected=True), procs_with_children())
        kill.assert_not_called()
        self.assertEqual(self.read("cgroup.freeze"), "0\n")


class HookPayloadTest(unittest.TestCase):
    def payload(self, growth=4.2 * GB, draining=False, nth=1, reasons=("(a) avail 15% < 25%",), u=None, procs=None):
        u = u or unit()
        top = act.unit_top(u, procs or procs_with_children(), set(), kill_min_gb=0.5)
        return act.hook_payload("warn", u, int(growth), top, machine(draining=draining), list(reasons), nth, "/cg")

    def test_hook_payload_schema_1_fields(self):
        p = self.payload()
        self.assertEqual(set(p), HOOK_KEYS)
        self.assertEqual(p["schema"], 1)
        self.assertEqual(p["stage"], "warn")
        self.assertEqual(p["class"], "apps")
        self.assertEqual(p["unit"], SCOPE)
        self.assertEqual(p["cgroup"], "/cg/" + SCOPE)
        self.assertEqual(p["pids"], [100, 201, 202])
        self.assertEqual(p["leader"], 100)
        self.assertEqual(p["top"][0], {"pid": 201, "comm": "bun", "anon": 6 * GB})
        self.assertLessEqual(len(p["top"]), 3)
        self.assertIs(p["draining"], False)
        self.assertEqual(set(p["machine"]), {"total", "avail", "fall_per_min", "swap_free_pct", "psi_full_avg10"})
        json.dumps(p)  # the wire form

    def test_payload_carries_concrete_numbers(self):
        u = unit(gb=9.5)
        p = self.payload(growth=4521000000, u=u)
        self.assertEqual(p["footprint"], u.footprint)
        self.assertEqual(p["growth_30s"], 4521000000)
        self.assertEqual(p["machine"]["avail"], machine().avail)
        self.assertEqual(p["machine"]["total"], TOTAL)
        self.assertEqual(p["machine"]["swap_free_pct"], 12.5)
        self.assertEqual(p["machine"]["psi_full_avg10"], 4.0)
        self.assertEqual([t["pid"] for t in p["top"]], [201, 202])

    def test_payload_draining_true_marks_text(self):
        p = self.payload(draining=True)
        self.assertIs(p["draining"], True)
        self.assertEqual(p["reasons"][-1], DRAIN_NOTE)
        self.assertEqual(p["reasons"][0], "(a) avail 15% < 25%")
        self.assertTrue(act.steer_text(p["reasons"], p["draining"]).endswith(DRAIN_NOTE))
        # the engine already appended the note: not twice
        p = self.payload(draining=True, reasons=("(a) avail 15% < 25%", DRAIN_NOTE))
        self.assertEqual(p["reasons"].count(DRAIN_NOTE), 1)
        self.assertIs(self.payload()["draining"], False)
        self.assertNotIn(DRAIN_NOTE, self.payload()["reasons"])

    def test_low_avail_payload_names_heavy_child_not_leader(self):
        """parity 176: the advice names the heavy child (bun 201), never the leader omp."""
        p = self.payload()
        self.assertEqual(p["top"][0]["pid"], 201)
        self.assertEqual(p["top"][0]["comm"], "bun")
        self.assertNotIn(100, [t["pid"] for t in p["top"]])
        # only the leader is heavy: no advice at all
        procs = {100: Proc(ppid=LAUNCHER, comm="omp", anon=8 * GB, cache=0, swap=0, uid=1000)}
        self.assertEqual(self.payload(u=unit(pids=(100,)), procs=procs)["top"], [])
        # a child below kill_min_gb is not worth naming
        small = procs_with_children()
        small[201].anon = small[202].anon = 100 * 1024**2
        self.assertEqual(self.payload(procs=small)["top"], [])

    def test_payload_nth_2_without_growth(self):
        """parity 260: a flat repeat says #2 and claims no growth."""
        p = self.payload(growth=0, nth=2)
        self.assertEqual(p["nth"], 2)
        self.assertEqual(p["growth_30s"], 0)
        self.assertEqual(p["reasons"], ["(a) avail 15% < 25%"])

    def test_top_reads_proc_when_the_snapshot_is_off(self):
        """A cgroup unit with no /proc snapshot this tick: read the unit's own pids only."""
        box = Box(self.enterContext(tempfile.TemporaryDirectory()))
        box.add_proc(100, LAUNCHER, "omp", anon=1 * GB)
        box.add_proc(201, 100, "bun", anon=6 * GB)
        box.add_proc(202, 100, "node", anon=1 * GB)
        box.add_proc(999, 1, "other", anon=20 * GB)
        top = act.unit_top(unit(), None, set(), kill_min_gb=0.5, proc_root=box.proc)
        self.assertEqual([(t[0], t[1]) for t in top], [(201, "bun"), (202, "node")])
        self.assertEqual(top[0][2], 6 * GB)
        # the kill path reads the same way (ledger #9: a critical kill while the scan is off)
        scope = os.path.join(box.cg, SCOPE)
        os.makedirs(scope)
        with open(os.path.join(scope, "cgroup.kill"), "w"):
            pass
        box.write_procs(scope, [100, 201, 202])
        with mock.patch("os.kill") as kill:
            got = act.Cgroup(box.cg, proc_root=box.proc).kill(unit(), None)
        self.assertEqual(kill.call_args_list, [mock.call(201, signal.SIGKILL)])
        self.assertEqual(got, [201])


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.log = Collect()
        self.runner = act.Runner(self.log, timeout_s=5, cap=4096, root=False)

    def test_runner_caps_output_at_4096(self):
        done = []
        t = self.runner.run_bg(
            ["sh", "-c", "head -c 10000 /dev/zero | tr '\\0' x"], "big", None, os.getuid(), done.append
        )
        t.join(10)
        [r] = done
        self.assertEqual(r.rc, 0)
        self.assertLessEqual(len(r.out), 4096 + len("…[truncated]"))
        self.assertTrue(r.out.endswith("…[truncated]"))
        self.assertEqual(r.out[:4096], "x" * 4096)
        small = self.runner.run(["sh", "-c", "echo out; echo err >&2"], "small", None, None)
        self.assertEqual((small.rc, small.out, small.stdout), (0, "out\nerr\n", "out\n"))
        # each stream is bounded on its own; a stderr flood never hides stdout
        both = self.runner.run(["sh", "-c", "head -c 9000 /dev/zero | tr '\\0' e >&2; echo out"], "both", None, None)
        self.assertEqual(both.stdout, "out\n")
        self.assertTrue(both.out.startswith("out\n" + "e" * 4096 + "…[truncated]"))
        # fix round 1 #7: the log line is bounded to cap too, not stdout + stderr (~8 KB)
        self.runner.run_logged(
            ["sh", "-c", "head -c 9000 /dev/zero | tr '\\0' o; head -c 9000 /dev/zero | tr '\\0' e >&2"],
            "flood",
            None,
            None,
        )
        line = next(m for m in self.log if m.startswith("flood: rc=0 "))
        self.assertLessEqual(len(line), len("flood: rc=0 ") + 4096 + len("…[truncated]"))
        self.assertTrue(line.endswith("…[truncated]"))

    def test_hung_hook_never_blocks_a_tick(self):
        """parity 316: a wedged hook returns to the caller at once and is killed at the timeout."""
        runner = act.Runner(self.log, timeout_s=0.5, cap=4096, root=False)
        done = []
        t0 = time.monotonic()
        t = runner.run_bg(["sh", "-c", "echo start; sleep 30"], "hung", None, os.getuid(), done.append)
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertEqual(done, [])
        t.join(10)
        [r] = done
        self.assertNotEqual(r.rc, 0)
        self.assertIn("start", r.out)
        self.assertIn("timeout", r.out)
        self.assertTrue(any("hung: rc=" in m and "timeout" in m for m in self.log), self.log)

    def test_stdin_reaches_the_hook_and_missing_command_is_a_result(self):
        done = []
        self.runner.run_bg(["sh", "-c", "cat"], "cat", b'{"schema": 1}', os.getuid(), done.append).join(10)
        self.assertEqual((done[0].rc, done[0].out), (0, '{"schema": 1}'))
        self.runner.run_bg(["/nonexistent/hook"], "gone", None, None, done.append).join(10)
        self.assertNotEqual(done[1].rc, 0)
        self.assertIn("FileNotFoundError", done[1].out)
        # a unit uid with no account on the host (a container's numeric uid): a result, not a KeyError
        root = act.Runner(self.log, timeout_s=5, root=True)
        done = []
        root.run_bg(["true"], "orphan-uid", None, 2147483646, done.append).join(10)
        self.assertEqual((done[0].rc, done[0].out), (-1, "uid 2147483646 has no account on this host"))
        self.assertTrue(any(m.startswith("orphan-uid: rc=-1 uid 2147483646") for m in self.log), self.log)

    def test_user_argv_runs_as_unit_user_with_path_home(self):
        pw = pwd.getpwuid(os.getuid())
        home = pw.pw_dir
        argv = act.user_argv(os.getuid(), ["omp-steer", "--memguard"])
        self.assertEqual(argv[:4], ["runuser", "-u", pw.pw_name, "--"])
        self.assertEqual(
            argv[4:],
            [
                "env",
                f"PATH={home}/.local/bin:{home}/.bun/bin:/usr/local/bin:/usr/bin:/bin",
                f"HOME={home}",
                "omp-steer",
                "--memguard",
            ],
        )
        with_env = act.user_argv(os.getuid(), ["notify-send"], {"DISPLAY": ":1"})
        self.assertEqual(with_env[7:], ["DISPLAY=:1", "notify-send"])
        # the runner wraps only when it runs as root; uid None (a root command) never wraps
        root = act.Runner(self.log, root=True)
        self.assertEqual(root.command(["x"], os.getuid(), None)[:3], ["runuser", "-u", pw.pw_name])
        self.assertEqual(root.command(["x"], None, None), ["x"])
        self.assertEqual(self.runner.command(["x"], os.getuid(), None), ["x"])

    def test_find_desktop_env_borrows_display_from_a_user_process(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        proc, run = os.path.join(tmp, "proc"), os.path.join(tmp, "run")
        uid = os.getuid()
        os.makedirs(os.path.join(proc, "4242"))
        os.makedirs(os.path.join(run, str(uid)))
        with open(os.path.join(run, str(uid), "bus"), "w"):
            pass
        with open(os.path.join(proc, "4242", "environ"), "wb") as f:
            f.write(b"HOME=/h\0WAYLAND_DISPLAY=wayland-0\0XDG_RUNTIME_DIR=/run/user/1000\0")
        env = act.find_desktop_env(uid, proc_root=proc, run_dir=run)
        self.assertEqual(
            env,
            {
                "DBUS_SESSION_BUS_ADDRESS": f"unix:path={run}/{uid}/bus",
                "WAYLAND_DISPLAY": "wayland-0",
                "XDG_RUNTIME_DIR": "/run/user/1000",
            },
        )
        self.assertEqual(act.find_desktop_env(uid + 1, proc_root=proc, run_dir=run), {})  # no bus: no desktop
        # the unit's own pids are read first: a scope's processes carry the display, so the
        # rest of /proc is not walked; the result is cached per uid for the TTL
        os.makedirs(os.path.join(proc, "7"))
        with open(os.path.join(proc, "7", "environ"), "wb") as f:
            f.write(b"DISPLAY=:9\0")
        with mock.patch("os.listdir", side_effect=AssertionError("walked /proc")):
            self.assertEqual(act.find_desktop_env(uid, proc_root=proc, run_dir=run, pids=[7])["DISPLAY"], ":9")
        cache = act.DesktopEnvCache(proc_root=proc, run_dir=run, ttl_s=60)
        self.assertEqual(cache.get(uid, pids=[7], now=0.0)["DISPLAY"], ":9")
        with mock.patch.object(act, "find_desktop_env", side_effect=AssertionError("re-read")):
            self.assertEqual(cache.get(uid, now=59.0)["DISPLAY"], ":9")
        self.assertEqual(cache.get(uid, pids=[4242], now=61.0)["WAYLAND_DISPLAY"], "wayland-0")


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.log = Collect()
        self.runner = act.Runner(self.log, timeout_s=5, root=False)
        self.notifier = act.Notifier(self.runner)
        u = unit()
        top = act.unit_top(u, procs_with_children(), set(), kill_min_gb=0.5)
        self.payload = act.hook_payload("warn", u, 4 * GB, top, machine(), ["(a) avail 15% < 25%"], 1, "/cg")

    def test_notify_exec_nonzero_is_no_channel(self):
        """parity 388: a hook that exits non-zero (unknown schema, no session) is no channel."""
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        seen = os.path.join(tmp, "stdin.json")
        hook = os.path.join(tmp, "hook")
        with open(hook, "w") as f:
            f.write(f"#!/bin/sh\ncat > {seen}\necho 'no live session'\nexit 1\n")
        os.chmod(hook, 0o755)
        t = self.notifier.notify(unit(), self.payload, Action(stage="warn", do="notify", exec=f"{hook} --memguard"), {})
        t.join(10)
        r = self.notifier.results[SCOPE]
        self.assertEqual((r.rc, r.channel, r.out), (1, False, "no live session\n"))
        with open(seen) as f:
            self.assertEqual(json.load(f), self.payload)
        self.assertTrue(any(m.startswith(f"notify {SCOPE}: rc=1 no live session") for m in self.log), self.log)
        ok = os.path.join(tmp, "ok")
        with open(ok, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(ok, 0o755)
        self.notifier.notify(unit(), self.payload, Action(stage="warn", do="notify", exec=ok), {}).join(10)
        self.assertTrue(self.notifier.results[SCOPE].channel)
        # a policy exec with a shell-quoting error is a logged failure, never an exception
        self.notifier.notify(
            unit(), self.payload, Action(stage="warn", do="notify", exec="hook 'unterminated"), {}
        ).join(10)
        r = self.notifier.results[SCOPE]
        self.assertEqual((r.rc, r.channel), (-1, False))
        self.assertIn("bad command", r.out)
        # whitespace-only and NUL-carrying exec strings (the policy parser accepts any string)
        for bad in ("   ", "hook\0arg"):
            self.notifier.notify(unit(), self.payload, Action(stage="warn", do="notify", exec=bad), {}).join(10)
            r = self.notifier.results[SCOPE]
            self.assertEqual((r.rc, r.channel), (-1, False), bad)

    def test_default_notify_is_notify_send_with_desktop_env(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        fake = os.path.join(tmp, "notify-send")
        with open(fake, "w") as f:
            f.write(f'#!/bin/sh\nprintf \'%s\\n\' "$@" > {tmp}/argv; echo "$WAYLAND_DISPLAY" > {tmp}/env\n')
        os.chmod(fake, 0o755)
        with mock.patch.dict(os.environ, {"PATH": tmp + os.pathsep + os.environ["PATH"]}):
            t = self.notifier.notify(
                unit(), self.payload, Action(stage="warn", do="notify"), {"WAYLAND_DISPLAY": "wayland-7"}, name="Files"
            )
            t.join(10)
        with open(os.path.join(tmp, "argv")) as f:
            argv = f.read().splitlines()
        self.assertEqual(argv, ["-p", "-u", "normal", "-a", "memguard", "Files", "Why: (a) avail 15% < 25%"])
        with open(os.path.join(tmp, "env")) as f:
            self.assertEqual(f.read().strip(), "wayland-7")
        self.assertTrue(self.notifier.results[SCOPE].channel)
        # a repeat says so in the title
        with mock.patch.dict(os.environ, {"PATH": tmp + os.pathsep + os.environ["PATH"]}):
            self.notifier.notify(
                unit(), dict(self.payload, nth=2), Action(stage="warn", do="notify"), {}, name="Files"
            ).join(10)
        with open(os.path.join(tmp, "argv")) as f:
            self.assertEqual(f.read().splitlines()[5], "Files — warning #2")

    def fake_tools(self, notify_out="42"):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        for name, body in (
            ("notify-send", f"printf '%s\\n' \"$@\" > {tmp}/notify-argv; echo '{notify_out}'"),
            ("gdbus", f"printf '%s\\n' \"$@\" >> {tmp}/gdbus-argv; echo '()'"),
        ):
            path = os.path.join(tmp, name)
            with open(path, "w") as f:
                f.write(f"#!/bin/sh\n{body}\n")
            os.chmod(path, 0o755)
        patch = mock.patch.dict(os.environ, {"PATH": tmp + os.pathsep + os.environ["PATH"]})
        patch.start()
        self.addCleanup(patch.stop)
        return tmp

    def lines(self, tmp, name):
        with open(os.path.join(tmp, name)) as f:
            return f.read().splitlines()

    def test_a_repeat_replaces_the_desktop_notice_and_clear_closes_it(self):
        """Ticket #143: old notices pile up; the default path keeps the notification id, replaces the
        notice with `-r <id>` instead of stacking a second one and closes it when the finding resolves."""
        tmp = self.fake_tools("42")
        warn = Action(stage="warn", do="notify")
        env = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus", "WAYLAND_DISPLAY": "wayland-0"}
        self.notifier.notify(unit(), self.payload, warn, env, name="Files").join(10)
        self.assertNotIn("-r", self.lines(tmp, "notify-argv"))
        self.notifier.notify(unit(), dict(self.payload, nth=2), warn, env, name="Files").join(10)
        argv = self.lines(tmp, "notify-argv")
        self.assertEqual(argv[argv.index("-r") + 1], "42")
        self.notifier.clear(unit(), env).join(10)
        self.assertEqual(
            self.lines(tmp, "gdbus-argv"),
            [
                "call",
                "--session",
                "--dest",
                "org.freedesktop.Notifications",
                "--object-path",
                "/org/freedesktop/Notifications",
                "--method",
                "org.freedesktop.Notifications.CloseNotification",
                "42",
            ],
        )
        self.assertIsNone(self.notifier.clear(unit(), env))  # nothing left to close
        self.notifier.notify(unit(), self.payload, warn, env, name="Files").join(10)
        self.assertNotIn("-r", self.lines(tmp, "notify-argv"))  # a new finding is a new notice

    def test_a_notice_id_from_another_desktop_session_is_never_reused_or_closed(self):
        """The server numbers its notices afresh when a session restarts: an id kept from the old
        one could replace or close an unrelated application's notice."""
        tmp = self.fake_tools("42")
        warn = Action(stage="warn", do="notify")
        before = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus", "WAYLAND_DISPLAY": "wayland-0"}
        after = dict(before, WAYLAND_DISPLAY="wayland-1")
        self.notifier.notify(unit(), self.payload, warn, before, name="Files").join(10)
        self.notifier.notify(unit(), dict(self.payload, nth=2), warn, after, name="Files").join(10)
        self.assertNotIn("-r", self.lines(tmp, "notify-argv"))
        self.notifier.notify(unit(), self.payload, warn, before, name="Files").join(10)
        self.assertIsNone(self.notifier.clear(unit(), after))
        self.assertFalse(os.path.exists(os.path.join(tmp, "gdbus-argv")))

    def test_a_notify_send_that_prints_no_id_is_replaced_by_nothing(self):
        tmp = self.fake_tools("not a number")
        warn = Action(stage="warn", do="notify")
        self.notifier.notify(unit(), self.payload, warn, {}, name="Files").join(10)
        self.notifier.notify(unit(), dict(self.payload, nth=2), warn, {}, name="Files").join(10)
        self.assertNotIn("-r", self.lines(tmp, "notify-argv"))
        self.assertIsNone(self.notifier.clear(unit(), {}))

    def test_a_default_kill_notice_is_critical_and_says_what_was_killed(self):
        tmp = self.fake_tools()
        payload = dict(self.payload, stage="killed", killed_pids=[100, 201, 202], grace_s=600)
        self.notifier.notify(unit(), payload, Action(stage="killed", do="notify"), {}, name="Files").join(10)
        argv = self.lines(tmp, "notify-argv")
        self.assertEqual(argv[:5], ["-p", "-u", "critical", "-a", "memguard"])
        self.assertEqual(argv[5], "Files — stopped")
        self.assertIn("10 min", argv[6])
        self.assertIn("3 processes", argv[6])


class DisplayTest(unittest.TestCase):
    def setUp(self):
        self.log = Collect()
        self.runner = act.Runner(self.log, timeout_s=5, root=False)
        self.cache = act.DisplayCache(self.runner)

    def resolve(self, u, now=None):
        return act.resolve_display(u, self.cache, [APPS], now=now)

    def settled(self, u, now):
        """Resolve, let the refresh land, resolve again: the value the dialog shows next tick."""
        self.resolve(u, now=now)
        self.cache.join(10)
        return self.resolve(u, now=now)

    def test_desktop_app_resolver_reads_name_and_icon(self):
        """The `.desktop` lookup runs off-thread too (a home on a stalled mount must not hold
        the tick): the scope name comes back first, the app name once the lookup landed."""
        u = unit(display={"resolver": "desktop-app"})
        self.assertEqual(self.resolve(u, now=1.0)["name"], "app-gnome-org.gnome.Nautilus-4242")
        self.cache.join(10)
        d = self.resolve(u, now=1.0)
        self.assertEqual(d, {"name": "Files", "detail": "org.gnome.Nautilus", "icon": "org.gnome.Nautilus"})
        unknown = unit(key="app.slice/app-gnome-com.example.Nope-7.scope", display={"resolver": "desktop-app"})
        self.assertEqual(self.settled(unknown, 1.0)["name"], "com.example.Nope")
        escaped = unit(key="app.slice/app-gnome-com.example.a\\x2db-7.scope", display={"resolver": "desktop-app"})
        self.assertEqual(self.settled(escaped, 1.0)["name"], "com.example.a-b")

    def test_hostile_scope_name_never_becomes_a_path(self):
        """Review: a user can name a delegated sub-cgroup anything; an id that unescapes to a
        NUL or a `/` is not an app id (no ValueError on open, no traversal), the scope name
        is shown instead."""
        for scope in (
            "app-gnome-a\\x00b-1.scope",
            "app-gnome-..\\x2fetc\\x2fpasswd-1.scope",
            "app-gnome-x\\x1by-1.scope",
        ):
            self.assertIsNone(act.desktop_app_id(scope), scope)
            hostile = unit(key=f"app.slice/{scope}", display={"resolver": "desktop-app"})
            self.assertEqual(self.settled(hostile, 1.0)["name"], scope[: -len(".scope")])
        self.assertEqual(act._desktop_entry("a\x00b", [APPS]), (None, None))  # belt and braces

    def test_flatpak_and_snap_ids(self):
        flatpak = unit(key="app.slice/app-flatpak-org.gnome.Nautilus-777.scope", display={"resolver": "desktop-app"})
        self.assertEqual(self.settled(flatpak, 1.0)["name"], "Files")
        snap = unit(key="app.slice/snap.firefox.firefox-1234.scope", display={"resolver": "desktop-app"})
        self.assertEqual(
            self.settled(snap, 1.0), {"name": "Firefox Web Browser", "detail": "firefox", "icon": "firefox"}
        )
        self.assertEqual(act.desktop_app_id("snap.firefox.firefox-1234.scope"), "firefox")
        self.assertEqual(act.desktop_app_id("app-gnome-org.gnome.Nautilus-4242.scope"), "org.gnome.Nautilus")
        self.assertEqual(act.desktop_app_id("app-flatpak-org.mozilla.firefox-9.scope"), "org.mozilla.firefox")
        self.assertIsNone(act.desktop_app_id("vte-spawn-1234.scope"))

    def test_cgroup_name_and_missing_resolver_show_the_scope(self):
        d = self.resolve(unit(display={"resolver": "cgroup-name"}))
        self.assertEqual(d, {"name": "app-gnome-org.gnome.Nautilus-4242", "detail": SCOPE, "icon": ""})
        self.assertEqual(self.resolve(unit(display={}))["name"], "app-gnome-org.gnome.Nautilus-4242")
        self.assertEqual(self.resolve(unit(key="pid-100", kind="tree", display={}))["name"], "pid-100")

    def exec_unit(self, cmd):
        return unit(display={"resolver": "exec", "exec": cmd})

    def test_display_exec_failure_keeps_cached_name(self):
        """parity 286: a failing command (rc 1, garbage) is not "no name"."""
        good = self.exec_unit(
            """sh -c 'echo "{\\"name\\": \\"omp session: CRYPT\\", \\"detail\\": \\"/w\\", \\"icon\\": \\"omp\\"}"'"""
        )
        d = self.settled(good, 1000.0)
        self.assertEqual(d, {"name": "omp session: CRYPT", "detail": "/w", "icon": "omp"})
        bad = self.exec_unit("sh -c 'echo backend unavailable >&2; exit 1'")
        self.assertEqual(self.resolve(bad, now=1020.0), d)  # the stale name is served while the refresh runs
        self.cache.join(10)
        self.assertEqual(self.resolve(bad, now=1021.0), d)  # and kept after it failed
        garbage = self.exec_unit("sh -c 'echo not json'")
        self.assertEqual(self.settled(garbage, 1040.0), d)
        self.assertTrue(any("display" in m and "rc=1" in m for m in self.log), self.log)
        # with nothing cached a failure falls back to the scope name
        fresh = unit(key="omp.slice/omp-9.scope", display={"resolver": "exec", "exec": "sh -c 'exit 1'"})
        self.assertEqual(self.settled(fresh, 1060.0)["name"], "omp-9")

    def test_display_exec_cached_15s(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        counter = os.path.join(tmp, "runs")
        cmd = f"""sh -c 'echo run >> {counter}; cat > {tmp}/stdin; echo "{{\\"name\\": \\"N\\", \\"detail\\": \\"D\\", \\"icon\\": \\"I\\"}}"'"""
        u = self.exec_unit(cmd)
        self.assertEqual(self.resolve(u, now=100.0)["name"], "app-gnome-org.gnome.Nautilus-4242")  # until it lands
        self.assertEqual(self.resolve(u, now=100.5)["name"], "app-gnome-org.gnome.Nautilus-4242")  # one run in flight
        self.cache.join(10)
        self.assertEqual(self.resolve(u, now=101.0)["name"], "N")
        self.assertEqual(self.resolve(u, now=110.0)["name"], "N")
        with open(counter) as f:
            self.assertEqual(f.read(), "run\n")
        self.resolve(u, now=100.0 + act.DISPLAY_CACHE_S + act.DISPLAY_JITTER_S + 1)  # past the longest life
        self.cache.join(10)
        with open(counter) as f:
            self.assertEqual(f.read(), "run\nrun\n")
        with open(os.path.join(tmp, "stdin")) as f:
            stdin = json.load(f)
        self.assertEqual(stdin["unit"], SCOPE)
        self.assertEqual(stdin["pids"], [100, 201, 202])
        self.assertEqual(stdin["schema"], 1)
        # the .desktop lookup is cached the same way
        app = unit(display={"resolver": "desktop-app"})
        self.assertEqual(self.settled(app, 200.0)["name"], "Files")
        with mock.patch.object(act, "_desktop_entry", side_effect=AssertionError("re-read")):
            self.assertEqual(self.resolve(app, now=210.0)["name"], "Files")

    def test_display_exec_timeout_is_a_failure(self):
        """A hung resolver never holds the tick: the caller gets the scope name at once and
        the refresh is killed at the display timeout."""
        u = self.exec_unit("sh -c 'sleep 30'")
        t0 = time.monotonic()
        with mock.patch.object(act, "DISPLAY_TIMEOUT_S", 0.3):
            d = self.resolve(u, now=1.0)
            self.assertLess(time.monotonic() - t0, 0.2)
            self.cache.join(10)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(d["name"], "app-gnome-org.gnome.Nautilus-4242")
        self.assertEqual(self.resolve(u, now=2.0)["name"], "app-gnome-org.gnome.Nautilus-4242")
        self.assertTrue(any("display" in m and "timeout" in m for m in self.log), self.log)

    def test_display_exec_json_survives_stderr_noise(self):
        """Review: a resolver that prints a diagnostic on stderr still has its stdout parsed."""
        u = self.exec_unit(
            """sh -c 'echo diagnostic >&2; echo "{\\"name\\": \\"N\\", \\"detail\\": \\"D\\", \\"icon\\": \\"I\\"}"'"""
        )
        self.assertEqual(self.settled(u, 1.0), {"name": "N", "detail": "D", "icon": "I"})

    def test_resolver_exception_frees_the_key_for_the_next_refresh(self):
        """Fix round 1 #6: a job that blows up (or is superseded) must not leave its token in
        `inflight`, or the unit is never refreshed again."""
        runs = []

        def boom():
            runs.append(1)
            raise RuntimeError("resolver crashed")

        u = unit()
        self.cache.refresh(u, boom, 0.0)
        self.cache.join(10)
        self.assertEqual((self.cache.inflight, self.cache.futures), ({}, {}))
        self.assertEqual(self.cache.get(u.key, 1.0)[0]["name"], "app-gnome-org.gnome.Nautilus-4242")
        self.cache.refresh(u, boom, 100.0)
        self.cache.join(10)
        self.assertEqual(len(runs), 2)
        self.assertTrue(any("RuntimeError" in m for m in self.log), self.log)

    def test_drop_gone_bounds_the_caches(self):
        self.cache.put("a", {}, 0.0)
        self.cache.put("b", {}, 0.0)
        notifier = act.Notifier(self.runner)
        notifier.results = {"a": act.NotifyResult(0, True, ""), "c": act.NotifyResult(1, False, "")}
        self.cache.drop_gone({"a": None})
        notifier.drop_gone({"a": None})
        self.assertEqual(set(self.cache.entries), {"a"})
        self.assertEqual(set(notifier.results), {"a"})
        self.assertEqual(notifier.result("a").channel, True)
        self.assertIsNone(notifier.result("c"))

    def test_stale_display_worker_never_publishes_over_a_reused_key(self):
        """Review: a resolver still running when its unit leaves (`drop_gone`) and a new unit
        takes the key must not overwrite the newcomer's name or drop its worker."""
        gate, started = threading.Event(), threading.Event()

        def old():
            started.set()
            gate.wait(5)
            return {"name": "old", "detail": "", "icon": ""}

        u = unit()
        self.cache.refresh(u, old, 0.0)
        self.assertTrue(started.wait(5))
        old_job = self.cache.futures[u.key]
        self.cache.drop_gone({})  # the unit left
        self.cache.refresh(u, lambda: {"name": "new", "detail": "", "icon": ""}, 1.0)  # a newcomer took the key
        gate.set()
        old_job.result(5)
        self.cache.join(5)
        self.assertEqual(self.cache.get(u.key, 2.0)[0]["name"], "new")
        self.assertEqual((self.cache.inflight, self.cache.futures), ({}, {}))

    def test_refreshes_run_at_most_display_parallel_at_once(self):
        """Review: N units behind a wedged resolver must not become N forks at once."""
        running, peak, lock = [0], [0], threading.Lock()
        gate = threading.Event()
        before = set(threading.enumerate())

        def slow():
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            gate.wait(5)
            with lock:
                running[0] -= 1
            return {"name": "n", "detail": "", "icon": ""}

        units = [unit(key=f"system.slice/docker-{i:064x}.scope") for i in range(10)]
        for u in units:
            self.cache.refresh(u, slow, 0.0)
        time.sleep(0.3)
        self.assertEqual(peak[0], act.DISPLAY_PARALLEL)
        workers = [t for t in threading.enumerate() if t not in before and t.name.startswith("memguard-display")]
        self.assertEqual(len(workers), act.DISPLAY_PARALLEL)  # a pool, not a thread per queued unit
        gate.set()
        self.cache.join(10)
        self.assertEqual({u.key for u in units}, {k for k in self.cache.entries})
        # entries resolved together expire spread over the jitter window, never all at once
        stamps = {self.cache.entries[u.key][0] for u in units}
        self.assertGreater(len(stamps), 1)
        self.assertTrue(all(0.0 <= s <= act.DISPLAY_JITTER_S for s in stamps), stamps)

    def test_stale_hook_result_never_publishes_over_a_reused_key(self):
        """Review: like the display cache, a hook whose unit left (or that was superseded by a
        newer delivery for the same key) must not become the newcomer's channel verdict."""
        callbacks = []
        runner = SimpleNamespace(run_bg=lambda argv, what, stdin, uid, on_done, **kw: callbacks.append(on_done))
        notifier = act.Notifier(runner)
        action = Action(stage="warn", do="notify", exec="hook")
        notifier.notify(unit(), {}, action, {})  # the old unit's hook, still running
        notifier.drop_gone({})  # the old unit left
        notifier.notify(unit(), {}, action, {})  # a new unit with the same key: no channel
        callbacks[1](act.RunResult(1, "new: unreachable"))
        callbacks[0](act.RunResult(0, "old: delivered"))
        self.assertEqual(notifier.result(SCOPE), act.NotifyResult(1, False, "new: unreachable"))
        # a newer delivery for a live key supersedes an older one still in flight
        notifier.notify(unit(), {}, action, {})
        notifier.notify(unit(), {}, action, {})
        callbacks[3](act.RunResult(1, "later: no channel"))
        callbacks[2](act.RunResult(0, "earlier: delivered"))
        self.assertEqual(notifier.result(SCOPE).out, "later: no channel")
        self.assertEqual(notifier.pending, {})

    def test_hook_completion_during_cleanup_is_serialised(self):
        """Review: a hook finishing on its thread while the tick prunes `results` must wait
        for the prune, not blow up the iteration."""
        notifier = act.Notifier(self.runner)
        notifier.results = {"gone": act.NotifyResult(0, True, "")}
        hook = notifier.notify(
            unit(), {"reasons": [], "draining": False}, Action(stage="warn", do="notify", exec="true"), {}
        )
        hook.join(10)  # one completion already landed; now race a second one against the prune

        class LiveKeys:
            def __contains__(_, key):
                t = threading.Thread(target=notifier.notify, args=(unit(), {"reasons": [], "draining": False},
                                                                    Action(stage="warn", do="notify", exec="true"), {}))  # fmt: skip
                t.start()
                t.join(0.3)  # the hook's on_done blocks on the lock the prune holds
                return False

        notifier.drop_gone(LiveKeys())
        time.sleep(0.5)
        self.assertEqual(set(notifier.results), {SCOPE})


class DockerNameTest(unittest.TestCase):
    CID = "0123456789abcdef" * 4
    SCRIPT = os.path.join(MODULE, "docker-name")

    def run_script(self, path_dirs, key=None):
        key = key or f"system.slice/docker-{self.CID}.scope"
        env = {**os.environ, "PATH": os.pathsep.join(path_dirs)}
        r = subprocess.run(
            [sys.executable, self.SCRIPT],
            input=json.dumps({"schema": 1, "unit": key}),
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        return r.returncode, r.stdout, r.stderr

    def test_docker_name_uses_docker_inspect_when_on_path(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        fake = os.path.join(tmp, "docker")
        with open(fake, "w") as f:
            f.write(f'#!/bin/sh\necho "$@" > {tmp}/argv\necho "/web nginx:1.27"\n')
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
        self.assertTrue(os.access(self.SCRIPT, os.X_OK))
        rc, out, err = self.run_script([tmp, "/usr/bin", "/bin"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            json.loads(out),
            {"name": "Docker: web", "detail": f"container {self.CID[:12]} nginx:1.27", "icon": "docker"},
        )
        with open(os.path.join(tmp, "argv")) as f:
            self.assertEqual(f.read().split(), ["inspect", "--format", "{{.Name}}", "{{.Config.Image}}", self.CID])

    def test_docker_name_falls_back_without_docker(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        rc, out, _ = self.run_script([tmp, "/usr/bin", "/bin"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out),
            {"name": f"Docker: {self.CID[:12]}", "detail": f"container {self.CID[:12]}", "icon": "docker"},
        )
        failing = os.path.join(tmp, "docker")
        with open(failing, "w") as f:
            f.write("#!/bin/sh\necho 'Error: No such object' >&2\nexit 1\n")
        os.chmod(failing, 0o755)
        rc, out, _ = self.run_script([tmp, "/usr/bin", "/bin"])
        self.assertEqual((rc, json.loads(out)["name"]), (0, f"Docker: {self.CID[:12]}"))
        rc, out, _ = self.run_script([tmp, "/usr/bin", "/bin"], key="system.slice/not-docker.scope")
        self.assertEqual((rc, json.loads(out)["name"]), (0, "not-docker"))
        r = subprocess.run([sys.executable, self.SCRIPT], input="{{{", capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 1)

    def test_hung_docker_still_yields_the_short_id_within_the_display_deadline(self):
        """Review: inspect's own timeout must end inside the daemon's 2 s display deadline, or
        the runner kills the helper before its fallback is printed."""
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        hung = os.path.join(tmp, "docker")
        with open(hung, "w") as f:
            f.write("#!/bin/sh\nsleep 30\n")
        os.chmod(hung, 0o755)
        cache = act.DisplayCache(act.Runner(Collect(), root=False))
        u = unit(key=f"system.slice/docker-{self.CID}.scope", display={"resolver": "exec", "exec": self.SCRIPT})
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([tmp, "/usr/bin", "/bin"])}):
            act.resolve_display(u, cache, [], now=0.0)
            cache.join(10)
        self.assertEqual(
            act.resolve_display(u, cache, [], now=1.0),
            {"name": f"Docker: {self.CID[:12]}", "detail": f"container {self.CID[:12]}", "icon": "docker"},
        )

    def test_resolver_runs_as_the_daemon_so_a_container_uid_still_resolves(self):
        """Fix round 1 #4: a container's uid has no host account; the shipped resolver runs
        as the daemon (uid None), so the fake docker still answers."""
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        fake = os.path.join(tmp, "docker")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\necho "/web nginx:1.27"\n')
        os.chmod(fake, 0o755)
        runner = act.Runner(Collect(), root=True)  # root: a uid would be wrapped in runuser
        seen = []
        original = runner.run_logged
        runner.run_logged = lambda argv, what, stdin, uid, *a, **kw: (
            seen.append(uid) or original(argv, what, stdin, uid, *a, **kw)
        )
        cache = act.DisplayCache(runner)
        u = unit(key=f"system.slice/docker-{self.CID}.scope", display={"resolver": "exec", "exec": self.SCRIPT})
        u.uid = 100000
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([tmp, "/usr/bin", "/bin"])}):
            with mock.patch.object(
                act, "TRUSTED_EXEC_DIR", MODULE + "/"
            ):  # the repo stands in for /usr/local/libexec/memguard/
                act.resolve_display(u, cache, [], now=0.0)
                cache.join(10)
        self.assertEqual(seen, [None])
        self.assertEqual(act.resolve_display(u, cache, [], now=1.0)["name"], "Docker: web")
        # a command outside the shipped directory (a user's ~/.config policy) never runs as root
        self.assertTrue(act.trusted_exec("/usr/local/libexec/memguard/docker-name --x"))
        for cmd in ("/home/u/resolver", "/usr/local/libexec/memguard/../../bin/sh", "docker-name", "", "'unterminated"):
            self.assertFalse(act.trusted_exec(cmd), cmd)
        user = unit(key="omp.slice/omp-9.scope", display={"resolver": "exec", "exec": "/home/u/resolver"})
        user.uid = 1000
        seen.clear()
        act.resolve_display(user, cache, [], now=0.0)
        cache.join(10)
        self.assertEqual(seen, [1000])
        # a unit sampled as uid 0 (a root-owned scope, or a vanished leader) never runs an
        # untrusted command as root — resolver or notify hook alike
        user.uid = 0
        r = runner.run("/home/u/resolver", "x", None, 0)
        self.assertEqual(r.rc, -1)
        self.assertIn("refusing to run", r.out)
        self.assertEqual(seen[-1], 1000)  # no further run was attempted for the root unit

    def test_user_policy_exec_runs_only_as_its_owner(self):
        """P2-2: a class from ~/.config/memguard/policy.d may match another user's unit; its
        exec never runs as anyone but the file's owner. A system-tier class may target any uid."""
        runner = act.Runner(Collect(), root=False)
        display = {"resolver": "exec", "exec": "/home/u/resolver"}
        user_cls = SimpleNamespace(name="mine", tier="user", owner_uid=1000, display=display, protect=False)
        r = runner.run(["true"], "x", None, 1001, cls=user_cls)
        self.assertEqual(r.rc, -1)
        self.assertIn("refusing to run 'true' as uid 1001: user policy class 'mine' is owned by uid 1000", r.out)
        self.assertEqual(runner.run(["true"], "x", None, 1000, cls=user_cls).rc, 0)
        system_cls = SimpleNamespace(name="sys", tier="system", owner_uid=0, display={}, protect=False)
        self.assertEqual(runner.run(["true"], "x", None, 1001, cls=system_cls).rc, 0)
        # the notify hook and the display resolver both hand the runner the unit's class
        seen = []
        runner.run_logged = lambda argv, what, stdin, uid, *a, **kw: seen.append(kw.get("cls")) or act.RunResult(0, "")
        u = unit()
        u.cls = user_cls
        cache = act.DisplayCache(runner)
        act.resolve_display(u, cache, [], now=0.0)
        cache.join(10)
        notifier = act.Notifier(runner)
        notifier.notify(
            u, {"reasons": [], "draining": False}, Action(stage="warn", do="notify", exec="/home/u/hook"), {}
        ).join(10)
        self.assertEqual(seen, [user_cls, user_cls])


class ThreadHygieneTest(unittest.TestCase):
    def test_runner_threads_are_daemon_threads(self):
        """A hook still running at daemon exit never keeps the process alive."""
        runner = act.Runner(Collect(), timeout_s=5, root=False)
        t = runner.run_bg(["true"], "t", None, None, lambda r: None)
        self.assertTrue(t.daemon)
        self.assertIsInstance(t, threading.Thread)
        t.join(10)


if __name__ == "__main__":
    unittest.main()
