"""ghostty-icons module against a scratch home: copies the prefix's icons, refreshes the cache, sees drift, is idempotent."""

import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))
sys.path.insert(0, str(MODULE))
sys.dont_write_bytecode = True

import ghostty_icons_lib as lib  # noqa: E402

from ubuntu_tweaks.manifest import load_manifest  # noqa: E402
from ubuntu_tweaks.module_script import EXIT_DRIFT, EXIT_OK, ModuleError, main  # noqa: E402
from ubuntu_tweaks.process import FakeProcess  # noqa: E402

SIZES = ("16x16", "16x16@2", "128x128", "256x256", "1024x1024")
NAME = "com.mitchellh.ghostty"
REAL_TOOL = shutil.which("gtk-update-icon-cache")
GI_PYTHON = "/usr/bin/python3"  # the distro interpreter carries PyGObject; the one on PATH may not
PROBE = """
import sys, gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gtk
theme = Gtk.IconTheme()
theme.set_search_path(sys.argv[1:])
theme.set_theme_name("hicolor")
print(theme.has_icon("com.mitchellh.ghostty"))
"""


def png(size):
    return b"\x89PNG\r\n\x1a\n" + size.encode()


class GhosttyIcons(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home/alice"
        self.prefix = self.home / ".local/opt/ghostty"
        self.theme = self.home / ".local/share/icons/hicolor"
        self.executed = []

        def effects(argv, _input):
            self.executed.append(argv)
            if argv[0] == "gtk-update-icon-cache":  # what the real tool leaves: a cache that lists every icon name
                theme = Path(argv[-1])
                names = {p.stem for p in theme.glob("*/apps/*")} | {str(p.relative_to(theme)) for p in theme.glob("*/apps")}
                (theme / "icon-theme.cache").write_bytes(b"GTKCACHE" + "\0".join(sorted(names)).encode())

        self.process = FakeProcess(effects=effects)

    def install_prefix(self, sizes=SIZES):
        for size in sizes:
            target = self.prefix / "usr/share/icons/hicolor" / size / "apps" / f"{NAME}.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(png(size))

    def module(self):
        return lib.GhosttyIcons(self.home, self.prefix, self.process)

    def with_cache(self):
        """A theme that already has a cache (the tool's stand-in writes one), as a machine whose apps keep one has."""
        self.theme.mkdir(parents=True, exist_ok=True)
        (self.theme / "icon-theme.cache").write_bytes(b"GTKCACHE")
        old = time.time() - 3600
        os.utime(self.theme / "icon-theme.cache", (old, old))

    def unmet(self):
        return [f.line() for f in self.module().findings() if not f.ok]

    def test_no_user_level_ghostty_means_nothing_to_do_and_nothing_is_created(self):
        self.assertEqual(self.unmet(), [])
        self.module().apply()
        self.assertEqual(self.executed, [])
        self.assertFalse((self.home / ".local").exists())
        self.assertEqual(self.module().plan(), [])

    def test_a_prefix_without_icons_is_nothing_to_do(self):
        self.prefix.mkdir(parents=True)
        self.assertEqual(self.unmet(), [])
        self.module().apply()
        self.assertEqual(self.executed, [])

    def test_fresh_home_is_drift_apply_converges_and_second_run_changes_nothing(self):
        self.install_prefix()
        self.assertTrue(self.unmet())
        self.module().apply()
        self.assertEqual(self.unmet(), [])
        for size in SIZES:
            self.assertEqual((self.theme / size / "apps" / f"{NAME}.png").read_bytes(), png(size))
        self.assertEqual(self.executed, [], "no cache existed, and a cache created here would hide icons other tools add later")
        self.assertFalse((self.theme / "icon-theme.cache").exists())
        before = {p: p.stat().st_mtime_ns for p in self.theme.rglob("*") if p.is_file()}
        self.module().apply()
        self.assertEqual(self.executed, [], "nothing changed")
        self.assertEqual({p: p.stat().st_mtime_ns for p in self.theme.rglob("*") if p.is_file()}, before)
        self.assertEqual(self.module().plan(), [])

    def test_a_missing_icon_is_drift_naming_it_and_only_that_icon_is_copied(self):
        self.install_prefix()
        self.module().apply()
        gone = self.theme / "256x256/apps" / f"{NAME}.png"
        gone.unlink()
        self.assertIn("256x256", self.unmet()[0])
        untouched = self.theme / "16x16/apps" / f"{NAME}.png"
        stamp = untouched.stat().st_mtime_ns
        self.module().apply()
        self.assertTrue(gone.is_file())
        self.assertEqual(untouched.stat().st_mtime_ns, stamp)
        self.assertEqual(self.unmet(), [])

    def test_a_changed_icon_is_replaced_not_kept(self):
        self.install_prefix()
        self.module().apply()
        (self.theme / "16x16/apps" / f"{NAME}.png").write_bytes(b"old art")
        self.assertTrue(self.unmet())
        self.module().apply()
        self.assertEqual((self.theme / "16x16/apps" / f"{NAME}.png").read_bytes(), png("16x16"))

    def test_a_reinstall_with_new_art_is_picked_up(self):
        self.install_prefix()
        self.module().apply()
        (self.prefix / "usr/share/icons/hicolor/512x512/apps").mkdir(parents=True)
        (self.prefix / "usr/share/icons/hicolor/512x512/apps" / f"{NAME}.png").write_bytes(png("512x512"))
        self.assertTrue(self.unmet())
        self.module().apply()
        self.assertEqual((self.theme / "512x512/apps" / f"{NAME}.png").read_bytes(), png("512x512"))
        self.assertEqual(self.unmet(), [])

    def test_an_existing_cache_is_refreshed_when_the_icons_are_copied(self):
        self.install_prefix()
        self.with_cache()
        self.assertTrue(self.unmet())
        self.module().apply()
        self.assertEqual(self.executed, [("gtk-update-icon-cache", "-f", "-t", str(self.theme))])
        self.assertEqual(self.unmet(), [])

    def test_a_theme_without_a_cache_stays_without_one_and_its_directory_is_touched(self):
        self.install_prefix()
        self.module().apply()
        self.assertFalse((self.theme / "icon-theme.cache").exists())
        self.assertEqual(self.unmet(), [])
        self.assertLess(time.time() - self.theme.stat().st_mtime, 60, "a running Shell rescans a theme whose directory changed")

    def test_copies_of_a_ghostty_that_is_gone_are_removed_and_other_icons_stay(self):
        self.install_prefix()
        self.module().apply()
        other = self.theme / "256x256/apps/io.example.other.png"
        other.write_bytes(b"other")
        shutil.rmtree(self.prefix)  # moved to the Ubuntu package, whose icons live in /usr/share/icons
        self.assertIn("no longer there", self.unmet()[0])
        self.assertIn("remove ~/.local/share/icons/hicolor/16x16/apps/com.mitchellh.ghostty.png", "\n".join(self.module().plan()))
        self.module().apply()
        self.assertEqual(self.unmet(), [])
        self.assertEqual(list(self.theme.glob(f"*/apps/{NAME}.*")), [])
        self.assertEqual(other.read_bytes(), b"other")

    def test_a_size_the_new_release_dropped_is_removed(self):
        self.install_prefix()
        self.module().apply()
        (self.prefix / "usr/share/icons/hicolor/1024x1024/apps" / f"{NAME}.png").unlink()
        self.module().apply()
        self.assertFalse((self.theme / "1024x1024/apps" / f"{NAME}.png").exists())
        self.assertTrue((self.theme / "256x256/apps" / f"{NAME}.png").exists())

    def test_a_cache_older_than_the_theme_directory_is_stale(self):
        """GTK drops a cache whose mtime is older than the directory's; a foreign icon added later has the same effect."""
        self.install_prefix()
        self.with_cache()
        self.module().apply()
        cache = self.theme / "icon-theme.cache"
        old = time.time() - 3600
        os.utime(cache, (old, old))
        self.assertIn("older", self.unmet()[0])
        self.module().apply()
        self.assertEqual(self.unmet(), [])

    def test_a_cache_that_does_not_list_the_icon_is_stale_even_when_it_is_newer(self):
        self.install_prefix()
        self.with_cache()
        self.module().apply()
        (self.theme / "icon-theme.cache").write_bytes(b"GTKCACHE")
        future = time.time() + 60
        os.utime(self.theme / "icon-theme.cache", (future, future))
        self.assertIn("does not list", self.unmet()[0])
        self.module().apply()
        self.assertEqual(self.unmet(), [])

    def test_other_apps_icons_in_the_same_theme_are_kept(self):
        self.install_prefix()
        other = self.theme / "256x256/apps/io.example.other.png"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"other")
        self.module().apply()
        self.assertEqual(other.read_bytes(), b"other")

    def test_only_this_apps_icons_of_the_prefix_are_copied(self):
        self.install_prefix()
        stray = self.prefix / "usr/share/icons/hicolor/16x16/apps/org.other.png"
        stray.write_bytes(b"x")
        self.module().apply()
        self.assertFalse((self.theme / "16x16/apps/org.other.png").exists())

    def test_a_vector_icon_is_copied_too(self):
        target = self.prefix / f"usr/share/icons/hicolor/scalable/apps/{NAME}.svg"
        target.parent.mkdir(parents=True)
        target.write_text("<svg/>")
        self.module().apply()
        self.assertEqual((self.theme / f"scalable/apps/{NAME}.svg").read_text(), "<svg/>")

    def test_plan_names_the_copies_and_the_cache_refresh(self):
        self.install_prefix()
        self.with_cache()
        text = "\n".join(self.module().plan())
        self.assertIn("256x256/apps/com.mitchellh.ghostty.png", text)
        self.assertIn("gtk-update-icon-cache -f -t ~/.local/share/icons/hicolor", text)
        self.module().apply()
        self.assertEqual(self.module().plan(), [])

    def test_a_failing_cache_tool_fails_the_install_and_leaves_the_copies(self):
        self.install_prefix()
        self.with_cache()

        def boom(argv, _input):
            raise ModuleError("gtk-update-icon-cache: exited with status 1")

        failing = lib.GhosttyIcons(self.home, self.prefix, FakeProcess(effects=boom))
        with self.assertRaises(ModuleError):
            failing.apply()
        self.assertTrue((self.theme / "256x256/apps" / f"{NAME}.png").is_file())
        self.assertTrue(self.unmet(), "the cache is still stale, so the next check reports it")

    def test_the_cli_exit_codes_follow_the_checker_protocol(self):
        self.install_prefix()

        def run(command):
            out, err = io.StringIO(), io.StringIO()
            return main(self.module(), [command], out=out, err=err), out.getvalue()

        self.assertEqual(run("check")[0], EXIT_DRIFT)
        self.assertEqual(run("install")[0], EXIT_OK)
        self.assertEqual(run("check"), (EXIT_OK, ""))

    def test_manifest_declares_a_user_level_system_module_that_needs_the_cache_tool(self):
        manifest = load_manifest(MODULE)
        self.assertEqual(manifest.source.kind, "system")
        self.assertFalse(manifest.source.root)
        self.assertEqual(manifest.source.check, ("ghostty-icons", "check"))
        self.assertEqual(manifest.source.preview, ("ghostty-icons", "plan"))
        self.assertIn("gtk-update-icon-cache", manifest.deps.apt)


@unittest.skipUnless(REAL_TOOL, "gtk-update-icon-cache is not installed")
class WithTheRealCacheTool(unittest.TestCase):
    """The real tool, a scratch home: its cache is what the module's staleness test must agree with."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home/alice"
        self.prefix = self.home / ".local/opt/ghostty"
        for size in SIZES:
            target = self.prefix / "usr/share/icons/hicolor" / size / "apps" / f"{NAME}.png"
            target.parent.mkdir(parents=True)
            shutil.copy(MODULE / "tests/icon.png", target)
        from ubuntu_tweaks.process import Process

        self.module = lib.GhosttyIcons(self.home, self.prefix, Process())

    def unmet(self):
        return [f.line() for f in self.module.findings() if not f.ok]

    def test_the_real_cache_satisfies_the_check_and_a_new_icon_makes_it_stale(self):
        theme = self.home / ".local/share/icons/hicolor"
        earlier = theme / "256x256/apps/io.example.first.png"
        earlier.parent.mkdir(parents=True)
        shutil.copy(MODULE / "tests/icon.png", earlier)
        subprocess.run(["gtk-update-icon-cache", "-f", "-t", str(theme)], check=True, capture_output=True)  # an app made a cache
        self.module.apply()
        self.assertEqual(self.unmet(), [])
        self.assertIn(NAME.encode(), (self.home / ".local/share/icons/hicolor/icon-theme.cache").read_bytes())
        foreign = self.home / ".local/share/icons/hicolor/256x256/apps/io.example.other.png"
        shutil.copy(MODULE / "tests/icon.png", foreign)
        earlier = time.time() - 10  # file times tick coarsely: make the cache unmistakably older than the directory
        os.utime(foreign.parent.parent.parent / "icon-theme.cache", (earlier, earlier))
        self.assertTrue(self.unmet(), "an icon added behind the cache's back is invisible to GTK until it is rebuilt")
        self.module.apply()
        self.assertEqual(self.unmet(), [])


@unittest.skipUnless(os.access(GI_PYTHON, os.X_OK) and REAL_TOOL, "PyGObject or the cache tool is missing")
class IconLookup(unittest.TestCase):
    """What the dock does: ask GTK's icon theme for the icon, before and after the module ran, with the scratch home's paths."""

    def has_icon(self, *search_path):
        run = subprocess.run([GI_PYTHON, "-c", PROBE, *map(str, search_path)], capture_output=True, text=True)
        if run.returncode != 0:
            self.skipTest(f"GTK 4 is not usable here: {run.stderr.strip()[-200:]}")
        return run.stdout.strip() == "True"

    def test_gtk_resolves_the_icon_only_after_the_module_ran(self):
        index = Path("/usr/share/icons/hicolor/index.theme")
        if not index.is_file():
            self.skipTest("no hicolor index.theme")
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        home = root / "home/alice"
        prefix = home / ".local/opt/ghostty"
        for size in SIZES:
            target = prefix / "usr/share/icons/hicolor" / size / "apps" / f"{NAME}.png"
            target.parent.mkdir(parents=True)
            shutil.copy(MODULE / "tests/icon.png", target)
        # the distro's hicolor supplies the theme definition (index.theme) and no Ghostty icon: the machine before the fix
        system_icons = root / "system/icons"
        (system_icons / "hicolor").mkdir(parents=True)
        shutil.copy(index, system_icons / "hicolor/index.theme")
        search = (home / ".local/share/icons", system_icons)
        from ubuntu_tweaks.process import Process

        self.assertFalse(self.has_icon(*search), "before the module the icon is only inside the private prefix")
        lib.GhosttyIcons(home, prefix, Process()).apply()
        self.assertTrue(self.has_icon(*search))


class ScriptEntry(unittest.TestCase):
    def load(self):
        loader = importlib.machinery.SourceFileLoader("ghostty_icons_script", str(MODULE / "ghostty-icons"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        script = importlib.util.module_from_spec(spec)
        loader.exec_module(script)
        return script

    def test_paths_follow_xdg_data_home_and_the_prefix_option(self):
        script = self.load()
        home = Path("/home/alice")
        self.assertEqual(script.data_home(home, {}), home / ".local/share")
        self.assertEqual(script.data_home(home, {"XDG_DATA_HOME": "/srv/data"}), Path("/srv/data"))
        self.assertEqual(script.data_home(home, {"XDG_DATA_HOME": ""}), home / ".local/share")
        self.assertEqual(script.prefix(home, {}), home / ".local/opt/ghostty")
        self.assertEqual(script.prefix(home, {"prefix": "~/apps/ghostty"}), home / "apps/ghostty")
        self.assertEqual(script.prefix(home, {"prefix": "/opt/g"}), Path("/opt/g"))
        with self.assertRaises(ModuleError):
            script.prefix(home, {"prefix": 3})

    def test_run_as_a_script_against_a_scratch_data_home(self):
        if not REAL_TOOL:
            self.skipTest("gtk-update-icon-cache is not installed")
        scratch = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        prefix = scratch / "prefix"
        for size in SIZES:
            target = prefix / "usr/share/icons/hicolor" / size / "apps" / f"{NAME}.png"
            target.parent.mkdir(parents=True)
            shutil.copy(MODULE / "tests/icon.png", target)
        env = {
            "PATH": os.environ["PATH"],
            "XDG_DATA_HOME": str(scratch / "data"),
            "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps({"prefix": str(prefix)}),
        }
        script = [sys.executable, "-B", str(MODULE / "ghostty-icons")]

        def run(command):
            return subprocess.run([*script, command], env=env, capture_output=True, text=True)

        self.assertEqual(run("check").returncode, EXIT_DRIFT)
        installed = run("install")
        self.assertEqual(installed.returncode, EXIT_OK, installed.stderr)
        self.assertEqual(run("check").returncode, EXIT_OK)
        self.assertTrue((scratch / "data/icons/hicolor/256x256/apps" / f"{NAME}.png").is_file())
        self.assertEqual(run("plan").stdout, "")


if __name__ == "__main__":
    unittest.main()
