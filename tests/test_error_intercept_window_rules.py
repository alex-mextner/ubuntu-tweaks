"""The error-intercept shell extension's pure parts: which windows its rules match, and the spool policy.

The JavaScript runs under gjs (bun or node when gjs is missing); the tests are skipped when none is installed.
The extension itself (Meta, Gio) needs a Shell and is proved by scripts/error-intercept-proof/run.sh.
"""

import json
import re
import shutil
import subprocess
import unittest

from tests import error_intercept_js as js

NEEDS_RUNTIME = unittest.skipUnless(js.runtime(), "no gjs, bun or node on this machine")

ACTIONS = {"intercept", "observe", "ignore"}
SEVERITIES = {"info", "warning", "critical"}
EVENTS = {"created", "not-responding"}
CRITERIA = ("wm_class", "app_id", "title", "cmdline", "invoked_as")
RULE_KEYS = {"id", "action", "severity", "on", "window_type", "require_wm_class", *CRITERIA}
ALLOW_KEYS = {"id", "on", "window_type", *CRITERIA}
WINDOW_TYPES = {"NORMAL", "DIALOG", "MODAL_DIALOG", "UTILITY"}


def validate_document(document: dict) -> list[str]:
    """The schema documented in docs/specs/error-intercept-shell.md, checked the dull way."""
    problems: list[str] = []
    if document.get("version") != 1:
        problems.append("version must be 1")
    unknown = set(document) - {"version", "rules", "allow", "extends_defaults"}
    problems += [f"unknown top-level key {key}" for key in sorted(unknown)]
    ids: set[str] = set()
    for where, entries, keys in (
        ("rules", document.get("rules", []), RULE_KEYS),
        ("allow", document.get("allow", []), ALLOW_KEYS),
    ):
        for index, entry in enumerate(entries):
            problems += validate_entry(f"{where}[{index}]", entry, keys, ids if where == "rules" else None)
    return problems


def validate_entry(where: str, entry: dict, keys: set[str], ids: set[str] | None) -> list[str]:
    problems = [f"{where}: unknown key {key}" for key in sorted(set(entry) - keys)]
    if ids is not None:
        rule_id = entry.get("id")
        if not isinstance(rule_id, str) or not rule_id or rule_id in ids:
            problems.append(f"{where}: id missing or duplicate")
        ids.add(str(rule_id))
        if entry.get("action") not in ACTIONS:
            problems.append(f"{where}: bad action")
        if entry.get("severity", "info") not in SEVERITIES:
            problems.append(f"{where}: bad severity")
        if entry.get("require_wm_class") and not entry.get("wm_class"):
            problems.append(f"{where}: require_wm_class without wm_class")
    if not any(entry.get(key) for key in CRITERIA):
        problems.append(f"{where}: no criteria")
    for key in CRITERIA:
        for pattern in entry.get(key, []):
            try:
                re.compile(pattern)
            except re.error as error:
                problems.append(f"{where}.{key}: {pattern!r}: {error}")
    if not set(entry.get("on", ["created"])) <= EVENTS:
        problems.append(f"{where}: bad on")
    if not {item.upper() for item in entry.get("window_type", ["NORMAL"])} <= WINDOW_TYPES:
        problems.append(f"{where}: bad window_type")
    return problems


def window(
    wm_class="", title="", window_type="NORMAL", cmdline="", app_id="", event="created", pid=4242, invoked_as=""
) -> dict:
    return {
        "invokedAs": invoked_as,
        "wmClass": wm_class,
        "appId": app_id,
        "title": title,
        "windowType": window_type,
        "cmdline": cmdline,
        "event": event,
        "pid": pid,
    }


def match_all(facts_list: list[dict], rules: dict) -> list[dict | None]:
    jobs = [{"op": "call", "module": "matcher", "fn": "matchWindow", "args": [facts, rules]} for facts in facts_list]
    return js.run_jobs(jobs)


def rule(rule_id: str, **fields) -> dict:
    return {"id": rule_id, "action": "intercept", **fields}


def document(rules: list[dict], allow: list[dict] | None = None) -> dict:
    return {"version": 1, "rules": rules, "allow": allow or []}


APPORT_CRASH = window(
    "Apport-gtk",
    "Sorry, Ubuntu 26.04 has experienced an internal error",
    cmdline="/usr/bin/python3 /usr/share/apport/apport-gtk",
)


class ShippedRulesFileTests(unittest.TestCase):
    def test_the_shipped_file_satisfies_the_documented_schema(self) -> None:
        self.assertEqual(validate_document(js.shipped_rules()), [])

    @NEEDS_RUNTIME
    def test_the_matcher_finds_no_problem_in_the_shipped_file(self) -> None:
        self.assertEqual(js.call("matcher", "rulesProblems", js.shipped_rules()), [])

    def test_the_observe_only_rule_is_not_an_intercept(self) -> None:
        by_id = {entry["id"]: entry for entry in js.shipped_rules()["rules"]}
        self.assertEqual(by_id["not-responding"]["action"], "observe")
        self.assertEqual(
            [entry["id"] for entry in js.shipped_rules()["rules"] if entry["action"] == "observe"], ["not-responding"]
        )


@NEEDS_RUNTIME
class ShippedRulesMatchTests(unittest.TestCase):
    rules = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = js.shipped_rules()

    def verdicts(self, *facts: dict) -> list[str | None]:
        return [(hit or {}).get("rule") for hit in match_all(list(facts), self.rules)]

    def test_apport_crash_dialog_is_intercepted_whatever_the_case_of_the_class(self) -> None:
        facts = [
            APPORT_CRASH,
            {**APPORT_CRASH, "wmClass": "apport-gtk"},
            {**APPORT_CRASH, "wmClass": "APPORT-GTK", "title": ""},
        ]
        self.assertEqual(self.verdicts(*facts), ["apport-gtk"] * 3)
        self.assertEqual(match_all([APPORT_CRASH], self.rules)[0]["action"], "intercept")

    def test_apport_dialog_is_found_by_its_title_when_the_class_is_something_else(self) -> None:
        facts = [
            window("python3", "Sorry, Ubuntu 26.04 has experienced an internal error.", "DIALOG"),
            window("python3.14", "Send problem report to the developers?", "DIALOG"),
        ]
        self.assertEqual(self.verdicts(*facts), ["apport-title", "apport-title"])

    def test_a_bug_report_the_user_asked_for_stays_visible_in_every_argument_form(self) -> None:
        forms = [
            "-f -p gnome-shell",
            "gnome-shell",
            "-u123",
            "--update-bug=123",
            "--symptom=network",
            "--file-bug",
            "-s network",
            "-w",
        ]
        asked = [{**APPORT_CRASH, "cmdline": f"/usr/bin/python3 /usr/share/apport/apport-gtk {args}"} for args in forms]
        self.assertEqual(self.verdicts(*asked), [None] * len(forms))

    def test_a_bare_ubuntu_bug_stays_visible_because_apport_bug_names_itself_in_the_environment(self) -> None:
        # `ubuntu-bug` with no argument runs apport-gtk with no argument, the same command line as the crash
        # handler's; only APPORT_INVOKED_AS (exported by apport-bug) tells them apart.
        bare = {**APPORT_CRASH, "cmdline": "/usr/bin/python3 /usr/share/apport/apport-gtk"}
        for invoked in ("/usr/bin/ubuntu-bug", "ubuntu-bug", "/usr/bin/apport-bug", "apport-bug"):
            with self.subTest(invoked=invoked):
                self.assertEqual(self.verdicts({**bare, "invokedAs": invoked}), [None])
        for invoked in ("", "/usr/share/apport/apport-gtk", "ubuntu-bug-evil"):
            with self.subTest(invoked=invoked):
                self.assertEqual(self.verdicts({**bare, "invokedAs": invoked}), ["apport-gtk"])

    def test_the_crash_handlers_own_invocations_are_intercepted(self) -> None:
        for args in ("", "-c /var/crash/_usr_bin_x.1000.crash", "--crash-file=/var/crash/x.crash"):
            with self.subTest(args=args):
                crash = {**APPORT_CRASH, "cmdline": f"/usr/bin/python3 /usr/share/apport/apport-gtk {args}".strip()}
                self.assertEqual(self.verdicts(crash), ["apport-gtk"])

    def test_update_notifier_and_update_manager_error_dialogs(self) -> None:
        facts = [
            window("update-notifier", "Software Updater: an error occurred", "DIALOG"),
            window("Update-manager", "Could not download the upgrade"),
            window("update-manager", "Software Updater"),
            window("update-notifier", "Software Updater"),
        ]
        self.assertEqual(self.verdicts(*facts), ["update-notifier-error", "update-notifier-error", None, None])

    def test_gnome_software_errors_only_when_they_are_dialogs(self) -> None:
        facts = [
            window("org.gnome.Software", "Unable to install", "MODAL_DIALOG"),
            window("org.gnome.Software", "Updates failed to download"),
            window("org.gnome.Software", "Software"),
        ]
        self.assertEqual(self.verdicts(*facts), ["gnome-software-error", None, None])

    def test_the_shell_oh_no_screen_is_critical(self) -> None:
        hit = match_all([window("org.gnome.Shell", "Oh no! Something has gone wrong.", "MODAL_DIALOG")], self.rules)[0]
        self.assertEqual((hit["rule"], hit["severity"]), ("shell-oh-no", "critical"))

    def test_crash_reporters_of_browsers(self) -> None:
        facts = [
            window("Crashreporter", "Mozilla Crash Reporter"),
            window("org.mozilla.crashreporter", ""),
            window("chromium", "Chromium crashed", "DIALOG"),
        ]
        self.assertEqual(self.verdicts(*facts), ["firefox-crashreporter", "firefox-crashreporter", "chromium-crash"])

    def test_generic_error_titles_need_to_be_dialogs(self) -> None:
        titles = ["Internal error", "Foo has crashed", "Bar unexpectedly quit", "Baz has stopped unexpectedly"]
        dialogs = [window("something-unknown", title, "DIALOG") for title in titles]
        windows = [window("something-unknown", title, "NORMAL") for title in titles]
        self.assertEqual(self.verdicts(*dialogs), ["generic-error-dialog"] * 4)
        self.assertEqual(self.verdicts(*windows), [None] * 4)

    def test_not_responding_is_observed_never_intercepted(self) -> None:
        hang = match_all([window("firefox", "Mozilla Firefox", event="not-responding")], self.rules)[0]
        self.assertEqual((hang["rule"], hang["action"], hang["severity"]), ("not-responding", "observe", "info"))
        self.assertIsNone(match_all([window("firefox", "Mozilla Firefox")], self.rules)[0])

    def test_normal_windows_are_never_matched(self) -> None:
        normal = [
            window("org.gnome.Nautilus", "Home"),
            window("org.gnome.Nautilus", "Error while copying", "DIALOG"),
            window("firefox", "Internal Error - Stack Overflow - Mozilla Firefox"),
            window("Firefox", "Sorry, Ubuntu has experienced an internal error - Ask Ubuntu", "NORMAL"),
            window("org.gnome.Terminal", "ultra@host: ~/xp"),
            window("gnome-terminal-server", "has crashed: why?"),
            window("com.mitchellh.ghostty", "Sorry, Ubuntu 26.04 has experienced an internal error"),
            window("ghostty", "tail -f crash.log - has crashed"),
            window("Code", "internal error handling.ts - ubuntu-tweaks - Visual Studio Code"),
            window("code", "problem report.md - notes - Visual Studio Code"),
            window("Code", "internal error", "DIALOG"),
            window("hyperdock", "Hyperdock Preferences"),
            window("org.gnome.Shell.Extensions", "Extensions"),
            window("org.gnome.Shell", "Applications"),
            window("", "Hello"),
            window("org.gnome.Settings", "Settings"),
        ]
        self.assertEqual(self.verdicts(*normal), [None] * len(normal))

    def test_a_dialog_with_an_error_title_from_an_editor_is_not_hidden(self) -> None:
        self.assertEqual(
            self.verdicts(window("Code", "Internal error", "DIALOG"), window("cursor", "has crashed", "MODAL_DIALOG")),
            [None, None],
        )


@NEEDS_RUNTIME
class RuleSemanticsTests(unittest.TestCase):
    def test_a_title_alone_cannot_trigger_a_rule_that_requires_a_class(self) -> None:
        guarded = document(
            [rule("guarded", wm_class=["Update.*", ".*"], title=[".*internal error.*"], require_wm_class=True)]
        )
        facts = [
            window("Code", "parser.ts: internal error"),
            window("", "internal error"),
            window("Update-manager", "internal error"),
        ]
        self.assertEqual([hit and hit["rule"] for hit in match_all(facts, guarded)], ["guarded", None, "guarded"])

    def test_require_wm_class_without_a_class_list_disables_the_rule(self) -> None:
        broken = document([rule("title-only", title=[".*internal error.*"], require_wm_class=True)])
        self.assertIsNone(match_all([window("Code", "internal error")], broken)[0])
        (problems,) = [js.call("matcher", "rulesProblems", broken)]
        self.assertEqual(len(problems), 1)
        self.assertIn("require_wm_class needs a wm_class list", problems[0])

    def test_patterns_are_anchored_and_case_insensitive(self) -> None:
        doc = document([rule("r", wm_class=["apport"], title=["error.*"])])
        facts = [
            window("APPORT", "Error: x"),
            window("apport-gtk", "error"),
            window("x-apport", "error"),
            window("apport", "an error"),
        ]
        self.assertEqual([hit and hit["rule"] for hit in match_all(facts, doc)], ["r", None, None, None])

    def test_every_criterion_must_match_and_any_pattern_of_a_list_may(self) -> None:
        doc = document([rule("r", wm_class=["a", "b"], title=["x", "y"], app_id=["id"])])
        facts = [
            window("a", "x", app_id="id"),
            window("b", "y", app_id="ID"),
            window("a", "x", app_id="other"),
            window("c", "x", app_id="id"),
        ]
        self.assertEqual([hit and hit["rule"] for hit in match_all(facts, doc)], ["r", "r", None, None])

    def test_first_match_wins_and_an_ignore_rule_shields_the_ones_after_it(self) -> None:
        doc = document(
            [
                rule("quiet", action="ignore", wm_class=["app"]),
                rule("loud", wm_class=["app"]),
                rule("other", title=["t"]),
            ]
        )
        hits = match_all([window("app", "t"), window("zzz", "t")], doc)
        self.assertEqual([(hit["rule"], hit["action"]) for hit in hits], [("quiet", "ignore"), ("other", "intercept")])

    def test_allow_beats_every_rule(self) -> None:
        doc = document([rule("r", title=[".*"])], allow=[{"wm_class": ["fine"]}])
        self.assertEqual(
            [hit and hit["rule"] for hit in match_all([window("fine", "x"), window("bad", "x")], doc)], [None, "r"]
        )

    def test_cmdline_and_window_type_narrow_a_rule(self) -> None:
        doc = document([rule("r", cmdline=[".*apport-gtk"], window_type=["dialog"])])
        facts = [
            window(cmdline="/usr/bin/python3 /x/apport-gtk", window_type="DIALOG"),
            window(cmdline="/x/apport-gtk"),
            window(cmdline="/x/other", window_type="DIALOG"),
        ]
        self.assertEqual([hit and hit["rule"] for hit in match_all(facts, doc)], ["r", None, None])

    def test_events_are_separate(self) -> None:
        doc = document([rule("hang", action="observe", on=["not-responding"], wm_class=[".*"])])
        self.assertIsNone(match_all([window("a")], doc)[0])
        self.assertEqual(match_all([window("a", event="not-responding")], doc)[0]["action"], "observe")

    def test_severity_defaults_follow_the_action(self) -> None:
        doc = document(
            [
                rule("a", wm_class=["a"]),
                rule("b", action="observe", wm_class=["b"]),
                rule("c", wm_class=["c"], severity="critical"),
            ]
        )
        self.assertEqual(
            [hit["severity"] for hit in match_all([window("a"), window("b"), window("c")], doc)],
            ["warning", "info", "critical"],
        )


@NEEDS_RUNTIME
class BadInputTests(unittest.TestCase):
    def test_an_invalid_regex_disables_only_its_rule_and_is_reported(self) -> None:
        doc = document([rule("broken", title=["(unclosed"]), rule("fine", title=["ok"])])
        self.assertEqual(
            [hit and hit["rule"] for hit in match_all([window("a", "ok"), window("a", "(unclosed")], doc)],
            ["fine", None],
        )
        problems = js.call("matcher", "rulesProblems", doc)
        self.assertEqual(len(problems), 1)
        self.assertIn("rules[0].title", problems[0])
        self.assertIn("(unclosed", problems[0])

    def test_malformed_rules_are_dropped_one_by_one(self) -> None:
        doc = document(
            [
                "not an object",
                rule("no-criteria"),
                {"id": "no-action", "title": ["x"]},
                rule("bad-severity", title=["x"], severity="loud"),
                rule("bad-type", title=["x"], window_type=[7]),
                rule("bad-on", title=["x"], on=["sometimes"]),
                rule("dup", title=["x"]),
                rule("dup", title=["y"]),
                rule("ok", title=["z"]),
                {"action": "intercept", "title": ["x"]},
            ]
        )
        facts = [window("a", "x"), window("a", "y"), window("a", "z")]
        self.assertEqual([hit and hit["rule"] for hit in match_all(facts, doc)], ["dup", None, "ok"])
        self.assertEqual(len(js.call("matcher", "rulesProblems", doc)), 8)  # one per malformed entry

    def test_garbage_documents_and_facts_never_throw(self) -> None:
        for garbage in (None, [], "text", 7, {}, {"version": 2, "rules": []}, {"version": 1, "rules": "x", "allow": 3}):
            with self.subTest(document=garbage):
                self.assertIsNone(match_all([window("a", "b")], garbage)[0])
        jobs = [
            {"op": "call", "module": "matcher", "fn": "matchWindow", "args": [facts, js.shipped_rules()]}
            for facts in (None, [], "x", {}, {"wmClass": 5, "title": None, "windowType": 3})
        ]
        self.assertEqual(js.run_jobs(jobs), [None] * 5)

    def test_a_broken_allow_entry_turns_interceptions_into_observations(self) -> None:
        doc = document(
            [rule("r", title=[".*"]), rule("o", action="observe", title=[".*"])],
            allow=[{"wm_class": ["(oops"]}, {"wm_class": ["fine"]}],
        )
        (hit,) = match_all([window("a", "t")], doc)
        self.assertEqual((hit["rule"], hit["action"]), ("r", "observe"))
        self.assertIsNone(match_all([window("fine", "t")], doc)[0])

    def test_an_allow_that_is_not_a_list_degrades_the_document_and_is_reported(self) -> None:
        doc = {"version": 1, "rules": [rule("r", title=[".*"])], "allow": {"wm_class": ["fine"]}}
        self.assertEqual(match_all([window("fine", "t")], doc)[0]["action"], "observe")
        self.assertEqual(len(js.call("matcher", "rulesProblems", doc)), 1)

    def test_an_unknown_window_type_in_an_allow_entry_degrades_the_document(self) -> None:
        doc = document([rule("r", title=[".*"])], allow=[{"wm_class": ["fine"], "window_type": ["DIALOGUE"]}])
        self.assertEqual(match_all([window("fine", "t")], doc)[0]["action"], "observe")
        (problem,) = js.call("matcher", "rulesProblems", doc)
        self.assertIn("unknown DIALOGUE", problem)

    def test_a_rule_with_an_unknown_window_type_is_disabled_alone(self) -> None:
        doc = document([rule("bad", title=["x"], window_type=["DIALOGUE"]), rule("ok", title=["x"])])
        self.assertEqual(match_all([window("a", "x")], doc)[0]["rule"], "ok")

    def test_a_rules_container_that_is_not_a_list_in_the_users_file_degrades_the_merged_document(self) -> None:
        user = {"version": 1, "rules": {"id": "generic-error-dialog", "action": "ignore", "title": [".*"]}}
        merged = js.call("matcher", "mergeRules", js.shipped_rules(), user)
        unknown_dialog = window("unknown-app", "Internal error", "DIALOG")
        self.assertEqual(match_all([unknown_dialog], merged)[0]["action"], "observe")
        self.assertTrue(js.call("matcher", "rulesProblems", merged))

    def test_an_ignore_rule_that_cannot_compile_degrades_the_document(self) -> None:
        doc = document([rule("quiet", action="ignore", title=["(oops"]), rule("loud", title=["x"])])
        self.assertEqual(match_all([window("a", "x")], doc)[0]["action"], "observe")

    def test_a_malformed_allow_in_the_users_file_cannot_silently_remove_the_shipped_exemptions(self) -> None:
        merged = js.call(
            "matcher", "mergeRules", js.shipped_rules(), {"version": 1, "allow": {"wm_class": ["apport-gtk"]}}
        )
        hit = match_all([APPORT_CRASH], merged)[0]
        self.assertEqual((hit["rule"], hit["action"]), ("apport-gtk", "observe"))
        self.assertTrue(js.call("matcher", "rulesProblems", merged))


@NEEDS_RUNTIME
class UsesAppIdTests(unittest.TestCase):
    """Waiting for the application id is needed by every entry that can exempt a window by looking at it."""

    def uses(self, document: dict) -> bool:
        return js.call("matcher", "usesAppId", document)

    def test_an_allow_entry_on_the_application_id_waits_for_it(self) -> None:
        self.assertTrue(self.uses(document([rule("r", wm_class=["x"])], allow=[{"app_id": ["a"]}])))

    def test_an_ignore_rule_on_the_application_id_waits_for_it_too(self) -> None:
        # it shields the rules after it; judged on half the facts, a later rule would close the window it shields
        self.assertTrue(self.uses(document([rule("i", action="ignore", app_id=["a"]), rule("r", wm_class=["x"])])))

    def test_rules_that_only_act_on_the_application_id_do_not_hold_every_window_back(self) -> None:
        self.assertFalse(self.uses(document([rule("r", app_id=["a"])])))
        self.assertFalse(self.uses(document([rule("r", action="observe", app_id=["a"])])))
        self.assertFalse(self.uses(document([rule("r", wm_class=["x"], title=["y"])], allow=[{"wm_class": ["z"]}])))


@NEEDS_RUNTIME
class MergeTests(unittest.TestCase):
    defaults = document([rule("a", wm_class=["a"]), rule("b", wm_class=["b"])], allow=[{"wm_class": ["keep"]}])

    def merged(self, user: object) -> dict:
        return js.call("matcher", "mergeRules", self.defaults, user)

    def test_user_rules_come_first_and_replace_shipped_rules_with_the_same_id(self) -> None:
        user = document(
            [rule("c", wm_class=["c"]), rule("a", action="observe", wm_class=["a"])], allow=[{"wm_class": ["mine"]}]
        )
        merged = self.merged(user)
        self.assertEqual([entry["id"] for entry in merged["rules"]], ["c", "a", "b"])
        self.assertEqual(merged["rules"][1]["action"], "observe")
        self.assertEqual(merged["allow"], [{"wm_class": ["mine"]}, {"wm_class": ["keep"]}])

    def test_a_user_file_can_switch_a_shipped_rule_off_with_ignore(self) -> None:
        merged = self.merged(document([rule("a", action="ignore", wm_class=["a"])]))
        self.assertEqual(match_all([window("a")], merged)[0]["action"], "ignore")

    def test_extends_defaults_false_makes_the_user_file_stand_alone(self) -> None:
        user = {**document([rule("c", wm_class=["c"])]), "extends_defaults": False}
        self.assertEqual([entry["id"] for entry in self.merged(user)["rules"]], ["c"])

    def test_an_unusable_user_file_leaves_the_defaults(self) -> None:
        self.assertEqual(self.merged(None), self.defaults)
        for user in ([], "x", {"version": 3}):
            with self.subTest(user=user):
                self.assertEqual(self.merged(user), {**self.defaults, "user_unusable": True})

    def test_an_unusable_user_file_makes_the_shipped_rules_only_observe(self) -> None:
        compiled = js.call("matcher", "compileRules", self.merged("x"))
        self.assertTrue(compiled["degraded"])
        self.assertTrue(any("user rules file" in problem for problem in compiled["problems"]))


@NEEDS_RUNTIME
class SpoolPolicyTests(unittest.TestCase):
    def admit(self, steps: list[tuple[str, int]]) -> list[str]:
        (results,) = js.run_jobs([{"op": "gate", "steps": [list(step) for step in steps]}])
        return [("ok" if result["ok"] else result["reason"]) for result in results]

    def test_an_identical_window_is_spooled_once_a_minute(self) -> None:
        steps = [("w", 0), ("w", 5_000), ("w", 59_999), ("w", 60_000), ("w", 61_000)]
        self.assertEqual(self.admit(steps), ["ok", "duplicate", "duplicate", "ok", "duplicate"])

    def test_different_windows_do_not_shadow_each_other(self) -> None:
        self.assertEqual(self.admit([("a", 0), ("b", 1), ("a", 2), ("b", 3)]), ["ok", "ok", "duplicate", "duplicate"])

    def test_at_most_ten_files_a_minute_and_duplicates_do_not_count(self) -> None:
        steps = [(f"w{n}", n * 1000) for n in range(10)]
        steps += [("w0", 10_000), ("w10", 11_000), ("w11", 12_000)]
        self.assertEqual(self.admit(steps), ["ok"] * 10 + ["duplicate", "rate-limit", "rate-limit"])

    def test_the_limit_recovers_when_the_minute_is_over(self) -> None:
        steps = [(f"w{n}", 0) for n in range(10)] + [("late", 30_000), ("later", 60_000)]
        self.assertEqual(self.admit(steps), ["ok"] * 10 + ["rate-limit", "ok"])

    def test_a_record_that_could_not_be_written_frees_its_slot_and_its_signature(self) -> None:
        steps = [(f"w{n}", n) for n in range(10)] + [("w3", 20, "release"), ("w3", 30), ("w10", 31)]
        self.assertEqual(self.admit(steps), ["ok"] * 10 + ["ok", "ok", "rate-limit"])
        self.assertEqual(self.admit([("a", 0), ("a", 1)]), ["ok", "duplicate"])
        self.assertEqual(self.admit([("a", 0), ("a", 1, "release"), ("a", 2)]), ["ok", "ok", "ok"])

    def token_steps(self, steps: list[list]) -> list[str]:
        (results,) = js.run_jobs([{"op": "gate-tokens", "steps": steps}])
        return [
            "released" if result.get("released") else "ok" if result["ok"] else result["reason"] for result in results
        ]

    def test_releasing_a_reservation_that_is_no_longer_current_changes_nothing(self) -> None:
        # A's write failed and was released; B, the same window, reserved the signature meanwhile. A failing again
        # on its retry must not free B's reservation: B would then be spooled twice.
        steps = [
            ["admit", "w", 0, "A"],
            ["release", "w", "A"],
            ["admit", "w", 1, "B"],
            ["release", "w", "A"],
            ["admit", "w", 2, "C"],
        ]
        self.assertEqual(self.token_steps(steps), ["ok", "released", "ok", "released", "duplicate"])

    def test_the_current_reservation_is_released_by_its_own_token(self) -> None:
        steps = [
            ["admit", "w", 0, "A"],
            ["release", "w", "A"],
            ["admit", "w", 1, "B"],
            ["release", "w", "B"],
            ["admit", "w", 2, "C"],
        ]
        self.assertEqual(self.token_steps(steps), ["ok", "released", "ok", "released", "ok"])

    def test_a_title_is_cut_by_characters_never_through_a_surrogate_pair(self) -> None:
        match = {"rule": "r", "action": "intercept", "severity": "warning"}
        for padding in (199, 198, 150):
            title = "a" * padding + "😀" * 5
            record = js.call("spoolPolicy", "buildSpoolRecord", match, {"title": title, "event": "created"}, 5_000)
            record["title"].encode("utf-8")  # a lone surrogate (an unreadable file for the ingester) would raise here
            self.assertLessEqual(len(record["title"].encode("utf-16-le")) // 2, 200 + 5, padding)
            self.assertTrue(title.startswith(record["title"]), padding)
        self.assertEqual(
            js.call("spoolPolicy", "buildSpoolRecord", match, {"title": "a" * 199 + "😀😀"}, 0)["title"],
            "a" * 199 + "😀",
        )

    def test_the_record_is_the_contract_of_the_ingester(self) -> None:
        facts = {"wmClass": "Apport-gtk", "appId": "apport-gtk", "title": "T" * 500, "pid": 4242, "event": "created"}
        match = {"rule": "apport-gtk", "action": "intercept", "severity": "warning"}
        record = js.call("spoolPolicy", "buildSpoolRecord", match, facts, 1_762_000_000_123)
        self.assertEqual(
            record,
            {
                "v": 1,
                "ts": 1_762_000_000,
                "source": "shell-extension",
                "kind": "window",
                "severity": "warning",
                "key": "apport-gtk|Apport-gtk",
                "rule": "apport-gtk",
                "action": "intercept",
                "wm_class": "Apport-gtk",
                "app_id": "apport-gtk",
                "sandboxed_app_id": "",
                "title": "T" * 200,
                "pid": 4242,
            },
        )

    def test_a_hang_is_its_own_kind_and_missing_facts_become_empty(self) -> None:
        match = {"rule": "not-responding", "action": "observe", "severity": "info"}
        record = js.call("spoolPolicy", "buildSpoolRecord", match, {"event": "not-responding"}, 5_000)
        self.assertEqual(
            (record["kind"], record["key"], record["pid"], record["title"]), ("hang", "not-responding|", 0, "")
        )

    def test_file_names_sort_by_time_and_end_in_json(self) -> None:
        name = js.call("spoolPolicy", "spoolFileName", 1_762_000_000_123, "ab12cd34")
        self.assertEqual(name, "1762000000123-ab12cd34.json")


class SyntaxTests(unittest.TestCase):
    """Every module of the extension parses as an ES module (the ones that need a Shell cannot be imported)."""

    def test_the_extension_sources_parse(self) -> None:
        if shutil.which("node"):
            command = ["node", "--input-type=module", "--check"]
        elif shutil.which("bun"):
            self.skipTest("bun has no stdin syntax check; node is needed")
        else:
            self.skipTest("no node to check the syntax with")
        for source in js.extension_sources():
            with self.subTest(source=source.name):
                done = subprocess.run(
                    command, input=source.read_text(encoding="utf-8"), capture_output=True, text=True, check=False
                )
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_every_module_the_extension_imports_exists(self) -> None:
        names = {path.name for path in js.extension_sources()}
        for source in js.extension_sources():
            for imported in re.findall(r"from '\./([\w.]+)'", source.read_text(encoding="utf-8")):
                with self.subTest(source=source.name, imported=imported):
                    self.assertIn(imported, names)

    def test_the_pure_modules_import_nothing_from_the_shell(self) -> None:
        for name in ("matcher.js", "spoolPolicy.js"):
            with self.subTest(module=name):
                self.assertNotRegex((js.EXTENSION / name).read_text(encoding="utf-8"), r"from '(gi|resource):")

    def test_metadata_matches_the_directory_and_targets_the_shell_it_was_written_for(self) -> None:
        metadata = json.loads((js.EXTENSION / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["uuid"], js.EXTENSION.name)
        self.assertEqual(metadata["shell-version"], ["50"])
        self.assertIn("user", metadata["session-modes"])


if __name__ == "__main__":
    unittest.main()
