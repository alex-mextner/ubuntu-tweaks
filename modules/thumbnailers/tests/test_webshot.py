"""Rendering an HTML page: the real WebKit in its sandbox (where installed), and how the parent treats the sandbox's output.

The real-WebKit cases need the distro's python3 (PyGObject), WebKitGTK, broadwayd and a working bubblewrap; they skip otherwise.
The output-handling cases need only Pillow: the sandbox's file is untrusted and is read without following links, as PNG only.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE))
sys.dont_write_bytecode = True

HAS_PIL = importlib.util.find_spec("PIL") is not None

from uthumb.errors import Unsupported  # noqa: E402
from uthumb.formats import webshot  # noqa: E402

BLUE = (10, 120, 200)
PAGE = (
    '<!doctype html><html><body style="margin:0;background:#0a78c8"><div style="width:80px;height:80px;background:#000"></div>'
    "</body></html>"
)


def webkit_unavailable() -> str:
    if not webshot.available():
        return "WebKitGTK, broadwayd or PyGObject is not installed"
    probe = subprocess.run(
        ["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
         "--unshare-all", webshot.PYTHON, "-c", "pass"],
        capture_output=True,
    )  # fmt: skip
    return "" if probe.returncode == 0 else "bubblewrap cannot create a sandbox here"


@unittest.skipUnless(HAS_PIL, "Pillow is not installed")
class SandboxOutputIsUntrusted(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)

    def png(self, size: int = 960, name: str = "page.png") -> str:
        from PIL import Image

        path = self.directory / name
        Image.new("RGB", (size, size), BLUE).save(path)
        return str(path)

    def test_a_png_of_the_expected_size_is_read(self):
        from uthumb.formats import webpage

        self.assertEqual(webpage._decoded(self.png()).size, (960, 960))

    def test_a_link_is_not_followed(self):
        from uthumb.formats import webpage

        link = self.directory / "link.png"
        link.symlink_to(self.png(name="private.png"))
        with self.assertRaises(OSError):
            webpage._decoded(str(link))

    def test_another_format_and_another_size_are_refused(self):
        from uthumb.formats import webpage

        postscript = self.directory / "page.png"
        postscript.write_bytes(b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 960 960\n")
        with self.assertRaises(OSError):  # PIL.UnidentifiedImageError: only PNG is tried
            webpage._decoded(str(postscript))
        with self.assertRaises(Unsupported):
            webpage._decoded(self.png(size=64, name="small.png"))

    def test_a_template_partial_is_not_sent_to_the_browser(self):
        from uthumb.formats import webpage

        self.assertFalse(webpage._looks_like_a_page(b'<div class="x">{{ title }}</div>\n<ul *ngFor="let a of b"></ul>'))
        self.assertTrue(webpage._looks_like_a_page(b"<!DOCTYPE HTML><title>x</title>"))
        self.assertTrue(webpage._looks_like_a_page(b"<HTML lang=en>"))

    def test_a_failure_of_the_renderer_or_the_disk_falls_back_to_the_card(self):
        from uthumb.formats import webpage

        for failure in (Unsupported("x"), OSError("no space left on device")):
            with self.subTest(failure=failure), unittest.mock.patch.object(webshot, "capture", side_effect=failure):
                self.assertIsNone(webpage._rendered("a.html", 64))

    def test_the_output_directory_is_removed_after_reading(self):
        from uthumb.formats import webpage

        shot = self.directory / "out"
        shot.mkdir()
        from PIL import Image

        picture = Image.new("RGB", (960, 960), BLUE)
        picture.paste((0, 0, 0), (0, 0, 40, 40))
        picture.save(shot / "page.png")
        with unittest.mock.patch.object(webshot, "capture", return_value=str(shot / "page.png")):
            self.assertIsNotNone(webpage._rendered("a.html", 64))
        self.assertFalse(shot.exists())


@unittest.skipIf(webkit_unavailable(), webkit_unavailable())
@unittest.skipUnless(HAS_PIL, "Pillow is not installed")
class RealWebKit(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.page = self.directory / "page.html"
        self.page.write_text(PAGE)

    def test_the_page_is_drawn_not_replaced_by_the_card(self):
        from PIL import Image

        png = webshot.capture(str(self.page))
        self.addCleanup(shutil.rmtree, os.path.dirname(png), ignore_errors=True)
        with Image.open(png) as shot:
            self.assertEqual(shot.size, (960, 960))
            rgb = shot.convert("RGB")
        self.assertEqual(rgb.getpixel((480, 480)), BLUE)
        self.assertEqual(rgb.getpixel((20, 20)), (0, 0, 0))

    def test_a_relative_path_works(self):
        previous = os.getcwd()
        os.chdir(self.directory)
        self.addCleanup(os.chdir, previous)
        png = webshot.capture("page.html")
        self.addCleanup(shutil.rmtree, os.path.dirname(png), ignore_errors=True)
        self.assertTrue(os.path.isfile(png))

    def test_a_page_that_takes_too_long_is_killed_and_leaves_nothing_behind(self):
        scratch = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        with (
            unittest.mock.patch.object(tempfile, "tempdir", str(scratch)),
            unittest.mock.patch.object(webshot, "DEADLINE", 0.05),
            self.assertRaises(Unsupported),
        ):
            webshot.capture(str(self.page))
        self.assertEqual(list(scratch.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
