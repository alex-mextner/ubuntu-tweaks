"""Exercise the module on a scratch home with build and platform boundary doubles."""

from __future__ import annotations

import hashlib
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))
sys.path.insert(0, str(MODULE))

import build_ibus_daemon as builder  # noqa: E402
import ibus_empty_surroundings as ibus_module  # noqa: E402
from ibus_empty_surroundings import IbusEmptySurroundings  # noqa: E402
from ubuntu_tweaks.module_script import ModuleError, NeedsManual  # noqa: E402
from ubuntu_tweaks.process import CommandResult, Process  # noqa: E402


class LingeringUserManager(Process):
    """Keep loaded paths separate from disk, as a lingering manager does until daemon-reload."""

    def __init__(self, dropin: Path) -> None:
        self.dropin = dropin
        self.load_state = "loaded"
        self.fragment = ibus_module.STOCK_UNIT
        self.other_dropins: list[Path] = []
        self.loaded: list[Path] = []
        self.start = ""
        self.reloads = 0
        self.reload_fails = False
        self.available = True

    def query(self, argv: list[str], **_kwargs: object) -> CommandResult:
        assert argv[:2] == ["/usr/bin/systemctl", "--user"], argv
        if argv[2] == "show":
            if not self.available:
                return CommandResult(1, "", "no user manager")
            return CommandResult(
                0,
                f"LoadState={self.load_state}\nFragmentPath={self.fragment}\n"
                f"DropInPaths={' '.join([*(str(p.with_suffix('')) for p in self.loaded), *map(str, self.other_dropins)])}\n"
                f"ExecStart={self.start}\n",
                "",
            )
        assert argv[2:] == ["daemon-reload"], argv
        self.reloads += 1
        if self.reload_fails:
            return CommandResult(1, "", "user manager reloading failed")
        self.loaded = [self.dropin] if self.dropin.is_file() else []
        self.start = self.dropin.read_text().splitlines()[-1].removeprefix("ExecStart=") if self.loaded else ""
        return CommandResult(0, "", "")


class IbusEmptySurroundingsTest(unittest.TestCase):
    def setUp(self) -> None:
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.home = Path(area.name)
        self.compatible: str | None = builder.BASE_VERSION
        self.payload = b"fixture daemon contents"
        self.dropin = self.home / (
            ".config/systemd/user/org.freedesktop.IBus.session.GNOME.service.d/"
            "90-ubuntu-tweaks-ibus-empty-surroundings.conf.in"
        )
        self.daemon = self.home / ".local/libexec/ubuntu-tweaks/ibus-empty-surroundings/ibus-daemon"
        self.manager = LingeringUserManager(self.dropin)
        self.module = IbusEmptySurroundings(self.home, os.geteuid(), self.manager)
        platform = patch.object(self.module, "supported_release", lambda: self.compatible)
        build = patch.object(self.module, "build_daemon", return_value=self.payload)
        self.addCleanup(platform.stop)
        self.addCleanup(build.stop)
        platform.start()
        self.build = build.start()
        verifier = patch.object(self.module, "_verify_dropin")
        self.addCleanup(verifier.stop)
        verifier.start()

    def test_generator_does_not_emit_override_when_vendor_command_changed(self) -> None:
        self.module.apply()
        vendor = self.home / "vendor.service"
        vendor.write_bytes(b"initial authorized vendor")
        initial = hashlib.sha256(vendor.read_bytes()).hexdigest()
        fixture = self.home / "generator"
        fixture.write_text(
            self.module.generator.read_text()
            .replace(str(ibus_module.STOCK_UNIT), str(vendor))
            .replace(ibus_module.STOCK_UNIT_SHA256, initial)
        )
        env = dict(os.environ, HOME=str(self.home))
        generated = self.home / "generated"
        target = generated / f"{ibus_module.UNIT}.d" / ibus_module.DROPIN_NAME
        subprocess.run(["/bin/sh", str(fixture), str(generated)], env=env, check=True, timeout=3)
        self.assertEqual(target.read_bytes(), self.dropin.read_bytes())
        target.unlink()
        vendor.write_text("[Service]\nExecStart=/usr/bin/new-ibus --changed-flags\n")
        subprocess.run(["/bin/sh", str(fixture), str(generated)], env=env, check=True, timeout=3)
        self.assertFalse(target.exists())

    def test_apply_never_masks_custom_full_units_or_launch_flags(self) -> None:
        conflicts = (
            self.home / ibus_module.UNIT,
            self.home / "40-my-ibus-flags.conf",
        )
        for file in conflicts:
            with self.subTest(path=file.name):
                contents = "[Service]\nExecStart=\nExecStart=/usr/bin/ibus-daemon --panel /custom\n"
                file.write_text(contents)
                self.manager.fragment = file if file == conflicts[0] else ibus_module.STOCK_UNIT
                self.manager.other_dropins = [file] if file == conflicts[1] else []
                with self.assertRaisesRegex(NeedsManual, file.name):
                    self.module.apply()
                self.assertEqual(file.read_text(), contents)
                self.assertFalse(self.dropin.exists())
                self.build.assert_not_called()

    def assert_converged(self) -> None:
        self.assertTrue(all(finding.ok for finding in self.module.findings()))

    def test_preview_is_read_only_and_apply_is_idempotent(self) -> None:
        self.assertFalse(all(finding.ok for finding in self.module.findings()))
        self.assertIn("daemon-reload", " ".join(self.module.plan()))
        self.assertEqual(list(self.home.iterdir()), [])
        self.build.assert_not_called()

        self.module.apply()
        contents = self.dropin.read_bytes()
        self.assertIn(b"/usr/bin/ibus-daemon", contents)
        self.assertIn(b"--xim", contents)
        self.assertNotIn(b"/run/media", contents)
        self.assertEqual(self.daemon.read_bytes(), self.payload)
        self.assert_converged()
        self.assertEqual(self.daemon.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.dropin.stat().st_mode & 0o777, 0o600)
        stamps = self.daemon.stat(), self.dropin.stat()
        self.assertEqual(self.manager.loaded, [self.dropin])
        self.assertEqual(self.manager.reloads, 1)
        self.module.apply()
        self.build.assert_called_once()
        self.assertEqual((self.daemon.stat(), self.dropin.stat()), stamps)
        self.assertEqual(self.manager.reloads, 1)

    def test_broken_loaded_unit_is_reported_as_drift(self) -> None:
        self.module.apply()
        self.manager.load_state = "bad-setting"
        (finding,) = self.module.findings()
        self.assertFalse(finding.ok)
        self.assertIn("bad-setting", finding.detail)

    def test_overlapping_retirement_cannot_remove_inflight_install_receipt(self) -> None:
        other = IbusEmptySurroundings(self.home, os.geteuid(), self.manager)
        real_write = ibus_module.write_file

        def write(path: Path, content: str | bytes, mode: int) -> None:
            real_write(path, content, mode)
            if path == self.dropin:
                with self.assertRaises(ibus_module.TempFail):
                    other.retire()

        with patch.object(ibus_module, "write_file", side_effect=write):
            self.module.apply()
        self.assert_converged()
        other.retire()
        self.assertFalse(self.daemon.exists())
        self.assertFalse(self.dropin.exists())

    def test_upgrade_retires_under_opt_in_and_does_not_rebuild(self) -> None:
        self.module.apply()
        self.compatible = None
        self.assertFalse(all(finding.ok for finding in self.module.findings()))
        self.assertIn("stock", " ".join(self.module.plan()))
        self.module.apply()
        self.assert_converged()
        self.assertFalse(self.daemon.exists())
        self.assertFalse(self.dropin.exists())
        self.build.assert_called_once()

    def test_matching_update_rebuilds_only_for_that_tuple(self) -> None:
        self.module.apply()
        old_unit = self.dropin.read_text()
        self.compatible = builder.SRU_VERSION
        self.payload = b"updated fixture daemon"
        self.build.return_value = self.payload
        self.assertFalse(all(finding.ok for finding in self.module.findings()))
        self.module.apply()
        new_unit = self.dropin.read_text()
        self.assertNotEqual(old_unit, new_unit)
        self.assertIn("ibus 1.5.34~rc2-1ubuntu0.1 ", new_unit)
        self.assertIn("libibus-1.0-5:amd64 1.5.34~rc2-1ubuntu0.1 ", new_unit)
        self.assertEqual(self.daemon.read_bytes(), self.payload)
        self.assert_converged()
        self.assertEqual(self.build.call_count, 2)
        self.build.assert_called_with(builder.SRU_VERSION)

    def test_vendor_unit_removed_during_candidate_verification_retires_old_override(self) -> None:
        self.module.apply()
        self.compatible = builder.SRU_VERSION

        def missing_unit(_text: str) -> None:
            self.compatible = None
            raise FileNotFoundError("vendor unit disappeared")

        with patch.object(self.module, "_verify_dropin", side_effect=missing_unit):
            self.module.apply()
        self.assertFalse(self.daemon.exists())
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.manager.loaded, [])
        self.assertEqual(self.manager.reloads, 2)

    def test_removed_vendor_unit_skips_verification_after_rebuild(self) -> None:
        self.module.apply()
        self.compatible = builder.SRU_VERSION

        def build(_release: str) -> bytes:
            self.compatible = None
            return b"rebuilt daemon"

        self.build.side_effect = build
        with patch.object(self.module, "_verify_dropin") as verify:
            self.module.apply()
        verify.assert_not_called()
        self.assertFalse(self.daemon.exists())
        self.assertFalse(self.dropin.exists())
        self.assertEqual(self.manager.loaded, [])

    def test_verification_error_on_supported_platform_preserves_old_override(self) -> None:
        self.module.apply()
        old_unit = self.dropin.read_bytes()
        self.compatible = builder.SRU_VERSION
        with (
            patch.object(self.module, "_verify_dropin", side_effect=ModuleError("invalid candidate")),
            self.assertRaisesRegex(ModuleError, "invalid candidate"),
        ):
            self.module.apply()
        self.assertEqual(self.dropin.read_bytes(), old_unit)
        self.assertEqual(self.manager.loaded, [self.dropin])
        self.assertEqual(self.manager.reloads, 1)

    def test_retire_recognizes_exact_earlier_managed_definitions(self) -> None:
        for checkpoint in ("guarded", "versioned", "reload", "original"):
            with self.subTest(checkpoint=checkpoint):
                self.module.apply()
                text = self.dropin.read_text()
                text = "\n".join(
                    [
                        text.splitlines()[0],
                        "[Service]",
                        "ExecStart=",
                        "ExecStart=sh -c 'd=/usr/bin/ibus-daemon; "
                        'c="$$1/.local/libexec/ubuntu-tweaks/ibus-empty-surroundings/ibus-daemon"; '
                        'if [ "$XDG_SESSION_TYPE" = wayland ] && [ -x "$$c" ] && [ ! -L "$$c" ] && '
                        '[ "$$(LC_ALL=C /usr/bin/dpkg-query --admindir=/var/lib/dpkg -W '
                        'ibus libglib2.0-0t64 libibus-1.0-5 2>/dev/null | /usr/bin/tr -s "[:space:]" " ")" '
                        '= "ibus 1.5.34~rc2-1 libglib2.0-0t64:amd64 2.88.0-1ubuntu0.1 libibus-1.0-5:amd64 1.5.34~rc2-1 " ] '
                        f'&& [ "$$(/usr/bin/sha256sum < "$$c")" = "{hashlib.sha256(self.payload).hexdigest()}  -" ]; '
                        'then d=$$c; fi; exec "$$d" --panel disable $([ "$XDG_SESSION_TYPE" = "x11" ] && echo "--xim")\' '
                        f"ibus %h {text.splitlines()[0].split()[-2]}",
                        "",
                    ]
                )
                if checkpoint == "guarded":
                    _, recipe, digest = self.dropin.read_text().splitlines()[0].split()[-3:]
                    text = ibus_module.dropin_text(builder.BASE_VERSION, recipe, digest, legacy_query=True)
                if checkpoint in ("reload", "original"):
                    text = text.replace(
                        f"ibus-empty-surroundings {builder.BASE_VERSION} ", "ibus-empty-surroundings ", 1
                    )
                if checkpoint == "original":
                    text = text.rsplit(" ", 1)[0] + "\n"
                self.dropin.unlink()
                self.module.legacy_dropin.write_text(text)
                self.module.retire()
                self.assertFalse(self.dropin.exists())
                self.assertFalse(self.module.legacy_dropin.exists())
                self.assertFalse(self.daemon.exists())
                self.assertEqual(self.manager.loaded, [])

    def test_preview_refuses_fifo_at_either_owned_path_without_blocking(self) -> None:
        self.module.apply()
        for path in (self.dropin, self.daemon):
            with self.subTest(path=path.name):
                payload = path.read_bytes()
                mode = path.stat().st_mode & 0o777
                path.unlink()
                os.mkfifo(path)
                try:
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            "import os,sys; from pathlib import Path; "
                            "from ibus_empty_surroundings import IbusEmptySurroundings; "
                            "m=IbusEmptySurroundings(Path(sys.argv[1]),os.geteuid()); "
                            f"m.supported_release=lambda: {builder.BASE_VERSION!r}; print(*m.plan())",
                            str(self.home),
                        ],
                        env=dict(os.environ, PYTHONPATH=os.pathsep.join((str(MODULE), str(MODULE.parents[1])))),
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=3,
                    )
                    self.assertIn("not a regular file", result.stdout)
                finally:
                    path.unlink()
                    path.write_bytes(payload)
                    path.chmod(mode)

    def test_retire_never_removes_unrecognized_destination(self) -> None:
        self.module.apply()
        self.dropin.write_text("# owner-maintained override\n")
        with self.assertRaises(NeedsManual):
            self.module.retire()
        self.assertTrue(self.daemon.exists())
        self.assertEqual(self.dropin.read_text(), "# owner-maintained override\n")

    def test_apply_refuses_symlinked_parent_before_build(self) -> None:
        outside = self.home / "elsewhere"
        outside.mkdir()
        self.daemon.parent.parent.mkdir(parents=True)
        self.daemon.parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(NeedsManual):
            self.module.apply()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(self.dropin.exists())
        self.build.assert_not_called()

    def test_disabled_retires_only_its_files(self) -> None:
        self.manager.available = False
        self.assertTrue(all(finding.ok for finding in self.module.retired_findings()))
        self.manager.available = True
        self.module.apply()
        neighbor = self.dropin.with_name("20-owner.conf")
        neighbor.write_text("# unrelated\n")
        self.module.retire()
        self.module.retire()
        self.assertEqual(self.manager.loaded, [])
        self.assertEqual(self.manager.reloads, 2)
        self.assertEqual(neighbor.read_text(), "# unrelated\n")
        self.assertFalse(self.daemon.exists())
        self.assertFalse(self.dropin.exists())
        self.assertTrue(all(finding.ok for finding in self.module.retired_findings()))

    def test_apply_retries_pending_manager_reload_without_rebuilding(self) -> None:
        self.manager.reload_fails = True
        with self.assertRaisesRegex(NeedsManual, "daemon-reload"):
            self.module.apply()
        self.assertTrue(self.daemon.is_file())
        self.assertFalse(all(finding.ok for finding in self.module.findings()))
        self.assertEqual(self.manager.loaded, [])
        self.manager.reload_fails = False
        self.module.apply()
        self.build.assert_called_once()
        self.assertEqual(self.manager.loaded, [self.dropin])
        self.assert_converged()

    def test_retirement_retries_if_manager_still_has_removed_dropin(self) -> None:
        self.module.apply()
        self.manager.reload_fails = True
        with self.assertRaisesRegex(NeedsManual, "daemon-reload"):
            self.module.retire()
        self.assertFalse(self.dropin.exists())
        self.assertFalse(all(finding.ok for finding in self.module.retired_findings()))
        self.manager.available = False
        self.assertFalse(all(finding.ok for finding in self.module.retired_findings()))
        with self.assertRaisesRegex(NeedsManual, "daemon-reload"):
            self.module.retire()
        self.manager.available = True
        self.manager.reload_fails = False
        self.module.retire()
        self.assertEqual(self.manager.loaded, [])
        self.assertTrue(all(finding.ok for finding in self.module.retired_findings()))

    def test_dropin_routes_only_exact_wayland_binary_to_candidate(self) -> None:
        self.module.apply()
        query = self.home / "fake-dpkg-query"
        query.write_text(
            "#!/bin/sh\n"
            'if printf "%s\\n" "$@" | grep -q db:Status-Status; then\n'
            '  status=installed; if test "$FIXTURE_PARTIAL" = yes; then status=unpacked; fi\n'
            '  printf "%s" "$FIXTURE_PACKAGES" | /usr/bin/sed "s/$/ $status/"\n'
            'else printf "%s" "$FIXTURE_PACKAGES"; fi\n'
            'case " $* " in *" libglib2.0-0t64 "*) printf "libglib2.0-0t64:i386 2.88.0-1ubuntu0.1\\n";; esac\n'
        )
        query.chmod(0o700)
        exact = "ibus 1.5.34~rc2-1\nlibglib2.0-0t64:amd64 2.88.0-1ubuntu0.1\nlibibus-1.0-5:amd64 1.5.34~rc2-1\n"
        candidate = [str(self.daemon), "--panel", "disable"]
        stock = ["/usr/bin/ibus-daemon", "--panel", "disable"]

        vendor = self.home / "vendor.service"
        vendor.write_bytes(b"supported vendor unit")
        vendor_digest = hashlib.sha256(vendor.read_bytes()).hexdigest()

        def argv(session: str, packages: str, *, partial: bool = False) -> list[str]:
            exec_start = self.dropin.read_text().splitlines()[-1].removeprefix("ExecStart=")
            argv_tokens = shlex.split(exec_start)
            # Preserve the launcher's branches and real checksum; replace only exec and the package database.
            command = argv_tokens[2].replace("$$", "$").replace('exec "$d"', 'printf "%s\\n" "$d"')
            command = command.replace("exec /proc/self/fd/3", 'printf "%s\\n" "$c"').replace(
                "--panel disable; fi; }", "--panel disable; exit 0; fi; }"
            )
            command = command.replace("/usr/bin/dpkg-query", str(query))
            command = command.replace(str(ibus_module.STOCK_UNIT), str(vendor))
            command = command.replace(ibus_module.STOCK_UNIT_SHA256, vendor_digest)
            return subprocess.run(
                ["/bin/sh", "-c", command, argv_tokens[3], str(self.home), *argv_tokens[5:]],
                env=dict(
                    os.environ,
                    XDG_SESSION_TYPE=session,
                    FIXTURE_PACKAGES=packages,
                    FIXTURE_PARTIAL="yes" if partial else "no",
                ),
                capture_output=True,
                text=True,
                check=True,
                timeout=3,
            ).stdout.splitlines()

        self.assertEqual(argv("wayland", exact), candidate)
        self.assertEqual(argv("wayland", exact, partial=True), stock)
        vendor.write_bytes(b"modified vendor unit")
        self.assertEqual(argv("wayland", exact), stock)
        vendor.unlink()
        self.assertEqual(argv("wayland", exact), stock)
        vendor.write_bytes(b"supported vendor unit")
        self.assertEqual(argv("x11", exact), [*stock, "--xim"])
        self.assertEqual(argv("", exact), stock)
        self.assertEqual(argv("wayland", exact.replace("~rc2-1", "~rc2-1ubuntu0.1")), stock)
        mixed = exact.replace("ibus 1.5.34~rc2-1", "ibus 1.5.34~rc2-1ubuntu0.1")
        self.assertEqual(argv("wayland", mixed), stock)
        self.assertEqual(argv("wayland", exact.replace("~rc2-1", "~rc2-2")), stock)
        updated = exact.replace("~rc2-1", "~rc2-1ubuntu0.1")
        self.compatible = builder.SRU_VERSION
        self.module.apply()
        self.assertEqual(argv("wayland", updated), candidate)
        self.assertEqual(argv("wayland", exact), stock)
        self.assertEqual(argv("wayland", mixed), stock)
        self.daemon.write_bytes(b"altered")
        self.assertEqual(argv("wayland", updated), stock)
        self.daemon.unlink()
        self.assertEqual(argv("wayland", updated), stock)
        os.mkfifo(self.daemon, 0o700)
        self.daemon.chmod(0o700)
        self.assertEqual(argv("wayland", updated), stock)


class LaunchRaceTest(unittest.TestCase):
    def test_launch_keeps_the_verified_file_when_retirement_unlinks_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            daemon = home / ibus_module.DAEMON_RELATIVE
            daemon.parent.mkdir(parents=True)
            daemon.write_bytes(Path("/usr/bin/true").read_bytes())
            daemon.chmod(0o700)
            digest = hashlib.sha256(daemon.read_bytes()).hexdigest()
            query = home / "packages"
            versions = "\n".join(
                f"{name} {version} installed"
                for name, version in ibus_module.expected_abi(builder.BASE_VERSION).items()
            )
            query.write_text(f"#!/bin/sh\nprintf '%s\\n' '{versions}'\n")
            query.chmod(0o700)
            sha = home / "sha"
            sha.write_text(
                "#!/bin/sh\nresult=$(/usr/bin/sha256sum) || exit\n"
                'case "$result" in "$FIXTURE_DIGEST  -") /usr/bin/unlink "$FIXTURE_DAEMON" || exit;; esac\n'
                'printf "%s\\n" "$result"\n'
            )
            sha.chmod(0o700)
            template = ibus_module.dropin_text(builder.BASE_VERSION, "a" * 64, digest)
            tokens = shlex.split(template.splitlines()[-1].removeprefix("ExecStart="))
            command = (
                tokens[2]
                .replace("$$", "$")
                .replace("/usr/bin/dpkg-query", str(query))
                .replace("/usr/bin/sha256sum", str(sha))
                .replace("/usr/bin/ibus-daemon", "/usr/bin/false")
            )
            result = subprocess.run(
                ["/bin/sh", "-c", command, tokens[3], str(home), *tokens[5:]],
                env=dict(os.environ, XDG_SESSION_TYPE="wayland", FIXTURE_DIGEST=digest, FIXTURE_DAEMON=str(daemon)),
                capture_output=True,
                text=True,
                timeout=3,
            )
            self.assertFalse(daemon.exists())
            self.assertEqual(result.returncode, 0, result.stderr)


class PlatformPreflightTest(unittest.TestCase):
    def test_only_whitelisted_matching_ibus_pairs_choose_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            unit = Path(temporary) / "fixture.service"
            unit.write_text("[Service]\nExecStart=/usr/bin/ibus-daemon\n")
            process = Process()
            module = IbusEmptySurroundings(Path(temporary), os.geteuid(), process)
            with (
                patch.object(
                    ibus_module.platform,
                    "freedesktop_os_release",
                    return_value={
                        "ID": "ubuntu",
                        "VERSION_CODENAME": "resolute",
                    },
                ),
                patch.object(ibus_module.platform, "machine", return_value="x86_64"),
                patch.object(ibus_module, "STOCK_UNIT", unit),
                patch.object(ibus_module, "STOCK_UNIT_SHA256", hashlib.sha256(unit.read_bytes()).hexdigest()),
                patch.object(process, "query") as query,
            ):
                for package, library, glib, expected in (
                    (builder.BASE_VERSION, builder.BASE_VERSION, "2.88.0-1ubuntu0.1", builder.BASE_VERSION),
                    (builder.SRU_VERSION, builder.SRU_VERSION, "2.88.0-1ubuntu0.1", builder.SRU_VERSION),
                    (builder.SRU_VERSION, builder.BASE_VERSION, "2.88.0-1ubuntu0.1", None),
                    (builder.BASE_VERSION, builder.SRU_VERSION, "2.88.0-1ubuntu0.1", None),
                    ("1.5.34~rc2-2", "1.5.34~rc2-2", "2.88.0-1ubuntu0.1", None),
                    (builder.SRU_VERSION, builder.SRU_VERSION, "2.88.0-1ubuntu0.2", None),
                ):
                    with self.subTest(package=package, library=library, glib=glib):
                        installed = (
                            f"ibus {package} installed\nlibibus-1.0-5:amd64 {library} installed\n"
                            f"libglib2.0-0t64:amd64 {glib} installed\n"
                        )
                        query.return_value = CommandResult(0, installed, "")
                        self.assertEqual(module.supported_release(), expected)
                raw = f"ibus {builder.BASE_VERSION}\nlibibus-1.0-5:amd64 {builder.BASE_VERSION}\nlibglib2.0-0t64:amd64 2.88.0-1ubuntu0.1\n"
                query.side_effect = lambda argv, **_kwargs: CommandResult(
                    0,
                    "".join(f"{line} unpacked\n" for line in raw.splitlines())
                    if any("db:Status-Status" in word for word in argv)
                    else raw,
                    "",
                )
                self.assertIsNone(module.supported_release())


class BuildPreflightTest(unittest.TestCase):
    def test_missing_exact_build_tools_stops_before_download(self) -> None:
        process = Process()
        with patch.object(process, "query", return_value=CommandResult(1, "", "missing package")) as query:
            with self.assertRaisesRegex(NeedsManual, "gcc-15"):
                builder.build_daemon(process, MODULE / "first-empty-snapshot.patch", builder.BASE_VERSION)
        query.assert_called_once()

    def test_same_size_wrong_source_never_reaches_extraction(self) -> None:
        calls = []

        def query(argv: list[str], **_kwargs: object) -> CommandResult:
            calls.append(argv)
            if "/usr/bin/dpkg-query" in argv:
                versions = {name: "release-build-tool" for name in builder.BUILD_TOOLS} | builder.BUILD_HEADERS
                return CommandResult(
                    0, "".join(f"{name} {version} installed\n" for name, version in versions.items()), ""
                )
            destination = Path(argv[argv.index("--output") + 1])
            destination.write_bytes(b"x" * builder.SOURCE_FILES[builder.SRU_VERSION][0][1])
            return CommandResult(0, "", "")

        process = Process()
        with patch.object(process, "query", side_effect=query):
            with self.assertRaisesRegex(ModuleError, "Ubuntu source checksum mismatch"):
                builder.build_daemon(process, MODULE / "first-empty-snapshot.patch", builder.SRU_VERSION)
        self.assertEqual(len(calls), 2)
        self.assertFalse(Path(calls[-1][calls[-1].index("--output") + 1]).parent.exists())
        self.assertTrue(any("1ubuntu0.1.dsc" in item for item in calls[-1]))
