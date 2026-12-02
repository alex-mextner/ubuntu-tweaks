"""The extension's Interceptor run for real under gjs against fake Meta windows.

Needs gjs and the Meta typelib of mutter (no Shell, no display); skipped without them. The pure matcher tests
inject window type names directly and so could not see that GJS has no number-to-name lookup for
Meta.WindowType; these do.
"""

import glob
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ubuntu_tweaks.context import REPO_ROOT

RUNNER = REPO_ROOT / "tests/error_intercept_shell_runner.mjs"
TYPELIBS = sorted(glob.glob("/usr/lib/*/mutter-*/Meta-*.typelib"))

USER_RULES = {
    "version": 1,
    "rules": [
        {"id": "test-title", "action": "intercept", "wm_class": ["com\\.example\\.Titled"], "title": ["Broken"]},
        {"id": "test-any", "action": "intercept", "wm_class": ["org\\.test\\..*"]},
    ],
    "allow": [{"id": "test-allowed", "app_id": ["org\\.test\\.Allowed"]}],
}


IGNORE_APP_ID_RULES = {
    "version": 1,
    "rules": [
        {"id": "test-ignore", "action": "ignore", "app_id": ["org\\.test\\.Ignored"]},
        {"id": "test-any", "action": "intercept", "wm_class": ["org\\.test\\..*"]},
    ],
}


@unittest.skipUnless(shutil.which("gjs") and TYPELIBS, "needs gjs and the mutter Meta typelib")
class GjsRunnerCase(unittest.TestCase):
    """One gjs process per class (it takes seconds: real timers, a real main loop); every test reads its results."""

    results: dict = {}
    user_rules = USER_RULES
    scenario = "main"

    @classmethod
    def setUpClass(cls) -> None:
        handle = tempfile.TemporaryDirectory()
        cls.addClassCleanup(handle.cleanup)
        cls.results = cls.run_runner(Path(handle.name))

    @classmethod
    def run_runner(cls, tmp: Path) -> dict:
        mutter = os.path.dirname(TYPELIBS[0])
        config, state = tmp / "config", tmp / "state"
        (config / "error-intercept").mkdir(parents=True)
        (config / "error-intercept/window-rules.json").write_text(json.dumps(cls.user_rules), encoding="utf-8")
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp / "home"),
            "XDG_CONFIG_HOME": str(config),
            "XDG_STATE_HOME": str(state),
            "XDG_DATA_HOME": str(tmp / "data"),
            "XDG_CACHE_HOME": str(tmp / "cache"),
            "GI_TYPELIB_PATH": mutter,
            "LD_LIBRARY_PATH": mutter,
            "EI_SCENARIO": cls.scenario,
            "APPORT_INVOKED_AS": "/usr/bin/ubuntu-bug",  # what apport-bug exports; the fake window runs as this process
        }
        done = subprocess.run(
            ["gjs", "-m", str(RUNNER)], env=env, capture_output=True, text=True, timeout=120, check=False
        )
        if done.returncode != 0:
            raise AssertionError(done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])



class InterceptorUnderGjsTests(GjsRunnerCase):
    def test_window_types_get_their_names_although_gjs_has_no_reverse_lookup(self) -> None:
        self.assertEqual(
            self.results["typeNames"],
            {
                "NORMAL": "NORMAL",
                "DIALOG": "DIALOG",
                "MODAL_DIALOG": "MODAL_DIALOG",
                "UTILITY": "UTILITY",
                "MENU": "MENU",
            },
        )
        self.assertEqual(self.results["unknownType"], "")

    def test_a_dialog_titled_like_an_error_is_closed_but_a_normal_window_with_that_title_is_not(self) -> None:
        self.assertEqual(self.results["dialogByTitle"], ["minimize", "delete"])
        self.assertEqual(self.results["normalWindowSameTitle"], [])

    def test_an_application_id_that_arrives_after_class_and_title_still_exempts_the_window(self) -> None:
        self.assertEqual(self.results["allowedByLateAppId"], [])

    def test_a_window_that_ignores_the_close_request_is_asked_once_more(self) -> None:
        self.assertEqual(self.results["ordinaryIntercept"], ["minimize", "delete"])
        self.assertEqual(self.results["retryWithoutSwitch"], ["minimize", "delete", "delete"])

    def test_the_stop_switch_cancels_a_close_request_that_was_still_scheduled(self) -> None:
        self.assertEqual(self.results["retryAfterSwitch"], ["minimize", "delete"])
        self.assertEqual(self.results["newWindowWhileSwitched"], [])

    def test_an_x11_dialog_is_hidden_but_never_sent_a_delete_that_could_kill_the_whole_client(self) -> None:
        # mutter answers delete() on an X11 window that has no WM_DELETE_WINDOW with XKillClient: every window of
        # that client goes with it. The dialog is only recorded (observe) and stays; a Wayland client is asked to close.
        self.assertEqual(self.results["x11Dialog"], [])
        self.assertEqual(self.results["waylandDialog"], ["minimize", "delete"])

    def test_a_window_mapped_without_an_application_id_is_judged_again_when_its_title_changes(self) -> None:
        self.assertEqual(self.results["titledAtMap"], [])
        self.assertEqual(self.results["titledAfterChange"], ["minimize", "delete"])

    def test_a_bare_ubuntu_bug_stays_but_the_crash_handlers_bare_apport_gtk_is_closed(self) -> None:
        self.assertEqual(self.results["bareUbuntuBug"], [])
        self.assertEqual(self.results["bareCrashHandler"], ["minimize", "delete"])

    def test_failed_spool_writes_are_retried_through_the_per_minute_limit(self) -> None:
        self.assertLessEqual(self.results["filesAfterRetry"], 10)
        self.assertGreater(self.results["filesAfterRetry"], 0)


class IgnoreOnApplicationIdTests(InterceptorUnderGjsTests):
    """An `ignore` rule that looks at the application id waits for it, like an allow entry does."""

    user_rules = IGNORE_APP_ID_RULES
    scenario = "ignore-app-id"
    test_window_types_get_their_names_although_gjs_has_no_reverse_lookup = None
    test_a_dialog_titled_like_an_error_is_closed_but_a_normal_window_with_that_title_is_not = None
    test_an_application_id_that_arrives_after_class_and_title_still_exempts_the_window = None
    test_a_window_that_ignores_the_close_request_is_asked_once_more = None
    test_the_stop_switch_cancels_a_close_request_that_was_still_scheduled = None
    test_an_x11_dialog_is_hidden_but_never_sent_a_delete_that_could_kill_the_whole_client = None
    test_a_window_mapped_without_an_application_id_is_judged_again_when_its_title_changes = None
    test_a_bare_ubuntu_bug_stays_but_the_crash_handlers_bare_apport_gtk_is_closed = None
    test_failed_spool_writes_are_retried_through_the_per_minute_limit = None

    def test_the_late_application_id_is_waited_for_before_the_rules_are_judged(self) -> None:
        self.assertEqual(self.results["ignoredByLateAppId"], [])
        self.assertEqual(self.results["otherWindowStillIntercepted"], ["minimize", "delete"])


class QueueStopSwitchTests(GjsRunnerCase):
    """A record that could not be written yet waits in a bounded queue; the stop switch holds the retry."""

    scenario = "queue-switch"

    def test_the_stop_switch_holds_the_retry_and_it_resumes_when_lifted(self) -> None:
        self.assertEqual(self.results["filesWhileSwitched"], 0)
        self.assertEqual(self.results["filesAfterSwitchLifted"], 1)


class QueueDuplicatesTests(GjsRunnerCase):
    scenario = "queue-duplicates"

    def test_identical_failed_windows_do_not_push_a_distinct_error_out_of_the_queue(self) -> None:
        self.assertEqual(self.results["queuedAfterDuplicateBurst"], ["Distinct", "Same again"])


class QueueReenableTests(GjsRunnerCase):
    scenario = "queue-reenable"

    def test_a_record_waiting_in_the_queue_survives_disable_and_enable(self) -> None:
        self.assertEqual(self.results["titlesAfterReenable"], ["Waiting"])


class QueueLimitTests(GjsRunnerCase):
    scenario = "queue-limit"

    def test_the_per_minute_limit_survives_disable_and_enable(self) -> None:
        self.assertEqual(self.results["filesAfterReenableBehindLimit"], 10)

    def test_the_record_that_waited_behind_the_limit_is_delivered_once_after_it(self) -> None:
        titles = self.results["titlesAfterLimitExpired"]
        self.assertEqual(len(titles), 11)
        self.assertEqual(titles.count("Limited 10"), 1)


class NullUserRulesFileTests(GjsRunnerCase):
    """A user file that holds the JSON literal null exists: the rules stay observe-only, as for any unusable file."""

    user_rules = None
    scenario = "null-rules"

    def test_a_user_file_holding_json_null_leaves_the_shipped_rules_observe_only(self) -> None:
        self.assertEqual(self.results["dialogWithNullUserFile"], [])
        records = self.results["recordsWithNullUserFile"]
        self.assertEqual([(r["action"], r["title"]) for r in records], [("observe", "Foo has crashed")])
        self.assertEqual(records[0]["rule"], "generic-error-dialog")


if __name__ == "__main__":
    unittest.main()
