"""Which calendar event the top bar names (upcoming.js), run under node."""

import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

UPCOMING = (
    pathlib.Path(__file__).resolve().parents[3] / "gnome-extensions/quiet-notifications@ubuntu-tweaks/upcoming.js"
)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Upcoming(unittest.TestCase):
    def line(self, events):
        """The line at 12:00 local time for events given as (summary, start, end) in minutes from then."""
        with tempfile.TemporaryDirectory() as tmp:
            module = pathlib.Path(tmp, "upcoming.mjs")  # .mjs: load as an ES module
            module.write_text(UPCOMING.read_text())
            code = (
                f"import {{upcomingLine}} from {json.dumps(module.as_uri())};\n"
                "const now = new Date(2026, 11, 31, 12, 0).getTime();\n"
                f"const events = {json.dumps(events)}.map(([summary, start, end]) =>"
                " ({summary, start: now + start * 60000, end: now + end * 60000}));\n"
                "console.log(JSON.stringify(upcomingLine(events, now)));"
            )
            done = subprocess.run(
                ["node", "--input-type=module", "-e", code], capture_output=True, text=True, check=False
            )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_the_next_event_is_named_with_the_minutes_left(self):
        self.assertEqual(self.line([["Later", 14, 40], ["Standup", 9.5, 30]]), "in 10 min: Standup")

    def test_an_event_that_just_started_wins_over_the_next_one(self):
        self.assertEqual(self.line([["Review", 3, 30], ["Standup", -2, 30]]), "now: Standup")

    def test_a_reminder_without_a_length_is_named_when_it_is_due(self):
        self.assertEqual(self.line([["Call", -1, -1]]), "now: Call")

    def test_nothing_far_ahead_long_running_over_or_all_day_is_named(self):
        self.assertEqual(
            self.line([["Far", 16, 30], ["Running", -20, 30], ["Over", -4, -2], ["Holiday", -720, 720]]), ""
        )


if __name__ == "__main__":
    unittest.main()
