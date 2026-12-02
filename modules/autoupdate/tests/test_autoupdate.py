"""autoupdate module: release discovery, notify, auto-apply, rollback of a failing release, an update that was killed
halfway, the lock shared with ``apply --commit``, the interval across logins, the user timer.

The updater runs against real git repositories in a scratch directory (an origin, a checkout cloned from it, tags,
a submodule like hyperdock); only the apply child and ``notify-send`` are faked, so a test can break the apply on
purpose. Nothing touches the real home, the real checkout or the network.
"""

import contextlib
import fcntl
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))
sys.path.insert(0, str(MODULE))
sys.dont_write_bytecode = True

import autoupdate_lib as lib  # noqa: E402

from ubuntu_tweaks import runlock  # noqa: E402
from ubuntu_tweaks.manifest import load_manifest  # noqa: E402
from ubuntu_tweaks.module_script import ModuleError, NeedsManual  # noqa: E402
from ubuntu_tweaks.process import CommandError, CommandResult, FakeProcess, Process  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.org",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.org",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_COUNT": "1",  # a submodule under file:// is refused by default
    "GIT_CONFIG_KEY_0": "protocol.file.allow",
    "GIT_CONFIG_VALUE_0": "always",
}


def git(directory: Path, *arguments: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(directory), *arguments],
        env={**os.environ, **GIT_ENV},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


class Machine(Process):
    """Real git, a scripted ``ubuntu-tweak apply`` and a recording ``notify-send``."""

    def __init__(self) -> None:
        self.applied: list[tuple[str, ...]] = []
        self.heads: list[str] = []  # HEAD of the checkout at the time of each apply
        self.notifications: list[tuple[str, str]] = []
        self.apply_effect: Callable[[], None] = lambda: None
        self.git_faults: dict[str, Callable[[], BaseException]] = {}  # git subcommand -> what it raises, once
        self.checkout: Path | None = None
        self.notify_works = True

    def query(self, argv: Sequence[str], *, timeout: float = 60.0, cwd: Path | None = None) -> CommandResult:
        if argv[0] == "notify-send":
            self.notifications.append((argv[-2], argv[-1]))
            return CommandResult(0, "", "") if self.notify_works else CommandResult(1, "", "no bus")
        return super().query(argv, timeout=timeout, cwd=cwd)

    def execute(self, argv: Sequence[str], *, input_text: str | None = None, cwd: Path | None = None) -> None:
        if argv[0] == "git" and argv[1] in self.git_faults:
            raise self.git_faults.pop(argv[1])()
        if argv[0].endswith("bin/ubuntu-tweak"):
            assert self.checkout is not None
            self.applied.append(tuple(argv[1:]))
            self.heads.append(git(self.checkout, "rev-parse", "HEAD"))
            self.apply_effect()
            return
        super().execute(argv, input_text=input_text, cwd=cwd)


class Scratch(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(contextlib.redirect_stdout(output := io.StringIO()))
        self.output = output
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.enterContext(unittest.mock.patch.dict(os.environ, GIT_ENV))
        self.home = self.root / "home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.origin = self.root / "origin"
        self.sub_origin = self.root / "hyperdock-origin"
        self.make_origin()
        self.checkout = self.root / "checkout"
        subprocess.run(
            ["git", "clone", "--quiet", "--recurse-submodules", str(self.origin), str(self.checkout)],
            env={**os.environ, **GIT_ENV},
            check=True,
        )
        self.machine = Machine()
        self.machine.checkout = self.checkout

    # ---- an origin with a submodule, like the umbrella and hyperdock ----

    def commit(self, directory: Path, name: str, text: str) -> str:
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        git(directory, "add", "-A")
        git(directory, "commit", "--quiet", "-m", f"{name}: {text}")
        return git(directory, "rev-parse", "HEAD")

    def make_origin(self) -> None:
        self.sub_origin.mkdir()
        git(self.sub_origin, "init", "--quiet", "-b", "main")
        self.commit(self.sub_origin, "extension.js", "v1")
        self.origin.mkdir()
        git(self.origin, "init", "--quiet", "-b", "main")
        self.commit(self.origin, "README.md", "umbrella 1")
        git(self.origin, "submodule", "add", "--quiet", str(self.sub_origin), "gnome-extensions/hyperdock")
        git(self.origin, "commit", "--quiet", "-m", "pin hyperdock")
        git(self.origin, "tag", "v1.0.0")

    def release(self, tag: str, *, extension: bool = False, annotated: bool = False) -> str:
        """A new commit on origin's main, tagged ``tag``; ``extension`` also moves the hyperdock pin."""
        if extension:
            self.commit(self.sub_origin, "extension.js", f"code for {tag}")
            pinned = self.origin / "gnome-extensions/hyperdock"
            git(pinned, "pull", "--quiet", str(self.sub_origin), "main")
        commit = self.commit(self.origin, "README.md", f"umbrella {tag}")
        git(self.origin, "tag", *(["-a", "-m", tag] if annotated else []), tag)
        return commit

    def updater(self) -> lib.Updater:
        return lib.Updater(self.checkout, self.machine, self.home, {"XDG_STATE_HOME": str(self.state)})

    def head(self) -> str:
        return git(self.checkout, "rev-parse", "HEAD")

    def text(self) -> str:
        return self.output.getvalue()

    def state_text(self) -> str:
        path = self.state / "ubuntu-tweaks" / lib.STATE_FILE
        return path.read_text() if path.exists() else ""

    def state_file(self) -> Path:
        return self.state / "ubuntu-tweaks" / lib.STATE_FILE

    def write_state(self, **entries: str) -> None:
        """Put ``entries`` into the state file, keeping what it already holds (an update's marker)."""
        state = json.loads(self.state_text() or "{}")
        self.state_file().parent.mkdir(parents=True, exist_ok=True)
        self.state_file().write_text(json.dumps({**state, **entries}))

    def journal(self, run_id: str, *, started: float | None = None, finished: bool = True, **statuses: str) -> None:
        """The run journal as the last ``apply --commit`` left it, ``statuses`` mapping an action to its outcome."""
        path = self.state / "ubuntu-tweaks/run-journal.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        entries = [
            {"key": key, "kind": "k", "text": key, "status": status, "detail": ""} for key, status in statuses.items()
        ]
        path.write_text(
            json.dumps(
                {
                    "id": run_id,
                    "command": "apply --commit",
                    "started": time.time() if started is None else started,
                    "finished": finished,
                    "exit_code": 7 if finished else None,
                    "entries": entries,
                }
            )
        )

    def pending(self) -> dict[str, object]:
        """The marker of an update that has begun and not ended (empty: none)."""
        return json.loads(self.state_text() or "{}").get("pending", {})

    def lock_path(self) -> Path:
        return self.state / "ubuntu-tweaks" / runlock.LOCK_NAME

    def lock_is_held(self) -> bool:
        """Whether another descriptor cannot take the apply lock now (what another process would see)."""
        self.lock_path().parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path(), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)
        return False

    def hold_the_lock_like_another_process(self) -> None:
        self.lock_path().parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path(), os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


class DiscoveryTests(Scratch):
    def test_the_newest_release_is_the_highest_version_not_the_latest_tag(self) -> None:
        self.release("v1.9.0")
        self.release("v1.10.0")
        self.release("v1.2.0")
        self.release("v2.0.0-rc1")  # a pre-release is not a release
        self.release("memguard-sentinel-trigger")  # nor is a tag that is not a version
        found = self.updater().newest("release")
        self.assertEqual(found.name, "v1.10.0")

    def test_an_annotated_tag_resolves_to_the_commit_it_points_at(self) -> None:
        commit = self.release("v1.1.0", annotated=True)
        self.assertEqual(self.updater().newest("release").commit, commit)

    def test_the_main_channel_is_the_tip_of_main(self) -> None:
        commit = self.release("v1.1.0")
        found = self.updater().newest("main")
        self.assertEqual((found.commit, found.name), (commit, f"main@{commit[:7]}"))

    def test_the_release_key_orders_numbers_not_text(self) -> None:
        self.assertEqual(lib.release_key("v1.10.0"), (1, 10, 0))
        self.assertGreater(lib.release_key("1.10.0"), lib.release_key("v1.9.9"))
        for text in ("v1.2", "v1.2.3-rc1", "latest", "v1.2.3.4"):
            self.assertIsNone(lib.release_key(text), text)


class NothingToDoTests(Scratch):
    def test_the_release_that_is_checked_out_is_up_to_date(self) -> None:
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertIn("up to date", self.text())
        self.assertEqual(self.machine.applied, [])

    def test_a_checkout_that_is_ahead_of_the_newest_release_is_up_to_date(self) -> None:
        self.commit(self.checkout, "local.txt", "a commit past the tag")
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertIn("up to date", self.text())
        self.assertEqual(self.machine.notifications, [])

    def test_no_release_tag_yet(self) -> None:
        git(self.origin, "tag", "-d", "v1.0.0")
        git(self.checkout, "tag", "-d", "v1.0.0")
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertIn("no release tag vX.Y.Z on origin yet", self.text())

    def test_offline_is_not_an_error(self) -> None:
        shutil.move(self.origin, self.root / "gone")
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertIn("unreachable", self.text())
        self.assertEqual(self.machine.applied, [])

    def test_the_off_channel_does_nothing_at_all(self) -> None:
        self.release("v1.1.0")
        before = self.head()
        self.assertEqual(self.updater().run("off", "auto-apply"), 0)
        self.assertEqual((self.head(), self.machine.applied, self.machine.notifications), (before, [], []))

    def test_a_tree_that_is_not_a_git_checkout_has_nothing_to_update(self) -> None:
        plain = self.root / "tarball"
        plain.mkdir()
        updater = lib.Updater(plain, self.machine, self.home, {"XDG_STATE_HOME": str(self.state)})
        self.assertEqual(updater.run("release", "auto-apply"), 0)
        self.assertIn("not a git checkout", self.text())

    def test_a_dry_run_reports_and_changes_nothing(self) -> None:
        self.release("v1.1.0")
        before = self.head()
        self.assertEqual(self.updater().run("release", "auto-apply", dry_run=True), 0)
        self.assertIn("would update to v1.1.0", self.text())
        self.assertEqual((self.head(), self.machine.applied, self.state_text()), (before, [], ""))


class NotifyTests(Scratch):
    def test_notify_mode_announces_a_release_once_and_changes_nothing(self) -> None:
        self.release("v1.1.0")
        before = self.head()
        self.assertEqual(self.updater().run("release", "notify"), 0)
        self.assertEqual(self.updater().run("release", "notify"), 0)
        self.assertEqual(len(self.machine.notifications), 1)
        self.assertIn("v1.1.0", self.machine.notifications[0][0])
        self.assertIn("autoupdate run --channel release", self.machine.notifications[0][1])
        self.assertEqual((self.head(), self.machine.applied), (before, []))
        self.assertIn("already notified", self.text())

    def test_a_newer_release_is_announced_again(self) -> None:
        self.release("v1.1.0")
        self.updater().run("release", "notify")
        self.release("v1.2.0")
        self.updater().run("release", "notify")
        self.assertEqual(
            [title for title, _ in self.machine.notifications].count("ubuntu-tweaks v1.2.0 is available"), 1
        )
        self.assertEqual(len(self.machine.notifications), 2)

    def test_a_missing_notifier_is_logged_not_fatal(self) -> None:
        self.machine.notify_works = False
        self.release("v1.1.0")
        self.assertEqual(self.updater().run("release", "notify"), 0)
        self.assertIn("no desktop notification", self.text())


class AutoApplyTests(Scratch):
    def test_a_new_release_is_fast_forwarded_and_applied_without_asking_for_root(self) -> None:
        commit = self.release("v1.1.0")
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.head(), commit)
        self.assertEqual(self.machine.applied, [("apply", "--commit", "--no-sudo", "--plain")])
        self.assertEqual(self.machine.heads, [commit], "the apply ran with the new code checked out")
        self.assertIn('"applied": "v1.1.0"', self.state_text())
        self.assertIn("no re-login needed", self.text())
        self.assertEqual(self.machine.notifications[-1][1], "Applied; no re-login needed.")

    def test_a_branch_stays_a_branch(self) -> None:
        self.release("v1.1.0")
        self.updater().run("release", "auto-apply")
        self.assertEqual(git(self.checkout, "rev-parse", "--abbrev-ref", "HEAD"), "main")

    def test_the_main_channel_follows_the_tip_of_main(self) -> None:
        tip = self.commit(self.origin, "README.md", "main moved, no tag")
        self.assertEqual(self.updater().run("main", "auto-apply"), 0)
        self.assertEqual(self.head(), tip)

    def test_changed_extension_code_says_it_takes_effect_after_the_next_login(self) -> None:
        self.release("v1.1.0", extension=True)
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        title, body = self.machine.notifications[-1]
        self.assertIn("v1.1.0", title)
        self.assertIn("hyperdock", body)
        self.assertIn("after you log out and back in", body)
        self.assertIn("Wayland", body)
        self.assertIn("вступит в силу после перелогина", body)
        self.assertEqual((self.checkout / "gnome-extensions/hyperdock/extension.js").read_text(), "code for v1.1.0")

    def test_a_second_run_with_nothing_new_applies_nothing_again(self) -> None:
        self.release("v1.1.0")
        self.updater().run("release", "auto-apply")
        self.updater().run("release", "auto-apply")
        self.assertEqual(len(self.machine.applied), 1)

    def test_a_checkout_with_local_changes_is_not_touched(self) -> None:
        self.release("v1.1.0")
        (self.checkout / "README.md").write_text("my edit")
        before = self.head()
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual((self.head(), self.machine.applied), (before, []))
        self.assertIn("local changes", self.text())
        self.assertEqual((self.checkout / "README.md").read_text(), "my edit")

    def test_a_checkout_with_commits_the_release_lacks_is_not_moved(self) -> None:
        self.release("v1.1.0")
        mine = self.commit(self.checkout, "local.txt", "mine")
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual((self.head(), self.machine.applied), (mine, []))
        self.assertIn("commits v1.1.0 lacks", self.text())


class RollbackTests(Scratch):
    def break_apply(self) -> None:
        def effect() -> None:
            if len(self.machine.applied) == 1:  # the new release; the second apply is the old version again
                raise CommandError("apply --commit: exited with status 7: a module failed", 7)

        self.machine.apply_effect = effect

    def test_a_failing_apply_goes_back_to_the_previous_version_and_applies_it_again(self) -> None:
        before = self.head()
        self.release("v1.1.0", extension=True)
        self.break_apply()
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual(self.head(), before, "the checkout is back on the commit it started from")
        self.assertEqual(
            (self.checkout / "gnome-extensions/hyperdock/extension.js").read_text(),
            "v1",
            "the submodule is back on its old pin",
        )
        self.assertEqual(len(self.machine.applied), 2)
        self.assertEqual(self.machine.heads[1], before, "the previous version was applied again")
        self.assertIn('"failed": "v1.1.0"', self.state_text())
        self.assertNotIn("applied", self.state_text())
        title, body = self.machine.notifications[-1]
        self.assertIn("v1.1.0 was rolled back", title)
        self.assertIn("previous version is applied again", body)
        self.assertIn("rolled back to", self.text())

    def test_a_release_that_failed_is_not_tried_again_but_a_newer_one_is(self) -> None:
        self.release("v1.1.0")
        self.break_apply()
        self.updater().run("release", "auto-apply")
        self.machine.applied.clear()
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.machine.applied, [])
        self.assertIn("waiting for a newer one", self.text())
        fixed = self.release("v1.2.0")
        self.machine.apply_effect = lambda: None
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.head(), fixed)
        self.assertNotIn("failed", self.state_text())

    def test_a_rollback_that_cannot_reapply_the_old_version_still_ends_rolled_back_and_failed(self) -> None:
        before = self.head()
        self.release("v1.1.0")

        def effect() -> None:
            raise CommandError("apply: exited with status 7", 7)

        self.machine.apply_effect = effect
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual(self.head(), before)
        self.assertIn("applying the previous version again also failed", self.text())

    def test_a_submodule_update_that_fails_puts_the_checkout_back_without_applying_anything(self) -> None:
        before = self.head()
        self.release("v1.1.0", extension=True)
        self.machine.git_faults["submodule"] = lambda: CommandError("git submodule update: exited with status 1", 1)
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual(self.head(), before)
        self.assertEqual((self.checkout / "gnome-extensions/hyperdock/extension.js").read_text(), "v1")
        self.assertEqual(self.machine.applied, [], "nothing new was applied, so the old version is not applied again")
        self.assertNotIn("failed", self.state_text(), "the release is not blacklisted for a network error")
        self.assertEqual(self.pending(), {}, "the update has ended")
        (title, body) = self.machine.notifications[-1]
        self.assertEqual(len(self.machine.notifications), 1)
        self.assertNotIn("rolled back", title)
        self.assertIn("tried again", body)

        self.machine.git_faults["submodule"] = lambda: CommandError("git submodule update: exited with status 1", 1)
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual(len(self.machine.notifications), 1, "the same release is announced once, not at every run")

        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertNotEqual(self.head(), before, "the next run installs it")
        self.assertEqual(len(self.machine.applied), 1)
        self.assertNotIn("stalled", self.state_text())

    def test_a_merge_that_left_the_checkout_alone_is_only_logged(self) -> None:
        before = self.head()
        self.commit(self.origin, "notes.txt", "from the release")
        git(self.origin, "tag", "v1.1.0")
        (self.checkout / "notes.txt").write_text("a stray file in the way")  # untracked: the merge refuses it
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.head(), before)
        self.assertEqual((self.machine.applied, self.machine.notifications), ([], []), "no apply, no 'rolled back'")
        self.assertNotIn("failed", self.state_text())
        self.assertEqual(self.pending(), {})
        self.assertIn("untouched", self.text())
        (self.checkout / "notes.txt").unlink()
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertNotEqual(self.head(), before, "the next run installs it")

    def test_a_reset_that_would_overwrite_a_local_edit_is_refused_and_the_edit_is_kept(self) -> None:
        release = self.release("v1.1.0")

        def effect() -> None:
            (self.checkout / "README.md").write_text("my edit")  # a tracked file the release changed
            raise CommandError("apply --commit: exited with status 7: a module failed", 7)

        self.machine.apply_effect = effect
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual((self.checkout / "README.md").read_text(), "my edit")
        self.assertEqual(self.head(), release, "the checkout is left where it is for a look by hand")
        self.assertIn("ROLLBACK FAILED", self.text())
        self.assertIn('"failed": "v1.1.0"', self.state_text(), "the release's own apply failed: blamed")
        self.assertEqual(self.pending(), {})

    def test_a_reset_that_fails_after_a_failed_submodule_update_does_not_blame_the_release(self) -> None:
        def fault() -> BaseException:
            (self.checkout / "README.md").write_text("my edit")  # the release changed this file too
            return CommandError("git submodule update: exited with status 1", 1)

        release = self.release("v1.1.0", extension=True)
        self.machine.git_faults["submodule"] = fault
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertIn("ROLLBACK FAILED", self.text())
        self.assertNotIn("failed", json.loads(self.state_text()), "the release is not blamed")
        self.assertEqual(self.machine.applied, [])
        self.assertEqual(self.pending()["commit"], release, "the marker stays: the next run finishes the update")
        git(self.checkout, "checkout", "--quiet", "README.md")  # the edit is dropped by hand
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.head(), release)
        self.assertEqual(len(self.machine.applied), 1)
        self.assertEqual(self.pending(), {})


class KnownFailureTests(Scratch):
    """A module that already fails here fails on every version: that is not the release's fault."""

    def apply_that_fails(self, **statuses: str) -> None:
        def effect() -> None:
            self.journal(f"run-{len(self.machine.applied)}", **statuses)
            if len(self.machine.applied) == 1:  # the new release; the second apply is the old version again
                raise CommandError("apply --commit: exited with status 7: a module failed", 7)

        self.machine.apply_effect = effect

    def test_an_apply_that_fails_only_what_failed_before_stays_applied(self) -> None:
        self.journal("before", broken="failed", fine="done")
        fixed = self.release("v1.1.0")
        self.apply_that_fails(broken="failed", fine="done")
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.head(), fixed)
        self.assertEqual(len(self.machine.applied), 1, "no rollback, no second apply")
        self.assertIn('"applied": "v1.1.0"', self.state_text())
        self.assertNotIn("failed", self.state_text())
        self.assertNotIn("rolled back", " ".join(title for title, _ in self.machine.notifications))

    def test_a_release_that_adds_a_failure_is_still_rolled_back_and_blamed(self) -> None:
        before = self.head()
        self.journal("before", broken="failed", fine="done")
        self.release("v1.1.0")
        self.apply_that_fails(broken="failed", fine="failed")
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual(self.head(), before)
        self.assertIn('"failed": "v1.1.0"', self.state_text())

    def test_without_a_journal_to_compare_with_a_failing_apply_is_rolled_back(self) -> None:
        before = self.head()
        self.release("v1.1.0")
        self.apply_that_fails(broken="failed")
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual(self.head(), before)

    def test_when_the_previous_version_fails_too_the_release_is_not_blamed(self) -> None:
        self.release("v1.1.0")

        def effect() -> None:
            raise CommandError("apply: exited with status 1", 1)

        self.machine.apply_effect = effect
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertNotIn("failed", self.state_text())

    def test_a_previous_version_that_only_fails_what_failed_before_is_good_again_and_the_release_is_blamed(
        self,
    ) -> None:
        before = self.head()
        self.journal("before", broken="failed", fine="done")
        self.release("v1.1.0")

        def effect() -> None:
            if len(self.machine.applied) == 1:  # the release adds a failure
                self.journal("release", broken="failed", fine="failed")
            else:  # the previous version still fails what it always failed
                self.journal("again", broken="failed", fine="done")
            raise CommandError("apply --commit: exited with status 7: a module failed", 7)

        self.machine.apply_effect = effect
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual(self.head(), before)
        self.assertIn('"failed": "v1.1.0"', self.state_text(), "the release is not retried at every run")
        self.assertIn("only fails what failed before", self.text())
        self.assertNotIn("tried again", self.machine.notifications[-1][1])
        self.machine.applied.clear()
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.machine.applied, [], "no merge, no apply, no second notification")
        self.assertEqual(len(self.machine.notifications), 1)

    def test_a_journal_that_started_before_the_apply_is_not_the_applys_result(self) -> None:
        before = self.head()
        self.journal("before", broken="failed")

        def effect() -> None:
            # another run's finished journal, older than this apply: what it failed says nothing about this apply
            self.journal("someone-else", started=0.0, broken="failed")
            raise CommandError("apply --commit: exited with status 7: a module failed", 7)

        self.release("v1.1.0")
        self.machine.apply_effect = effect
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual(self.head(), before, "rolled back: no known-failures judgement on a foreign journal")


class InterruptedUpdateTests(Scratch):
    """A run killed by a logout, a timeout or a power cut leaves the update half done: the next run ends it."""

    def kill(self) -> Callable[[], BaseException]:
        return lambda: KeyboardInterrupt()

    def kill_the_run(self) -> None:
        with self.assertRaises(KeyboardInterrupt):
            self.updater().run("release", "auto-apply")

    def test_the_marker_is_written_before_the_checkout_moves(self) -> None:
        before = self.head()
        release = self.release("v1.1.0")
        self.machine.git_faults["merge"] = self.kill()
        self.kill_the_run()
        self.assertEqual(self.head(), before)
        self.assertEqual(self.pending(), {"from": before, "target": "v1.1.0", "commit": release})

    def test_a_run_killed_before_the_merge_is_looked_at_again_by_the_next_one(self) -> None:
        release = self.release("v1.1.0")
        self.machine.git_faults["merge"] = self.kill()
        self.kill_the_run()
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.head(), release)
        self.assertEqual(len(self.machine.applied), 1)
        self.assertEqual(self.pending(), {})

    def test_a_run_killed_during_the_apply_is_finished_not_called_up_to_date(self) -> None:
        release = self.release("v1.1.0")

        def killed() -> None:
            if len(self.machine.applied) == 1:
                raise KeyboardInterrupt

        self.machine.apply_effect = killed
        self.kill_the_run()
        self.assertEqual(self.head(), release, "the checkout already has the release")
        self.assertEqual(self.pending()["commit"], release)
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertNotIn("up to date", self.text())
        self.assertIn("finishing the update to v1.1.0", self.text())
        self.assertEqual(len(self.machine.applied), 2, "the apply that was cut short ran again")
        self.assertIn('"applied": "v1.1.0"', self.state_text())
        self.assertEqual(self.pending(), {})
        self.assertIn("v1.1.0", self.machine.notifications[-1][0])

    def test_a_run_killed_between_the_merge_and_the_submodule_update_does_not_leave_the_checkout_dirty_for_good(
        self,
    ) -> None:
        release = self.release("v1.1.0", extension=True)
        self.machine.git_faults["submodule"] = self.kill()
        self.kill_the_run()
        self.assertEqual(self.head(), release)
        self.assertIn("hyperdock", git(self.checkout, "status", "--porcelain", "--untracked-files=no"))
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(git(self.checkout, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertEqual((self.checkout / "gnome-extensions/hyperdock/extension.js").read_text(), "code for v1.1.0")
        self.assertEqual(len(self.machine.applied), 1)

    def test_the_finished_update_is_judged_like_any_other_and_rolled_back_when_it_fails(self) -> None:
        before = self.head()
        self.release("v1.1.0")

        def effect() -> None:
            if len(self.machine.applied) == 1:
                raise KeyboardInterrupt
            if len(self.machine.applied) == 2:  # the resumed run: the release really fails
                raise CommandError("apply --commit: exited with status 7: a module failed", 7)

        self.machine.apply_effect = effect
        self.kill_the_run()
        self.assertEqual(self.updater().run("release", "auto-apply"), 1)
        self.assertEqual(self.head(), before)
        self.assertEqual(len(self.machine.applied), 3, "the interrupted one, the resumed one, the previous version")
        self.assertIn('"failed": "v1.1.0"', self.state_text())
        self.assertEqual(self.pending(), {})
        self.assertIn("was rolled back", self.machine.notifications[-1][0])

    def test_the_failures_the_machine_had_before_the_update_survive_the_kill(self) -> None:
        self.journal("before", broken="failed", fine="done")
        release = self.release("v1.1.0")

        def effect() -> None:
            if len(self.machine.applied) == 1:  # the apply that is killed has already replaced the journal
                self.journal("cut", finished=False)
                raise KeyboardInterrupt
            self.journal("resumed", broken="failed", fine="done")
            raise CommandError("apply --commit: exited with status 7: a module failed", 7)

        self.machine.apply_effect = effect
        self.kill_the_run()
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.head(), release, "what still fails is what failed before: the release stays")
        self.assertEqual(len(self.machine.applied), 2)
        self.assertIn('"applied": "v1.1.0"', self.state_text())

    def test_a_checkout_somebody_moved_in_the_meantime_is_left_alone(self) -> None:
        self.release("v1.1.0")
        self.machine.git_faults["merge"] = self.kill()
        self.kill_the_run()
        mine = self.commit(self.checkout, "local.txt", "mine")
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.head(), mine, "no reset over a commit that is not the update's")
        self.assertIn("leaving it alone", self.text())
        self.assertEqual(self.pending(), {})
        self.assertEqual(len(self.machine.applied), 0)

    def test_a_dry_run_says_what_it_would_finish_and_changes_nothing(self) -> None:
        self.release("v1.1.0")
        self.machine.git_faults["merge"] = self.kill()
        self.kill_the_run()
        before = (self.head(), self.state_text())
        self.assertEqual(self.updater().run("release", "auto-apply", dry_run=True), 0)
        self.assertIn("would finish the update to v1.1.0", self.text())
        self.assertEqual((self.head(), self.state_text()), before)

    def test_a_run_that_cannot_get_the_lock_leaves_the_interrupted_update_for_the_next_one(self) -> None:
        release = self.release("v1.1.0")
        self.machine.git_faults["merge"] = self.kill()
        self.kill_the_run()
        self.hold_the_lock_like_another_process()
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.pending()["commit"], release, "an update in progress elsewhere must not be 'finished'")
        self.assertEqual(self.machine.applied, [])

    def test_an_interrupted_update_is_finished_even_when_origin_was_asked_a_moment_ago(self) -> None:
        release = self.release("v1.1.0")
        self.machine.git_faults["merge"] = self.kill()
        self.kill_the_run()
        self.write_state(checked_at=datetime.now().astimezone().isoformat())
        self.assertEqual(self.updater().run("release", "auto-apply", interval="1d"), 0)
        self.assertEqual(self.head(), release)


class LockTests(Scratch):
    def test_a_run_that_cannot_get_the_lock_skips_the_update_and_says_so(self) -> None:
        before = self.head()
        self.release("v1.1.0")
        self.hold_the_lock_like_another_process()
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertIn("another ubuntu-tweak apply or update is running", self.text())
        self.assertEqual((self.head(), self.machine.applied, self.machine.notifications), (before, [], []))
        self.assertEqual(self.state_text(), "", "a run that could not start has not looked: no stamp, no marker")

    def test_the_child_apply_runs_under_the_lock_the_updater_holds(self) -> None:
        seen: list[tuple[bool, str | None]] = []

        def effect() -> None:
            seen.append((self.lock_is_held(), os.environ.get(runlock.HELD_ENV)))

        self.release("v1.1.0")
        self.machine.apply_effect = effect
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(seen, [(True, str(self.lock_path()))], "the lock is held and the child is told so")
        self.assertFalse(self.lock_is_held(), "released when the run ends")
        self.assertNotIn(runlock.HELD_ENV, os.environ)

    def test_the_lock_is_held_while_the_checkout_moves(self) -> None:
        seen: list[bool] = []

        def fault() -> BaseException:
            seen.append(self.lock_is_held())
            return CommandError("git merge: exited with status 1", 1)

        self.release("v1.1.0")
        self.machine.git_faults["merge"] = fault
        self.updater().run("release", "auto-apply")
        self.assertEqual(seen, [True])

    def test_the_lock_is_released_when_the_run_is_killed(self) -> None:
        self.release("v1.1.0")

        def killed() -> None:
            raise KeyboardInterrupt

        self.machine.apply_effect = killed
        with self.assertRaises(KeyboardInterrupt):
            self.updater().run("release", "auto-apply")
        self.assertFalse(self.lock_is_held())
        self.assertNotIn(runlock.HELD_ENV, os.environ)

    def test_a_run_that_does_not_hold_the_lock_never_rewrites_the_state_file(self) -> None:
        # the file also carries an update's marker: only the holder of the lock may write it
        self.release("v1.1.0")
        self.hold_the_lock_like_another_process()
        self.assertEqual(self.updater().run("release", "notify"), 0)
        self.assertEqual(len(self.machine.notifications), 1)
        self.assertEqual(self.state_text(), "")


class IntervalTests(Scratch):
    """``OnStartupSec`` fires at every login: the run itself keeps the interval."""

    @staticmethod
    def ago(**delta: float) -> str:
        return (datetime.now().astimezone() - timedelta(**delta)).isoformat()

    def test_a_tick_that_comes_too_soon_after_the_last_look_does_nothing(self) -> None:
        before = self.head()
        self.release("v1.1.0")
        self.write_state(checked_at=self.ago(hours=3))
        self.assertEqual(self.updater().run("release", "auto-apply", interval="1d"), 0)
        self.assertIn("origin was asked 180 min ago and the interval is 1d", self.text())
        self.assertEqual((self.head(), self.machine.applied), (before, []))

    def test_a_tick_after_the_interval_looks_again(self) -> None:
        release = self.release("v1.1.0")
        self.write_state(checked_at=self.ago(hours=30))
        self.assertEqual(self.updater().run("release", "auto-apply", interval="1d"), 0)
        self.assertEqual(self.head(), release)

    def test_the_timers_own_tick_a_whole_interval_after_the_last_start_is_not_skipped(self) -> None:
        # the last look was recorded a few seconds after the unit started, and the timer adds no delay at times
        release = self.release("v1.1.0")
        self.write_state(checked_at=self.ago(days=1, seconds=-5))
        self.assertEqual(self.updater().run("release", "auto-apply", interval="1d"), 0)
        self.assertEqual(self.head(), release)

    def test_a_run_by_hand_looks_at_once(self) -> None:
        release = self.release("v1.1.0")
        self.write_state(checked_at=self.ago(minutes=1))
        self.assertEqual(self.updater().run("release", "auto-apply"), 0)
        self.assertEqual(self.head(), release)

    def test_a_clock_that_ran_backwards_or_a_garbled_stamp_does_not_stop_the_updates(self) -> None:
        for stamp in (self.ago(hours=-5), "yesterday", "2024-01-01T00:00:00"):  # the last one has no time zone
            with self.subTest(stamp=stamp):
                self.write_state(checked_at=stamp)
                self.assertEqual(self.updater().run("release", "auto-apply", interval="1d"), 0)
                self.assertIn("up to date", self.output.getvalue().splitlines()[-1])

    def test_every_look_at_origin_is_recorded_even_when_nothing_is_new(self) -> None:
        self.assertEqual(self.updater().run("release", "auto-apply", interval="1d"), 0)
        stamp = datetime.fromisoformat(json.loads(self.state_text())["checked_at"])
        self.assertLess(abs((datetime.now().astimezone() - stamp).total_seconds()), 60)

    def test_a_look_is_kept_by_the_update_that_follows_it(self) -> None:
        self.release("v1.1.0")
        self.updater().run("release", "auto-apply", interval="1d")
        self.assertIn("checked_at", self.state_text())
        self.assertIn('"applied": "v1.1.0"', self.state_text())

    def test_a_run_that_could_not_reach_origin_has_not_looked(self) -> None:
        shutil.move(self.origin, self.root / "gone")
        self.assertEqual(self.updater().run("release", "auto-apply", interval="1d"), 0)
        self.assertEqual(self.state_text(), "")

    def test_a_failed_download_is_not_a_look_either(self) -> None:
        self.release("v1.1.0")
        self.machine.git_faults["fetch"] = lambda: CommandError("git fetch: exited with status 128", 128)
        self.assertEqual(self.updater().run("release", "auto-apply", interval="1d"), 0)
        self.assertIn("fetching", self.text())
        self.assertEqual(self.state_text(), "")


class SettingsTests(unittest.TestCase):
    def test_defaults_follow_releases_daily_and_apply(self) -> None:
        self.assertEqual(lib.parse_settings({}), lib.Settings("release", "auto-apply", "1d"))

    def test_intervals(self) -> None:
        for given, expected in [("hourly", "1h"), ("daily", "1d"), ("weekly", "1w"), ("6h", "6h"), ("45min", "45min")]:
            self.assertEqual(lib.parse_settings({"interval": given}).interval, expected)

    def test_an_interval_that_is_not_one_is_a_module_error_not_an_assertion(self) -> None:
        with self.assertRaisesRegex(ModuleError, "interval 'often' is not"):
            lib.interval_seconds("often")

    def test_the_timers_slack_is_a_tenth_of_the_interval_but_at_most_fifteen_minutes(self) -> None:
        self.assertEqual(lib.jitter_seconds("30min"), 180)
        self.assertEqual(lib.jitter_seconds("1h"), 360)
        self.assertEqual(lib.jitter_seconds("1w"), 900)

    def test_wrong_options_are_named(self) -> None:
        for options, message in [
            ({"channel": "beta"}, "channel must be one of"),
            ({"mode": "ask"}, "mode must be one of"),
            ({"interval": "5min"}, "at least 30min"),
            ({"interval": "often"}, "interval must be"),
            ({"interval": 3}, "interval must be"),
            ({"chanel": "main"}, "unknown option"),
        ]:
            with self.subTest(options=options), self.assertRaisesRegex(ModuleError, message):
                lib.parse_settings(options)


class Systemd(FakeProcess):
    def __init__(self) -> None:
        super().__init__()
        self.enabled: set[str] = set()
        self.active: set[str] = set()
        self.answers = True

    def query(self, argv: Sequence[str], **kwargs: object) -> CommandResult:  # type: ignore[override]
        self.queries.append(tuple(argv))
        if tuple(argv[:2]) == ("systemctl", "--user") and argv[2] in ("is-enabled", "is-active"):
            members = self.enabled if argv[2] == "is-enabled" else self.active
            state = "enabled" if argv[2] == "is-enabled" else "active"
            return CommandResult(0, state + "\n", "") if argv[3] in members else CommandResult(1, "no\n", "")
        return CommandResult(127, "", "")

    def execute(self, argv: Sequence[str], **kwargs: object) -> None:  # type: ignore[override]
        self.executed.append((tuple(argv), None))
        if not self.answers:
            raise CommandError("Failed to connect to bus", 1)
        verb, *units = argv[2:]
        if verb == "enable":
            self.enabled.update(units)
        elif verb == "restart":
            self.active.update(units)
        elif verb == "disable":
            self.enabled.difference_update(units)
            self.active.difference_update(units)


class TimerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.systemd = Systemd()

    def module(self, **options: object) -> lib.AutoUpdate:
        return lib.AutoUpdate(
            self.home,
            self.systemd,
            options,
            checkout=Path("/opt/ubuntu-tweaks"),
            env={"XDG_STATE_HOME": str(self.root)},
        )

    units = property(lambda self: self.home / ".config/systemd/user")

    def test_install_makes_a_timer_that_runs_the_configured_update(self) -> None:
        module = self.module(channel="main", mode="notify", interval="6h")
        self.assertFalse(all(f.ok for f in module.findings()))
        module.apply()
        service = (self.units / "autoupdate.service").read_text()
        timer = (self.units / "autoupdate.timer").read_text()
        self.assertIn(
            "ExecStart=/opt/ubuntu-tweaks/modules/autoupdate/autoupdate run --channel main --mode notify --interval 6h",
            service,
        )
        self.assertIn("OnUnitActiveSec=6h", timer)
        self.assertIn("OnStartupSec=10min", timer)
        self.assertIn("RandomizedDelaySec=900s", timer)
        self.assertIn("WantedBy=timers.target", timer)
        self.assertEqual(self.systemd.enabled, {"autoupdate.timer"})
        self.assertEqual(self.systemd.active, {"autoupdate.timer"})
        self.assertTrue(all(f.ok for f in module.findings()), [f.line() for f in module.findings()])

    def test_the_service_has_a_start_timeout_so_a_stalled_fetch_cannot_stop_the_timer(self) -> None:
        self.assertIn("TimeoutStartSec=1h", self.module().units().service_text())

    def test_the_defaults_install_release_auto_apply_daily(self) -> None:
        self.module().apply()
        self.assertIn(
            "run --channel release --mode auto-apply --interval 1d", (self.units / "autoupdate.service").read_text()
        )
        self.assertIn("OnUnitActiveSec=1d", (self.units / "autoupdate.timer").read_text())

    def test_changing_the_mode_or_the_interval_is_drift_the_next_apply_fixes(self) -> None:
        self.module().apply()
        for options in ({"mode": "notify"}, {"interval": "weekly"}, {"channel": "main"}):
            with self.subTest(options=options):
                self.assertFalse(all(f.ok for f in self.module(**options).findings()))

    def test_the_off_channel_removes_the_timer_and_leaves_the_machine_clean(self) -> None:
        self.module().apply()
        off = self.module(channel="off")
        off.apply()
        self.assertFalse(list(self.units.glob("autoupdate.*")))
        self.assertEqual((self.systemd.enabled, self.systemd.active), (set(), set()))
        self.assertTrue(all(f.ok for f in off.findings()), [f.line() for f in off.findings()])
        off.apply()  # and again: nothing left to do
        self.assertEqual(off.plan(), [])

    def test_the_plan_lists_the_units_and_the_enable(self) -> None:
        plan = "\n".join(self.module().plan())
        self.assertIn("autoupdate.timer", plan)
        self.assertIn("systemctl --user enable autoupdate.timer", plan)

    def test_it_never_runs_anything_as_root(self) -> None:
        self.module().apply()
        self.assertFalse(any(call[0][0] == "sudo" for call in self.systemd.executed))

    def test_without_a_user_systemd_manager_it_needs_a_login_session(self) -> None:
        self.systemd.answers = False
        with self.assertRaisesRegex(NeedsManual, "desktop login session"):
            self.module().apply()

    def test_the_status_names_channel_mode_and_interval(self) -> None:
        (line,) = [f for f in self.module(interval="12h").findings() if f.subject == "updates"]
        self.assertIn("channel release, mode auto-apply, every 12h", line.detail)


class ManifestTests(unittest.TestCase):
    def test_the_module_is_on_by_default_user_level_and_last_in_the_pipeline(self) -> None:
        manifest = load_manifest(MODULE)
        self.assertTrue(manifest.enabled)
        self.assertFalse(manifest.source.root)
        self.assertEqual(manifest.order, 96)
        self.assertEqual(manifest.source.install, ("autoupdate", "install"))
        self.assertTrue(manifest.manual)
        self.assertEqual(manifest.deps.apt, ("git", "libnotify-bin"))


class RunCommandLine(Scratch):
    """The real ``autoupdate run`` against the scratch origin (``UBUNTU_TWEAKS_DIR`` points at the checkout)."""

    def setUp(self) -> None:
        super().setUp()
        binary = self.root / "bin"
        binary.mkdir()
        self.sent = self.root / "sent.txt"
        fake = binary / "notify-send"
        fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" >> {self.sent}\n")
        fake.chmod(0o755)
        self.environment = {
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "UBUNTU_TWEAKS_DIR": str(self.checkout),
            "XDG_STATE_HOME": str(self.state),
        }
        self.environment.pop("UBUNTU_TWEAK_MODULE_CONFIG", None)

    def run_script(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(MODULE / "autoupdate"), "run", *arguments],
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_dry_run_names_the_release(self) -> None:
        self.release("v1.1.0")
        result = self.run_script("--dry-run")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("would update to v1.1.0", result.stdout)

    def test_notify_mode_sends_one_notification(self) -> None:
        self.release("v1.1.0")
        result = self.run_script("--mode", "notify")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ubuntu-tweaks v1.1.0 is available", self.sent.read_text())

    def test_a_bad_channel_is_a_usage_error(self) -> None:
        self.assertEqual(self.run_script("--channel", "beta").returncode, 2)

    def test_a_bad_interval_is_a_usage_error(self) -> None:
        self.assertEqual(self.run_script("--interval", "5min").returncode, 2)
        self.assertEqual(self.run_script("--interval", "often").returncode, 2)

    def test_a_tick_with_the_timers_interval_that_comes_too_soon_does_nothing(self) -> None:
        self.release("v1.1.0")
        self.write_state(checked_at=(datetime.now().astimezone() - timedelta(hours=1)).isoformat())
        before = self.head()
        result = self.run_script("--interval", "1d", "--mode", "notify")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("the interval is 1d", result.stdout)
        self.assertFalse(self.sent.exists(), "nothing was announced")
        self.assertEqual(self.head(), before)

    def test_a_run_by_hand_without_an_interval_looks_at_once(self) -> None:
        self.release("v1.1.0")
        self.write_state(checked_at=datetime.now().astimezone().isoformat())
        result = self.run_script("--mode", "notify")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ubuntu-tweaks v1.1.0 is available", self.sent.read_text())


if __name__ == "__main__":
    unittest.main()
