"""privacy-crash-reporting against a fake `systemctl` on PATH and a scratch /etc (no real systemd, no root)."""

import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
SCRIPT = MODULE / "privacy-crash-reporting"
sys.path.insert(0, str(MODULE.parents[1]))
sys.dont_write_bytecode = True

from ubuntu_tweaks.manifest import load_manifest  # noqa: E402
from ubuntu_tweaks.module_script import main  # noqa: E402
from ubuntu_tweaks.process import CommandResult, FakeProcess  # noqa: E402

# A stateful fake: STATE_FILE is JSON {unit: [enabled-word, active-word]}; absent unit = unknown to systemd.
FAKE_SYSTEMCTL = r"""#!/usr/bin/python3
import json, os, sys
path = os.environ["FAKE_SYSTEMD"]
state = json.load(open(path))
log = open(path + ".log", "a")
log.write(" ".join(sys.argv[1:]) + "\n")
cmd, units = sys.argv[1], sys.argv[2:]
if cmd == "is-enabled":
    entry = state.get(units[0])
    if entry is None:
        sys.stderr.write(f"Failed to get unit file state for {units[0]}: No such file or directory\n")
        sys.exit(1)
    print(entry[0]); sys.exit(0 if entry[0] in ("enabled", "static") else 1)
if cmd == "is-active":
    entry = state.get(units[0])
    word = entry[1] if entry else "inactive"
    print(word); sys.exit(0 if word == "active" else 3)
if cmd == "disable" and units[0] == "--now":
    for unit in units[1:]:
        if unit in state:
            state[unit] = ["static" if state[unit][0] == "static" else "disabled", "inactive"]
    json.dump(state, open(path, "w")); sys.exit(0)
if cmd == "mask":
    for unit in units:
        if unit in state:
            state[unit] = ["masked", state[unit][1]]
    json.dump(state, open(path, "w")); sys.exit(0)
if cmd == "stop":
    for unit in units:
        if unit in state:
            state[unit] = [state[unit][0], "inactive"]
    json.dump(state, open(path, "w")); sys.exit(0)
sys.exit(64)
"""


def load_script():
    loader = importlib.machinery.SourceFileLoader("privacy_crash_reporting_script", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def answers(enabled: CommandResult, active: CommandResult) -> FakeProcess:
    responses = {}
    for unit in ("whoopsie.path", "whoopsie.service"):
        responses[("systemctl", "is-enabled", unit)] = enabled
        responses[("systemctl", "is-active", unit)] = active
    return FakeProcess(responses)


class SystemctlAnswerTests(unittest.TestCase):
    """What the module concludes from systemctl's real answers, including the failed queries."""

    def run_check(self, process: FakeProcess) -> tuple[int, str, str]:
        script = load_script()
        module = script.CrashReporting(process, Path("/nonexistent"), apport=False)
        out, err = io.StringIO(), io.StringIO()
        return main(module, ["check"], out=out, err=err), out.getvalue(), err.getvalue()

    def test_not_found_with_exit_4_is_an_absent_unit_and_satisfied(self) -> None:
        process = answers(CommandResult(4, "not-found\n", ""), CommandResult(3, "inactive\n", ""))

        self.assertEqual(self.run_check(process), (0, "", ""))

    def test_a_failed_is_enabled_query_is_an_error_not_a_pass(self) -> None:
        for failed in (
            CommandResult(1, "", "Access denied"),
            CommandResult(124, "", "systemctl: timed out after 60 s"),
            CommandResult(127, "", "systemctl: command not found"),
        ):
            with self.subTest(failed.returncode):
                status, out, err = self.run_check(answers(failed, CommandResult(3, "inactive\n", "")))
                self.assertEqual(status, 1)
                self.assertEqual(out, "")
                self.assertIn("systemctl is-enabled whoopsie.path", err)

    def test_a_failed_is_active_query_is_an_error_not_a_pass(self) -> None:
        status, _, err = self.run_check(
            answers(CommandResult(0, "disabled\n", ""), CommandResult(1, "", "Access denied"))
        )

        self.assertEqual(status, 1)
        self.assertIn("systemctl is-active whoopsie.path: exit 1: Access denied", err)

    def test_an_enabled_word_is_drift_and_a_running_word_too(self) -> None:
        for enabled, active in (
            ("enabled-runtime", "inactive"),
            ("disabled", "activating"),
            ("masked", "active"),
        ):
            with self.subTest(enabled=enabled, active=active):
                status, out, _ = self.run_check(
                    answers(CommandResult(0, enabled + "\n", ""), CommandResult(0, active + "\n", ""))
                )
                self.assertEqual(status, 3)
                self.assertIn("whoopsie.path", out)


    def test_disabled_static_and_indirect_are_drift_because_only_a_mask_survives_a_wants(self) -> None:
        for word in ("disabled", "static", "indirect", "generated", "transient"):
            with self.subTest(word):
                status, out, _ = self.run_check(
                    answers(CommandResult(1, word + "\n", ""), CommandResult(3, "inactive\n", ""))
                )
                self.assertEqual(status, 3)
                self.assertIn("whoopsie.path is masked", out)
                self.assertIn(word, out)

    def test_a_persistent_mask_that_is_not_running_is_satisfied(self) -> None:
        process = answers(CommandResult(1, "masked\n", ""), CommandResult(3, "inactive\n", ""))

        self.assertEqual(self.run_check(process), (0, "", ""))


class RuntimeEnablementTests(unittest.TestCase):
    """`disable --now` does not clear an enablement under /run; the module removes it with `disable --runtime`."""

    def test_a_runtime_enabled_unit_gets_the_second_command(self) -> None:
        script = load_script()
        states = {"whoopsie.path": ["enabled-runtime", "enabled-runtime"], "whoopsie.service": ["masked"]}

        class Fake(FakeProcess):
            def query(self, argv, **kwargs):
                unit = argv[-1]
                if argv[1] == "is-enabled":
                    word = states[unit][0]
                    return CommandResult(0 if word != "disabled" else 1, word + "\n", "")
                return CommandResult(3, "inactive\n", "")

            def execute(self, argv, **kwargs):
                super().execute(argv, **kwargs)
                if argv[2:] == ["--runtime", "whoopsie.path"]:
                    states["whoopsie.path"] = ["disabled"]

        process = Fake()
        module = script.CrashReporting(process, Path("/nonexistent"), apport=False)

        self.assertEqual(
            module.plan(),
            [
                "systemctl disable --now whoopsie.path",
                "systemctl disable --runtime whoopsie.path",
                "systemctl mask whoopsie.path",
            ],
        )
        module.apply()

        self.assertEqual(
            [argv for argv, _ in process.executed],
            [
                ("systemctl", "disable", "--now", "whoopsie.path"),
                ("systemctl", "disable", "--runtime", "whoopsie.path"),
                ("systemctl", "mask", "whoopsie.path"),
            ],
        )


class RuntimeMaskTests(unittest.TestCase):
    def test_a_runtime_mask_over_a_persistent_enablement_is_unmasked_before_the_disable(self) -> None:
        script = load_script()
        states = {"whoopsie.path": "masked-runtime", "whoopsie.service": "masked"}

        class Fake(FakeProcess):
            def query(self, argv, **kwargs):
                if argv[1] == "is-enabled":
                    return CommandResult(1, states[argv[-1]] + "\n", "")
                return CommandResult(3, "inactive\n", "")

            def execute(self, argv, **kwargs):
                super().execute(argv, **kwargs)
                if argv[1] == "disable" and states["whoopsie.path"] == "disabled-after-unmask":
                    states["whoopsie.path"] = "disabled"
                if argv[1] == "unmask":
                    states["whoopsie.path"] = "disabled-after-unmask"

        process = Fake()
        module = script.CrashReporting(process, Path("/nonexistent"), apport=False)

        self.assertEqual(
            module.plan(),
            [
                "systemctl unmask --runtime whoopsie.path",
                "systemctl disable --now whoopsie.path",
                "systemctl mask whoopsie.path",
            ],
        )

    def test_check_reports_drift_for_masked_runtime(self) -> None:
        script = load_script()
        process = answers(CommandResult(1, "masked-runtime\n", ""), CommandResult(3, "inactive\n", ""))
        module = script.CrashReporting(process, Path("/nonexistent"), apport=False)
        out, err = io.StringIO(), io.StringIO()

        self.assertEqual(main(module, ["check"], out=out, err=err), 3)


class AliasTests(unittest.TestCase):
    def test_an_alias_is_an_error_not_a_pass(self) -> None:
        script = load_script()
        process = answers(CommandResult(0, "alias\n", ""), CommandResult(3, "inactive\n", ""))
        module = script.CrashReporting(process, Path("/nonexistent"), apport=False)
        out, err = io.StringIO(), io.StringIO()

        self.assertEqual(main(module, ["check"], out=out, err=err), 1)
        self.assertIn("alias", err.getvalue())


class CrashReportingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        (self.tmp / "bin").mkdir()
        fake = self.tmp / "bin/systemctl"
        fake.write_text(FAKE_SYSTEMCTL)
        fake.chmod(0o755)
        self.state = self.tmp / "systemd.json"
        self.root = self.tmp / "root"
        (self.root / "etc/default").mkdir(parents=True)
        self.apport = self.root / "etc/default/apport"
        self.apport.write_text("# apport\nenabled=1\n")

    def set_units(self, **units: list[str]) -> None:
        self.state.write_text(json.dumps({name.replace("_", ".", 1): value for name, value in units.items()}))

    def run_module(self, command: str, options: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(
            os.environ,
            PATH=f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
            FAKE_SYSTEMD=str(self.state),
            PRIVACY_CRASH_REPORTING_ROOT=str(self.root),
        )
        env.pop("UBUNTU_TWEAK_MODULE_CONFIG", None)
        if options is not None:
            env["UBUNTU_TWEAK_MODULE_CONFIG"] = json.dumps(options)
        return subprocess.run([sys.executable, "-B", str(SCRIPT), command], env=env, capture_output=True, text=True)

    def calls(self) -> list[str]:
        log = Path(str(self.state) + ".log")
        mutating = ("disable", "mask", "unmask", "stop")
        return [line for line in log.read_text().splitlines() if line.startswith(mutating)] if log.exists() else []

    def test_the_manifest_is_off_by_default_and_root(self) -> None:
        manifest = load_manifest(MODULE)
        self.assertFalse(manifest.enabled)
        self.assertTrue(manifest.source.root)

    def test_the_path_unit_enabled_is_drift_and_plan_names_the_exact_command(self) -> None:
        self.set_units(whoopsie_path=["enabled", "inactive"], whoopsie_service=["static", "inactive"])

        check = self.run_module("check")
        plan = self.run_module("plan")

        self.assertEqual(check.returncode, 3)
        self.assertIn("whoopsie.path is masked", check.stdout)
        self.assertEqual(
            plan.stdout.splitlines(),
            [
                "systemctl disable --now whoopsie.path",
                "systemctl mask whoopsie.path",
                "systemctl mask whoopsie.service",
            ],
        )

    def test_install_disables_stops_and_masks_then_check_passes_and_a_second_install_does_nothing(self) -> None:
        self.set_units(whoopsie_path=["enabled", "active"], whoopsie_service=["static", "active"])

        self.assertEqual(self.run_module("install").returncode, 0)
        self.assertEqual(self.run_module("check").returncode, 0)
        self.assertEqual(self.run_module("install").returncode, 0)

        self.assertEqual(
            self.calls(),
            [
                "disable --now whoopsie.path",
                "mask whoopsie.path",
                "disable --now whoopsie.service",
                "mask whoopsie.service",
            ],
        )

    def test_an_absent_unit_and_a_masked_inactive_unit_are_satisfied(self) -> None:
        self.set_units()
        self.assertEqual(self.run_module("check").returncode, 0)
        self.set_units(whoopsie_path=["masked", "inactive"], whoopsie_service=["masked", "inactive"])
        self.assertEqual(self.run_module("check").returncode, 0)
        self.assertEqual(self.run_module("plan").stdout, "")

    def test_a_disabled_unit_is_masked_without_a_disable(self) -> None:
        """The 196 gap: apport-autoreport.service Wants= whoopsie.path, and a disabled unit can still be pulled in."""
        self.set_units(whoopsie_path=["disabled", "inactive"], whoopsie_service=["static", "inactive"])

        self.assertEqual(self.run_module("check").returncode, 3)
        self.assertEqual(
            self.run_module("plan").stdout.splitlines(), ["systemctl mask whoopsie.path", "systemctl mask whoopsie.service"]
        )
        self.assertEqual(self.run_module("install").returncode, 0)
        self.assertEqual(self.calls(), ["mask whoopsie.path", "mask whoopsie.service"])
        self.assertEqual(self.run_module("check").returncode, 0)

    def test_a_running_service_is_drift_even_when_masked_and_is_stopped_without_a_second_mask(self) -> None:
        self.set_units(whoopsie_path=["masked", "inactive"], whoopsie_service=["masked", "active"])

        self.assertEqual(self.run_module("check").returncode, 3)
        self.assertEqual(self.run_module("plan").stdout.splitlines(), ["systemctl stop whoopsie.service"])
        self.assertEqual(self.run_module("install").returncode, 0)
        self.assertEqual(self.calls(), ["stop whoopsie.service"])
        self.assertEqual(self.run_module("check").returncode, 0)

    def test_a_manual_unmask_is_drift_again(self) -> None:
        self.set_units(whoopsie_path=["masked", "inactive"], whoopsie_service=["masked", "inactive"])
        self.assertEqual(self.run_module("check").returncode, 0)
        self.set_units(whoopsie_path=["disabled", "inactive"], whoopsie_service=["masked", "inactive"])

        self.assertEqual(self.run_module("check").returncode, 3)
        self.assertIn("whoopsie.path is masked", self.run_module("check").stdout)

    def test_apport_is_left_alone_unless_the_option_is_on(self) -> None:
        self.set_units()

        self.assertEqual(self.run_module("check").returncode, 0)
        self.run_module("install")

        self.assertEqual(self.apport.read_text(), "# apport\nenabled=1\n")

    def test_the_apport_option_sets_enabled_0_keeping_comments_and_other_lines(self) -> None:
        self.set_units()
        self.apport.write_text("# keep me\nenabled=1\nother=2\n")
        options = {"apport": True}

        self.assertEqual(self.run_module("check", options).returncode, 3)
        plan = self.run_module("plan", options).stdout
        self.assertIn("-enabled=1", plan)
        self.assertIn("+enabled=0", plan)
        self.assertEqual(self.run_module("install", options).returncode, 0)

        self.assertEqual(self.apport.read_text(), "# keep me\nenabled=0\nother=2\n")
        self.assertEqual(self.run_module("check", options).returncode, 0)
        self.assertEqual(self.apport.stat().st_mode & 0o777, 0o644)

    def test_a_missing_apport_file_gets_the_line_when_the_option_is_on(self) -> None:
        self.set_units()
        self.apport.unlink()

        self.assertEqual(self.run_module("install", {"apport": True}).returncode, 0)

        self.assertEqual(self.apport.read_text(), "enabled=0\n")

    def test_a_wrong_option_is_refused(self) -> None:
        self.assertEqual(self.run_module("check", {"apport": "yes"}).returncode, 1)
        self.assertEqual(self.run_module("check", {"nope": 1}).returncode, 1)


if __name__ == "__main__":
    unittest.main()
