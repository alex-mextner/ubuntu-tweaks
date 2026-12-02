"""Journal source: rules, nested-shell downgrade, dedup, rate limit, masking, cursor, follower, stop switch.

Fixtures marked REAL are journal entries recorded on the author's machine (`journalctl -o json --all`, trimmed to
the fields the source reads). Extension / Gjs-CRITICAL / Gtk-WARNING lines never occurred there, so those are
shaped after the GLib and gnome-shell log formats. No journalctl, no network: every collaborator is a fake, and
test tokens are assembled at runtime so no realistic secret sits in this file.
"""

import collections
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MODULE))
sys.dont_write_bytecode = True

from error_intercept import journal_rules as jr  # noqa: E402
from error_intercept import journal_source as js  # noqa: E402

SESSION_PID = "1832736"
SESSION_UNIT = "org.gnome.Shell@ubuntu.service"


EXE_OF = {"gnome-shell": "/usr/bin/gnome-shell", "systemd": "/usr/lib/systemd/systemd"}


def je(
    message,
    *,
    ident="gnome-shell",
    comm=None,
    exe=None,
    pid=SESSION_PID,
    priority="4",
    ts="1793544726843091",
    unit="user@1000.service",
    user_unit=SESSION_UNIT,
    cmdline="/usr/bin/gnome-shell --mode=ubuntu",
    transport="stdout",
    cursor=None,
):
    """A `journalctl -o json` object (every value a string, like journalctl prints them)."""
    obj = {
        "MESSAGE": message,
        "PRIORITY": priority,
        "SYSLOG_IDENTIFIER": ident,
        "_COMM": ident if comm is None else (comm or None),  # comm="" leaves it out, like real kernel entries
        "_EXE": EXE_OF.get(ident) if exe is None else (exe or None),
        "_PID": pid,
        "__REALTIME_TIMESTAMP": ts,
        "_SYSTEMD_UNIT": unit,
        "_SYSTEMD_USER_UNIT": user_unit,
        "_TRANSPORT": transport,
        "_CMDLINE": cmdline,
    }
    if cursor:
        obj["__CURSOR"] = cursor
    return {k: v for k, v in obj.items() if v is not None}


def cur(i):
    return f"s=312073560a6749ef83efe120a6ab0993;i={i:x};b=b1d088e402504cc19f5aac490d098237;m=1;t=1;x=1"


JS_STACK = (
    'JS ERROR: TypeError: can\'t access property "ensure_style", firstIcon.icon is null\n'
    "_adjustIconSize@resource:///org/gnome/shell/ui/dash.js:602:9\n"
    "_redisplay@resource:///org/gnome/shell/ui/dash.js:791:14\n"
    "_runDeferredWork@resource:///org/gnome/shell/ui/main.js:986:31\n"
    "@resource:///org/gnome/shell/ui/init.js:20:20"
)
JS_ERROR = je(JS_STACK, cursor=cur(0xE756A))  # REAL
JS_ERROR_OLD = je(  # REAL: an earlier shell process (other pid), same signature family
    'JS ERROR: TypeError: can\'t access property "get_transition", this.actor is null\n'
    "_syncEnabled@resource:///org/gnome/shell/ui/windowManager.js:136:27",
    pid="13673",
)
KERNEL_SEGV = je(  # REAL
    "gnome-shell[2640822]: segfault at 8 ip 00007dcbd2afda1e sp 00007ffe719b1cc0 error 4 in "
    "libmutter-mtk-18.so.0.0.0[5a1e,7dcbd2afc000+5000] likely on CPU 8 (core 2, socket 0)",
    ident="kernel",
    comm="",
    pid=None,
    priority="6",
    ts="1793547459551081",
    unit=None,
    user_unit=None,
    cmdline=None,
    transport="kernel",
    cursor=cur(0xE827B),
)
KERNEL_SEGV_2 = je(  # REAL: another crash, other pid/ip, same site
    "gnome-shell[2633694]: segfault at 8 ip 00007357c0eeca1e sp 00007ffe7c79cf70 error 4 in "
    "libmutter-mtk-18.so.0.0.0[5a1e,7357c0eeb000+5000] likely on CPU 6 (core 0, socket 0)",
    ident="kernel",
    comm="",
    pid=None,
    priority="6",
    unit=None,
    user_unit=None,
    cmdline=None,
    transport="kernel",
)
WEBKIT_SEGV = je(  # REAL
    "WebKitWebProces[3845685]: segfault at 1230 ip 0000777c3cc3538f sp 00007ffcca712600 error 4 in "
    "libnvidia-eglcore.so.595.99.02[a3538f,777c3c439000+c93000] likely on CPU 7 (core 1, socket 0)",
    ident="kernel",
    comm="",
    pid=None,
    priority="6",
    unit=None,
    user_unit=None,
    cmdline=None,
    transport="kernel",
)
UNIT_FAILED = je(  # REAL
    "Failed to start agent-browser-memory-guard.service - Close runaway agent-browser Chrome sessions before host "
    "memory exhaustion.",
    ident="systemd",
    pid="2024",
    priority="3",
    user_unit="init.scope",
    transport="journal",
    cmdline="/usr/lib/systemd/systemd --user",
)
PM_QUOTES_UNIT_FAILED = je(  # REAL: a script that prints a copy of a systemd line; must never match unit-failed
    "ноя 01 00:20:42 ubuntu-pc systemd[2024]: Failed to start chatgpt-guardian-glide.service - ChatGPT Guardian.",
    ident="pm",
    pid="3026944",
    priority="6",
    user_unit="guardian-observation-control.service",
    cmdline="/usr/bin/python /usr/local/bin/pm chatgpt logs",
)
GSCONNECT_NOISE = je(  # REAL
    "GSConnect: [Errno 2] No translation file found for domain: 'org.gnome.Shell.Extensions.GSConnect'",
    ident="org.gnome.Nautilus",
    comm="nautilus",
    pid="2974364",
    priority="6",
    user_unit="dbus.service",
)
NULL_MESSAGE = je(None, ident="python", pid="2966686", priority="6")  # REAL: journalctl prints null
EXTENSION_ERROR = je(
    "Extension quiet-notifications@ubuntu-tweaks: TypeError: this._source is undefined\n"
    "_update@file:///home/alice/.local/share/gnome-shell/extensions/quiet-notifications@ubuntu-tweaks/extension.js:41:9"
)
GJS_CRITICAL = je(
    "(gnome-shell:1832736): Gjs-CRITICAL **: 16:41:02.113: Unhandled promise rejection", ident="gnome-shell"
)
GTK_WARNING = je(
    "Gtk-WARNING **: 16:41:02.113: Theme parsing error: gtk.css:42:7: Junk at end of value",
    ident="nautilus",
    pid="4242",
    priority="4",
    user_unit="dbus.service",
    cmdline="/usr/bin/nautilus",
)
NESTED_JS_ERROR = je(
    "JS ERROR: TypeError: x is undefined\n_foo@resource:///org/gnome/shell/ui/main.js:1:1",
    pid="2949180",
    cmdline="gnome-shell --headless --no-x11 --virtual-monitor 1200x800",
    user_unit="app-test.scope",
)
SHELL_SEGV_TEMPLATE = (
    "gnome-shell[{pid}]: segfault at 8 ip 00007dcbd2afda1e sp 00007ffe719b1cc0 error 4 in "
    "libmutter-mtk-18.so.0.0.0[5a1e,7dcbd2afc000+5000] likely on CPU 8 (core 2, socket 0)"
)


def kernel_segv(pid, cursor=None):
    return je(
        SHELL_SEGV_TEMPLATE.format(pid=pid),
        ident="kernel",
        comm="",
        pid=None,
        priority="6",
        unit=None,
        user_unit=None,
        cmdline=None,
        transport="kernel",
        cursor=cursor,
    )


def upd(obj, cursor=None, ts=None, **fields):
    """Copy of a journal object with some fields replaced (cursor/ts avoid `__` keyword names in classes)."""
    out = dict(obj, **fields)
    if cursor is not None:
        out["__CURSOR"] = cursor
    if ts is not None:
        out["__REALTIME_TIMESTAMP"] = str(ts)
    return out


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Rig:
    """Engine wired to fakes: fake clock, recording publisher, temp XDG dirs, the shipped rules file."""

    def __init__(self, test, *, user_rules=None, rate=None, replay=False, session=True, procs=None, intercept=None):
        self.tmp = Path(tempfile.mkdtemp(prefix="ei-journal-"))
        test.addCleanup(shutil.rmtree, self.tmp, True)
        self.paths = js.Paths(
            {
                "HOME": str(self.tmp),
                "XDG_STATE_HOME": str(self.tmp / "state"),
                "XDG_CONFIG_HOME": str(self.tmp / "config"),
            }
        )
        if user_rules is not None:
            self.paths.user_rules.parent.mkdir(parents=True)
            self.paths.user_rules.write_text(user_rules if isinstance(user_rules, str) else json.dumps(user_rules))
        if intercept is not None:
            self.paths.user_intercept.parent.mkdir(parents=True, exist_ok=True)
            self.paths.user_intercept.write_text(intercept if isinstance(intercept, str) else json.dumps(intercept))
        self.clock = Clock()
        self.events, self.logs, self.fail = [], [], False
        self.stats = collections.Counter()
        self.rules = js.RulesSource(self.paths, self.logs.append)
        self.cursors = js.CursorStore(self.paths.cursor, self.clock)
        self.publisher = js.RetryingPublisher(self.publish, self.logs.append, self.stats)
        self.procs = procs or {}
        self.shells = js.ShellPids(lambda pid: self.procs.get(pid))
        self.switch = js.StopSwitch(self.paths.disabled, self.clock)
        self.engine = js.Engine(
            self.rules,
            self.publisher,
            self.shells,
            self.cursors,
            self.switch,
            self.clock,
            self.stats,
            rate,
            replay_time=replay,
        )
        if session:
            self.shells.observe(jr.parse_entry(JS_ERROR_OLD | {"_PID": SESSION_PID}))  # the session shell's pid
            self.clock.advance(1000)

    def publish(self, event):
        if self.fail:
            raise RuntimeError("agent-sub unavailable")
        self.events.append(event)
        return f"id-{len(self.events)}"

    def feed(self, obj, stream="user"):
        self.engine.handle_raw(stream, json.dumps(obj))


def raw_line(obj):
    return (json.dumps(obj) + "\n").encode()


class RulesAndMatching(unittest.TestCase):
    def test_shipped_defaults_are_the_documented_ones(self):
        rig = Rig(self)
        rules = {r.id: r.enabled for r in rig.rules.ruleset.rules}
        self.assertEqual(
            rules,
            {
                "shell-segfault": True,
                "kernel-segfault": True,
                "shell-extension-error": True,
                "shell-js-error": True,
                "unit-failed": False,
                "gjs-critical": False,
                "gtk-warning": False,
            },
        )
        self.assertTrue(all(r.severity in jr.SEVERITIES for r in rig.rules.ruleset.rules))
        self.assertEqual(rig.rules.ruleset.limits["rate_per_min"], 30)

    def test_real_js_error_becomes_a_warning_event(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        (event,) = rig.events
        self.assertEqual(
            (event["topic"], event["kind"], event["severity"], event["source"]),
            ("errors", "js-error", "warning", "gnome-shell"),
        )
        self.assertEqual(
            event["key"],
            'shell-js-error|JS ERROR: TypeError: can\'t access property "ensure_style", firstIcon.icon is null',
        )
        self.assertIn("_adjustIconSize@resource:///org/gnome/shell/ui/dash.js:602:9", event["text"])
        self.assertEqual(event["data"]["pid"], int(SESSION_PID))
        self.assertEqual(event["data"]["count"], 1)
        self.assertEqual(event["frames"], [])

    def test_key_has_no_pid_so_two_shell_processes_dedup(self):
        rig = Rig(self)
        other = dict(JS_ERROR, _PID="999999")
        rig.feed(JS_ERROR)
        rig.clock.advance(1000)
        rig.feed(other)
        self.assertEqual(rig.events[0]["key"], rig.events[1]["key"])

    def test_real_session_shell_segfault_is_critical(self):
        rig = Rig(self)
        rig.shells.seen[2640822] = "session"
        rig.feed(KERNEL_SEGV, stream="kernel")
        (event,) = rig.events
        self.assertEqual((event["kind"], event["severity"], event["source"]), ("segfault", "critical", "gnome-shell"))
        self.assertEqual(event["key"], "shell-segfault|gnome-shell|SIGSEGV|libmutter-mtk-18.so.0.0.0+5a1e")
        self.assertIn("libmutter-mtk-18.so.0.0.0", event["text"])

    def test_two_real_crashes_of_one_site_share_a_key(self):
        rig = Rig(self)
        rig.shells.seen[2640822] = rig.shells.seen[2633694] = "session"
        rig.feed(KERNEL_SEGV, stream="kernel")
        rig.clock.advance(1000)
        rig.feed(KERNEL_SEGV_2, stream="kernel")
        self.assertEqual(len({e["key"] for e in rig.events}), 1)
        self.assertEqual(len(rig.events), 2)

    def test_other_process_segfault_is_a_warning(self):
        rig = Rig(self)
        rig.feed(WEBKIT_SEGV, stream="kernel")
        (event,) = rig.events
        self.assertEqual((event["severity"], event["source"]), ("warning", "WebKitWebProces"))
        self.assertEqual(event["key"], "kernel-segfault|WebKitWebProces|SIGSEGV|libnvidia-eglcore.so.595.99.02+a3538f")

    def test_segfault_in_libmutter_of_another_exe_is_critical(self):
        rig = Rig(self)
        line = (
            "mutter-x11-frames[771]: segfault at 0 ip 00007f1a2b3c4d5e sp 00007ffd1c2b3a40 error 6 in "
            "libmutter-mtk-18.so.0.0.0[1b2c,7f1a2b3c0000+9000] likely on CPU 1 (core 1, socket 0)"
        )  # shaped after the real gnome-shell line; no such crash was recorded for another exe
        rig.feed(upd(KERNEL_SEGV, MESSAGE=line), stream="kernel")
        self.assertEqual(rig.events[0]["severity"], "critical")

    def test_extension_error_is_its_own_rule(self):
        rig = Rig(self)
        rig.feed(EXTENSION_ERROR)
        (event,) = rig.events
        self.assertEqual((event["kind"], event["source"]), ("js-error", "quiet-notifications@ubuntu-tweaks"))
        self.assertTrue(event["key"].startswith("shell-extension-error|quiet-notifications@ubuntu-tweaks|"))
        self.assertNotIn("/home/alice", event["text"])  # home paths are folded to ~

    def test_unrelated_lines_publish_nothing(self):
        rig = Rig(self)
        for obj in (GSCONNECT_NOISE, NULL_MESSAGE, PM_QUOTES_UNIT_FAILED, je("hello", ident="sshd")):
            rig.feed(obj)
        self.assertEqual(rig.events, [])
        self.assertEqual(rig.stats["no_message"], 1)

    def test_disabled_rules_stay_silent_by_default(self):
        rig = Rig(self)
        for obj in (UNIT_FAILED, GJS_CRITICAL, GTK_WARNING):
            rig.feed(obj)
        self.assertEqual(rig.events, [])

    def test_unit_failed_when_enabled_by_the_user(self):
        rig = Rig(self, user_rules={"version": 1, "rules": [{"id": "unit-failed", "enabled": True}]})
        rig.feed(UNIT_FAILED)
        rig.feed(PM_QUOTES_UNIT_FAILED)  # a script quoting the line is not systemd saying it
        (event,) = rig.events
        self.assertEqual(
            (event["kind"], event["source"], event["key"]),
            ("unit-failed", "agent-browser-memory-guard.service", "unit-failed|agent-browser-memory-guard.service"),
        )

    def test_generic_warnings_when_enabled(self):
        enable = [{"id": "gjs-critical", "enabled": True}, {"id": "gtk-warning", "enabled": True}]
        rig = Rig(self, user_rules={"version": 1, "rules": enable})
        rig.feed(GJS_CRITICAL)
        rig.feed(GTK_WARNING)
        self.assertEqual([e["key"].split("|")[0] for e in rig.events], ["gjs-critical", "gtk-warning"])

    def test_own_services_are_ignored_to_avoid_a_feedback_loop(self):
        rig = Rig(self)
        rig.feed(
            je(
                "JS ERROR: TypeError: boom",
                ident="error-intercept-journal",
                user_unit="error-intercept-journal.service",
            )
        )
        rig.feed(je("JS ERROR: TypeError: boom", ident="gnome-shell", user_unit="error-intercept-journal.service"))
        self.assertEqual(rig.events, [])
        self.assertEqual(rig.stats["ignored"], 2)

    def test_user_rule_override_adds_a_rule_and_merges_match_fields(self):
        override = {
            "version": 1,
            "rules": [
                {"id": "shell-js-error", "severity": "critical", "match": {"message": ["^JS ERROR: TypeError"]}},
                {
                    "id": "my-rule",
                    "kind": "custom",
                    "severity": "info",
                    "match": {"message": ["GSConnect: \\[Errno"]},
                    "key_template": "{rule}|{msg}",
                },
            ],
        }
        rig = Rig(self, user_rules=override)
        rig.feed(JS_ERROR)  # shipped identifier match kept, message regex replaced, severity overridden
        rig.feed(GSCONNECT_NOISE)
        self.assertEqual(
            [(e["kind"], e["severity"]) for e in rig.events], [("js-error", "critical"), ("custom", "info")]
        )

    def test_broken_user_file_falls_back_to_defaults_with_a_warning(self):
        for bad in (
            "{not json",
            json.dumps({"version": 9}),
            json.dumps({"version": 1, "rules": [{"id": "x", "match": {"message": ["("]}}]}),
        ):
            rig = Rig(self, user_rules=bad)
            rig.feed(JS_ERROR)
            self.assertEqual(len(rig.events), 1, bad)
            self.assertTrue(any("ignoring user rules" in m for m in rig.logs), bad)

    def test_enabled_must_be_a_real_boolean(self):
        for flag in ("false", 0, None, "no"):
            rules = {"version": 1, "rules": [{"id": "unit-failed", "enabled": flag}]}
            rig = Rig(self, user_rules=rules)
            rig.feed(UNIT_FAILED)
            self.assertEqual(rig.events, [], flag)
            self.assertTrue(any("enabled must be" in m for m in rig.logs), flag)

    def test_unusable_shipped_file_is_an_error(self):
        path = Path(tempfile.mkdtemp()) / "rules.json"
        self.addCleanup(shutil.rmtree, path.parent, True)
        path.write_text(
            json.dumps({"version": 1, "rules": [{"id": "x", "severity": "loud", "match": {"message": ["a"]}}]})
        )
        with self.assertRaises(jr.RulesError):
            jr.load_ruleset(path)

    def test_match_that_would_hit_every_line_is_rejected(self):
        path = Path(tempfile.mkdtemp()) / "rules.json"
        self.addCleanup(shutil.rmtree, path.parent, True)
        path.write_text(json.dumps({"version": 1, "rules": [{"id": "x", "match": {}}]}))
        with self.assertRaises(jr.RulesError):
            jr.load_ruleset(path)

    def test_priority_max_and_comm_filters(self):
        rules = {"version": 1, "rules": [{"id": "p", "match": {"comm": ["^python$"], "priority_max": 3}}]}
        rig = Rig(self, user_rules=rules)
        rig.feed(je("boom", ident="python", priority="3"))
        rig.feed(je("boom", ident="python", priority="6"))
        rig.feed(je("boom", ident="other", comm="other", priority="3"))
        self.assertEqual(len(rig.events), 1)

    def test_rules_reload_when_the_user_file_changes(self):
        rig = Rig(self, user_rules={"version": 1})
        rig.feed(GSCONNECT_NOISE)
        self.assertEqual(rig.events, [])
        rig.paths.user_rules.write_text(
            json.dumps({"version": 1, "rules": [{"id": "g", "match": {"message": ["GSConnect"]}}], "pad": "x" * 10})
        )
        self.assertTrue(rig.rules.reload_if_changed())
        rig.feed(GSCONNECT_NOISE)
        self.assertEqual(len(rig.events), 1)
        rig.paths.user_rules.write_text("{broken")
        self.assertFalse(rig.rules.reload_if_changed())
        rig.feed(upd(GSCONNECT_NOISE, MESSAGE="GSConnect: another message"))  # a new key: only the kept rules decide
        self.assertEqual(len(rig.events), 2)
        self.assertTrue(any("keeping the previous rules" in m for m in rig.logs))

    def test_segfault_without_a_library_still_matches(self):
        """A NULL function-pointer call lands outside any file mapping: the kernel prints no ` in lib[...]`."""
        line = "gnome-shell[%s]: segfault at 0 ip 0000000000000000 sp 00007ffe719b1cc8 error 14 likely on CPU 2 (core 2, socket 0)"
        rig = Rig(self)
        rig.feed(upd(KERNEL_SEGV, MESSAGE=line % SESSION_PID), stream="kernel")
        (event,) = rig.events
        self.assertEqual((event["severity"], event["source"]), ("critical", "gnome-shell"))
        self.assertEqual(event["key"], "shell-segfault|gnome-shell|SIGSEGV|none+0")
        self.assertIn("an unmapped or anonymous region", event["text"])

    def test_segfault_of_a_thread_with_a_space_in_its_name_matches(self):
        line = (
            "JS Helper[2640830]: segfault at 10 ip 00007f3c1c0a1b2c sp 00007f3bf7ffe0a0 error 4 in "
            "libmozjs-128.so[a1b2c,7f3c1bf00000+700000] likely on CPU 1 (core 1, socket 0)"
        )
        rig = Rig(self)
        rig.feed(upd(KERNEL_SEGV, MESSAGE=line), stream="kernel")
        (event,) = rig.events
        self.assertEqual((event["severity"], event["source"]), ("critical", "JS Helper"))
        self.assertEqual(event["key"], "shell-segfault|JS Helper|SIGSEGV|libmozjs-128.so+a1b2c")

    def test_lines_forged_through_logger_or_the_journal_api_are_ignored(self):
        forged_kernel = upd(KERNEL_SEGV, _COMM="logger", SYSLOG_IDENTIFIER="kernel", _TRANSPORT="syslog")
        forged_shell = upd(
            JS_ERROR,
            _COMM="logger",
            _EXE="/usr/bin/logger",
            SYSLOG_IDENTIFIER="gnome-shell",
            _CMDLINE="logger -t gnome-shell x",
        )
        forged_unit = upd(UNIT_FAILED, _COMM="logger", _EXE="/usr/bin/logger", SYSLOG_IDENTIFIER="systemd")
        rig = Rig(self, user_rules={"version": 1, "rules": [{"id": "unit-failed", "enabled": True}]})
        for obj in (forged_kernel, forged_shell, forged_unit):
            rig.feed(obj)
        self.assertEqual(rig.events, [])

    def test_a_process_that_renames_itself_gnome_shell_is_still_not_gnome_shell(self):
        """`_COMM` is whatever the process set with prctl; `_EXE` is the binary the kernel ran."""
        sandboxed = upd(JS_ERROR, _EXE="/app/bin/evil-app", _SYSTEMD_USER_UNIT="app-flatpak-evil-1.scope")
        rig = Rig(self)
        rig.feed(sandboxed)
        self.assertEqual(rig.events, [])

    def test_malformed_user_overrides_fall_back_instead_of_crashing(self):
        for bad in (
            {"version": 1, "rules": [{"id": "shell-js-error", "match": None}]},
            {"version": 1, "rules": [{"id": "shell-js-error", "match": 5}]},
            {"version": 1, "rules": 5},
            {"version": 1, "rules": ["x"]},
            {"version": 1, "ignore": {"id": "x"}},
            {"version": 1, "limits": 5},
            {"version": 1, "limits": "ab"},
            {"version": 1, "limits": {"rate_per_min": "many"}},
            {"version": 1, "rules": [{"id": "r", "match": {"message": ["a{99999999999}"]}}]},
            {"version": 1, "rules": [{"id": "r", "match": {"message": ["a"]}, "dedup_window_s": float("nan")}]},
            {"version": 1, "rules": [{"id": "r", "match": {"message": [5]}}]},
            {"version": 1, "rules": [{"id": 5, "match": {"message": ["a"]}}]},
        ):
            rig = Rig(self, user_rules=json.dumps(bad))
            rig.feed(JS_ERROR)
            self.assertEqual(len(rig.events), 1, bad)
            self.assertTrue(any("ignoring user rules" in m for m in rig.logs), bad)

    def test_template_fallback_syntax(self):
        self.assertEqual(jr.render("{a|none}+{b|0}+{c}", {"a": "", "b": "x"}), "none+x+")


class NestedShells(unittest.TestCase):
    def test_nested_shell_journal_line_keeps_its_severity_and_is_tagged(self):
        rig = Rig(self)
        rig.feed(NESTED_JS_ERROR)
        (event,) = rig.events
        self.assertEqual(event["severity"], "warning")
        self.assertEqual(event["data"]["tags"], [js.TAG_NESTED])
        self.assertTrue(event["text"].startswith("[nested-test-shell] "))

    def test_every_nested_marker_counts(self):
        for marker in jr.NESTED_ARGV_MARKERS:
            rig = Rig(self)
            rig.feed(dict(NESTED_JS_ERROR, _CMDLINE=f"/usr/bin/gnome-shell {marker}"))
            self.assertEqual((rig.events[0]["severity"], rig.events[0]["data"]["tags"]), ("warning", [js.TAG_NESTED]))

    def test_segfault_of_a_pid_seen_as_nested_in_the_journal_is_critical_and_tagged(self):
        rig = Rig(self)
        rig.feed(dict(NESTED_JS_ERROR, _PID="2640822"))
        rig.events.clear()
        rig.feed(KERNEL_SEGV, stream="kernel")
        self.assertEqual((rig.events[0]["severity"], rig.events[0]["data"]["tags"]), ("critical", [js.TAG_NESTED]))

    def test_segfault_of_a_pid_found_nested_in_proc_is_critical(self):
        rig = Rig(self, procs={2640822: "gnome-shell --headless --no-x11 --virtual-monitor 1200x800"})
        rig.feed(KERNEL_SEGV, stream="kernel")
        self.assertEqual(rig.events[0]["severity"], "critical")

    def test_exempt_switch_drops_nested_lines_and_segfaults_to_the_stats_only(self):
        rig = Rig(
            self,
            intercept={"version": 1, "nested_test_shell": {"exempt": True}},
            procs={2640822: "gnome-shell --headless"},
        )
        rig.feed(NESTED_JS_ERROR)
        rig.feed(KERNEL_SEGV, stream="kernel")
        self.assertEqual((rig.events, rig.stats["exempt_nested"], rig.stats["published"]), ([], 2, 0))
        rig.feed(kernel_segv(SESSION_PID), stream="kernel")  # the real session shell is untouched
        self.assertEqual([(e["severity"], e["data"]["tags"]) for e in rig.events], [("critical", [])])

    def test_exempt_false_and_a_missing_file_route_nested_shells(self):
        for intercept in (None, {"version": 1, "nested_test_shell": {"exempt": False}}):
            rig = Rig(self, intercept=intercept)
            rig.feed(NESTED_JS_ERROR)
            self.assertEqual((len(rig.events), rig.stats["exempt_nested"]), (1, 0))

    def test_invalid_intercept_file_means_off_and_is_logged(self):
        for bad in (
            "not json",
            '{"version": 1, "nested_test_shell": {"exempt": "yes"}}',
            '{"version": 2, "nested_test_shell": {"exempt": true}}',
            '{"version": 1, "nested_test_shell": {"exempt": true, "mode": "x"}}',
        ):
            rig = Rig(self, intercept=bad)
            rig.feed(NESTED_JS_ERROR)
            self.assertEqual(len(rig.events), 1, bad)
            self.assertTrue(any("intercept rules" in line for line in rig.logs), bad)

    def test_user_override_wins_over_the_shipped_file_and_is_reloaded(self):
        rig = Rig(self)
        rig.paths.default_intercept.parent.mkdir(parents=True, exist_ok=True)
        shipped = rig.paths.default_intercept
        self.addCleanup(lambda: shipped.exists() and shipped.unlink())
        exempt, problems = jr.load_nested_exempt(shipped, None)
        self.assertEqual((exempt, problems), (False, []))
        shipped.write_text('{"version": 1, "nested_test_shell": {"exempt": true}}')
        rig.paths.user_intercept.parent.mkdir(parents=True, exist_ok=True)
        rig.paths.user_intercept.write_text('{"version": 1, "nested_test_shell": {"exempt": false}}')
        self.assertEqual(jr.load_nested_exempt(shipped, rig.paths.user_intercept), (False, []))
        rig.paths.user_intercept.unlink()
        self.assertEqual(jr.load_nested_exempt(shipped, rig.paths.user_intercept), (True, []))

    def test_editing_the_intercept_file_takes_effect_without_a_restart(self):
        rig = Rig(self)
        rig.paths.user_intercept.parent.mkdir(parents=True, exist_ok=True)
        rig.paths.user_intercept.write_text('{"version": 1, "nested_test_shell": {"exempt": true}}')
        rig.clock.advance(60)
        rig.engine.tick()
        rig.feed(NESTED_JS_ERROR)
        self.assertEqual((rig.events, rig.stats["exempt_nested"]), ([], 1))

    def test_a_new_session_shell_pid_is_learned_from_the_journal_before_its_crash_is_judged(self):
        rig = Rig(self)  # knows the OLD session pid only; the crashed pid belongs to the restarted session
        reads = []

        def reseed():
            reads.append(1)
            rig.shells.observe(jr.parse_entry(upd(JS_ERROR, _PID="2640822")))

        rig.shells.reseed = reseed
        rig.feed(KERNEL_SEGV, stream="kernel")
        self.assertEqual((rig.events[0]["severity"], rig.events[0]["data"]["tags"]), ("critical", []))
        rig.feed(
            upd(KERNEL_SEGV_2, MESSAGE=SHELL_SEGV_TEMPLATE.format(pid="999").replace("at 8", "at 9")), stream="kernel"
        )
        rig.feed(
            upd(KERNEL_SEGV_2, MESSAGE=SHELL_SEGV_TEMPLATE.format(pid="998").replace("at 8", "at 7")), stream="kernel"
        )
        self.assertEqual(len(reads), 1)  # re-reading the journal is throttled

    def test_unknown_pid_while_the_session_shell_is_known_is_not_the_session_shell(self):
        rig = Rig(self)  # the session shell pid is in the table
        rig.feed(KERNEL_SEGV, stream="kernel")
        self.assertEqual((rig.events[0]["severity"], rig.events[0]["data"]["tags"]), ("info", [js.TAG_FOREIGN]))

    def test_session_shell_crash_stays_critical(self):
        rig = Rig(self)
        rig.feed(kernel_segv(SESSION_PID), stream="kernel")
        self.assertEqual((rig.events[0]["severity"], rig.events[0]["data"]["tags"]), ("critical", []))

    def test_unknown_pid_without_any_session_knowledge_stays_critical_but_is_tagged(self):
        rig = Rig(self, session=False)
        rig.feed(KERNEL_SEGV, stream="kernel")
        self.assertEqual((rig.events[0]["severity"], rig.events[0]["data"]["tags"]), ("critical", [js.TAG_UNVERIFIED]))

    def test_seeding_learns_the_session_shell_from_the_journal(self):
        rig = Rig(self, session=False)
        lines = b"".join(raw_line(o) for o in (JS_ERROR, NESTED_JS_ERROR))
        js.seed_shell_pids(lambda argv: FakeProc([lines]), rig.shells, rig.stats, rig.logs.append)
        self.assertEqual(rig.shells.classify(int(SESSION_PID)), "session")
        self.assertEqual(rig.shells.classify(2949180), "nested")


class Normalise(unittest.TestCase):
    def test_numbers_addresses_ids_and_paths_are_stripped(self):
        a = "st_widget_get_theme_node called on the widget [0x55d0c8a1b2c0 StBoxLayout:insensitive] in /run/user/1000/app-3f2a9c1d8e/x"
        b = "st_widget_get_theme_node called on the widget [0x7f12aa00ff10 StBoxLayout:insensitive] in /run/user/1001/app-9aa8bb77cc/x"
        self.assertEqual(jr.normalise(a), jr.normalise(b))

    def test_uuid_pid_and_hex_run_are_stripped(self):
        a = "gnome-shell[123]: failed 123e4567-e89b-12d3-a456-426614174000 token deadbeef01234567"
        b = "gnome-shell[98765]: failed 00000000-0000-0000-0000-000000000000 token 0123456789abcdef"
        self.assertEqual(jr.normalise(a), jr.normalise(b))

    def test_different_errors_keep_different_signatures(self):
        self.assertNotEqual(jr.normalise("TypeError: a is null"), jr.normalise("TypeError: b is null"))

    def test_only_the_first_line_counts(self):
        self.assertEqual(jr.normalise("JS ERROR: x\n_a@file.js:1:1"), jr.normalise("JS ERROR: x\n_b@other.js:9:9"))

    def test_signature_is_bounded(self):
        self.assertLessEqual(len(jr.normalise("e" * 5000)), jr.MAX_KEY_MESSAGE)


class CollapseAndRateLimit(unittest.TestCase):
    def test_a_storm_of_identical_lines_is_one_publish_then_one_summary(self):
        rig = Rig(self)
        for _ in range(50):
            rig.feed(JS_ERROR)
            rig.clock.advance(0.5)
        self.assertEqual(len(rig.events), 1)  # first one went out at once
        self.assertEqual(rig.events[0]["data"]["count"], 1)
        rig.clock.advance(300)
        rig.engine.tick()
        self.assertEqual(len(rig.events), 2)
        summary = rig.events[1]
        self.assertEqual(
            (summary["data"]["count"], summary["data"]["repeats"], summary["data"]["summary"]), (50, 49, True)
        )
        self.assertEqual(summary["key"], rig.events[0]["key"])
        self.assertEqual(rig.stats["collapsed"], 49)

    def test_a_single_occurrence_publishes_no_summary(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        rig.clock.advance(3600)
        rig.engine.tick()
        rig.engine.close()
        self.assertEqual(len(rig.events), 1)

    def test_a_repeat_after_the_window_publishes_again(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        rig.clock.advance(301)
        rig.feed(JS_ERROR)
        self.assertEqual(len(rig.events), 2)
        self.assertEqual(rig.events[1]["data"]["count"], 1)

    def test_open_windows_are_reported_on_shutdown(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        rig.feed(JS_ERROR)
        rig.feed(JS_ERROR)
        rig.engine.close()
        self.assertEqual([e["data"]["count"] for e in rig.events], [1, 3])

    def test_window_zero_disables_collapsing(self):
        rules = {"version": 1, "rules": [{"id": "shell-js-error", "dedup_window_s": 0}]}
        rig = Rig(self, user_rules=rules)
        for _ in range(3):
            rig.feed(JS_ERROR)
        self.assertEqual(len(rig.events), 3)

    def test_collapse_table_is_bounded(self):
        rig = Rig(self)
        rig.engine.collapser.max_states = 3
        for i in range(6):
            rig.feed(dict(JS_ERROR, MESSAGE=f"JS ERROR: Error: kind-{chr(97 + i)}"))
            rig.feed(dict(JS_ERROR, MESSAGE=f"JS ERROR: Error: kind-{chr(97 + i)}"))
        self.assertLessEqual(len(rig.engine.collapser.open), 3)

    def test_token_bucket_refills_over_time(self):
        bucket = js.TokenBucket(per_minute=60, burst=3)
        self.assertEqual([bucket.take(100.0) for _ in range(4)], [True, True, True, False])
        self.assertFalse(bucket.take(100.5))
        self.assertTrue(bucket.take(101.5))
        self.assertTrue(bucket.has_token(160.0))
        self.assertAlmostEqual(bucket.tokens, 3.0)

    def test_token_bucket_tolerates_time_going_backwards(self):
        bucket = js.TokenBucket(per_minute=60, burst=1)
        self.assertTrue(bucket.take(100.0))
        self.assertFalse(bucket.take(50.0))

    def test_distinct_errors_are_rate_limited_and_reported_once(self):
        rig = Rig(self)
        for i in range(40):
            rig.feed(upd(JS_ERROR, MESSAGE=f"JS ERROR: Error: distinct-{chr(65 + i % 26)}{chr(97 + i // 26)}"))
        self.assertEqual(len(rig.events), 25)  # 30 burst tokens, 5 reserved for critical events
        self.assertEqual(rig.stats["rate_limited"], 15)
        rig.engine.tick()
        self.assertEqual(len(rig.events), 25)  # still no token
        rig.clock.advance(60)
        rig.engine.tick()
        report = rig.events[-1]
        self.assertEqual((report["kind"], report["severity"], report["data"]["dropped"]), ("rate-limit", "info", 15))
        rig.engine.tick()
        self.assertEqual(len(rig.events), 26)

    def test_rate_flag_overrides_the_rules_file(self):
        rig = Rig(self, rate=2)
        self.assertEqual(round(rig.engine.bucket.rate * 60, 6), 2)
        self.assertEqual(rig.engine.bucket.burst, 30.0)  # burst comes from the file; the refill rate is the flag
        for i in range(35):
            rig.feed(upd(JS_ERROR, MESSAGE=f"JS ERROR: Error: other-{chr(65 + i % 26)}{chr(97 + i // 26)}"))
        self.assertEqual((len(rig.events), rig.stats["rate_limited"]), (25, 10))

    def test_nested_and_real_crashes_at_one_site_are_not_folded_into_each_other(self):
        rig = Rig(self)
        rig.feed(dict(NESTED_JS_ERROR, _PID="2640822"))  # makes the pid below a known nested shell
        rig.events.clear()
        rig.feed(KERNEL_SEGV, stream="kernel")  # nested test shell crash: critical, tagged
        rig.feed(KERNEL_SEGV_2, stream="kernel")  # unknown pid: info + foreign tag, its own window
        rig.feed(kernel_segv(SESSION_PID), stream="kernel")  # the real shell, same site and address: critical
        self.assertEqual(
            [(e["severity"], e["data"]["count"]) for e in rig.events], [("critical", 1), ("info", 1), ("critical", 1)]
        )
        rig.feed(KERNEL_SEGV, stream="kernel")
        rig.feed(kernel_segv(SESSION_PID), stream="kernel")
        rig.clock.advance(400)
        rig.engine.tick()
        summaries = [e for e in rig.events if e["data"].get("summary")]
        self.assertEqual(
            sorted((e["severity"], e["data"]["count"], tuple(e["data"]["tags"])) for e in summaries),
            [("critical", 2, ()), ("critical", 2, (js.TAG_NESTED,))],
        )

    def test_a_flood_of_warnings_cannot_rate_limit_a_critical_crash(self):
        rig = Rig(self)
        for i in range(40):
            rig.feed(upd(JS_ERROR, MESSAGE=f"JS ERROR: Error: flood-{chr(65 + i % 26)}{chr(97 + i // 26)}"))
        self.assertEqual(len(rig.events), 25)  # 30 tokens, 5 of them kept back for critical events
        for pid in ("500001", "500002", "500003"):
            rig.shells.seen[int(pid)] = "session"
            line = (
                SHELL_SEGV_TEMPLATE.format(pid=pid)
                .replace("[5a1e,", "[5a1e%s," % pid[-1])
                .replace("0.0.0[5a1e", "0.0.0[5a1e")
            )  # a distinct key per crash: another offset
            rig.feed(upd(kernel_segv(pid), MESSAGE=line), stream="kernel")
        self.assertEqual([e["severity"] for e in rig.events[-3:]], ["critical"] * 3)

    def test_a_repeat_after_the_window_is_published_before_the_summary_of_the_old_window(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        rig.feed(JS_ERROR)  # folded
        rig.clock.advance(301)
        rig.feed(JS_ERROR)  # window closed: the new event goes first, the old window's summary after it
        shape = [(e["data"]["count"], e["data"].get("summary", False)) for e in rig.events]
        self.assertEqual(shape, [(1, False), (1, False), (2, True)])

    def test_recovered_publisher_gets_the_backlog_in_small_batches(self):
        rig = Rig(self)
        rig.fail = True
        for i in range(30):
            rig.feed(upd(JS_ERROR, MESSAGE=f"JS ERROR: Error: outage-{chr(65 + i % 26)}{chr(97 + i // 26)}"))
        self.assertEqual(len(rig.publisher.backlog), 25)
        rig.fail = False
        rig.clock.advance(600)

        def retried():
            return len([e for e in rig.events if e["kind"] != "rate-limit"])

        rig.engine.tick()
        self.assertEqual(retried(), js.RETRY_BATCH)
        rig.engine.tick()  # same instant: the batch interval has not passed
        self.assertEqual(retried(), js.RETRY_BATCH)
        rig.clock.advance(js.RETRY_INTERVAL)
        rig.engine.tick()
        self.assertEqual(retried(), 2 * js.RETRY_BATCH)
        rig.engine.close()
        self.assertEqual(retried(), 25)  # the forced pass (up to RETRY_BATCH_FORCED) drains what is left

    def test_reloaded_limits_reach_the_running_engine_but_the_flag_still_wins(self):
        rules = {"version": 1, "limits": {"rate_per_min": 7, "burst": 2, "max_collapse_states": 9}}
        rig = Rig(self, user_rules={"version": 1})
        rig.paths.user_rules.write_text(json.dumps(rules))
        rig.engine._last_reload = float("-inf")
        rig.engine.tick()
        self.assertEqual(
            (round(rig.engine.bucket.rate * 60, 6), rig.engine.bucket.burst, rig.engine.collapser.max_states),
            (7, 2.0, 9),
        )
        flagged = Rig(self, rate=3, user_rules={"version": 1})
        flagged.paths.user_rules.write_text(json.dumps(rules))
        flagged.engine.tick()
        self.assertEqual((round(flagged.engine.bucket.rate * 60, 6), flagged.engine.bucket.burst), (3, 2.0))


class Sanitising(unittest.TestCase):
    TOKEN = "gh" + "p_" + "A1b2C3d4" * 5
    BEARER = "Bearer " + "q" * 30
    API = "OPENAI_API_" + "KEY=" + "z9" * 12
    SECRETS = (TOKEN, "q" * 30, "z9" * 12, "hunter2hunter2", "s3cr3tpw")

    def test_secrets_are_masked_in_text_key_and_data(self):
        message = (
            f"JS ERROR: request failed Authorization: {self.BEARER} {self.API} password=hunter2hunter2 "
            f"url=https://bob:s3cr3tpw@example.invalid/x token {self.TOKEN}"
        )
        rig = Rig(self)
        rig.feed(dict(JS_ERROR, MESSAGE=message))
        blob = json.dumps(rig.events[0])
        for secret in self.SECRETS:
            self.assertNotIn(secret, blob)
        self.assertIn(jr.MASK, rig.events[0]["text"])

    def test_json_and_header_credentials_are_masked(self):
        pw = "pw" + "-value-" + "123456"
        tk = "tk" + "-value-" + "654321"
        lines = [
            'JS ERROR: {"password": "%s", "token":"%s"}' % (pw, tk),
            "JS ERROR: {'api_key': '%s'}" % tk,
            'JS ERROR: {"Authorization": "Basic %s"}' % tk,
            "JS ERROR: Authorization: ApiKey %s" % tk,
            "JS ERROR: Authorization: Digest username=bob, response=%s" % tk,
            "JS ERROR: Proxy-Authorization: Negotiate %s" % tk,
            "JS ERROR: x-api-key: %s" % tk,
        ]
        for line in lines:
            rig = Rig(self)
            rig.feed(upd(JS_ERROR, MESSAGE=line))
            blob = json.dumps(rig.events[0])
            self.assertNotIn(pw, blob, line)
            self.assertNotIn(tk, blob, line)
            self.assertIn(jr.MASK, blob, line)

    def test_masking_is_not_quadratic_on_long_word_runs(self):
        started = time.time()
        jr.mask_secrets("x" * jr.MAX_ENTRY_CHARS)
        jr.mask_secrets("token" * (jr.MAX_ENTRY_CHARS // 5))
        jr.mask_secrets("password_" * (jr.MAX_ENTRY_CHARS // 9))
        jr.normalise("e" * jr.MAX_ENTRY_CHARS)
        self.assertLess(time.time() - started, 2.0)

    def test_masking_keeps_ordinary_text(self):
        text = 'JS ERROR: TypeError: can\'t access property "get_transition", this.actor is null'
        self.assertEqual(jr.mask_secrets(text), text)

    def test_huge_message_is_truncated_with_a_marker(self):
        rig = Rig(self)
        rig.feed(dict(JS_ERROR, MESSAGE="JS ERROR: " + "x" * 1_000_000))
        event = rig.events[0]
        self.assertLessEqual(len(event["text"]), jr.MAX_TEXT + 40)
        self.assertIn("[truncated", event["text"])
        self.assertLessEqual(len(event["key"]), 256)
        self.assertLess(len(json.dumps(event)), 8192)

    def test_byte_array_message_is_decoded_with_replacement(self):
        raw = b"JS ERROR: bad \xff\xfe bytes \x00\x07 end"
        rig = Rig(self)
        rig.feed(dict(JS_ERROR, MESSAGE=list(raw)))
        self.assertIn("bad \ufffd\ufffd bytes  end", rig.events[0]["text"])

    def test_malformed_messages_never_crash(self):
        rig = Rig(self)
        for message in ([1, 2, 300], [-1], {"a": 1}, 12, True, [], ""):
            rig.feed(dict(JS_ERROR, MESSAGE=message))
        for raw in ("not json", "[]", "{", "", "null", "\xff"):
            rig.engine.handle_raw("user", raw)
        rig.engine.handle_raw("user", b"\xff\xfe{")
        self.assertEqual(rig.events, [])
        self.assertGreaterEqual(rig.stats["malformed"], 3)

    def test_odd_field_types_are_tolerated(self):
        rig = Rig(self)
        rig.feed(upd(JS_ERROR, ts="nan?", _PID=[1, 2], PRIORITY="x", SYSLOG_IDENTIFIER=None))
        rig.feed(dict(JS_ERROR, SYSLOG_IDENTIFIER=list(b"gnome-shell"), _PID=list(b"12")))
        self.assertTrue(rig.events)  # the second one decodes the byte-array identifier

    def test_credentials_in_journal_metadata_are_masked(self):
        token = "gh" + "p_" + "Z9y8X7w6" * 5
        rig = Rig(self)
        rig.feed(upd(JS_ERROR, SYSLOG_IDENTIFIER="token=" + token, _SYSTEMD_USER_UNIT="x-" + token + ".service"))
        self.assertNotIn(token, json.dumps(rig.events[0]))

    def test_an_escaped_quote_does_not_end_a_masked_value_early(self):
        secret = "after-" + "secret-" + "value"
        message = "JS ERROR: " + json.dumps({"password": 'before"' + secret})
        rig = Rig(self)
        rig.feed(upd(JS_ERROR, MESSAGE=message))
        self.assertNotIn(secret, json.dumps(rig.events[0]))


class Cursor(unittest.TestCase):
    def test_publishing_persists_the_cursor_immediately(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        saved = json.loads(rig.paths.cursor.read_text())
        self.assertEqual(saved["cursors"]["user"], cur(0xE756A))

    def test_non_matching_lines_are_throttled_to_one_write_a_second(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        rig.feed(upd(GSCONNECT_NOISE, cursor=cur(1)))
        self.assertEqual(json.loads(rig.paths.cursor.read_text())["cursors"]["user"], cur(0xE756A))
        rig.clock.advance(1.5)
        rig.feed(upd(GSCONNECT_NOISE, cursor=cur(2)))
        self.assertEqual(json.loads(rig.paths.cursor.read_text())["cursors"]["user"], cur(2))

    def test_close_flushes_a_pending_cursor(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        rig.feed(upd(GSCONNECT_NOISE, cursor=cur(5)))
        rig.engine.close()
        self.assertEqual(json.loads(rig.paths.cursor.read_text())["cursors"]["user"], cur(5))

    def test_each_stream_has_its_own_cursor_and_a_restart_reads_both(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        rig.feed(KERNEL_SEGV, stream="kernel")
        again = js.CursorStore(rig.paths.cursor, rig.clock)
        self.assertEqual((again.get("user"), again.get("kernel")), (cur(0xE756A), cur(0xE827B)))

    def test_corrupt_cursor_file_is_ignored(self):
        rig = Rig(self)
        rig.paths.cursor.parent.mkdir(parents=True, exist_ok=True)
        for text in ("garbage", "[]", json.dumps({"cursors": {"user": 5, "kernel": ""}})):
            rig.paths.cursor.write_text(text)
            store = js.CursorStore(rig.paths.cursor, rig.clock)
            self.assertEqual((store.get("user"), store.get("kernel")), ("", ""))

    def test_no_cursor_file_is_written_without_a_path(self):
        store = js.CursorStore(None, Clock())
        store.set("user", "c")
        store.flush(force=True)
        self.assertEqual(store.get("user"), "c")

    def test_restart_replays_nothing_twice(self):
        """The event published before a restart is not republished from the saved position."""
        rig = Rig(self)
        rig.feed(JS_ERROR)
        rig.engine.close()
        cursor = js.CursorStore(rig.paths.cursor, rig.clock).get("user")
        argv = js.journalctl_argv(("--user",), follow=True, cursor=cursor)
        self.assertIn(f"--after-cursor={cur(0xE756A)}", argv)
        self.assertFalse([a for a in argv if a.startswith("--since")])

    def test_cursor_file_with_a_wrong_shape_is_ignored(self):
        rig = Rig(self)
        rig.paths.cursor.parent.mkdir(parents=True, exist_ok=True)
        rig.paths.cursor.write_text(json.dumps({"cursors": ["user"]}))
        self.assertEqual(js.CursorStore(rig.paths.cursor, rig.clock).get("user"), "")

    def test_a_failing_cursor_write_does_not_stop_the_source_and_is_retried(self):
        blocked = Path(tempfile.mkdtemp(prefix="ei-cursor-"))
        self.addCleanup(shutil.rmtree, blocked, True)
        (blocked / "state").write_text("a file where the state dir should be")
        store = js.CursorStore(blocked / "state" / "journal.cursor", Clock())
        store.set("user", "c1")
        store.flush(force=True)
        self.assertEqual((store.write_failures, store.dirty), (1, True))
        (blocked / "state").unlink()
        store.flush(force=True)
        self.assertEqual(json.loads((blocked / "state" / "journal.cursor").read_text())["cursors"]["user"], "c1")

    def test_concurrent_follower_and_consumer_flushes_do_not_race(self):
        rig = Rig(self)
        errors = []

        def hammer(stream):
            try:
                for i in range(300):
                    rig.cursors.set(stream, cur(i))
                    rig.cursors.flush(force=True)
                    rig.cursors.set(stream, "")
            except Exception as exc:  # the test wants any exception, not a specific one
                errors.append(exc)

        threads = [threading.Thread(target=hammer, args=(s,)) for s in ("user", "kernel", "user", "kernel")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        json.loads(rig.paths.cursor.read_text())


class FakeProc:
    """journalctl stand-in: stdout is a byte stream; terminate/wait are recorded."""

    def __init__(self, chunks, returncode=0, block_until_terminated=False):
        self.stdout = io.BytesIO(b"".join(chunks))
        self.returncode = returncode
        self.terminated = 0
        self._gate = threading.Event()
        self._block = block_until_terminated
        if block_until_terminated:
            self.stdout = _BlockingStdout(self.stdout, self._gate)

    def terminate(self):
        self.terminated += 1
        self._gate.set()

    def wait(self):
        return self.returncode


class _BlockingStdout:
    """After the canned lines it waits for terminate(), like a live `journalctl -f` pipe."""

    def __init__(self, inner, gate):
        self.inner, self.gate = inner, gate

    def readline(self, size=-1):
        line = self.inner.readline(size)
        if line:
            return line
        self.gate.wait(10)
        return b""


class FollowerRig:
    def __init__(self, test, procs, cursors=None):
        self.argvs, self.sleeps = [], []
        self.procs = list(procs)
        self.clock = Clock()
        self.stop = threading.Event()
        self.stats = collections.Counter()
        self.logs = []
        self.cursors = cursors or js.CursorStore(None, self.clock)
        self.follower = js.Follower(
            "user",
            ("--user",),
            self.runner,
            self.cursors,
            self.clock,
            self.sleep,
            self.stop,
            self.logs.append,
            self.stats,
        )

    def runner(self, argv):
        self.argvs.append(argv)
        if not self.procs:
            self.stop.set()
            return FakeProc([])
        item = self.procs.pop(0)
        if isinstance(item, Exception):
            raise item
        self.clock.advance(getattr(item, "ran_for", 0))
        return item

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def collect(self):
        return list(self.follower.lines())


class FollowerTests(unittest.TestCase):
    def test_first_start_follows_from_now_without_a_cursor(self):
        rig = FollowerRig(self, [FakeProc([b"a\n"])])
        self.assertEqual(rig.collect()[:1], [b"a\n"])
        first = rig.argvs[0]
        self.assertEqual(first[:2], ["journalctl", "--user"])
        self.assertIn("-f", first)
        self.assertIn("--since=now", first)
        self.assertTrue(any(a.startswith("--output-fields=MESSAGE") for a in first))
        self.assertFalse([a for a in first if a.startswith("--after-cursor")])

    def test_a_restart_resumes_after_the_last_line_the_reader_handed_over(self):
        """The consumer's saved cursor lags by whatever is still queued: restarting from it would read those twice."""
        store = js.CursorStore(None, Clock())
        store.set("user", "OLD")
        first = [b'{"MESSAGE":"a","__CURSOR":"c1"}\n', b'{"__CURSOR":"c2","MESSAGE":"b"}\n']
        rig = FollowerRig(self, [FakeProc(first, returncode=1), FakeProc([b'{"__CURSOR":"c3"}\n'])], store)
        rig.collect()
        self.assertIn("--after-cursor=OLD", rig.argvs[0])
        self.assertIn("--after-cursor=c2", rig.argvs[1])
        self.assertEqual(store.get("user"), "OLD")  # only the consumer moves the persisted cursor

    def test_line_cursor_extraction(self):
        self.assertEqual(js.line_cursor(b'{"x":"1","__CURSOR" : "s=a;i=1"}'), "s=a;i=1")
        self.assertEqual(js.line_cursor(b'{"x":"1"}'), "")

    def test_restart_resumes_after_the_saved_cursor_with_exponential_backoff(self):
        store = js.CursorStore(None, Clock())
        rig = FollowerRig(
            self,
            [
                FakeProc([b"1\n"], returncode=1),
                FakeProc([b"2\n"], returncode=1),
                FakeProc([], returncode=1),
                FakeProc([b"3\n"]),
            ],
            store,
        )
        store.set("user", "CUR1")
        self.assertEqual([x for x in rig.collect() if x.strip()], [b"1\n", b"2\n", b"3\n"])
        self.assertEqual(rig.sleeps[:4], [1.0, 2.0, 4.0, 8.0])
        self.assertTrue(all("--after-cursor=CUR1" in a for a in rig.argvs[:4]))  # one empty failure is not proof

    def test_backoff_is_capped_and_a_healthy_run_resets_it(self):
        backoff = js.Backoff(base=1, cap=8, healthy_after=30)
        self.assertEqual([backoff.delay(0) for _ in range(6)], [1, 2, 4, 8, 8, 8])
        self.assertEqual(backoff.delay(31), 1)
        self.assertEqual(backoff.delay(0), 2)

    def test_healthy_run_resets_the_delay_in_the_follower(self):
        slow = FakeProc([b"x\n"], returncode=1)
        slow.ran_for = 120  # the fake clock jumps 120 s while this one "runs"
        rig = FollowerRig(
            self, [FakeProc([], returncode=1), FakeProc([], returncode=1), slow, FakeProc([], returncode=1)]
        )
        rig.collect()
        self.assertEqual(rig.sleeps[:4], [1.0, 2.0, 1.0, 2.0])

    def test_missing_journalctl_is_retried_not_fatal(self):
        rig = FollowerRig(self, [FileNotFoundError("journalctl"), OSError("again"), FakeProc([b"ok\n"])])
        self.assertEqual([x for x in rig.collect() if x.strip()], [b"ok\n"])
        self.assertEqual(rig.sleeps[:2], [1.0, 2.0])
        self.assertTrue(any("cannot start journalctl" in m for m in rig.logs))

    def test_a_cursor_that_fails_twice_in_a_row_is_dropped_so_the_follower_does_not_loop_forever(self):
        store = js.CursorStore(None, Clock())
        store.set("user", "STALE")
        rig = FollowerRig(self, [FakeProc([], returncode=1), FakeProc([], returncode=1), FakeProc([b"fresh\n"])], store)
        rig.collect()
        self.assertIn("--after-cursor=STALE", rig.argvs[0])
        self.assertIn("--after-cursor=STALE", rig.argvs[1])
        self.assertIn("--since=now", rig.argvs[2])
        self.assertEqual(store.get("user"), "")

    def test_one_failed_start_or_a_kill_does_not_cost_the_cursor(self):
        """An OOM kill (rc -9) or a transient exit is not proof that the cursor is bad: dropping it would lose
        every event logged while the follower was down."""
        for exits in ([1], [-9, -9, -9], [1, 0, 1]):
            store = js.CursorStore(None, Clock())
            store.set("user", "KEEP")
            procs = [FakeProc([], returncode=rc) for rc in exits]
            if exits == [1, 0, 1]:
                procs.insert(1, FakeProc([b"x\n"], returncode=0))
            rig = FollowerRig(self, procs, store)
            rig.collect()
            self.assertEqual(store.get("user"), "KEEP", exits)

    def test_cursor_survives_a_clean_exit_with_no_lines(self):
        store = js.CursorStore(None, Clock())
        store.set("user", "KEEP")
        rig = FollowerRig(self, [FakeProc([], returncode=0)], store)
        rig.collect()
        self.assertEqual(store.get("user"), "KEEP")

    def test_oversized_line_is_skipped_and_counted(self):
        big = b"x" * (js.MAX_LINE + 10) + b"\n"
        rig = FollowerRig(self, [FakeProc([b"a\n", big, b"b\n"])])
        self.assertEqual([x for x in rig.collect() if x.strip()], [b"a\n", b"b\n"])
        self.assertEqual(rig.stats["oversize"], 1)

    def test_stop_ends_the_generator_and_terminates_the_child(self):
        proc = FakeProc([b"a\n"], block_until_terminated=True)
        rig = FollowerRig(self, [proc])
        seen = []
        for line in rig.follower.lines():
            seen.append(line)
            rig.stop.set()
            rig.follower.terminate()
        self.assertEqual(seen, [b"a\n"])
        self.assertGreaterEqual(proc.terminated, 1)


class StopSwitchAndPublishing(unittest.TestCase):
    def test_disabled_file_publishes_nothing_but_the_cursor_still_advances(self):
        rig = Rig(self)
        rig.paths.disabled.parent.mkdir(parents=True, exist_ok=True)
        rig.paths.disabled.write_text("")
        rig.feed(upd(JS_ERROR, cursor=cur(7)))
        self.assertEqual(rig.events, [])
        self.assertEqual(rig.stats["held_by_switch"], 1)
        rig.engine.close()
        self.assertEqual(json.loads(rig.paths.cursor.read_text())["cursors"]["user"], cur(7))

    def test_removing_the_file_resumes_publishing(self):
        rig = Rig(self)
        rig.paths.disabled.parent.mkdir(parents=True, exist_ok=True)
        rig.paths.disabled.write_text("")
        rig.feed(JS_ERROR)
        rig.paths.disabled.unlink()
        rig.clock.advance(2)
        rig.feed(JS_ERROR)
        self.assertEqual(len(rig.events), 1)

    def test_disabled_flushes_no_summaries_or_retries(self):
        rig = Rig(self)
        rig.feed(JS_ERROR)
        rig.feed(JS_ERROR)
        rig.paths.disabled.parent.mkdir(parents=True, exist_ok=True)
        rig.paths.disabled.write_text("")
        rig.clock.advance(400)
        rig.engine.tick()
        rig.engine.close()
        self.assertEqual(len(rig.events), 1)

    def test_publish_failure_does_not_break_the_loop_and_is_retried_with_backoff(self):
        rig = Rig(self)
        rig.fail = True
        rig.feed(JS_ERROR)
        rig.feed(dict(GSCONNECT_NOISE))
        self.assertEqual(rig.events, [])
        self.assertEqual(len(rig.publisher.backlog), 1)
        rig.clock.advance(1)
        rig.engine.tick()
        self.assertEqual(rig.events, [])  # first retry is due after 2 s
        rig.clock.advance(5)
        rig.engine.tick()  # fails again, now 4 s
        self.assertEqual(rig.events, [])
        rig.fail = False
        rig.clock.advance(5)
        rig.engine.tick()
        self.assertEqual(len(rig.events), 1)
        self.assertEqual(rig.stats["retried_ok"], 1)
        self.assertEqual(len(rig.publisher.backlog), 0)

    def test_an_event_is_given_up_after_max_tries(self):
        rig = Rig(self)
        rig.fail = True
        rig.feed(JS_ERROR)
        for _ in range(40):
            rig.clock.advance(600)
            rig.engine.tick()
        self.assertEqual(rig.stats["dropped_publish"], 1)
        self.assertEqual(len(rig.publisher.backlog), 0)

    def test_backlog_is_bounded(self):
        rig = Rig(self)
        rig.fail = True
        rig.publisher.backlog = collections.deque(maxlen=3)
        for i in range(8):
            rig.publisher.send({"key": str(i)}, rig.clock())
        self.assertEqual(len(rig.publisher.backlog), 3)
        self.assertEqual(rig.stats["dropped_backlog"], 5)

    def test_close_gives_failed_events_one_last_try(self):
        rig = Rig(self)
        rig.fail = True
        rig.feed(JS_ERROR)
        rig.fail = False
        rig.engine.close()
        self.assertEqual(len(rig.events), 1)


class Replay(unittest.TestCase):
    def test_replay_uses_entry_time_so_old_storms_still_collapse(self):
        rig = Rig(self, replay=True, session=False)
        for i in range(10):
            rig.feed(upd(JS_ERROR, ts=1793544726000000 + i * 1_000_000))
        rig.engine.close()
        self.assertEqual([e["data"]["count"] for e in rig.events], [1, 10])

    def test_replay_far_apart_in_time_publishes_each(self):
        rig = Rig(self, replay=True, session=False)
        for day in range(3):
            rig.feed(upd(JS_ERROR, ts=1793544726000000 + day * 86_400_000_000))
        self.assertEqual(len(rig.events), 3)


class MainEntry(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ei-main-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {
            "HOME": str(self.tmp),
            "XDG_STATE_HOME": str(self.tmp / "state"),
            "XDG_CONFIG_HOME": str(self.tmp / "config"),
        }

    def run_main(self, publish, argv, stdin=b"", runner=None):
        out, err = io.StringIO(), io.StringIO()
        kwargs = {"runner": runner} if runner else {}
        code = js.main(publish, argv=argv, env=self.env, stdin=io.BytesIO(stdin), stdout=out, stderr=err, **kwargs)
        return code, out.getvalue(), err.getvalue()

    def recorded(self):
        return b"".join(raw_line(o) for o in (GSCONNECT_NOISE, JS_ERROR, KERNEL_SEGV, UNIT_FAILED, NULL_MESSAGE))

    def test_stdin_dry_run_prints_events_and_publishes_nothing(self):
        calls = []
        code, out, err = self.run_main(lambda e: calls.append(e) or "id", ["--stdin", "--dry-run"], self.recorded())
        self.assertEqual(code, 0)
        events = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([e["kind"] for e in events], ["js-error", "segfault"])
        self.assertEqual(calls, [])
        self.assertIn("matched=2", err)
        self.assertFalse((self.tmp / "state").exists())  # a dry run or replay never writes state

    def test_stdin_publishes_through_the_seam(self):
        calls = []
        code, _, _ = self.run_main(lambda e: calls.append(e) or "id", ["--stdin"], self.recorded())
        self.assertEqual((code, len(calls)), (0, 2))
        self.assertEqual(set(calls[0]), {"topic", "kind", "severity", "source", "key", "text", "data", "frames"})

    def test_replay_file(self):
        path = self.tmp / "rec.jsonl"
        path.write_bytes(self.recorded())
        calls = []
        code, _, _ = self.run_main(lambda e: calls.append(e) or "id", ["--replay", str(path)])
        self.assertEqual((code, len(calls)), (0, 2))

    def test_once_since_reads_both_journals_without_following(self):
        argvs = []

        def runner(argv):
            argvs.append(argv)
            return FakeProc([raw_line(KERNEL_SEGV if "-k" in argv else JS_ERROR)])

        calls = []
        code, _, _ = self.run_main(lambda e: calls.append(e) or "id", ["--once", "--since", "-2h"], runner=runner)
        self.assertEqual((code, len(calls)), (0, 2))
        self.assertTrue(all("-f" not in a and "--since=-2h" in a for a in argvs))
        self.assertEqual([("--user" in a, "-k" in a) for a in argvs], [(True, False), (False, True)])

    def test_bad_arguments_exit_2(self):
        for argv in (["--once"], ["--bogus"], ["--rate-per-min", "0"], ["--stdin", "--once", "--since", "x"]):
            code, _, _ = self.run_main(lambda e: "id", argv)
            self.assertEqual(code, 2, argv)

    def test_unusable_shipped_rules_exit_2(self):
        bad = self.tmp / "bad.json"
        bad.write_text("{}")
        code, _, err = self.run_main(lambda e: "id", ["--stdin", "--rules", str(bad)])
        self.assertEqual(code, 2)
        self.assertIn("unusable rules", err)

    def test_live_run_stops_cleanly_on_sigterm_and_keeps_the_cursor(self):
        procs = []

        def runner(argv):
            if "-b" in argv:  # the shell-pid seed read
                return FakeProc([raw_line(JS_ERROR)])
            lines = [raw_line(upd(JS_ERROR, cursor=cur(9)))] if "--user" in argv else [raw_line(KERNEL_SEGV)]
            proc = FakeProc(lines, block_until_terminated=True)
            procs.append(proc)
            return proc

        calls = []
        before = signal.getsignal(signal.SIGTERM)
        failure = []

        def killer():
            deadline = time.time() + 8
            while len(calls) < 2 and time.time() < deadline:
                time.sleep(0.02)
            if signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, signal.SIG_IGN, None):
                failure.append("handler not installed")
                return
            os.kill(os.getpid(), signal.SIGTERM)

        thread = threading.Thread(target=killer)
        thread.start()
        code, _, _ = self.run_main(lambda e: calls.append(e) or "id", [], runner=runner)
        thread.join()
        self.assertEqual(failure, [])
        self.assertEqual(code, 0)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        self.assertEqual(len(procs), 2)
        self.assertTrue(all(p.terminated >= 1 for p in procs))
        saved = json.loads((self.tmp / "state" / "error-intercept" / "journal.cursor").read_text())
        self.assertEqual(saved["cursors"]["user"], cur(9))
        self.assertEqual(sorted(e["kind"] for e in calls), ["js-error", "segfault"])

    def test_no_kernel_flag_follows_only_the_user_journal(self):
        procs = []

        def runner(argv):
            if "-b" in argv:
                return FakeProc([])
            proc = FakeProc([], block_until_terminated=True)
            procs.append((argv, proc))
            if len(procs) == 1:
                threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
            return proc

        code, _, _ = self.run_main(lambda e: "id", ["--no-kernel"], runner=runner)
        self.assertEqual(code, 0)
        followed = [a for a, _ in procs if "-f" in a]
        self.assertEqual(len(followed), 1)
        self.assertIn("--user", followed[0])


class Robustness(unittest.TestCase):
    def test_an_internal_error_on_one_entry_is_counted_and_the_next_entry_still_works(self):
        rig = Rig(self)
        real = rig.engine.handle_raw

        def flaky(stream, raw):
            if b"boom" in raw:
                raise RuntimeError("template bug")
            real(stream, raw)

        rig.engine.handle_raw = flaky
        for _ in range(8):
            js.handle_safely(rig.engine, "user", b'{"boom": 1}', rig.logs.append)
        js.handle_safely(rig.engine, "user", raw_line(JS_ERROR), rig.logs.append)
        self.assertEqual(rig.stats["engine_errors"], 8)
        self.assertEqual(len([m for m in rig.logs if "internal error" in m]), 5)  # the log is bounded
        self.assertEqual(len(rig.events), 1)

    def test_a_dying_reader_stops_the_source_with_a_non_zero_exit(self):
        class Exploding:
            def readline(self, size=-1):
                raise ValueError("pipe closed")

        class Proc:
            stdout = Exploding()

            def terminate(self):
                pass

            def wait(self):
                return 0

        def runner(argv):
            return FakeProc([]) if "-b" in argv else Proc()

        tmp = Path(tempfile.mkdtemp(prefix="ei-dying-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        env = {"HOME": str(tmp), "XDG_STATE_HOME": str(tmp / "s"), "XDG_CONFIG_HOME": str(tmp / "c")}
        err = io.StringIO()
        code = js.main(lambda e: "id", argv=[], runner=runner, env=env, stderr=err)
        self.assertEqual(code, 1)
        self.assertIn("reader stopped", err.getvalue())


class ReplayInputErrors(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ei-replay-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {
            "HOME": str(self.tmp),
            "XDG_STATE_HOME": str(self.tmp / "s"),
            "XDG_CONFIG_HOME": str(self.tmp / "c"),
        }

    def test_absurd_numbers_and_deep_nesting_are_counted_not_fatal(self):
        lines = b'{"MESSAGE":"x","__REALTIME_TIMESTAMP":1e999}\n' + b"[" * 100000 + b"\n" + raw_line(JS_ERROR)
        calls, err = [], io.StringIO()
        code = js.main(
            lambda e: calls.append(e) or "id", argv=["--stdin"], env=self.env, stdin=io.BytesIO(lines), stderr=err
        )
        self.assertEqual((code, len(calls)), (0, 1))

    def test_a_failed_journal_read_in_once_mode_is_a_non_zero_exit(self):
        err = io.StringIO()
        code = js.main(
            lambda e: "id",
            argv=["--once", "--since", "bogus"],
            env=self.env,
            stderr=err,
            runner=lambda argv: FakeProc([], returncode=1),
        )
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
