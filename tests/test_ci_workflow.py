"""The CI workflow must cover stacked branches without running twice per PR update (ticket #41)."""

import unittest
from pathlib import Path

try:
    import yaml
except ImportError:
    raise unittest.SkipTest("PyYAML is not installed") from None

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"


class CiTriggerTests(unittest.TestCase):
    def setUp(self):
        document = yaml.safe_load(WORKFLOW.read_text())
        self.triggers = document.get("on", document.get(True))  # YAML 1.1 reads the key `on` as True
        self.check = document["jobs"]["check"]

    def test_push_and_pull_request_have_no_branch_filter(self):
        self.assertEqual(sorted(self.triggers), ["pull_request", "push"])
        for event, options in self.triggers.items():
            with self.subTest(event=event):
                self.assertFalse(options, f"{event} must run for every branch and base (stacked branches)")

    def test_same_repository_pull_requests_are_left_to_the_push_run(self):
        condition = self.check["if"]
        self.assertIn("github.event_name == 'push'", condition)
        self.assertIn("github.event.pull_request.head.repo.full_name != github.repository", condition)

    def test_only_the_push_job_is_named_check(self):
        # A skipped job reports success; if the skipped PR variant were also `check` it could satisfy a required
        # `check` while the push run of the same commit is red.
        name = self.check["name"]
        self.assertEqual(name, "${{ github.event_name == 'push' && 'check' || 'check (fork PR)' }}")
        self.assertIn("'check (fork PR)'", name)
        self.assertNotEqual(name, "check")


if __name__ == "__main__":
    unittest.main()
