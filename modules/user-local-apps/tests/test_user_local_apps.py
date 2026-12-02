"""user-local-apps against a staged home (USER_LOCAL_APPS_HOME) with a fake downloader: no network, no root.

The command line is driven through `build` + `main` with an injected fetch (so every download is visible and can fail on
demand) and, for exit codes and option errors, through the script itself with file:// urls.
"""

import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))  # the suite runs from the module directory: ubuntu_tweaks is two levels up

from ubuntu_tweaks.module_script import TempFail, main  # noqa: E402

SCRIPT = MODULE / "user-local-apps"

_loader = importlib.machinery.SourceFileLoader("user_local_apps_script", str(SCRIPT))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
script = importlib.util.module_from_spec(_spec)
sys.modules[_loader.name] = script  # dataclasses look their module up in sys.modules (Python 3.14)
_loader.exec_module(script)

DESKTOP_SOURCE = """\
[Desktop Entry]
Version=1.0
Name=Fake Browser
Name[ru]=Фейк
Exec=/usr/bin/fake-browser %U
Icon=fake-browser
Actions=new-window;

[Desktop Action new-window]
Name=New Window
Exec=/usr/bin/fake-browser --new
"""

APPIMAGE = """\
#!/bin/sh
# fake AppImage: only --appimage-extract <path> is understood
if [ "$1" = "--appimage-extract" ]; then
  mkdir -p "squashfs-root/$(dirname "$2")" && printf 'icon-bytes' > "squashfs-root/$2"
  exit 0
fi
echo "orca $*"
"""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_tarball(path: Path, *, top: str = "blend-1.0", extra: dict[str, bytes] | None = None) -> str:
    files = {
        f"{top}/blender": b"#!/bin/sh\necho blender 1.0\n",
        f"{top}/blender.svg": b"<svg/>",
        f"{top}/blender.desktop": DESKTOP_SOURCE.encode(),
        **(extra or {}),
    }
    with tarfile.open(path, "w:xz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith("/blender") else 0o644
            tar.addfile(info, io.BytesIO(data))
    return digest(path.read_bytes())


def make_deb(path: Path, workdir: Path, payload: bytes = b"chrome-v1") -> str:
    tree = workdir / "debtree"
    shutil.rmtree(tree, ignore_errors=True)
    (tree / "DEBIAN").mkdir(parents=True)
    (tree / "DEBIAN/control").write_text(
        "Package: fake-chrome\nVersion: 1\nArchitecture: all\nMaintainer: t <t@example.test>\nDescription: fake\n"
    )
    (tree / "opt/fake").mkdir(parents=True)
    (tree / "opt/fake/chrome").write_bytes(payload)
    (tree / "opt/fake/logo_256.png").write_bytes(b"png-" + payload)
    (tree / "usr/share/applications").mkdir(parents=True)
    (tree / "usr/share/applications/fake.desktop").write_text(DESKTOP_SOURCE)
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(tree), str(path)], check=True, capture_output=True)
    return digest(path.read_bytes())


class FakeFetch:
    """url -> bytes; records every request; ``down`` urls fail like a dead network."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.calls: list[str] = []
        self.down: set[str] = set()

    def __call__(self, url, destination):
        self.calls.append(url)
        if url in self.down:
            raise TempFail(f"{url}: network unreachable")
        destination.write_bytes(self.files[url])


class NoNetwork:
    def __call__(self, url, destination):
        raise AssertionError(f"check/plan must not download: {url}")


class Staged(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.fetch = FakeFetch()
        self.dist = self.tmp / "dist"
        self.dist.mkdir()

    # -- running ---------------------------------------------------------------------------------------------

    def run_command(self, command, options, *, fetch=None, stamp=None):
        clock = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC) if stamp else None
        env = {script.HOME_ENV: str(self.home), "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps(options)}
        out, err = io.StringIO(), io.StringIO()
        stdout, sys.stdout = sys.stdout, out
        try:
            try:
                module = script.build(env, fetch=fetch or self.fetch, clock=clock)
            except script.ModuleError as error:
                return 1, "", str(error)
            code = main(module, [command], out=out, err=err)
        finally:
            sys.stdout = stdout
        return code, out.getvalue(), err.getvalue()

    def run_cli(self, command, options):
        env = {
            **os.environ,
            script.HOME_ENV: str(self.home),
            "UBUNTU_TWEAK_MODULE_CONFIG": json.dumps(options),
        }
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), command], env=env, capture_output=True, text=True, timeout=120
        )

    # -- fixtures --------------------------------------------------------------------------------------------

    def tarball_app(self, **overrides):
        archive = self.dist / "blend-1.0.tar.xz"
        sha = make_tarball(archive)
        url = "https://example.test/blend-1.0.tar.xz"
        self.fetch.files[url] = archive.read_bytes()
        app = {
            "kind": "tarball",
            "url": url,
            "sha256": sha,
            "version": "1.0",
            "dir": "~/.local/opt/blend-1.0",
            "marker": "blender",
            "size": archive.stat().st_size,
            "bin": {"blend": "blender"},
            "icons": {"scalable/apps/blend.svg": "blender.svg"},
            "desktop": {
                "source": "blender.desktop",
                "replace": {"/usr/bin/fake-browser": "{path}/blender"},
                "icon": "blend",
            },
            **overrides,
        }
        return {"apps": {"blend": app}}

    def deb_app(self, payload=b"chrome-v1", version="1", **overrides):
        archive = self.dist / f"fake-{version}.deb"
        sha = make_deb(archive, self.tmp, payload)
        url = f"https://example.test/fake-{version}.deb"
        self.fetch.files[url] = archive.read_bytes()
        return {
            "kind": "deb",
            "url": url,
            "sha256": sha,
            "version": version,
            "dir": "~/.local/opt/fake",
            "marker": "opt/fake/chrome",
            "icons": {"256x256/apps/fake.png": "opt/fake/logo_256.png"},
            "desktop": {
                "source": "usr/share/applications/fake.desktop",
                "replace": {"/usr/bin/fake-browser": "{path}/opt/fake/chrome"},
            },
            **overrides,
        }

    def appimage_app(self, data=APPIMAGE.encode(), **overrides):
        url = "https://example.test/Orca.AppImage"
        self.fetch.files[url] = data
        return {
            "kind": "appimage",
            "url": url,
            "sha256": digest(data),
            "version": "2.4.0-linux.5",
            "file": "Orca.AppImage",
            "bin": {"orca": "."},
            "icons": {"192x192/apps/orca.png": "Orca.png"},
            "desktop": {
                "name": "Orca",
                "exec": "{path} %F",
                "icon": "orca",
                "categories": ["Graphics", "3DGraphics"],
                "mime": ["model/stl"],
                "wm_class": "orca",
            },
            **overrides,
        }

    def plain_appimage(self, **overrides):
        """An AppImage app with nothing but the file, so a second app can sit next to ``appimage_app``."""
        app = self.appimage_app(**overrides)
        for key in ("bin", "icons", "desktop"):
            del app[key]
        return app

    def plain_tarball(self, **overrides):
        app = self.tarball_app(**overrides)["apps"]["blend"]
        for key in ("bin", "icons", "desktop"):
            del app[key]
        return app

    def lock(self, name):
        return json.loads((self.home / ".local/state/ubuntu-tweaks/user-local-apps" / f"{name}.json").read_text())

    def leftovers(self, directory):
        return sorted(p.name for p in directory.iterdir() if p.name.startswith(".user-local-apps-"))


class Tarball(Staged):
    def test_install_converges_and_is_idempotent(self):
        options = self.tarball_app()
        self.assertEqual(self.run_command("check", options, fetch=NoNetwork())[0], 3)
        code, out, err = self.run_command("install", options)
        self.assertEqual(code, 0, err + out)
        install = self.home / ".local/opt/blend-1.0"
        self.assertEqual((install / "blender").read_text(), "#!/bin/sh\necho blender 1.0\n")
        self.assertTrue(os.access(install / "blender", os.X_OK))
        self.assertEqual(self.leftovers(install.parent), [])
        self.assertEqual((self.home / ".local/bin/blend").readlink(), install / "blender")
        self.assertEqual((self.home / ".local/share/icons/hicolor/scalable/apps/blend.svg").read_bytes(), b"<svg/>")
        desktop = (self.home / ".local/share/applications/blend.desktop").read_text()
        self.assertIn(f"Exec={install}/blender %U", desktop)
        self.assertIn("Icon=blend", desktop)
        self.assertIn("Name[ru]=Фейк", desktop)
        self.assertIn(f"Exec={install}/blender --new", desktop)
        self.assertEqual(self.lock("blend")["version"], "1.0")
        self.assertEqual(self.run_command("check", options, fetch=NoNetwork())[0], 0)
        before = self.fetch.calls[:]
        code, out, err = self.run_command("install", options)
        self.assertEqual((code, self.fetch.calls), (0, before), err + out)
        self.assertEqual(self.run_command("plan", options, fetch=NoNetwork())[1], "nothing to change\n")

    def test_plan_is_offline_and_names_url_size_and_sha256(self):
        options = self.tarball_app()
        code, out, err = self.run_command("plan", options, fetch=NoNetwork())
        self.assertEqual(code, 0, err)
        app = options["apps"]["blend"]
        self.assertIn(f"download {app['url']} ({app['size']} bytes)", out)
        self.assertIn(f"expect sha256 {app['sha256']}", out)
        self.assertIn("extract (strip 1) into ~/.local/opt/blend-1.0", out)
        self.assertIn("link ~/.local/bin/blend -> ~/.local/opt/blend-1.0/blender", out)
        self.assertIn("rewritten from blender.desktop of the new install", out)
        self.assertFalse((self.home / ".local").exists(), "plan must not write anything")

    def test_checksum_mismatch_installs_nothing(self):
        options = self.tarball_app(sha256="0" * 64)
        code, out, err = self.run_command("install", options)
        self.assertEqual(code, 1)
        self.assertIn("sha256 mismatch", err)
        self.assertFalse((self.home / ".local/opt/blend-1.0").exists())
        self.assertEqual(self.leftovers(self.home / ".local/opt"), [])
        self.assertFalse((self.home / ".local/bin/blend").exists())
        self.assertFalse((self.home / ".local/state").exists())

    def test_network_failure_is_tempfail_and_leaves_no_trace(self):
        options = self.tarball_app()
        self.fetch.down.add(options["apps"]["blend"]["url"])
        code, out, err = self.run_command("install", options)
        self.assertEqual(code, 75, err)
        self.assertEqual(self.leftovers(self.home / ".local/opt"), [])
        self.assertFalse((self.home / ".local/opt/blend-1.0").exists())

    def test_version_bump_replaces_and_keeps_the_old_tree(self):
        options = self.tarball_app()
        self.assertEqual(self.run_command("install", options)[0], 0)
        new = self.dist / "blend-2.0.tar.xz"
        sha = make_tarball(new, top="blend-2.0", extra={"blend-2.0/blender": b"#!/bin/sh\necho 2\n"})
        url = "https://example.test/blend-2.0.tar.xz"
        self.fetch.files[url] = new.read_bytes()
        options["apps"]["blend"].update(url=url, sha256=sha, version="2.0")
        code, out, err = self.run_command("check", options, fetch=NoNetwork())
        self.assertEqual(code, 3)
        self.assertIn("recorded version '1.0', pinned '2.0'", out)
        code, out, err = self.run_command("install", options, stamp="20261103T000000Z")
        self.assertEqual(code, 0, err + out)
        install = self.home / ".local/opt/blend-1.0"
        self.assertEqual((install / "blender").read_text(), "#!/bin/sh\necho 2\n")
        self.assertEqual(
            (install.with_name("blend-1.0.bak-20261103T000000Z") / "blender").read_text(),
            "#!/bin/sh\necho blender 1.0\n",
        )
        self.assertEqual(self.lock("blend")["version"], "2.0")
        self.assertEqual(self.run_command("check", options, fetch=NoNetwork())[0], 0)

    def test_unsafe_archive_member_is_refused(self):
        archive = self.dist / "evil.tar.xz"
        sha = make_tarball(archive, extra={"blend-1.0/../../escape": b"x"})
        options = self.tarball_app(sha256=sha)
        self.fetch.files[options["apps"]["blend"]["url"]] = archive.read_bytes()
        code, out, err = self.run_command("install", options)
        self.assertEqual(code, 1, err)
        self.assertFalse((self.home / ".local/opt/blend-1.0").exists())
        self.assertFalse((self.home / "escape").exists())
        self.assertFalse((self.home / ".local/opt/escape").exists())

    def test_missing_marker_in_archive_installs_nothing(self):
        options = self.tarball_app(marker="bin/not-there")
        code, out, err = self.run_command("install", options)
        self.assertEqual(code, 1)
        self.assertIn("has no bin/not-there", err)
        self.assertFalse((self.home / ".local/opt/blend-1.0").exists())

    def test_marker_changed_after_install_is_drift(self):
        options = self.tarball_app()
        self.assertEqual(self.run_command("install", options)[0], 0)
        (self.home / ".local/opt/blend-1.0/blender").write_text("tampered, longer than before\n")
        code, out, err = self.run_command("check", options, fetch=NoNetwork())
        self.assertEqual(code, 3)
        self.assertIn("changed since the install", out)

    def test_removed_install_is_drift_again(self):
        options = self.tarball_app()
        self.assertEqual(self.run_command("install", options)[0], 0)
        shutil.rmtree(self.home / ".local/opt/blend-1.0")
        code, out, err = self.run_command("check", options, fetch=NoNetwork())
        self.assertEqual(code, 3)
        self.assertIn("is gone", out)


class Adoption(Staged):
    def test_existing_matching_tree_is_recorded_not_downloaded_or_replaced(self):
        options = self.tarball_app()
        install = self.home / ".local/opt/blend-1.0"
        install.mkdir(parents=True)
        (install / "blender").write_text("hand made")
        (install / "my-notes").write_text("user data")
        options["apps"]["blend"]["marker_sha256"] = digest(b"hand made")
        del options["apps"]["blend"]["icons"], options["apps"]["blend"]["desktop"]
        inode = (install / "blender").stat().st_ino
        code, out, err = self.run_command("check", options, fetch=NoNetwork())
        self.assertEqual(code, 3)
        self.assertIn("lock not recorded yet", out)
        self.assertIn(
            "record the lock for the existing ~/.local/opt/blend-1.0 (no download)",
            self.run_command("plan", options, fetch=NoNetwork())[1],
        )
        code, out, err = self.run_command("install", options, fetch=NoNetwork())
        self.assertEqual(code, 0, err + out)
        self.assertEqual((install / "blender").stat().st_ino, inode)
        self.assertEqual((install / "my-notes").read_text(), "user data")
        self.assertEqual(self.lock("blend")["adopted"], True)
        self.assertEqual(self.run_command("check", options, fetch=NoNetwork())[0], 0)
        self.assertEqual([p.name for p in install.parent.iterdir()], ["blend-1.0"])

    def test_existing_different_tree_is_replaced_and_backed_up(self):
        options = self.tarball_app()
        install = self.home / ".local/opt/blend-1.0"
        install.mkdir(parents=True)
        (install / "blender").write_text("something else")
        options["apps"]["blend"]["marker_sha256"] = digest(b"the pinned build")
        code, out, err = self.run_command("check", options, fetch=NoNetwork())
        self.assertEqual(code, 3)
        self.assertIn("is not the pinned build", out)
        self.assertEqual(self.run_command("install", options, stamp="20261103T010101Z")[0], 0)
        backup = install.with_name("blend-1.0.bak-20261103T010101Z")
        self.assertEqual((backup / "blender").read_text(), "something else")

    def test_existing_tree_without_any_way_to_recognise_it_is_replaced_with_a_backup(self):
        options = self.tarball_app()
        install = self.home / ".local/opt/blend-1.0"
        install.mkdir(parents=True)
        (install / "blender").write_text("old")
        code, out, err = self.run_command("plan", options, fetch=NoNetwork())
        self.assertIn("no lock and no marker_sha256", out)
        self.assertIn("kept as ~/.local/opt/blend-1.0.bak-<UTC timestamp>", out)

    def test_existing_appimage_with_the_pinned_sha256_is_recorded(self):
        options = {"apps": {"orca": self.appimage_app()}}
        target = self.home / "Applications/Orca.AppImage"
        target.parent.mkdir()
        target.write_bytes(APPIMAGE.encode())
        target.chmod(0o755)
        icon = self.home / ".local/share/icons/hicolor/192x192/apps/orca.png"
        icon.parent.mkdir(parents=True)
        icon.write_bytes(b"mine")
        code, out, err = self.run_command("install", options, fetch=NoNetwork())
        self.assertEqual(code, 0, err + out)
        self.assertEqual(target.read_bytes(), APPIMAGE.encode())
        self.assertEqual(icon.read_bytes(), b"mine", "an icon that is already there is not extracted again")
        self.assertEqual(self.run_command("check", options, fetch=NoNetwork())[0], 0)

    def test_an_icon_source_missing_from_an_adopted_tree_is_an_error_not_a_crash(self):
        options = self.tarball_app()
        install = self.home / ".local/opt/blend-1.0"
        install.mkdir(parents=True)
        (install / "blender").write_text("hand made")
        options["apps"]["blend"]["marker_sha256"] = digest(b"hand made")
        del options["apps"]["blend"]["desktop"]
        code, out, err = self.run_command("install", options, fetch=NoNetwork())
        self.assertEqual(code, 1)
        self.assertIn("icon source blender.svg is not in", err)


class Plan(Staged):
    def test_a_long_desktop_diff_is_cut(self):
        app = self.appimage_app()
        app["desktop"]["extra"] = {f"X-Test-{i}": f"text {i}" for i in range(80)}
        code, out, err = self.run_command("plan", {"apps": {"orca": app}}, fetch=NoNetwork())
        self.assertEqual(code, 0, err)
        self.assertIn("more diff lines", out)
        self.assertLess(len(out.splitlines()), 80)


class Deb(Staged):
    @unittest.skipUnless(shutil.which("dpkg-deb"), "dpkg-deb is not installed")
    def test_deb_install_icons_desktop_and_no_sandbox_flag(self):
        options = {"apps": {"fake": self.deb_app()}}
        code, out, err = self.run_command("install", options)
        self.assertEqual(code, 0, err + out)
        install = self.home / ".local/opt/fake"
        self.assertEqual((install / "opt/fake/chrome").read_bytes(), b"chrome-v1")
        desktop = (self.home / ".local/share/applications/fake.desktop").read_text()
        self.assertIn(f"Exec={install}/opt/fake/chrome %U", desktop)
        self.assertNotIn("--no-sandbox", desktop)
        self.assertEqual(
            (self.home / ".local/share/icons/hicolor/256x256/apps/fake.png").read_bytes(), b"png-chrome-v1"
        )
        self.assertEqual(self.run_command("check", options, fetch=NoNetwork())[0], 0)

    @unittest.skipUnless(shutil.which("dpkg-deb"), "dpkg-deb is not installed")
    def test_foreign_desktop_file_is_backed_up_before_it_is_replaced(self):
        options = {"apps": {"fake": self.deb_app()}}
        applications = self.home / ".local/share/applications"
        applications.mkdir(parents=True)
        (applications / "fake.desktop").write_text("[Desktop Entry]\nName=Hand made\n")
        code, out, err = self.run_command("install", options, stamp="20261103T020202Z")
        self.assertEqual(code, 0, err + out)
        backup = self.home / ".local/state/ubuntu-tweaks/user-local-apps/backup/20261103T020202Z/fake.desktop"
        self.assertEqual(backup.read_text(), "[Desktop Entry]\nName=Hand made\n")
        self.assertNotIn("Hand made", (applications / "fake.desktop").read_text())

    @unittest.skipUnless(shutil.which("dpkg-deb"), "dpkg-deb is not installed")
    def test_broken_deb_is_a_hard_error(self):
        options = {"apps": {"fake": self.deb_app()}}
        garbage = b"not a deb"
        self.fetch.files[options["apps"]["fake"]["url"]] = garbage
        options["apps"]["fake"]["sha256"] = digest(garbage)
        code, out, err = self.run_command("install", options)
        self.assertEqual(code, 1)
        self.assertIn("dpkg-deb -x failed", err)
        self.assertFalse((self.home / ".local/opt/fake").exists())


class AppImage(Staged):
    def test_install_extracts_the_icon_and_writes_a_desktop_entry_from_options(self):
        options = {"apps": {"orca": self.appimage_app()}}
        code, out, err = self.run_command("install", options)
        self.assertEqual(code, 0, err + out)
        target = self.home / "Applications/Orca.AppImage"
        self.assertTrue(os.access(target, os.X_OK))
        self.assertEqual((self.home / ".local/bin/orca").readlink(), target)
        self.assertEqual((self.home / ".local/share/icons/hicolor/192x192/apps/orca.png").read_bytes(), b"icon-bytes")
        self.assertEqual(
            (self.home / ".local/share/applications/orca.desktop").read_text(),
            "[Desktop Entry]\nName=Orca\n"
            f"Exec={target} %F\nIcon=orca\nTerminal=false\nType=Application\n"
            "Categories=Graphics;3DGraphics;\nMimeType=model/stl;\nStartupWMClass=orca\n",
        )
        self.assertEqual(self.run_command("check", options, fetch=NoNetwork())[0], 0)

    def test_new_pin_replaces_atomically_and_keeps_the_previous_file(self):
        options = {"apps": {"orca": self.appimage_app()}}
        self.assertEqual(self.run_command("install", options)[0], 0)
        options = {"apps": {"orca": self.appimage_app(APPIMAGE.encode() + b"# v6\n", version="2.4.0-linux.6")}}
        code, out, err = self.run_command("install", options, stamp="20261103T030303Z")
        self.assertEqual(code, 0, err + out)
        target = self.home / "Applications/Orca.AppImage"
        self.assertTrue(target.read_bytes().endswith(b"# v6\n"))
        self.assertEqual(target.with_name("Orca.AppImage.bak-20261103T030303Z").read_bytes(), APPIMAGE.encode())
        self.assertEqual(self.lock("orca")["version"], "2.4.0-linux.6")

    def test_a_regular_file_in_bin_is_never_overwritten(self):
        options = {"apps": {"orca": self.appimage_app()}}
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/orca").write_text("#!/bin/sh\nmy wrapper\n")
        code, out, err = self.run_command("install", options)
        self.assertEqual(code, 10, err)
        self.assertIn("needs manual", out)
        self.assertEqual((self.home / ".local/bin/orca").read_text(), "#!/bin/sh\nmy wrapper\n")
        self.assertTrue((self.home / "Applications/Orca.AppImage").is_file(), "everything else was still done")
        self.assertTrue((self.home / ".local/share/applications/orca.desktop").is_file())
        self.assertEqual(self.run_command("check", options, fetch=NoNetwork())[0], 3)

    def test_a_link_to_somewhere_else_is_repointed(self):
        options = {"apps": {"orca": self.appimage_app()}}
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/orca").symlink_to("/nonexistent/old")
        self.assertEqual(self.run_command("install", options)[0], 0)
        self.assertEqual((self.home / ".local/bin/orca").readlink(), self.home / "Applications/Orca.AppImage")


class Isolation(Staged):
    def test_one_failing_app_does_not_stop_the_others(self):
        good = self.appimage_app()
        bad = self.plain_appimage(sha256="1" * 64)
        bad["url"] = "https://example.test/Bad.AppImage"
        bad["file"] = "Bad.AppImage"
        self.fetch.files[bad["url"]] = b"whatever"
        code, out, err = self.run_command("install", {"apps": {"bad": bad, "good": good}})
        self.assertEqual(code, 1)
        self.assertIn("bad: sha256 mismatch", err)
        self.assertTrue((self.home / "Applications/Orca.AppImage").is_file())
        self.assertFalse((self.home / "Applications/Bad.AppImage").exists())

    def test_hard_error_wins_over_a_network_error(self):
        good = self.appimage_app()
        bad = self.plain_appimage(sha256="1" * 64, file="Bad.AppImage", url="https://example.test/Bad.AppImage")
        self.fetch.files[bad["url"]] = b"whatever"
        self.fetch.down.add(good["url"])
        code, out, err = self.run_command("install", {"apps": {"bad": bad, "good": good}})
        self.assertEqual(code, 1)
        self.assertIn("network unreachable", err)

    def test_no_apps_is_converged(self):
        self.assertEqual(self.run_command("check", {}, fetch=NoNetwork()), (0, "", ""))
        self.assertEqual(self.run_command("plan", {}, fetch=NoNetwork())[1], "nothing to change\n")


class Options(Staged):
    def rejected(self, options, fragment):
        code, out, err = self.run_command("check", options, fetch=NoNetwork())
        self.assertEqual(code, 1, out)
        self.assertIn(fragment, err)

    def test_an_app_without_sha256_is_refused(self):
        app = self.appimage_app()
        del app["sha256"]
        self.rejected({"apps": {"orca": app}}, "has no sha256")

    def test_bad_sha256(self):
        self.rejected({"apps": {"orca": self.appimage_app(sha256="abc")}}, "64 hex digits")

    def test_floating_version(self):
        self.rejected({"apps": {"orca": self.appimage_app(version="latest")}}, "floating label")

    def test_unknown_options(self):
        self.rejected({"apps": {"orca": self.appimage_app(color="red")}}, "unknown option(s): color")
        self.rejected({"mirror": "x"}, "unknown option(s): mirror")
        self.rejected({"apps": {"orca": self.appimage_app(desktop={"name": "x", "exec": "y", "bogus": 1})}}, "bogus")

    def test_wrong_types(self):
        self.rejected({"apps": []}, "apps must be a table")
        self.rejected({"apps": {"orca": "x"}}, "must be a table")
        self.rejected({"apps": {"orca": self.appimage_app(size="big")}}, "size must be")
        self.rejected({"apps": {"orca": self.appimage_app(bin=[])}}, "bin must be a table")

    def test_kind_specific_options(self):
        self.rejected({"apps": {"orca": self.appimage_app(marker="x")}}, "belong to deb/tarball")
        self.rejected({"apps": {"orca": self.appimage_app(kind="rpm")}}, "kind must be one of")
        app = self.tarball_app()["apps"]["blend"]
        del app["marker"]
        self.rejected({"apps": {"blend": app}}, "marker is required")
        self.rejected({"apps": {"orca": self.appimage_app(bin={"x": "sub"})}}, 'must be "."')

    def test_urls_and_paths(self):
        self.rejected({"apps": {"orca": self.appimage_app(url="http://example.test/x")}}, "must start with")
        self.rejected({"apps": {"orca": self.appimage_app(dir="/etc")}}, "must be a path below")
        self.rejected({"apps": {"orca": self.appimage_app(dir="~/..")}}, "must be a path below")
        self.rejected({"apps": {"orca": self.appimage_app(file="../x")}}, "plain file name")
        self.rejected({"apps": {"orca": self.appimage_app(icons={"x/y.png": "../etc/passwd"})}}, "without '..'")

    def test_two_apps_cannot_share_a_target(self):
        one, two = self.plain_appimage(), self.plain_appimage()
        self.rejected({"apps": {"one": one, "two": two}}, "install path")

    def test_dir_must_not_swallow_the_modules_own_paths(self):
        for directory in (
            "~/.local",
            "~/.local/bin",
            "~/.local/share",
            "~/.local/share/applications",
            "~/.local/state",
        ):
            with self.subTest(directory=directory):
                self.rejected({"apps": {"blend": self.tarball_app(dir=directory)["apps"]["blend"]}}, "overlaps")
        self.rejected(
            {"apps": {"blend": self.tarball_app(dir="~/.local/state/ubuntu-tweaks/x")["apps"]["blend"]}}, "overlaps"
        )
        self.rejected(
            {"apps": {"blend": self.tarball_app(dir="~/.local/share/icons/hicolor/x")["apps"]["blend"]}}, "overlaps"
        )
        self.rejected(
            {"apps": {"blend": self.tarball_app(dir=str(self.home))["apps"]["blend"]}}, "must be a path below"
        )

    def test_a_tree_may_not_take_over_the_shared_parent_of_installs(self):
        for directory in ("~/.local/opt", "~/Applications"):
            with self.subTest(directory=directory):
                self.rejected({"apps": {"blend": self.plain_tarball(dir=directory)}}, "shared parent of other installs")
                deb = self.deb_app(dir=directory)
                self.rejected({"apps": {"fake": deb}}, "shared parent of other installs")

    def test_an_appimage_may_live_directly_in_applications(self):
        options = {"apps": {"orca": self.plain_appimage(dir="~/Applications")}}
        self.assertEqual(self.run_command("check", options, fetch=NoNetwork())[0], 3)

    def test_a_directory_next_to_the_modules_paths_is_fine(self):
        for directory in ("~/.local/opt/blend", "~/Applications/blend", "~/.local/share/blend"):
            with self.subTest(directory=directory):
                app = self.plain_tarball(dir=directory)
                self.assertEqual(self.run_command("check", {"apps": {"blend": app}}, fetch=NoNetwork())[0], 3)

    def test_dirs_of_two_apps_must_not_nest(self):
        outer = self.plain_tarball(dir="~/.local/opt/outer")
        inner = self.plain_tarball(dir="~/.local/opt/outer/inner")
        self.rejected({"apps": {"a": outer, "b": inner}}, "collides with install path")
        self.rejected({"apps": {"a": inner, "b": outer}}, "collides with install path")
        file_inside = self.plain_appimage(dir="~/.local/opt/outer/inner")
        self.rejected({"apps": {"a": inner, "b": file_inside}}, "collides with install path")

    def test_two_apps_must_not_share_a_link_icon_or_desktop_file(self):
        one = self.appimage_app()
        one["desktop"]["file"] = "orca.desktop"
        other = self.plain_appimage(file="Other.AppImage", url="https://example.test/Other.AppImage")
        other["bin"] = {"orca": "."}
        self.rejected({"apps": {"one": one, "other": other}}, "bin link orca")
        del other["bin"]
        other["icons"] = {"192x192/apps/orca.png": "Orca.png"}
        self.rejected({"apps": {"one": one, "other": other}}, "icon 192x192/apps/orca.png")
        del other["icons"]
        other["desktop"] = {"name": "x", "exec": "y", "file": "orca.desktop"}
        self.rejected({"apps": {"one": one, "other": other}}, "desktop entry orca.desktop")

    def test_a_bin_link_may_not_hide_inside_another_apps_dir(self):
        app = self.appimage_app(bin={"x": "."})
        tree = self.plain_tarball(dir="~/.local/bin/x")
        self.rejected({"apps": {"a": app, "b": tree}}, "overlaps")

    def test_reserved_bin_names_are_refused(self):
        for name in ("google-chrome", "chatgpt-guardian-chrome"):
            with self.subTest(name=name):
                self.rejected({"apps": {"orca": self.appimage_app(bin={name: "."})}}, f"bin link {name} is reserved")

    def test_the_script_rejects_bad_json_and_unknown_commands(self):
        env = {**os.environ, script.HOME_ENV: str(self.home), "UBUNTU_TWEAK_MODULE_CONFIG": "{"}
        bad = subprocess.run([sys.executable, "-B", str(SCRIPT), "check"], env=env, capture_output=True, text=True)
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(self.run_cli("frobnicate", {}).returncode, 2)


class Script(Staged):
    """The real script with the real downloader: file:// for success, a closed local port for the network failure."""

    def test_install_from_a_file_url_then_check(self):
        archive = self.dist / "blend.tar.xz"
        sha = make_tarball(archive)
        options = {
            "apps": {
                "blend": {
                    "kind": "tarball", "url": archive.as_uri(), "sha256": sha, "version": "1.0",
                    "marker": "blender", "bin": {"blend": "blender"},
                }
            }
        }  # fmt: skip
        self.assertEqual(self.run_cli("check", options).returncode, 3)
        done = self.run_cli("install", options)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertEqual(self.run_cli("check", options).returncode, 0)
        self.assertEqual(self.run_cli("plan", options).stdout, "nothing to change\n")
        self.assertEqual((self.home / ".local/opt/blend/blender").read_text(), "#!/bin/sh\necho blender 1.0\n")

    def test_unreachable_network_exits_75(self):
        options = {
            "apps": {
                "orca": {
                    "kind": "appimage", "url": "https://127.0.0.1:9/Orca.AppImage", "sha256": "a" * 64, "version": "1",
                }
            }
        }  # fmt: skip
        done = self.run_cli("install", options)
        self.assertEqual(done.returncode, 75, done.stderr)
        self.assertFalse((self.home / "Applications/orca.AppImage").exists())

    def test_missing_local_file_is_a_hard_error(self):
        options = {
            "apps": {
                "orca": {
                    "kind": "appimage", "url": (self.dist / "nope").as_uri(), "sha256": "a" * 64, "version": "1",
                }
            }
        }  # fmt: skip
        self.assertEqual(self.run_cli("install", options).returncode, 1)


if __name__ == "__main__":
    unittest.main()
