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

    def test_processes_of_one_app_name_share_a_stack_unnamed_and_critical_stay_apart(self):
        got = self.run_js(
            "return [s.stackPid(11, 'notify-send'), s.stackPid(12, 'notify-send'),"
            " s.stackPid(11, ''), s.stackPid(12, 'notify-send', true)];"
        )
        self.assertEqual(got[0], got[1])
        self.assertTrue(got[0])
        self.assertEqual(got[2:], [11, 12])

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
