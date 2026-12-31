"""The pure stacking logic of the quiet-notifications extension (stacks.js), run under node."""

import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

STACKS = pathlib.Path(__file__).resolve().parents[3] / "gnome-extensions/quiet-notifications@ubuntu-tweaks/stacks.js"


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Stacks(unittest.TestCase):
    def run_js(self, script):
        with tempfile.TemporaryDirectory() as tmp:
            module = pathlib.Path(tmp, "stacks.mjs")  # .mjs: load as an ES module
            module.write_text(STACKS.read_text())
            code = (
                f"import * as s from {json.dumps(module.as_uri())};\n"
                f"console.log(JSON.stringify((() => {{ {script} }})()));"
            )
            done = subprocess.run(
                ["node", "--input-type=module", "-e", code],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_a_stack_is_one_sender_and_one_kind_of_message(self):
        got = self.run_js(
            "const key = (sender, category, title, urgent) =>"
            " s.stackKey(sender, s.messageKind(category, title, urgent));"
            "return [key('ci', undefined, 'Build 3 passed'), key('ci', undefined, 'Build 12 passed'),"
            " key('ci', undefined, 'Build 3 failed'), key('bot', undefined, 'Build 3 passed'),"
            " key('chat', 'im.received', 'Alice'), key('chat', 'im.received', 'Bob'),"
            " key('chat', 'im.received', 'Alice', true),"
            " key('ops', 'build\\nfailed', ''), key('ops\\nbuild', 'failed', ''),"
            " key('ci', undefined, 'Report', true), key('ci', undefined, 'urgent Report'),"
            " key('chat', undefined, 'im.received')];"
        )
        self.assertEqual(got[0], got[1])
        self.assertEqual(got[4], got[5])
        self.assertEqual(len(set(got[2:5] + got[6:] + got[:1])), 10)

    def test_only_the_kill_notices_of_gnome_settings_daemon_are_dropped(self):
        got = self.run_js(
            # a translation that moves the application's name
            "const de = {'%s Stopped': 'Gestoppt: %s',"
            " 'Device memory is nearly full. %s was using a lot of memory and was forced to stop.':"
            " 'Speicher voll. %s wurde beendet.'};"
            "const killed = 'Device memory is nearly full. An application was using a lot of memory and was forced to stop.';"
            "const files = 'Device memory is nearly full. Files was using a lot of memory and was forced to stop.';"
            "const en = msgid => msgid;"
            "return [s.isKillNotice('Files Stopped', files, en),"
            " s.isKillNotice('Application Stopped', killed, en),"
            " s.isKillNotice('Virtual Terminal Stopped', 'Device memory is nearly full. Virtual terminal processes"
            " were using a lot of memory and were forced to stop.', en),"
            " s.isKillNotice('Gestoppt: Files', 'Speicher voll. Files wurde beendet.', msgid => de[msgid] ?? msgid),"
            " s.isKillNotice('Docker Stopped', 'The service exited.', en),"
            " s.isKillNotice('Files Stopped', '', en),"
            " s.isKillNotice('Low Disk Space', 'The volume has only 1 GB disk space remaining.', en)];"
        )
        self.assertEqual(got, [True, True, True, True, False, False, False])

    def test_one_waiting_banner_per_source_newest_of_the_most_urgent_wins(self):
        got = self.run_js(
            "const q = [{id: 1, source: 'a', urgency: 2}, {id: 2, source: 'b', urgency: 1},"
            " {id: 3, source: 'a', urgency: 1}, {id: 4, source: 'b', urgency: 1}];"
            "return s.collapseBanners(null, q, () => false).map(n => n.id);"
        )
        self.assertEqual(got, [1, 4])

    def test_nothing_waits_behind_a_banner_of_its_source_unless_more_urgent(self):
        got = self.run_js(
            "const shown = {source: 'a', urgency: 1};"
            "const q = [{id: 1, source: 'a', urgency: 2}, {id: 2, source: 'b', urgency: 1}];"
            "return [s.collapseBanners(shown, q, () => false).map(n => n.id),"
            " s.collapseBanners(shown, [{id: 3, source: 'a', urgency: 1}], () => false)];"
        )
        self.assertEqual(got, [[1, 2], []])

    def test_an_ordinary_banner_keeps_its_place_behind_a_critical_one(self):
        got = self.run_js(
            "return s.collapseBanners({source: 'a', urgency: 3}, [{id: 1, source: 'a', urgency: 1}],"
            " () => false).map(n => n.id);"
        )
        self.assertEqual(got, [1])

    def test_the_history_cap_drops_the_oldest_and_never_what_is_kept(self):
        got = self.run_js(
            "const all = [{id: 1, time: 5}, {id: 2, time: 1, keep: true}, {id: 3, time: 2},"
            " {id: 4, time: 9}, {id: 5, time: 3}];"
            "return [s.overflow(all, 3).map(n => n.id), s.overflow(all, 5)];"
        )
        self.assertEqual(got, [[3, 5], []])

    def test_a_quiet_source_gets_no_banner(self):
        got = self.run_js(
            "const q = [{id: 1, source: 'a', urgency: 1}, {id: 2, source: 'b', urgency: 1}];"
            "return s.collapseBanners(null, q, n => n.source === 'a').map(n => n.id);"
        )
        self.assertEqual(got, [2])

    def test_critical_and_shell_notices_are_never_dropped(self):
        got = self.run_js(
            "const q = [{id: 1, source: 'a', urgency: 3}, {id: 2, source: 'a', urgency: 3},"
            " {id: 3, source: 's', urgency: 1, stock: true}, {id: 4, source: 's', urgency: 1, stock: true}];"
            "return s.collapseBanners({source: 'a', urgency: 3}, q, () => true).map(n => n.id);"
        )
        self.assertEqual(got, [1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
