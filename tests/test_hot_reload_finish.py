"""The shell-hot-reload finish step: done once the host owns its name on the session bus."""

import importlib.machinery
import importlib.util
import io
import sys
import unittest
from contextlib import redirect_stdout

from ubuntu_tweaks.context import REPO_ROOT
from ubuntu_tweaks.manifest import load_manifest

SCRIPT = REPO_ROOT / "modules/shell-hot-reload/finish"


def load_script():
    loader = importlib.machinery.SourceFileLoader("hot_reload_finish", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    loader.exec_module(module)
    return module


finish = load_script()


class FakeBus:
    def __init__(self, code: int, text: str) -> None:
        self.answer = (code, text)
        self.calls: list[list[str]] = []

    def capture(self, argv, env):
        self.calls.append(list(argv))
        return self.answer


class CheckTests(unittest.TestCase):
    def check(self, bus: FakeBus) -> tuple[int, str]:
        with redirect_stdout(io.StringIO()) as out:
            code = finish.check(bus, {})
        return code, out.getvalue()

    def test_a_name_with_an_owner_is_done_and_the_session_bus_is_asked_for_the_hosts_name(self) -> None:
        bus = FakeBus(0, "(true,)")
        self.assertEqual(self.check(bus)[0], 0)
        self.assertIn("--session", bus.calls[0])
        self.assertEqual(bus.calls[0][-1], "org.ubuntu_tweaks.ShellHotReload")

    def test_a_name_without_an_owner_asks_for_the_login(self) -> None:
        code, text = self.check(FakeBus(0, "(false,)"))
        self.assertEqual(code, 1)
        self.assertIn("log out and back in", text)

    def test_no_session_bus_says_where_to_run_it(self) -> None:
        code, text = self.check(FakeBus(1, "Cannot autolaunch D-Bus"))
        self.assertEqual(code, 1)
        self.assertIn("desktop session", text)

    def test_unknown_arguments_are_a_usage_error(self) -> None:
        self.assertEqual(finish.main(["run"]), 2)


class ManifestTests(unittest.TestCase):
    def test_the_module_declares_one_step_after_apply_with_nothing_to_run(self) -> None:
        (step,) = load_manifest(REPO_ROOT / "modules/shell-hot-reload").finish
        self.assertEqual((step.id, step.requires, step.run, step.prepare), ("hot-reload-login", ("apply",), (), ()))


if __name__ == "__main__":
    unittest.main()
