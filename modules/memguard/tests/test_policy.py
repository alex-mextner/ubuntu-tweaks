"""memguard_policy: policy.d loading and merging, class matching.

Run: python3 -B -m unittest discover -s modules/memguard/tests
"""

import os
import sys
import tempfile
import time
import unittest

MODULE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, MODULE)
from memguard_policy import PolicyError, UnitFacts, classify, load_policy  # noqa: E402

DESKTOP = """
[[class]]
name = "desktop-app"
match = { cgroup = "user.slice/*/*/app.slice/app-*.scope" }
display = { resolver = "desktop-app" }
actions = [
  { stage = "warn",     do = "notify" },
  { stage = "critical", do = "freeze" },
]
"""

PROTECTED = """
[[class]]
name = "protected"
match = { comm = "^(gnome-shell|sshd)$" }
protect = true
"""

SCOPE = "user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-firefox-123.scope"


def facts(cgroup=None, comms=(), cmdlines=(), uid=None):
    return UnitFacts(cgroup=cgroup, comms=list(comms), cmdlines=list(cmdlines), uid=uid)


class PolicyDirs(unittest.TestCase):
    def setUp(self):
        self.sys = tempfile.TemporaryDirectory()
        self.user = tempfile.TemporaryDirectory()
        self.addCleanup(self.sys.cleanup)
        self.addCleanup(self.user.cleanup)

    def put(self, d, name, text):
        with open(os.path.join(d.name, name), "w") as f:
            f.write(text)

    def load(self):
        return load_policy([self.sys.name, self.user.name])


class Merge(PolicyDirs):
    def test_user_dir_replaces_same_name(self):
        self.put(self.sys, "10-desktop.toml", DESKTOP)
        self.put(
            self.user,
            "10-desktop.toml",
            '[[class]]\nname = "desktop-app"\nmatch = { cgroup = "user.slice/*/*/app.slice/app-*.scope" }\n',
        )
        pol = self.load()
        self.assertEqual([c.name for c in pol.classes], ["desktop-app"])
        self.assertEqual(pol.classes[0].actions, [])

    def test_lexical_order_within_dir(self):
        self.put(self.sys, "20-b.toml", '[[class]]\nname = "b"\nmatch = { comm = "b" }\n')
        self.put(self.sys, "10-a.toml", '[[class]]\nname = "a"\nmatch = { comm = "a" }\n')
        pol = self.load()
        self.assertEqual([c.name for c in pol.classes], ["a", "b"])

    def test_replacement_keeps_position(self):
        self.put(self.sys, "10-a.toml", '[[class]]\nname = "a"\nmatch = { comm = "a" }\n')
        self.put(self.sys, "20-b.toml", '[[class]]\nname = "b"\nmatch = { comm = "b" }\n')
        self.put(self.user, "50-a.toml", '[[class]]\nname = "a"\nmatch = { comm = "a2" }\n')
        pol = self.load()
        self.assertEqual([c.name for c in pol.classes], ["a", "b"])
        self.assertEqual(pol.classes[0].match.comm.pattern, "a2")

    def test_oomd_pressure_kill_union(self):
        self.put(self.sys, "10.toml", '[oomd]\npressure_kill = ["omp.slice", "x.slice"]\n')
        self.put(self.user, "10.toml", '[oomd]\npressure_kill = ["x.slice", "y.slice"]\n')
        self.assertEqual(self.load().oomd_pressure_kill, ["omp.slice", "x.slice", "y.slice"])

    def test_cgroup_globs(self):
        self.put(self.sys, "10-desktop.toml", DESKTOP)
        self.put(self.sys, "00-protected.toml", PROTECTED)
        self.assertEqual(self.load().cgroup_globs(), ["user.slice/*/*/app.slice/app-*.scope"])

    def test_missing_dir_is_empty(self):
        pol = load_policy([os.path.join(self.sys.name, "nope")])
        self.assertEqual(pol.classes, [])
        self.assertEqual(pol.oomd_pressure_kill, [])

    def test_dotfiles_are_skipped(self):
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { comm = "a" }\n')
        self.put(self.sys, ".#10-x.toml", "not toml at all [[[\n")
        self.assertEqual([c.name for c in self.load().classes], ["x"])


class Matching(PolicyDirs):
    def test_cgroup_glob_matches_scope(self):
        self.put(self.sys, "10-desktop.toml", DESKTOP)
        cls = classify(self.load(), facts(cgroup=SCOPE))
        self.assertEqual(cls.name, "desktop-app")
        self.assertIsNone(classify(self.load(), facts(cgroup="system.slice/cron.service")))

    def test_star_stays_in_a_segment_and_doublestar_spans(self):
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "a/**/c-*.scope" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="a/b1/b2/c-1.scope")))
        self.assertIsNotNone(classify(pol, facts(cgroup="a/c-1.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="a/b/c-1.slice/d.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="a/b/c-1.scope/x")))
        self.assertIsNone(classify(pol, facts(cgroup="xa/b/c-1.scope")))
        # an embedded ** is a plain * for glob.glob too: it must not cross a slash
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "a/c-**.scope" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="a/c-1.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="a/c-1.slice/d.scope")))
        # a negated class never consumes a slash either
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "app-*[!x]*.scope" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="app-firefox.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="app-terminal.slice/vte-spawn-abc.scope")))
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "app-[!-a].scope" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="app-1.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="app--.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="app-/.scope")))
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "app-[!a-].scope" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="app-b.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="app--.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="app-/.scope")))
        # a class spanning a slash is split at the slash, as glob.glob splits its pattern
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "app-[a/]*.scope" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="app-[a/]b.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="app-ab.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="app-/vte-spawn.scope")))
        # a terminal ** names the directory itself (glob.glob lists "work.slice/") and all below
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "work.slice/**" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="work.slice")))
        self.assertIsNotNone(classify(pol, facts(cgroup="work.slice/a/b.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="work.slicex")))
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "work.slice/**/**" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="work.slice")))
        self.assertIsNotNone(classify(pol, facts(cgroup="work.slice/a/b.scope")))
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "work.slice/**/**/**.scope" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="work.slice/team/job.scope")))
        self.assertIsNotNone(classify(pol, facts(cgroup="work.slice/job.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="work.slice/job.scope/x")))
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "work.slice/**" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="work.slice/job\nchild.scope")))

    def test_many_stars_do_not_backtrack_exponentially(self):
        pattern = "work.slice/" + "*a" * 12 + "b.scope"
        self.put(self.sys, "10-x.toml", f'[[class]]\nname = "x"\nmatch = {{ cgroup = "{pattern}" }}\n')
        pol = self.load()
        t0 = time.monotonic()
        self.assertIsNone(classify(pol, facts(cgroup="work.slice/" + "a" * 60 + ".scope")))
        self.assertIsNotNone(classify(pol, facts(cgroup="work.slice/" + "a" * 60 + "b.scope")))
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_hidden_segments_need_a_literal_dot(self):
        # glob.glob never lists dot-prefixed entries for a wildcard segment or under **
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "a/**/*.scope" }\n')
        pol = self.load()
        self.assertIsNotNone(classify(pol, facts(cgroup="a/b/c.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="a/.b/c.scope")))
        self.assertIsNone(classify(pol, facts(cgroup="a/b/.c.scope")))
        self.put(self.sys, "10-x.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "a/.b/*.scope" }\n')
        self.assertIsNotNone(classify(self.load(), facts(cgroup="a/.b/c.scope")))

    def test_many_globstars_do_not_backtrack_exponentially(self):
        pattern = "**/a/" * 12 + "Z"
        self.put(self.sys, "10-x.toml", f'[[class]]\nname = "x"\nmatch = {{ cgroup = "{pattern}" }}\n')
        pol = self.load()
        t0 = time.monotonic()
        self.assertIsNone(classify(pol, facts(cgroup="a/" * 60 + "Y")))
        self.assertIsNotNone(classify(pol, facts(cgroup="a/" * 60 + "Z")))
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_all_given_keys_must_match(self):
        self.put(self.sys, "10.toml", '[[class]]\nname = "x"\nmatch = { comm = "^foo$", uid = 1000 }\n')
        pol = self.load()
        self.assertIsNone(classify(pol, facts(comms=["foo"], uid=0)))
        self.assertEqual(classify(pol, facts(comms=["foo"], uid=1000)).name, "x")

    def test_protect_wins_over_earlier_class(self):
        self.put(self.sys, "10-desktop.toml", DESKTOP)
        self.put(self.sys, "90-protected.toml", PROTECTED)
        pol = self.load()
        self.assertEqual([c.name for c in pol.classes], ["desktop-app", "protected"])
        cls = classify(pol, facts(cgroup=SCOPE, comms=["gnome-shell"]))
        self.assertTrue(cls.protect)
        self.assertEqual(cls.name, "protected")

    def test_first_match_wins(self):
        self.put(self.sys, "10.toml", '[[class]]\nname = "one"\nmatch = { comm = "foo" }\n')
        self.put(self.sys, "20.toml", '[[class]]\nname = "two"\nmatch = { comm = "foo" }\n')
        self.assertEqual(classify(self.load(), facts(comms=["foobar"])).name, "one")

    def test_ignore_class_is_returned_with_ignore_true(self):
        self.put(self.sys, "10-desktop.toml", DESKTOP)
        self.put(
            self.user,
            "50-agents.toml",
            '[[class]]\nname = "short"\nmatch = { cmdline = "classify_server" }\nignore = true\n',
        )
        cls = classify(self.load(), facts(cgroup=SCOPE, cmdlines=["python -m tasklib.classify_server"]))
        self.assertEqual(cls.name, "short")
        self.assertTrue(cls.ignore)
        self.assertFalse(cls.protect)

    def test_empty_match_never_matches(self):
        self.put(self.sys, "10.toml", '[[class]]\nname = "x"\nmatch = {}\n')
        self.assertIsNone(classify(self.load(), facts(cgroup=SCOPE, comms=["a"], uid=1)))


class Errors(PolicyDirs):
    def test_bad_file_keeps_previous_policy(self):
        self.put(self.sys, "10-desktop.toml", DESKTOP)
        old = self.load()
        bad = os.path.join(self.user.name, "50-bad.toml")
        self.put(self.user, "50-bad.toml", '[[class]]\nname = "bad"\nmatch = { comm = "(" }\n')
        with self.assertRaises(PolicyError) as cm:
            self.load()
        self.assertEqual(cm.exception.file, bad)
        self.assertIn("comm", str(cm.exception))
        self.assertEqual([c.name for c in old.classes], ["desktop-app"])
        self.assertEqual(len(old.classes[0].actions), 2)

    def test_bad_stage_and_do(self):
        self.put(
            self.sys,
            "10.toml",
            '[[class]]\nname = "x"\nmatch = { comm = "a" }\nactions = [{ stage = "panic", do = "kill" }]\n',
        )
        with self.assertRaisesRegex(PolicyError, "stage"):
            self.load()
        self.put(
            self.sys,
            "10.toml",
            '[[class]]\nname = "x"\nmatch = { comm = "a" }\nactions = [{ stage = "high", do = "reboot" }]\n',
        )
        with self.assertRaisesRegex(PolicyError, "do"):
            self.load()

    def test_unheeded_kill_unit_resolved_and_killed_actions_parse(self):
        """Ticket #143: `unheeded -> kill_unit` carries its grace period; `resolved` and `killed` are
        notify-only stages that a class opts into with its own hook."""
        self.put(
            self.sys,
            "10.toml",
            '[[class]]\nname = "agents"\nmatch = { comm = "a" }\nactions = [\n'
            '  { stage = "warn", do = "notify", exec = "h" },\n'
            '  { stage = "unheeded", do = "kill_unit", grace_s = 600 },\n'
            '  { stage = "resolved", do = "notify", exec = "h" },\n'
            '  { stage = "killed", do = "notify", exec = "h" },\n]\n',
        )
        cls = self.load().classes[0]
        self.assertEqual(
            [(a.stage, a.do, a.grace_s) for a in cls.actions],
            [
                ("warn", "notify", None),
                ("unheeded", "kill_unit", 600),
                ("resolved", "notify", None),
                ("killed", "notify", None),
            ],
        )

    def test_grace_actions_are_validated(self):
        for action, word in (
            ('{ stage = "unheeded", do = "kill_unit" }', "grace_s"),  # no grace period
            ('{ stage = "unheeded", do = "kill_unit", grace_s = 0 }', "grace_s"),
            ('{ stage = "unheeded", do = "kill_unit", grace_s = "ten" }', "grace_s"),
            ('{ stage = "unheeded", do = "kill_unit", grace_s = 999999 }', "grace_s"),
            ('{ stage = "unheeded", do = "freeze", grace_s = 60 }', "unheeded"),
            ('{ stage = "warn", do = "kill_unit", grace_s = 60 }', "kill_unit"),
            ('{ stage = "warn", do = "notify", grace_s = 60 }', "grace_s"),
            ('{ stage = "resolved", do = "kill" }', "resolved"),
            ('{ stage = "resolved", do = "notify" }', "exec"),  # the default desktop notice is closed, not repeated
            ('{ stage = "killed", do = "freeze" }', "killed"),
        ):
            with self.subTest(action=action):
                self.put(
                    self.sys, "10.toml", f'[[class]]\nname = "x"\nmatch = {{ comm = "a" }}\nactions = [{action}]\n'
                )
                with self.assertRaisesRegex(PolicyError, word):
                    self.load()

    def test_missing_name_and_bad_toml(self):
        self.put(self.sys, "10.toml", '[[class]]\nmatch = { comm = "a" }\n')
        with self.assertRaisesRegex(PolicyError, "name"):
            self.load()
        self.put(self.sys, "10.toml", "[[class\n")
        with self.assertRaises(PolicyError):
            self.load()

    def test_class_and_actions_must_be_arrays(self):
        for text, key in (
            ("class = 1\n", "class"),
            ('[[class]]\nname = "x"\nmatch = {}\nactions = false\n', "actions"),
        ):
            self.put(self.sys, "10.toml", text)
            with self.assertRaisesRegex(PolicyError, key):
                self.load()

    def test_unknown_class_key_is_an_error(self):
        self.put(self.sys, "10.toml", '[[class]]\nname = "x"\nmatch = { comm = "a" }\nprotected = true\n')
        with self.assertRaisesRegex(PolicyError, "unknown key 'protected'"):
            self.load()

    def test_match_is_required(self):
        self.put(self.sys, "10.toml", '[[class]]\nname = "x"\nprotect = true\n')
        with self.assertRaisesRegex(PolicyError, "class 'x': match required"):
            self.load()

    def test_deeply_nested_toml_is_a_policy_error(self):
        self.put(self.sys, "10.toml", "x = " + "[" * 1100 + "0" + "]" * 1100 + "\n")
        with self.assertRaises(PolicyError) as cm:
            self.load()
        self.assertEqual(cm.exception.file, os.path.join(self.sys.name, "10.toml"))

    def test_regex_overflow_and_recursion_are_policy_errors(self):
        for pattern in ("a{4294967296}", "(" * 1000 + "a" + ")" * 1000):
            self.put(self.sys, "10.toml", f'[[class]]\nname = "x"\nmatch = {{ comm = "{pattern}" }}\n')
            with self.assertRaisesRegex(PolicyError, "invalid regex"):
                self.load()

    def test_file_in_place_of_dir_is_an_error(self):
        self.put(self.sys, "10-desktop.toml", DESKTOP)
        path = os.path.join(self.sys.name, "10-desktop.toml")
        with self.assertRaises(PolicyError) as cm:
            load_policy([self.sys.name, path])
        self.assertEqual(cm.exception.file, path)

    def test_unreadable_dir_is_an_error(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory modes")
        self.put(self.sys, "10-desktop.toml", DESKTOP)
        os.chmod(self.user.name, 0)
        self.addCleanup(os.chmod, self.user.name, 0o700)
        with self.assertRaises(PolicyError) as cm:
            self.load()
        self.assertEqual(cm.exception.file, self.user.name)

    def test_cgroup_pattern_may_not_escape_the_root(self):
        # P1-1: a `..` segment (or anything normalising above the root) would let a
        # user-writable policy steer the root daemon's cgroup.freeze writes anywhere
        for pattern in ("../x", "a/../../x", "**/..", "a/./../../b", "/../x"):
            self.put(self.sys, "10.toml", f'[[class]]\nname = "x"\nmatch = {{ cgroup = "{pattern}" }}\n')
            with self.assertRaisesRegex(PolicyError, "match.cgroup.*escape", msg=pattern):
                self.load()
        self.put(self.sys, "10.toml", '[[class]]\nname = "x"\nmatch = { cgroup = "a/..b/c" }\n')
        self.assertEqual(self.load().cgroup_globs(), ["a/..b/c"])

    def test_pressure_kill_names_are_validated(self):
        # P2-1: the names become root-written drop-in paths
        for name in ("../x.slice", "a/b.slice", "omp", "a b.slice", "", ".slice", "omp.service"):
            self.put(self.sys, "10.toml", f'[oomd]\npressure_kill = ["{name}"]\n')
            with self.assertRaisesRegex(PolicyError, "pressure_kill", msg=name):
                self.load()
        self.put(self.sys, "10.toml", '[oomd]\npressure_kill = ["omp.slice", "user-1000.slice", "a_b:c@d.slice"]\n')
        self.assertEqual(self.load().oomd_pressure_kill, ["omp.slice", "user-1000.slice", "a_b:c@d.slice"])

    def test_classes_carry_tier_and_owner(self):
        # P2-2: a user-dir class may only act as its file's owner
        self.put(self.sys, "10.toml", '[[class]]\nname = "s"\nmatch = { comm = "a" }\n')
        self.put(self.user, "10.toml", '[[class]]\nname = "u"\nmatch = { comm = "b" }\n')
        pol = self.load()
        self.assertEqual(
            [(c.name, c.tier, c.owner_uid) for c in pol.classes],
            [("s", "system", os.getuid()), ("u", "user", os.getuid())],
        )
        pol = load_policy([self.sys.name])
        self.assertEqual([(c.tier, c.owner_uid) for c in pol.classes], [("system", os.getuid())])


APP_SLICE = "user.slice/user-1000.slice/user@1000.service/app.slice/"


class Shipped(unittest.TestCase):
    def setUp(self):
        self.pol = load_policy([os.path.join(MODULE, "policy.d")])

    def scope(self, name, uid=1000):
        return classify(self.pol, UnitFacts(cgroup=APP_SLICE + name, comms=[], cmdlines=[], uid=uid))

    def test_shipped_policy_d_loads(self):
        pol = self.pol
        self.assertEqual(
            [c.name for c in pol.classes], ["protected", "desktop-app", "snap-app", "docker", "docker-limited"]
        )
        self.assertEqual(pol.oomd_pressure_kill, [])
        self.assertTrue(pol.classes[0].protect)
        for cls in pol.classes[1:3]:
            self.assertEqual(cls.display, {"resolver": "desktop-app"})
            self.assertEqual([(a.stage, a.do) for a in cls.actions], [("warn", "notify"), ("critical", "freeze")])
        for cls in pol.classes[3:]:
            self.assertEqual(cls.display, {"resolver": "exec", "exec": "/usr/local/libexec/memguard/docker-name"})
            self.assertEqual([(a.stage, a.do) for a in cls.actions], [("critical", "freeze")])
        self.assertEqual(
            classify(pol, UnitFacts(cgroup=None, comms=["gnome-shell"], cmdlines=[], uid=1000)).name, "protected"
        )
        self.assertEqual(
            classify(
                pol, UnitFacts(cgroup="system.slice/docker-abc.scope", comms=["containerd-shim"], cmdlines=[], uid=0)
            ).name,
            "docker",
        )
        self.assertEqual(
            classify(
                pol,
                UnitFacts(cgroup="docker.slice/docker-limited.slice/docker-abc.scope", comms=[], cmdlines=[], uid=0),
            ).name,
            "docker-limited",
        )
        self.assertEqual(self.scope("app-gnome-firefox-123.scope").name, "desktop-app")
        self.assertEqual(self.scope("app-flatpak-org.gimp.GIMP-9.scope").name, "desktop-app")
        self.assertEqual(self.scope("snap.firefox.firefox-1a2b.scope").name, "snap-app")

    def test_terminal_spawn_scope_is_unclassified(self):
        # a user shell (and any legacy omp session started in it) must never be frozen
        # as a "desktop app": the spec forbids freezing all sessions plus the terminal
        self.assertIsNone(self.scope("ptyxis-spawn-7f3a2c1e-9b8d-4e2f-a1c3-5d6e7f8a9b0c.scope"))
        self.assertIsNone(self.scope("vte-spawn-7f3a2c1e-9b8d-4e2f-a1c3-5d6e7f8a9b0c.scope"))

    def test_nested_terminal_scope_is_not_desktop_app(self):
        # GNOME Terminal puts each tab in app-org.gnome.Terminal.slice/vte-spawn-*.scope:
        # `*` must not cross `/`, or `app-*.scope` swallows the nested shell scope
        self.assertIsNone(self.scope("app-org.gnome.Terminal.slice/vte-spawn-abc.scope"))


if __name__ == "__main__":
    unittest.main()
