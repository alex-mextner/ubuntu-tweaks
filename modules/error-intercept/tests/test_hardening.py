"""Regression tests for the review findings of the first error-intercept commits (tickets 193 and 195).

One class per finding: masked classification, linear-time masking, per-user validated claims and claim-before-
inspect, publisher argument limits, apport's own ProcCmdline escaping, the stop switch over the retry queue and the
timer, the timer retrying the local queue, journal options forwarded unchanged, a malformed spool record.
"""

import io
import json
import os
import subprocess
import time
import unittest

from ei_fixtures import MODULE, Case, FakePublish, crash_text
from test_apport_source import IngestCase
from test_cli import CliCase
from test_publisher import Runner

from error_intercept import archive
from error_intercept.archive import archive_file, claim_dir_name, recover_claims
from error_intercept.classify import arguments, classify
from error_intercept.publisher import AgentSubPublisher, DurablePublisher, PublishError
from error_intercept.sanitize import mask
from error_intercept.spool import ingest_spool

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.c2lnbmF0dXJlLXZhbHVl"
EVENT = {
    "topic": "errors",
    "kind": "crash",
    "severity": "warning",
    "source": "app",
    "key": "app|SIGSEGV|f",
    "text": "text",
    "data": {},
    "frames": [],
}


class MaskedClassificationTest(IngestCase):
    def serialized(self, publish):
        return json.dumps(publish.events) + self.paths.audit.read_text()

    def test_a_jwt_in_tags_reaches_neither_the_event_nor_the_audit_log(self):
        text = crash_text(cmdline="/usr/bin/gnome-shell").replace("Tags: resolute wayland-session", f"Tags: resolute {JWT}")
        self.write_crash(text=text)
        publish = FakePublish()
        self.ingester(publish).run()
        self.assertEqual(len(publish.events), 1)
        self.assertIn("resolute", json.dumps(publish.events[0]["data"]["tags"]))
        self.assertNotIn(JWT, self.serialized(publish))
        self.assertNotIn("c2lnbmF0dXJlLXZhbHVl", self.serialized(publish))

    def test_every_classification_field_is_masked_before_it_is_serialized(self):
        secret = "ghp_" + "Zk3QxP9vLm2NwR7tYb5CdF8gHj1sAe4UoI6V"
        fields = {
            "ProblemType": "Crash",
            "ExecutablePath": f"/opt/{secret}/bin/app",
            "Signal": "11",
            "SignalName": f"SIG{secret}",
            "StacktraceTop": f" fn_{secret} () at /lib/x.so\n",
            "Tags": f"ok {JWT}",
        }
        cls = classify(fields)
        for value in (cls.source, cls.key, cls.signal, cls.function, *cls.tags):
            self.assertNotIn(secret, value)
            self.assertNotIn("c2lnbmF0dXJl", value)

    def test_masking_the_routing_values_does_not_change_the_routing(self):
        cls = classify({"ExecutablePath": "/usr/bin/gnome-shell", "SignalName": "SIGSEGV", "StacktraceTop": " f ()\n"})
        self.assertEqual((cls.severity, cls.source, cls.key), ("critical", "gnome-shell", "gnome-shell|SIGSEGV|f"))


class LinearMaskingTest(unittest.TestCase):
    SHAPES = (
        "token",
        "token ",
        "token-",
        "-token",
        "--token ",
        "--token-",
        "_token",
        "secretsecret",
        "password ",
        "passwd=",
        "api_key",
        "api-key-",
        "credential:",
        "private_key ",
        "access-key=\\",
    )

    def test_16_kb_of_repeated_secret_words_is_masked_in_under_a_second(self):
        for shape in self.SHAPES:
            text = (shape * (16384 // len(shape) + 1))[:16384]
            started = time.monotonic()
            mask(text)
            self.assertLess(time.monotonic() - started, 1.0, repr(shape))

    def test_the_masks_still_apply_after_the_rewrite(self):
        self.assertEqual(mask("my_token=abc123"), "my_token=[masked]")
        self.assertEqual(mask("x --api-key secret"), "x --api-key=[masked]")
        self.assertEqual(mask('{"password": "p w"}'), '{"password"=[masked]}')
        self.assertNotIn("abc", mask("foo-token=abc"))


class ClaimDirectoryTest(Case):
    def setUp(self):
        super().setUp()
        self.dest = self.root / "archive"
        self.uid = os.geteuid()
        self.claims = self.crash / claim_dir_name(self.uid)

    def report(self, name="_usr_bin_app.1000.crash"):
        path = self.crash / name
        path.write_text("ProblemType: Crash\n")
        return path

    def test_the_claim_directory_is_per_user_and_private(self):
        path = self.report()
        archive_file(path, self.dest, self.now)
        self.assertEqual(oct(self.claims.stat().st_mode & 0o777), "0o700")
        self.assertEqual(self.claims.name, f".ei-claims-{self.uid}")

    def test_a_claim_directory_that_is_a_symlink_is_refused_and_the_report_stays(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.claims.symlink_to(elsewhere)
        path = self.report()
        with self.assertRaises(OSError):
            archive_file(path, self.dest, self.now)
        self.assertTrue(path.exists())
        self.assertEqual(os.listdir(elsewhere), [])

    def test_a_claim_directory_of_somebody_else_is_refused(self):
        self.claims.mkdir(mode=0o700)
        path = self.report()
        real = os.lstat

        def foreign(target, *args, **kwargs):
            info = real(target, *args, **kwargs)
            if str(target) == str(self.claims):
                return os.stat_result((info.st_mode, *info[1:4], self.uid + 1, *info[5:]))
            return info

        from unittest import mock

        with mock.patch.object(archive.os, "lstat", foreign):
            with self.assertRaises(OSError):
                archive_file(path, self.dest, self.now)
            self.assertEqual(recover_claims(self.crash, self.uid), [])
        self.assertTrue(path.exists())

    def test_a_group_readable_claim_directory_of_the_user_is_tightened_not_trusted(self):
        self.claims.mkdir(mode=0o755)
        os.chmod(self.claims, 0o755)
        archive_file(self.report(), self.dest, self.now)
        self.assertEqual(oct(self.claims.stat().st_mode & 0o777), "0o700")

    def test_recover_ignores_the_claims_of_another_user(self):
        other = self.crash / claim_dir_name(self.uid + 1)
        other.mkdir(mode=0o700)
        (other / "x.crash").write_text("theirs")
        self.assertEqual(recover_claims(self.crash, self.uid), [])
        self.assertTrue((other / "x.crash").exists())


class ClaimBeforeInspectTest(IngestCase):
    def test_a_report_that_replaces_ours_while_we_publish_is_never_archived_unpublished(self):
        path = self.write_crash()
        first = crash_text()
        second = crash_text().replace("mtk_anonymous_file_open_fd", "another_function")

        class Publish(FakePublish):
            def __call__(inner, event):  # noqa: N805 - apport writes a new report under the same name meanwhile
                if not inner.events:
                    path.write_text(second)
                    os.utime(path, (self.now - 100, self.now - 50))
                return super().__call__(event)

        publish = Publish()
        self.ingester(publish).run()
        self.assertEqual(len(publish.events), 1)
        self.assertIn("mtk_anonymous_file_open_fd", json.dumps(publish.events[0]))
        self.assertEqual(self.crash_files(), [path.name])  # the new report waits for its own turn
        self.assertEqual(path.read_text(), second)
        self.ingester(publish).run()
        self.assertEqual(len(publish.events), 2)
        self.assertIn("another_function", json.dumps(publish.events[1]))
        self.assertEqual(self.crash_files(), [])
        self.assertNotEqual(first, second)

    def test_the_report_is_back_in_the_crash_directory_when_publishing_blows_up(self):
        path = self.write_crash()

        def explode(event):
            raise RuntimeError("bug")

        with self.assertRaises(RuntimeError):
            self.ingester(explode).run()
        self.assertEqual(self.crash_files(), [path.name])
        self.assertEqual(os.listdir(self.crash / claim_dir_name(os.geteuid())), [])

    def test_an_unusable_claim_directory_leaves_the_report_alone_and_says_so(self):
        path = self.write_crash()
        (self.crash / claim_dir_name(os.geteuid())).symlink_to(self.root)
        publish = FakePublish()
        outcome = self.ingester(publish).run()
        self.assertEqual((publish.events, outcome.archived), ([], 0))
        self.assertEqual(self.crash_files(), [path.name])
        self.assertIn("claim-failed", self.audit_decisions())


class PublisherLimitsTest(Case):
    def publisher(self, runner):
        return AgentSubPublisher(self.paths, self.env, runner, locate=lambda: "/x/agent-sub")

    def test_a_nul_byte_is_a_permanent_failure_and_agent_sub_is_not_run(self):
        runner = Runner()
        with self.assertRaises(PublishError) as raised:
            self.publisher(runner)({**EVENT, "text": "a\x00b"})
        self.assertTrue(raised.exception.permanent)
        self.assertEqual(runner.calls, [])

    def test_an_oversized_argument_is_a_permanent_failure(self):
        runner = Runner()
        with self.assertRaises(PublishError) as raised:
            self.publisher(runner)({**EVENT, "text": "x" * 200_000})
        self.assertTrue(raised.exception.permanent)
        self.assertEqual(runner.calls, [])

    def test_many_medium_arguments_that_exceed_the_total_are_permanent_too(self):
        with self.assertRaises(PublishError) as raised:
            self.publisher(Runner())({**EVENT, "frames": ["y" * 100_000 for _ in range(12)]})
        self.assertTrue(raised.exception.permanent)

    def test_a_lone_surrogate_cannot_be_encoded_and_is_permanent(self):
        with self.assertRaises(PublishError) as raised:
            self.publisher(Runner())({**EVENT, "text": "bad \ud800 text"})
        self.assertTrue(raised.exception.permanent)

    def test_the_operating_system_refusing_the_argument_list_is_permanent(self):
        runner = Runner(raises=OSError(7, "Argument list too long"))
        with self.assertRaises(PublishError) as raised:
            self.publisher(runner)(EVENT)
        self.assertTrue(raised.exception.permanent)

    def test_a_rejected_event_does_not_block_the_retry_queue(self):
        durable = DurablePublisher(self.publisher(Runner()), self.paths, self.audit, self.clock)
        local = durable({**EVENT, "text": "a\x00b"})
        self.assertTrue(local.startswith("pending-"))
        self.assertEqual(list(self.paths.pending.glob("*.json")), [])
        self.assertEqual(len(list(self.paths.pending.glob("*.rejected"))), 1)


class ProcCmdlineEscapingTest(unittest.TestCase):
    def test_arguments_use_apports_escaping_only(self):
        self.assertEqual(arguments(r"gnome-shell --foo\ bar"), ["gnome-shell", "--foo bar"])
        self.assertEqual(arguments(r"a\\ b"), ["a\\", "b"])
        self.assertEqual(arguments("a  b"), ["a", "b"])

    def test_shell_quotes_are_ordinary_characters(self):
        self.assertEqual(arguments("x \"--nested\" 'y z'"), ["x", '"--nested"', "'y", "z'"])

    def test_a_quoted_flag_is_not_a_nested_shell_flag(self):
        fields = {
            "ExecutablePath": "/usr/bin/gnome-shell",
            "SignalName": "SIGSEGV",
            "ProcCmdline": 'gnome-shell "--nested"',
        }
        self.assertFalse(classify(fields).nested)
        fields["ProcCmdline"] = "gnome-shell --nested"
        self.assertTrue(classify(fields).nested)

    def test_an_escaped_space_keeps_a_flag_inside_one_argument(self):
        fields = {
            "ExecutablePath": "/usr/bin/gnome-shell",
            "SignalName": "SIGSEGV",
            "ProcCmdline": r"gnome-shell session\ --nested",
        }
        self.assertFalse(classify(fields).nested)


class StopSwitchTest(CliCase):
    def pend(self):
        self.paths.pending.mkdir(parents=True)
        (self.paths.pending / "pending-1-aaaaaaaa.json").write_text(
            json.dumps({"id": "pending-1-aaaaaaaa", "event": EVENT})
        )

    def test_disabled_ingest_spool_retries_and_drains_nothing(self):
        self.pend()
        self.paths.spool.mkdir(parents=True)
        (self.paths.spool / "a.json").write_text("{}")
        self.run_cli("disable")
        code, out, _ = self.run_cli("ingest-spool")
        self.assertEqual(code, 0)
        self.assertEqual(self.runner.calls, [])
        self.assertTrue((self.paths.pending / "pending-1-aaaaaaaa.json").exists())
        self.assertTrue((self.paths.spool / "a.json").exists())
        self.assertIn("DISABLED", out)

    def test_disabled_drain_publishes_and_drains_nothing(self):
        self.pend()
        self.run_cli("disable")
        code, out, _ = self.run_cli("drain")
        self.assertEqual(code, 0)
        self.assertEqual(self.runner.calls, [])
        self.assertTrue((self.paths.pending / "pending-1-aaaaaaaa.json").exists())
        self.assertIn("DISABLED", out)

    def test_the_retry_queue_itself_is_idle_while_disabled(self):
        self.pend()
        self.paths.state.mkdir(parents=True, exist_ok=True)
        self.paths.disabled.write_text("1\n")
        publish = FakePublish()
        self.assertEqual(DurablePublisher(publish, self.paths, self.audit, self.clock).retry_pending(), [])
        self.assertEqual(publish.events, [])

    def test_the_drain_unit_is_not_even_started_while_disabled(self):
        unit = (
            self.__class__.__module__ and __import__("ei_fixtures").MODULE / "units/error-intercept-drain.service"
        ).read_text()
        self.assertIn("ConditionPathExists=!%S/error-intercept/DISABLED", unit)


class DrainTimerTest(CliCase):
    def test_the_timer_retries_the_local_pending_queue_before_agent_sub_drain(self):
        self.paths.pending.mkdir(parents=True)
        kept = self.paths.pending / "pending-1-aaaaaaaa.json"
        kept.write_text(json.dumps({"id": "pending-1-aaaaaaaa", "event": EVENT}))
        code, out, _ = self.run_cli("drain")
        self.assertEqual(code, 0)
        self.assertEqual([c[1] for c in self.runner.calls], ["publish", "drain"])
        self.assertFalse(kept.exists())
        self.assertIn("retried pending event", out)

    def test_a_down_agent_sub_keeps_the_queue_and_exits_nonzero_only_for_the_drain(self):
        self.paths.pending.mkdir(parents=True)
        (self.paths.pending / "pending-1-aaaaaaaa.json").write_text(json.dumps({"id": "x", "event": EVENT}))
        from test_cli import FakeAgentSub

        code, _, err = self.run_cli("drain", runner=FakeAgentSub(fail=True, drain_fails=True))
        self.assertEqual(code, 1)
        self.assertEqual(len(list(self.paths.pending.glob("*.json"))), 1)
        self.assertIn("drain failed", err)


class JournalOptionsTest(CliCase):
    def forwarded(self, *argv):
        import sys
        import types
        from unittest import mock

        seen = []
        fake = types.ModuleType("error_intercept.journal_source")
        fake.main = lambda publish, argv=None: seen.append(argv) or 0
        with mock.patch.dict(sys.modules, {"error_intercept.journal_source": fake}):
            code, _, _ = self.run_cli(*argv)
        return code, seen

    def test_options_with_values_arrive_in_order_and_unchanged(self):
        code, seen = self.forwarded("journal", "--since", "5m", "--rules=x.json", "--limit", "3", "--once")
        self.assertEqual(code, 0)
        self.assertEqual(seen, [["--since", "5m", "--rules=x.json", "--limit", "3", "--once"]])

    def test_help_and_a_double_dash_belong_to_the_journal_source(self):
        _, seen = self.forwarded("journal", "-h")
        self.assertEqual(seen, [["-h"]])
        _, seen = self.forwarded("journal", "--", "--once")
        self.assertEqual(seen, [["--", "--once"]])

    def test_other_commands_still_reject_unknown_options(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit):
            from unittest import mock

            with mock.patch("sys.stderr", err):
                self.run_cli("list", "--nope")
        self.assertIn("unrecognized", err.getvalue())


class MalformedSpoolRecordTest(Case):
    def drop(self, name, record):
        self.paths.spool.mkdir(parents=True, exist_ok=True)
        (self.paths.spool / name).write_text(json.dumps(record))

    def test_an_unhashable_action_is_quarantined_and_later_records_are_published(self):
        good = {"rule": "r", "action": "intercept", "wm_class": "Apport-gtk", "title": "t"}
        self.drop("1-bad.json", {"rule": "r", "action": ["x"], "severity": {"a": 1}})
        self.drop("2-good.json", good)
        publish = FakePublish()
        lines = ingest_spool(self.paths, publish, self.audit)
        self.assertEqual(len(publish.events), 1)
        self.assertEqual(publish.events[0]["source"], "Apport-gtk")
        self.assertEqual(list(self.paths.spool.glob("*.json")), [])
        self.assertIn("spool-malformed", self.audit_decisions())
        self.assertTrue(any("1-bad.json" in line for line in lines))
        self.assertEqual(ingest_spool(self.paths, publish, self.audit), [])  # never retried

    def test_a_quarantine_that_cannot_be_archived_is_renamed_out_of_the_way(self):
        from unittest import mock

        from error_intercept import spool

        self.drop("1-bad.json", {"action": ["x"]})
        self.drop("2-good.json", {"rule": "r", "wm_class": "A"})
        publish = FakePublish()
        with mock.patch.object(spool, "_archive", side_effect=OSError("disk full")):
            ingest_spool(self.paths, publish, self.audit)
        self.assertEqual(len(publish.events), 1)
        self.assertTrue((self.paths.spool / "1-bad.json.bad").exists())


if __name__ == "__main__":
    unittest.main()
