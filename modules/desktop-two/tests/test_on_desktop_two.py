"""on-desktop-two against a fake X server that behaves as mutter 50.1 does (read from its source, checked live):

a startup sequence lives 15 s past its TIMESTAMP and places a new window that carries its id in ``_NET_STARTUP_ID``,
or, for a window without one, whose WM_CLASS is the announced class; an id can be announced only once (libsn ignores
a second ``new:`` for it); any other new window lands on the current workspace; a ``_NET_WM_DESKTOP`` request moves it.
"""

from __future__ import annotations

import ctypes
import importlib.machinery
import importlib.util
import os
import random
import re
import signal
import subprocess
import sys
import time
import types
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "on-desktop-two"


def load():
    loader = importlib.machinery.SourceFileLoader("on_desktop_two", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


tool = load()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeX:
    def __init__(self, clock, *, desktops=2, current=0):
        self.clock = clock
        self.count = desktops
        self.now_on = current
        self.windows = {}  # id -> tool.Window, in map order
        self.sequences = {}  # startup id -> (wmclass, desktop, forgotten at), oldest first
        self.used = set()  # ids ever announced
        self.scheduled = []  # (at, callback)
        self.requests = []  # (window, desktop) asked of the window manager
        self.sticky = set()  # windows the window manager keeps on every workspace
        self.ids = 0

    def clients(self):
        return list(self.windows)

    def window(self, ident):  # as the real one: a closed window reads with no desktop
        return self.windows.get(ident) or tool.Window(ident, (), None, None, None)

    def desktops(self):
        return self.count

    def current(self):
        return self.now_on

    def announce(self, startup_id, wmclass, desktop, lifetime):
        if startup_id not in self.used:
            self.used.add(startup_id)
            # libsn takes the timestamp of an id ending in _TIME<n> and ignores TIMESTAMP: _TIME0 is long past.
            stamped = re.search(r"_TIME(\d+)$", startup_id)
            lasts = 1.0 if stamped and int(stamped[1]) == 0 else lifetime
            self.sequences[startup_id] = (wmclass, desktop, self.clock() + lasts)

    def remove(self, startup_id):
        self.sequences.pop(startup_id, None)

    def request_desktop(self, ident, desktop):
        self.requests.append((ident, desktop))
        if ident not in self.sticky:
            old = self.windows[ident]
            self.windows[ident] = tool.Window(ident, old.classes, old.pid, old.startup_id, desktop)

    def wait(self, timeout):
        self.clock.now += timeout
        due = [entry for entry in self.scheduled if entry[0] <= self.clock()]
        self.scheduled = [entry for entry in self.scheduled if entry[0] > self.clock()]
        for _, callback in sorted(due, key=lambda entry: entry[0]):
            callback()

    # ---- the window manager's side ----

    def at(self, delay, callback):
        self.scheduled.append((self.clock() + delay, callback))

    def map(self, classes=("app", "App"), pid=None, startup_id=None, sticky=False, ident=None, leader_id=None):
        self.ids += 1
        ident = ident or 0x100 + self.ids  # X gives a new client the ids of a closed one
        desktop = self.now_on
        live = {sid: seq for sid, seq in reversed(self.sequences.items()) if self.clock() < seq[2]}  # newest first
        if startup_id is not None:
            if startup_id in live:
                desktop = live[startup_id][1]
        else:
            for sid, (wmclass, target, _) in live.items():
                if wmclass in classes:
                    desktop = target
                    del self.sequences[sid]  # mutter completes a sequence matched by class
                    break
        if sticky:
            self.sticky.add(ident)
            desktop = tool.ALL_DESKTOPS
        self.windows[ident] = tool.Window(ident, classes, pid, startup_id, desktop, leader_id)
        return ident

    def close(self, ident):
        del self.windows[ident]


class Child:
    pid = 5000
    log = None

    def __init__(self):
        self.returncode = None
        self.stopped = []  # (signal, other processes) of each stop

    def poll(self):
        return self.returncode

    def stop(self, number, pids):
        self.stopped.append((number, sorted(pids)))


class World:
    """The fake X server plus the started application."""

    def __init__(self, **x):
        self.clock = Clock()
        self.x = FakeX(self.clock, **x)
        self.child = Child()
        self.started = None  # (argv, env, detached)
        self.ours = {Child.pid}
        self.lines = []
        self.app = lambda argv, env: None

    def spawn(self, argv, env, detached):
        self.started = (argv, env, detached)
        self.app(argv, env)
        return self.child

    def marker(self):
        return next(a.split("=", 1)[1] for a in self.started[0] if a.startswith("--class="))

    def run(self, *argv, environ=None):
        return tool.run(
            list(argv),
            x=self.x,
            spawn=self.spawn,
            clock=self.clock,
            belongs=lambda pid, child, startup_id: pid in self.ours,
            environ=environ if environ is not None else {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0"},
            log=self.lines.append,
        )


CHROME = ("--once", "--", "/opt/google/chrome/chrome", "--user-data-dir=/tmp/p")


class Placement(unittest.TestCase):
    def test_a_chrome_window_opens_on_workspace_two_without_a_move(self):
        world = World()
        world.app = lambda argv, env: world.x.at(1, lambda: world.x.map(("chrome", world.marker()), Child.pid))
        self.assertEqual(world.run(*CHROME), 0, world.lines)
        [window] = world.x.windows.values()
        self.assertEqual(window.desktop, 1)
        self.assertEqual(world.x.requests, [], "it was never shown on the first workspace")
        self.assertEqual(world.x.current(), 0)
        self.assertEqual(world.x.sequences, {}, "nothing stays announced")

    def test_the_app_is_told_to_use_x11_and_given_the_startup_id(self):
        world = World()
        world.app = lambda argv, env: world.x.map(("chrome", world.marker()), Child.pid)
        world.run(
            *CHROME,
            environ={"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "XDG_ACTIVATION_TOKEN": "t", "HOME": "/h"},
        )
        argv, env, detached = world.started
        self.assertEqual(argv[0], "/opt/google/chrome/chrome")
        self.assertIn("--ozone-platform=x11", argv)
        self.assertNotIn("WAYLAND_DISPLAY", env)
        self.assertNotIn("XDG_ACTIVATION_TOKEN", env)
        self.assertEqual(env["GDK_BACKEND"], "x11")
        self.assertEqual(env["HOME"], "/h")
        self.assertEqual(env["DESKTOP_STARTUP_ID"], env["DESKTOP_TWO_ID"])
        self.assertTrue(detached, "--once leaves the application running")

    def test_a_fixed_class_app_that_sets_the_startup_id_is_placed_even_when_slow(self):
        world = World()

        def app(argv, env):
            world.x.at(40, lambda: world.x.map(("code", "Code"), Child.pid, env["DESKTOP_STARTUP_ID"]))

        world.app = app
        self.assertEqual(world.run("--once", "--", "/opt/tempo/Tempo.AppImage"), 0, world.lines)
        self.assertEqual([w.desktop for w in world.x.windows.values()], [1])
        self.assertEqual(world.x.requests, [], "the announcement is renewed before mutter forgets it")

    def test_an_app_that_ignores_both_is_moved_and_the_flash_is_reported(self):
        world = World()
        world.app = lambda argv, env: world.x.at(1, lambda: world.x.map(("thing", "Thing"), Child.pid))
        self.assertEqual(world.run("--once", "--", "thing"), 0, world.lines)
        [(ident, window)] = world.x.windows.items()
        self.assertEqual(world.x.requests, [(ident, 1)])
        self.assertEqual(window.desktop, 1)
        self.assertTrue(any("was briefly on workspace 1" in line for line in world.lines), world.lines)

    def test_later_windows_of_a_followed_app_are_placed_too(self):
        world = World()

        def app(argv, env):
            marker = world.marker()
            first = []
            world.x.at(1, lambda: first.append(world.x.map(("chrome", marker), Child.pid)))
            world.x.at(30, lambda: first.append(world.x.map(("chrome", marker), Child.pid)))
            world.x.at(31, lambda: self.seen.extend(w.desktop for w in world.x.windows.values()))
            world.x.at(32, lambda: [world.x.close(ident) for ident in first])
            world.x.at(33, lambda: setattr(world.child, "returncode", 0))

        self.seen = []
        world.app = app
        self.assertEqual(world.run("--", "google-chrome", "--user-data-dir=/tmp/p"), 0, world.lines)
        self.assertEqual(self.seen, [1, 1])
        self.assertEqual(world.x.requests, [])
        self.assertFalse(world.started[2], "a followed application stays in the launcher's process group")

    def test_a_launcher_that_forks_and_exits_is_still_waited_for(self):
        world = World()

        def app(argv, env):
            world.child.returncode = 0
            world.x.at(3, lambda: world.x.map(("code", "Code"), 6000, env["DESKTOP_STARTUP_ID"]))

        world.app = app
        self.assertEqual(world.run("--once", "--", "code", "--user-data-dir=/tmp/p"), 0, world.lines)
        self.assertEqual([w.desktop for w in world.x.windows.values()], [1])

    def test_a_new_window_with_the_id_of_a_closed_one_is_looked_at(self):
        world = World()
        owner = world.x.map(("code", "Code"), 10)

        def app(argv, env):
            world.x.at(1, lambda: world.x.close(owner))
            world.x.at(3, lambda: world.x.map(("app", "App"), Child.pid, ident=owner))

        world.app = app
        self.assertEqual(world.run("--once", "--", "thing"), 0, world.lines)
        self.assertEqual(world.x.windows[owner].desktop, 1)

    def test_the_owners_windows_are_never_touched(self):
        for seed in range(200):
            rng = random.Random(seed)
            world = World()
            owner = [world.x.map(("code", "Code"), 10 + i) for i in range(rng.randrange(4))]
            mine = []

            def app(argv, env, rng=rng, world=world, owner=owner, mine=mine):
                startup_id = env["DESKTOP_STARTUP_ID"]
                for _ in range(rng.randrange(1, 4)):
                    sets_id = rng.random() < 0.5
                    world.x.at(
                        rng.uniform(0, 20),
                        lambda sets_id=sets_id: mine.append(
                            world.x.map(("code", "Code"), Child.pid, startup_id if sets_id else None)
                        ),
                    )
                for i in range(rng.randrange(4)):
                    world.x.at(rng.uniform(0, 20), lambda i=i: owner.append(world.x.map(("code", "Code"), 20 + i)))
                world.x.at(25, lambda: [world.x.close(ident) for ident in mine])
                world.x.at(26, lambda: setattr(world.child, "returncode", 0))

            world.app = app
            self.assertEqual(world.run("--", "code", "--user-data-dir=/tmp/p"), 0, (seed, world.lines))
            self.assertEqual({world.x.windows[i].desktop for i in owner} - {0}, set(), seed)
            self.assertEqual({i for i, _ in world.x.requests} & set(owner), set(), seed)


class Failures(unittest.TestCase):
    def test_no_second_workspace_starts_nothing(self):
        world = World(desktops=1)
        self.assertEqual(world.run(*CHROME), 3)
        self.assertIsNone(world.started)

    def test_no_window_within_the_timeout(self):
        world = World()
        self.assertEqual(world.run("--once", "--timeout", "30", "--", "thing"), 4, world.lines)
        self.assertLess(world.clock() - 1000, 40)
        self.assertEqual(world.x.sequences, {})

    def test_an_application_that_fails_before_any_window_gives_its_exit_status(self):
        world = World()
        world.app = lambda argv, env: setattr(world.child, "returncode", 7)
        self.assertEqual(world.run("--once", "--", "thing"), 7)

    def test_a_missing_program(self):
        world = World()

        def app(argv, env):
            raise FileNotFoundError(2, "No such file or directory", "nope")

        world.app = app
        self.assertEqual(world.run("--once", "--", "nope"), 127)
        self.assertEqual(world.x.sequences, {})

    def test_a_window_the_window_manager_keeps_everywhere_is_a_failure(self):
        world = World()
        world.app = lambda argv, env: world.x.map(("thing", "Thing"), Child.pid, sticky=True)
        self.assertEqual(world.run("--once", "--", "thing"), 5, world.lines)

    def test_a_window_that_closes_before_its_move_shows_is_not_a_failure(self):
        world = World()
        move, splash = world.x.request_desktop, []

        def request(ident, desktop):
            world.x.close(ident) if ident in splash else move(ident, desktop)

        def app(argv, env):
            world.x.at(1, lambda: splash.append(world.x.map(("thing", "Splash"), Child.pid)))
            world.x.at(3, lambda: world.x.map(("thing", "Thing"), Child.pid))

        world.x.request_desktop, world.app = request, app
        self.assertEqual(world.run("--once", "--", "thing"), 0, world.lines)
        self.assertEqual([w.desktop for w in world.x.windows.values()], [1])

    def test_a_window_another_launch_asked_for_is_not_taken_from_a_single_instance(self):
        world = World()
        owners = []

        def app(argv, env):
            world.x.at(1, lambda: owners.append(world.x.map(("thing", "Thing"), Child.pid, "gnome-shell-1_TIME5")))
            world.x.at(1, lambda: world.x.map(("thing", "Thing"), Child.pid))

        world.app = app
        self.assertEqual(world.run("--once", "--", "thing"), 0, world.lines)
        self.assertEqual(world.x.windows[owners[0]].desktop, 0)
        self.assertNotIn(owners[0], [ident for ident, _ in world.x.requests])

    def test_the_launch_named_on_the_client_leader_only_counts_after_the_first_window(self):
        world = World()
        later = []

        def app(argv, env):
            # the first window of a program a launcher gave its own id; then one the owner asked that instance for
            world.x.at(1, lambda: world.x.map(("gimp", "Gimp"), Child.pid, leader_id="gtk-launch-1"))
            world.x.at(3, lambda: world.x.map(("gimp", "Gimp"), Child.pid, leader_id="gtk-launch-1"))
            world.x.at(5, lambda: later.append(world.x.map(("gimp", "Gimp"), Child.pid, leader_id="gnome-shell-2")))
            world.x.at(9, lambda: setattr(world.child, "returncode", 0))
            world.x.at(9, lambda: [world.x.close(ident) for ident in list(world.x.windows)])

        world.app = app
        self.assertEqual(world.run("--", "thing"), 0, world.lines)
        self.assertEqual(len(world.x.requests), 2, "both windows of the launch, not the owner's")
        self.assertNotIn(later[0], [ident for ident, _ in world.x.requests])

    def test_the_window_after_a_closed_first_one_needs_the_learned_launch(self):
        world = World()
        move, splash = world.x.request_desktop, []

        def request(ident, desktop):
            world.x.close(ident) if ident in splash else move(ident, desktop)

        owner = []

        def app(argv, env):
            # a splash closes before its move shows: the next window may already be the owner's activation
            world.x.at(1, lambda: splash.append(world.x.map(("gimp", "Gimp"), Child.pid, leader_id="gtk-launch-1")))
            world.x.at(3, lambda: owner.append(world.x.map(("gimp", "Gimp"), Child.pid, leader_id="gnome-shell-2")))
            world.x.at(7, lambda: setattr(world.child, "returncode", 0))
            world.x.at(9, lambda: [world.x.close(ident) for ident in list(world.x.windows)])

        world.x.request_desktop, world.app = request, app
        self.assertEqual(world.run("--timeout", "5", "--", "thing"), 4, world.lines)
        self.assertNotIn(owner[0], [ident for ident, _ in world.x.requests], "its leader names another launch")
        self.assertEqual(world.x.windows[owner[0]].desktop, 0)

    def test_a_leader_naming_our_launch_does_not_make_a_foreign_process_ours(self):
        world = World()
        owner = []

        def app(argv, env):
            marker = env["DESKTOP_STARTUP_ID"]
            world.x.at(1, lambda: owner.append(world.x.map(("gedit", "Gedit"), 999, leader_id=marker)))

        world.app = app
        self.assertEqual(world.run("--once", "--timeout", "5", "--", "thing"), 4, world.lines)
        self.assertEqual(world.x.requests, [])

    def test_a_process_that_is_not_ours_is_never_signalled_though_its_window_is_placed(self):
        world = World()

        def app(argv, env):
            world.child.returncode = 0
            world.x.at(1, lambda: world.x.map(("code", "Code"), 999, env["DESKTOP_STARTUP_ID"]))

            def interrupt():
                raise tool.Stopped(15)

            world.x.at(2, interrupt)

        world.app = app
        self.assertEqual(world.run("--", "code", "--user-data-dir=/tmp/p"), 143, world.lines)
        self.assertEqual(world.child.stopped, [(15, [])])

    def test_shared_profile_apps_need_their_own_user_data_dir(self):
        for program in ("google-chrome", "chromium", "/snap/bin/code"):
            world = World()
            self.assertEqual(world.run("--once", "--", program), 2, program)
            self.assertIsNone(world.started, "the running instance would open the window on the first workspace")

    def test_wayland_is_refused(self):
        world = World()
        self.assertEqual(world.run(*CHROME, "--ozone-platform=wayland"), 2)
        self.assertIsNone(world.started)

    def test_shared_profile_apps_need_their_own_user_data_dir_in_a_form_they_read(self):
        # Chromium reads a switch value only after "=": a bare --user-data-dir leaves the running profile.
        for arguments in (("--user-data-dir", "/tmp/p"), ("--user-data-dir=",), ("--user-data-dir",)):
            world = World()
            self.assertEqual(world.run("--once", "--", "google-chrome", *arguments), 2, arguments)
            self.assertIsNone(world.started)
        world = World()
        world.app = lambda argv, env: world.x.map(("code", "Code"), Child.pid, env["DESKTOP_STARTUP_ID"])
        self.assertEqual(world.run("--once", "--", "code", "--user-data-dir", "/tmp/p"), 0, world.lines)

    def test_firefox_needs_its_own_profile_and_instance(self):
        for arguments in ((), ("http://localhost",), ("--profile", "/tmp/p"), ("--new-instance",)):
            world = World()
            self.assertEqual(world.run("--once", "--", "firefox", *arguments), 2, arguments)
            self.assertIsNone(world.started)
        world = World()
        world.app = lambda argv, env: world.x.map(("Navigator", "firefox"), Child.pid)
        self.assertEqual(world.run("--once", "--", "firefox", "--new-instance", "--profile", "/tmp/p"), 0, world.lines)

    def test_an_application_ended_by_a_signal(self):
        world = World()
        world.app = lambda argv, env: setattr(world.child, "returncode", -11)
        self.assertEqual(world.run("--once", "--", "thing"), 139)
        world = World()

        def app(argv, env):
            window = []
            world.x.at(1, lambda: window.append(world.x.map(pid=Child.pid)))
            world.x.at(3, lambda: world.x.close(window[0]))
            world.x.at(3, lambda: setattr(world.child, "returncode", -9))

        world.app = app
        self.assertEqual(world.run("--", "thing"), 137)

    def test_no_window_in_time_ends_the_application(self):
        world = World()
        self.assertEqual(world.run("--once", "--timeout", "5", "--", "thing"), 4)
        self.assertEqual(world.child.stopped, [(15, [])])

    def test_a_signal_to_the_tool_ends_the_application_and_the_processes_that_show_its_windows(self):
        world = World()
        world.ours.add(6000)

        def app(argv, env):
            world.child.returncode = 0  # a launcher that forked
            world.x.at(1, lambda: world.x.map(("code", "Code"), 6000, env["DESKTOP_STARTUP_ID"]))

            def interrupt():
                raise tool.Stopped(15)

            world.x.at(2, interrupt)

        world.app = app
        self.assertEqual(world.run("--", "code", "--user-data-dir=/tmp/p"), 143, world.lines)
        self.assertEqual(world.child.stopped, [(15, [6000])])
        self.assertEqual(world.x.sequences, {})

    def test_a_timeout_that_is_not_a_positive_number_is_a_usage_error(self):
        for value in ("inf", "nan", "0", "-3", "1e306"):
            with self.assertRaises(SystemExit) as caught:
                World().run("--timeout", value, "--", "thing")
            self.assertEqual(caught.exception.code, 2, value)


class Processes(unittest.TestCase):
    """The real process side, without any display."""

    def test_a_detached_application_does_not_hold_the_callers_output(self):
        code = (
            "import importlib.machinery, importlib.util, os, sys\n"
            f"loader = importlib.machinery.SourceFileLoader('t', {str(SCRIPT)!r})\n"
            "t = importlib.util.module_from_spec(importlib.util.spec_from_loader('t', loader)); sys.modules['t'] = t\n"
            "loader.exec_module(t)\n"
            "child = t.Spawned(['sh', '-c', 'echo from-the-app; sleep 30'], dict(os.environ), True)\n"
            "print(child.pid, child.log)\n"
        )
        done = subprocess.run(
            [sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=10, check=True
        )
        pid, log = done.stdout.split()
        self.addCleanup(os.unlink, log)
        self.addCleanup(os.killpg, int(pid), signal.SIGKILL)
        deadline = time.monotonic() + 5
        while "from-the-app" not in Path(log).read_text() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIn("from-the-app", Path(log).read_text())

    def test_stopping_reaches_a_forked_process_that_has_no_window_yet(self):
        token = f"desktop-two-stop-{os.getpid()}"
        launcher = tool.Spawned(
            ["sh", "-c", "setsid sleep 30 >/dev/null 2>&1 &"], {**os.environ, "DESKTOP_TWO_ID": token}, False
        )
        self.addCleanup(lambda: [os.kill(pid, signal.SIGKILL) for pid in tool.carriers(token)])
        deadline = time.monotonic() + 5
        while launcher.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(launcher.poll(), 0)
        self.assertEqual(len(tool.carriers(token)), 1, "the forked process outlives the launcher")
        launcher.stop(signal.SIGTERM, set())
        while tool.carriers(token) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(tool.carriers(token), set())

    def test_a_window_belongs_to_the_program_through_its_parents_or_its_environment(self):
        env = {**os.environ, "DESKTOP_TWO_ID": "desktop-two-abc"}
        child = subprocess.Popen(["sh", "-c", "sleep 30 & echo $!; wait"], stdout=subprocess.PIPE, text=True)
        other = subprocess.Popen(["sleep", "30"], env=env)
        self.addCleanup(child.stdout.close)
        for process in (child, other):
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
        grandchild = int(child.stdout.readline())
        self.addCleanup(os.kill, grandchild, signal.SIGKILL)
        time.sleep(0.2)
        self.assertTrue(tool.belongs(grandchild, child.pid, "desktop-two-abc"), "a descendant")
        self.assertTrue(tool.belongs(other.pid, child.pid, "desktop-two-abc"), "inherited the marker")
        self.assertFalse(tool.belongs(other.pid, child.pid, "desktop-two-other"))
        self.assertFalse(tool.belongs(os.getppid(), child.pid, "desktop-two-abc"))


class Wire(unittest.TestCase):
    def test_the_client_message_data_sits_where_xlib_reads_it(self):
        # XClientMessageEvent's data union holds longs: it starts on a long boundary, not right after ``format``.
        self.assertEqual(tool.ClientMessage.data.offset % ctypes.alignment(ctypes.c_long), 0)
        self.assertEqual(tool.ClientMessage.data.size, 5 * ctypes.sizeof(ctypes.c_long))

    def test_a_startup_message_is_cut_into_nul_terminated_chunks_of_twenty_bytes(self):
        for length in range(1, 90):
            message = "x" * length
            chunks = tool.startup_chunks(message)
            self.assertEqual({len(chunk) for chunk in chunks}, {20})
            self.assertEqual(b"".join(chunks).split(b"\0", 1)[0].decode(), message)
            self.assertIn(b"\0", b"".join(chunks))


class Reading(unittest.TestCase):
    def test_the_client_leaders_startup_id_is_read_apart_from_the_windows_own(self):
        # GTK writes the id of the last launch on WM_CLIENT_LEADER only
        x = tool.X11.__new__(tool.X11)
        properties = {
            (1, "WM_CLIENT_LEADER"): [2],
            (2, "_NET_STARTUP_ID"): b"gnome-shell-1",
            (1, "_NET_WM_DESKTOP"): [0],
        }
        x._property = lambda window, name: properties.get((window, name))
        x._res, x._display = types.SimpleNamespace(pid=lambda display, window: 42), None
        window = x.window(1)
        self.assertEqual((window.startup_id, window.leader_id), (None, "gnome-shell-1"))


if __name__ == "__main__":
    unittest.main()
