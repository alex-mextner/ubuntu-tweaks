"""The x11-grab-guard shim and the module that installs it.

The shim runs for real, as ~/.local/bin/<name> would, first on PATH in front of stand-ins for the machine's programs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))
sys.path.insert(0, str(MODULE))

from x11_grab_guard_lib import NAMES, X11GrabGuard  # noqa: E402

from ubuntu_tweaks.module_script import NeedsManual  # noqa: E402

SHIM = MODULE / "x11-grab-shim.sh"
MARKERS = ("AGENT", "CLAUDECODE", "OMPCODE", "CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED")

# (program, arguments, refused to an agent on the owner's display)
CASES = [
    ("import", ["argparse"], True),
    ("import", ["-frame", "a.png"], True), # -frame takes no value: a.png is the file name and the capture is live
    ("import", ["-window", "root", "a.png"], False),
    ("import", ["-version"], False),
    ("xprop", [], True),
    ("xprop", ["WM_CLASS"], True),
    ("xprop", ["-root", "_NET_ACTIVE_WINDOW"], False),
    ("xprop", ["-id", "0x1", "WM_CLASS"], False),
    ("xwininfo", ["-tree"], True),
    ("xwininfo", ["-root", "-tree"], False),
    ("xwd", ["-out", "a.xwd"], True),
    ("xwd", ["-root", "-out", "a.xwd"], False),
    ("xkill", [], True),
    ("xkill", ["-id", "0x1"], False),
    ("xdotool", ["selectwindow"], True),
    ("xdotool", ["search", "--name", "Terminal"], False),
    ("slop", [], True),
    ("slop", ["--version"], False),
    ("scrot", ["-s", "a.png"], True),
    ("scrot", ["-us"], True),
    ("scrot", ["--select"], True),
    ("scrot", ["--sel"], True),
    ("scrot", ["-smode=edge"], True), # s takes the glued `mode=edge`; either it parses or scrot dies, never safe
    ("scrot", ["-us", "5", "shot.png"], True), # s was read before getopt stopped: the select still happens
    ("scrot", ["--silent", "-d", "5", "shot.png"], False),
    ("scrot", ["-fsmode=edge"], True), # f is a flag; s gets the glued rest; select again
    ("scrot", ["-us5"], True), # s takes the glued `5` (optional value), select still on
    ("scrot", ["-Fshots.png"], False),
    ("maim", ["-s"], True),
    ("maim", ["--hidecursor", "a.png"], False),
    ("gnome-screenshot", ["-a"], True),
    ("gnome-screenshot", ["--interactive"], True),
    ("gnome-screenshot", ["-f", "a.png"], False),
]


class Shim(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="x11 guard "))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.shims, self.real = self.root / "shims", self.root / "real"
        self.shims.mkdir()
        self.real.mkdir()
        for name in NAMES:
            shutil.copy(SHIM, self.shims / name)
            (self.shims / name).chmod(0o755)
            self.stand_in(self.real, name, "REAL")

    def stand_in(self, folder: Path, name: str, word: str) -> None:
        folder.mkdir(exist_ok=True)
        (folder / name).write_text(f'#!/bin/sh\nprintf "{word} %s" "${{0##*/}}"; printf " [%s]" "$@"; echo\n')
        (folder / name).chmod(0o755)

    def run_shim(self, name, arguments, *, path=None, **env):
        path = path or [self.shims, self.real, "/usr/bin", "/bin"]
        environment = {"PATH": os.pathsep.join(map(str, path)), "DISPLAY": ":0", **env}
        return subprocess.run(
            [name, *arguments], env=environment, capture_output=True, text=True, timeout=10, check=False
        )

    def test_an_agent_on_the_owners_display(self):
        for marker in (*MARKERS, "OPENCODE", "RIG_AGENT_ID"):
            for name, arguments, refused in CASES:
                done = self.run_shim(name, arguments, **{marker: "1"})
                with self.subTest(marker=marker, name=name, arguments=arguments):
                    if refused:
                        self.assertEqual((done.returncode, done.stdout), (126, ""), done.stderr)
                        self.assertIn("x11-grab-guard", done.stderr)
                    else:
                        self.assertEqual(done.returncode, 0, done.stderr)
                        self.assertTrue(done.stdout.startswith(f"REAL {name}"), done.stdout)

    def test_the_owners_own_terminal_gets_the_real_program_with_its_arguments(self):
        for name, arguments, _ in CASES:
            done = self.run_shim(name, arguments)
            expected = f"REAL {name}" + "".join(f" [{a}]" for a in arguments or [""]) + "\n"
            self.assertEqual((done.returncode, done.stdout), (0, expected), done.stderr)

    def test_the_next_program_on_path_is_the_one_run(self):
        local = self.root / "local"
        self.stand_in(local, "import", "LOCAL")
        done = self.run_shim("import", ["-version"], path=[self.shims, local, self.real, "/bin"])
        self.assertEqual(done.stdout, "LOCAL import [-version]\n", done.stderr)
        (self.real / "slop").unlink()
        done = self.run_shim("slop", ["--version"], path=[self.shims, self.real])
        self.assertEqual((done.returncode, done.stderr), (127, "slop: not found\n"))

    def test_an_agent_on_a_private_display_or_none_is_let_through_except_for_the_shell_screenshot(self):
        for display in ("", ":20", ":99", ":99.0", ":104"):
            for name, arguments, refused in CASES:
                done = self.run_shim(name, arguments, AGENT="1", DISPLAY=display)
                with self.subTest(display=display, name=name, arguments=arguments):
                    self.assertEqual(done.returncode, 126 if refused and name == "gnome-screenshot" else 0, done.stderr)
        for display in (":1", ":2.0", "localhost:10.0"):
            self.assertEqual(self.run_shim("xprop", [], AGENT="1", DISPLAY=display).returncode, 126, display)

    def test_a_display_argument_wins_over_the_variable(self):
        owners = (
            ("xwininfo", ["-display", ":0", "-tree"]),
            ("import", ["-display", ":0", "a.png"]),
            ("scrot", ["-D", ":0", "-s"]),
            ("scrot", ["--display=:0", "-s"]),
            ("maim", ["-x", ":0", "-s"]),
            ("slop", ["--xdisplay=:0"]),
            ("xprop", ["-d", ":0"]),
            ("xkill", ["-d", ":0"]),
            ("maim", ["-sx", ":0"]),
            ("scrot", ["--disp=:0", "-s"]),
            ("scrot", ["--di", ":0", "-s"]),
            ("scrot", ["-uD", ":0", "-s"]),
            ("slop", ["-Dx", ":0"]), # D is a flag, x is the group's last letter: it takes the next argument
            ("maim", ["-Bx", ":0", "-s"]), # the same: B is a flag, x names the display, s selects
            ("xkill", ["-disp", ":0"]), # xkill dispatches on the second letter: any -d… takes the NEXT argument
            ("xkill", ["-d:99", ":0"]), # the glued word is not the display; the one after it is
            ("scrot", ["--select", "--display", ":0", "a.png"]), # a long flag never eats the option after it
            ("maim", ["--select", "-x", ":0"]), # the same for cxxopts
            ("import", ["-silent", "-display", ":0", "a.png"]), # an option that takes no value swallows nothing
        )
        for name, arguments in owners:
            for display in ("", ":99"):
                done = self.run_shim(name, arguments, AGENT="1", DISPLAY=display)
                self.assertEqual(done.returncode, 126, (name, arguments, display))
        for name, arguments in (
            ("xprop", ["-display", ":99"]),
            ("maim", ["-x:99", "-s"]),
            ("scrot", ["-s", "-F/tmp/Diagram.png"]),  # the D belongs to a file name, not to -D
            ("scrot", ["-s", "--", "-D:0"]),
        ):
            done = self.run_shim(name, arguments, AGENT="1", DISPLAY=":99")
            self.assertEqual(done.returncode, 0, (name, arguments, done.stderr))
        on_the_owners_display = (
            ("scrot", ["-s", "-Fshot-D:99.png"]),
            ("xwininfo", ["-display", "", "-tree"]),  # an empty name opens $DISPLAY
            ("scrot", ["--display=", "-s"]),
            ("import", ["--", "-display", ":99", "a.png"]),  # import captures at `--`, before it reads -display
            ("slop", ["-fx:99"]),  # that x is in the format string
            ("maim", ["-x", ":99", "-sx", "", "-s"]),  # an empty -x name reopens $DISPLAY, maim keeps the last value
            ("slop", ["-x:99", "-Dx", ""]),
            ("import", ["-display", "", "--", "-display", ":99", "a.png"]),  # the capture at `--` uses $DISPLAY
            ("import", ["shot.png", "-display", ":99"]),  # import captures at every file name, where it stands
            ("import", ["a.png", "-window", "root", "b.png"]),  # the capture at a.png happens before -window is read
            ("scrot", ["-s", "-F", "-D:99"]),  # getopt gives -F the value: it is the font, and -D is never read
            ("slop", ["-f", "-x:99"]),  # the same: -f takes "-x:99" as its format string
        )
        for name, arguments in on_the_owners_display:
            done = self.run_shim(name, arguments, AGENT="1", DISPLAY=":0")
            self.assertEqual(done.returncode, 126, (name, arguments))

    def test_python_read_by_a_shell_never_reaches_the_real_import(self):
        script = self.root / "server-run"
        script.write_text("#!/usr/bin/env python3\nimport argparse\nimport os\n")
        done = self.run_shim("bash", [str(script)], AGENT="1")
        self.assertNotIn("REAL", done.stdout)
        self.assertEqual(done.stderr.count("takes the owner's pointer"), 2, done.stderr)


class Install(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home, self.real, self.brew = self.root / "home", self.root / "real", self.root / "brew"
        self.bin = self.home / ".local/bin"
        for folder, name in ((self.real, "import"), (self.real, "xprop"), (self.brew, "maim")):
            folder.mkdir(exist_ok=True)
            (folder / name).write_text("#!/bin/sh\n")

    def module(self):
        return X11GrabGuard(self.home, (self.real, self.brew))

    def unmet(self):
        return [finding.subject for finding in self.module().findings() if not finding.ok]

    def test_only_programs_the_machine_has_get_a_shim(self):
        self.module().apply()
        self.assertEqual(sorted(os.listdir(self.bin)), ["import", "maim", "xprop"])
        self.assertEqual(self.unmet(), [])
        self.assertEqual(self.module().plan(), [])
        self.assertEqual((self.bin / "import").read_bytes(), SHIM.read_bytes())
        self.assertTrue(os.access(self.bin / "import", os.X_OK))
        (self.real / "scrot").write_text("#!/bin/sh\n")  # installed later: drift, then one more shim
        self.assertEqual(self.unmet(), ["~/.local/bin/scrot"])

    def test_the_shim_of_a_removed_program_is_removed(self):
        self.module().apply()
        (self.brew / "maim").unlink()
        self.assertEqual(self.unmet(), ["~/.local/bin/maim"])
        self.assertIn("remove ~/.local/bin/maim", "\n".join(self.module().plan()))
        self.module().apply()
        self.assertFalse((self.bin / "maim").exists())
        self.assertEqual(self.unmet(), [])

    def test_an_older_shim_is_replaced_and_a_foreign_file_is_left_alone(self):
        self.bin.mkdir(parents=True)
        (self.bin / "xprop").write_text("#!/bin/sh\n# x11-grab-guard (ubuntu-tweaks): an older one\n")
        (self.bin / "import").write_text("#!/bin/sh\necho mine\n")
        with self.assertRaises(NeedsManual):
            self.module().apply()
        self.assertEqual((self.bin / "import").read_text(), "#!/bin/sh\necho mine\n")
        self.assertEqual((self.bin / "xprop").read_bytes(), SHIM.read_bytes())
        [left] = [f for f in self.module().findings() if not f.ok]
        self.assertTrue(left.manual)

    def test_switching_the_module_off_removes_its_shims_and_nothing_else(self):
        self.module().apply()
        (self.bin / "xkill").write_text("#!/bin/sh\necho mine\n")
        self.assertEqual(
            [f.subject for f in self.module().retired_findings() if not f.ok],
            ["~/.local/bin/import is absent", "~/.local/bin/xprop is absent", "~/.local/bin/maim is absent"],
        )
        self.module().retire()
        self.assertEqual(os.listdir(self.bin), ["xkill"])
        self.assertEqual([f for f in self.module().retired_findings() if not f.ok], [])
        self.assertEqual(self.module().retire_plan(), [])

    def test_the_manifest_declares_the_retirement_without_which_the_engine_leaves_the_shims(self):
        source = tomllib.loads((MODULE / "module.toml").read_text())["source"]
        self.assertEqual(
            [source.get(key) for key in ("retire", "retire_check", "retire_preview")],
            [f"x11-grab-guard {verb}" for verb in ("retire", "retire-check", "retire-plan")],
        )

    def test_the_manifest_claims_exactly_the_files_the_module_can_write(self):
        manifest = tomllib.loads((MODULE / "module.toml").read_text())
        claimed = [match for entry in manifest["coverage"] for match in entry["match"]]
        self.assertEqual(sorted(claimed), sorted(f"file:~/.local/bin/{name}" for name in NAMES))


if __name__ == "__main__":
    unittest.main()
