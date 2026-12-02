"""Every previewed type through libgnome-desktop's real thumbnail factory, in its real bubblewrap sandbox.

Unit tests prove a renderer draws; this proves the desktop reaches it: GIO names the MIME type, the factory finds the
``.thumbnailer`` entry the module installed, runs its ``Exec=`` line in the sandbox (only ``/usr`` and the one input file
visible) and gets back a 256x256 picture. ``HOME``, ``XDG_DATA_HOME`` and ``XDG_CACHE_HOME`` are a scratch directory: the
real thumbnail cache, MIME database and thumbnailer directory are never read or written. Skipped where the system
python lacks PyGObject/GnomeDesktop, or bubblewrap cannot start (no user namespaces).
"""

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))
sys.path.insert(0, str(MODULE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

import thumb_fixtures as fixtures  # noqa: E402
import thumbnailers_lib as lib  # noqa: E402

from ubuntu_tweaks.process import FakeProcess  # noqa: E402

SYSTEM_PYTHON = "/usr/bin/python3"
PROBE = MODULE / "tools" / "factory_probe.py"
HAS_PIL = importlib.util.find_spec("PIL") is not None


def factory_unavailable() -> str:
    """Why the real factory cannot run here, or an empty string."""
    if not Path(SYSTEM_PYTHON).exists() or not shutil.which("update-mime-database"):
        return "needs /usr/bin/python3 and update-mime-database"
    deps = subprocess.run([SYSTEM_PYTHON, "-c", "import PIL, pygments"], capture_output=True)
    if deps.returncode != 0:
        return "the system python3 lacks python3-pil or python3-pygments, which the module needs"
    gi = subprocess.run(
        [
            SYSTEM_PYTHON,
            "-c",
            "import gi; gi.require_version('GnomeDesktop', '4.0'); from gi.repository import GnomeDesktop",
        ],
        capture_output=True,
    )
    if gi.returncode != 0:
        return "python3-gi with gir1.2-gnomedesktop-4.0 is not installed"
    if not shutil.which("bwrap"):
        return "bubblewrap is not installed"
    sandbox = subprocess.run(
        ["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
         "--unshare-all", SYSTEM_PYTHON, "-c", "pass"],
        capture_output=True,
        text=True,
    )  # fmt: skip
    if sandbox.returncode != 0:
        return f"bubblewrap cannot create a sandbox here: {sandbox.stderr.strip()}"
    return ""


UNAVAILABLE = factory_unavailable()

# a page whose picture cannot be mistaken for the title card: a solid colour with one dark corner
MOCKUP = (
    b'<!doctype html><title>Mockup</title><body style="margin:0;background:#0a78c8">'
    b'<div style="width:96px;height:96px;background:#000"></div></body>'
)

# file name -> the MIME type GIO must give it with the module's database. The first block is ticket #188's list.
SAMPLES = {
    "plate.bgcode": ("application/x-bgcode", fixtures.bgcode),
    "part.FCStd": ("application/x-extension-fcstd", lambda: fixtures.fcstd(True)),
    "embedded.gltf": ("model/gltf+json", fixtures.gltf_embedded),
    "scene.x3d": ("model/x3d+xml", fixtures.x3d),
    "README.md": ("text/markdown", lambda: b"# Title\n\nSome *text* and `code`.\n\n- one\n- two\n"),
    "package.json": ("application/json", lambda: b'{"name": "demo", "scripts": {"build": "tsc"}}\n'),
    "pyproject.toml": ("application/toml", lambda: b'[project]\nname = "demo"\nversion = "1.0"\n'),
    "index.php": ("application/x-php", lambda: b"<?php\nfunction add(int $a, int $b) { return $a + $b; }\n"),
    "part.scad": ("application/x-openscad", lambda: b"difference() { cube([10, 10, 10]); sphere(6); }\n"),
    "run.sh": ("application/x-shellscript", lambda: b"#!/bin/sh\nset -eu\necho hello\n"),
    "tool.py": ("text/x-python", lambda: b"def main():\n    print('hi')\n"),
    # controls: types ticket #166 listed that have a different handler
    "cube.stl": ("model/stl", fixtures.stl_binary),
    "plate.3mf": ("model/3mf", lambda: fixtures.threemf(with_picture=True)),
    "plate.gcode": ("text/x.gcode", lambda: fixtures.gcode(False)),
    "bracket.step": ("model/step", fixtures.step),
    "Component.tsx": ("text/tsx", lambda: b"export const A = () => <div>hi</div>;\n"),
    "Dockerfile": ("text/x-dockerfile", lambda: b"FROM alpine\nRUN true\n"),
    "page.html": ("text/html", lambda: fixtures.HTML_PAGE),
    "analysis.ipynb": ("application/x-ipynb+json", fixtures.notebook),
    "mockup.html": ("text/html", lambda: MOCKUP),
}


@unittest.skipUnless(HAS_PIL, "Pillow draws the sample files and reads the pictures back")
@unittest.skipIf(UNAVAILABLE, UNAVAILABLE)
class RealFactory(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="uthumb-factory-"))
        cls.addClassCleanup(shutil.rmtree, cls.root, ignore_errors=True)
        cls.home = cls.root / "home"
        cls.home.mkdir()
        cls.samples = cls.root / "samples"
        cls.samples.mkdir()
        for name, (_mime, build) in SAMPLES.items():
            (cls.samples / name).write_bytes(build())
        cls.empty_home = cls.root / "empty-home"
        cls.empty_home.mkdir()

        def really_compile_mime_database(argv, _input):
            subprocess.run(argv, check=True, capture_output=True)

        lib.Thumbnailers(cls.home, FakeProcess(effects=really_compile_mime_database)).apply()
        cls.results = cls.run_factory(cls.home, "pictures", sorted(cls.samples.iterdir()))

    @classmethod
    def run_factory(cls, home: Path, outdir: str, files: list[Path]) -> dict[str, dict]:
        # the system's data directory minus its thumbnailers is visible next to the scratch home: /usr/share/thumbnailers (f3d, stl-thumb, ...) is not
        data_dirs = cls.root / "data-dirs"
        data_dirs.mkdir(exist_ok=True)
        for entry in Path(
            "/usr/share"
        ).iterdir():  # everything GIO and the image loaders need, except the system's thumbnailers
            if entry.name != "thumbnailers" and not (data_dirs / entry.name).exists():
                (data_dirs / entry.name).symlink_to(entry)
        environment = {
            "PATH": "/usr/bin:/bin",
            "XDG_DATA_DIRS": str(data_dirs),
            "HOME": str(home),
            "XDG_DATA_HOME": str(home / ".local/share"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_CONFIG_HOME": str(home / ".config"),
        }
        run = subprocess.run(
            [SYSTEM_PYTHON, str(PROBE), str(cls.root / outdir), *map(str, files)],
            env=environment,
            capture_output=True,
            text=True,
            timeout=600,
        )
        lines = [json.loads(line) for line in run.stdout.splitlines() if line.startswith("{")]
        return {entry["file"]: entry | {"stderr": run.stderr} for entry in lines}

    def test_every_type_is_found_by_mime_and_gets_a_256_picture_through_the_sandbox(self):
        from PIL import Image

        for name, (mime, _build) in SAMPLES.items():
            with self.subTest(name):
                result = self.results.get(name)
                self.assertIsNotNone(result, f"{name} was not probed")
                self.assertEqual(result["mime"], mime)
                self.assertTrue(result["can_thumbnail"], f"no thumbnailer registered for {mime}")
                self.assertTrue(result["ok"], result.get("error", ""))
                self.assertEqual((result["width"], result["height"]), (256, 256))
                with Image.open(self.root / "pictures" / f"{name}.png") as picture:
                    colors = picture.convert("RGB").getcolors(maxcolors=100_000)
                self.assertGreater(len(colors), 12, "a picture, not a flat square")

    def test_a_page_is_drawn_by_webkit_through_the_factory_not_replaced_by_the_card(self):
        from PIL import Image

        from uthumb.formats import webshot

        if not webshot.available():
            self.skipTest("WebKitGTK or broadwayd is not installed: the card is the specified fallback")
        with Image.open(self.root / "pictures" / "mockup.html.png") as picture:
            rgb = picture.convert("RGB")
        self.assertEqual(rgb.getpixel((128, 128)), (10, 120, 200), "the page's own background fills the thumbnail")
        self.assertLess(sum(rgb.getpixel((12, 12))), 60, "the dark corner box of the page")

    def test_the_factory_reads_only_the_scratch_home(self):
        """Without the module's entry in the scratch home, nothing claims an STL: the probe sees no ambient entries (XDG_DATA_DIRS is the system's data without its thumbnailers)."""
        result = self.run_factory(self.empty_home, "none", [self.samples / "cube.stl"])["cube.stl"]
        self.assertFalse(result["can_thumbnail"])
        self.assertFalse(list((self.home / ".cache").rglob("*.png")), "the probe never writes a cache entry")


if __name__ == "__main__":
    unittest.main()
