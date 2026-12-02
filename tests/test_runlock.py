"""runlock: the lock between two ``apply --commit`` runs, and its wiring into ``reconcile.apply``."""

import contextlib
import fcntl
import io
import os
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.util import TempDirCase

try:
    from tests.actions_scenario import Scenario
    from ubuntu_tweaks import planners, reconcile, runlock
    from ubuntu_tweaks.actions import Action, Phase
    from ubuntu_tweaks.errors import ExitCode
except ImportError as error:  # pragma: no cover - PyGObject is a distro package
    raise unittest.SkipTest(f"PyGObject unavailable: {error}") from error


def is_locked_elsewhere(path: Path) -> bool:
    """Whether another descriptor cannot take the lock now (a probe that never keeps it)."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


class HeldTests(TempDirCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = self.tmp / "state/ubuntu-tweaks" / runlock.LOCK_NAME
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop(runlock.HELD_ENV, None)

    def test_the_lock_is_held_inside_the_block_and_free_after_it(self) -> None:
        with runlock.held(self.path):
            self.assertTrue(is_locked_elsewhere(self.path))
        self.assertFalse(is_locked_elsewhere(self.path))

    def test_the_lock_is_free_after_a_run_that_was_interrupted(self) -> None:
        with self.assertRaises(KeyboardInterrupt), runlock.held(self.path):
            raise KeyboardInterrupt
        self.assertFalse(is_locked_elsewhere(self.path))

    def test_a_second_holder_is_refused_at_once_and_says_so(self) -> None:
        with runlock.held(self.path):
            os.environ.pop(runlock.HELD_ENV)  # this block plays another process: it has no claim on the lock
            with self.assertRaisesRegex(runlock.Busy, "another ubuntu-tweak apply is running"):
                with runlock.held(self.path):
                    self.fail("two holders at once")
            os.environ[runlock.HELD_ENV] = str(self.path)
        self.assertEqual(runlock.Busy.exit_code, ExitCode.INTERNAL)

    def test_a_child_that_spells_the_lock_path_differently_is_still_covered(self) -> None:
        # a HOME seen through a symlink, a stray `.` component: the same file, so the same lock
        alias = self.tmp / "alias"
        alias.symlink_to(self.path.parent.parent)
        with runlock.held(self.path):
            with runlock.held(alias / "ubuntu-tweaks" / "." / runlock.LOCK_NAME):
                self.assertTrue(is_locked_elsewhere(self.path))

    def test_the_state_directory_is_made_and_the_file_is_private(self) -> None:
        with runlock.held(self.path):
            pass
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_a_blocking_holder_waits_for_the_one_that_has_it(self) -> None:
        released = threading.Event()
        taken = threading.Event()

        def hold() -> None:
            with runlock.held(self.path):
                taken.set()
                released.wait(5)

        # a thread has its own descriptor, so its flock conflicts with ours exactly like another process
        thread = threading.Thread(target=hold)
        thread.start()
        self.assertTrue(taken.wait(5))
        os.environ.pop(
            runlock.HELD_ENV, None
        )  # the thread's claim is process-wide here; a real waiter is another process
        threading.Timer(0.2, released.set).start()
        try:
            with runlock.held(self.path, blocking=True):
                self.assertTrue(released.is_set(), "it waited until the holder let go")
        finally:
            released.set()
            thread.join()

    def test_a_child_of_the_holder_goes_on_without_the_lock_it_cannot_take(self) -> None:
        with runlock.held(self.path):
            # what the child process sees: the lock busy and the holder's variable in its environment
            with runlock.held(self.path):
                self.assertTrue(is_locked_elsewhere(self.path))
            self.assertTrue(is_locked_elsewhere(self.path), "the child's exit does not release the parent's lock")
        self.assertFalse(is_locked_elsewhere(self.path))

    def test_the_variable_is_set_while_held_and_restored_after(self) -> None:
        with runlock.held(self.path):
            self.assertEqual(os.environ[runlock.HELD_ENV], str(self.path))
        self.assertNotIn(runlock.HELD_ENV, os.environ)

    def test_a_variable_that_names_another_lock_covers_nothing(self) -> None:
        other = self.tmp / "other.lock"
        with runlock.held(self.path):
            os.environ[runlock.HELD_ENV] = str(other)
            with self.assertRaises(runlock.Busy), runlock.held(self.path):
                pass

    def test_a_stale_variable_does_not_skip_a_lock_nobody_holds(self) -> None:
        os.environ[runlock.HELD_ENV] = str(self.path)
        with runlock.held(self.path):
            self.assertTrue(is_locked_elsewhere(self.path), "the parent is gone: this process holds it itself")
        self.assertEqual(os.environ[runlock.HELD_ENV], str(self.path), "the earlier value comes back")

    def test_a_blocking_child_of_the_holder_does_not_wait_for_its_own_parent(self) -> None:
        with runlock.held(self.path), runlock.held(self.path, blocking=True):
            pass


class RecordingAction(Action):
    """An action that notes whether the lock was held while it ran."""

    kind = "set-key"
    phase = Phase.SETTINGS_MODULE

    def __init__(self, path: Path, seen: list[bool]) -> None:
        self._path = path
        self._seen = seen
        self._done = False

    def describe(self) -> str:
        return "record the lock"

    def check(self) -> bool:
        return self._done

    def run(self) -> None:
        self._seen.append(is_locked_elsewhere(self._path))
        self._done = True


class ApplyCommitTests(Scenario):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(mock.patch.object(planners, "discover_planners", return_value=[]))
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop(runlock.HELD_ENV, None)
        self.path = Path(os.environ["XDG_STATE_HOME"]) / "ubuntu-tweaks" / runlock.LOCK_NAME
        self.seen: list[bool] = []

    def commit(self) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            return reconcile.apply(
                self.context(),
                commit=True,
                no_sudo=True,
                extra_actions=[RecordingAction(self.path, self.seen)],
                backend_factory=lambda _ctx: self.backend(),
            )

    def test_a_commit_holds_the_lock_while_it_runs_and_frees_it_after(self) -> None:
        self.assertEqual(self.commit(), 0)
        self.assertEqual(self.seen, [True])
        self.assertFalse(is_locked_elsewhere(self.path))

    def test_a_commit_while_another_apply_runs_changes_nothing_and_says_so(self) -> None:
        with runlock.held(self.path), mock.patch.dict(os.environ):
            os.environ.pop(runlock.HELD_ENV)  # another process: it has no claim on the lock
            with self.assertRaisesRegex(runlock.Busy, "another ubuntu-tweak apply is running"):
                self.commit()
        self.assertEqual(self.seen, [], "no action ran")

    def test_a_preview_never_takes_the_lock(self) -> None:
        with runlock.held(self.path), mock.patch.dict(os.environ), contextlib.redirect_stdout(io.StringIO()):
            os.environ.pop(runlock.HELD_ENV)
            code = reconcile.apply(
                self.context(), commit=False, no_sudo=True, backend_factory=lambda _ctx: self.backend()
            )
        self.assertEqual(code, 0)

    def test_the_child_apply_of_a_holder_runs_under_its_parents_lock(self) -> None:
        with runlock.held(self.path):
            self.assertEqual(self.commit(), 0)
            self.assertEqual(self.seen, [True])
            self.assertTrue(is_locked_elsewhere(self.path), "the parent still holds it")


if __name__ == "__main__":
    unittest.main()
