"""Check private enrollment and rendered systemd units without accessing host devices."""

import importlib.machinery
import importlib.util
import io
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_loader(
    "provision", importlib.machinery.SourceFileLoader("provision", str(MODULE / "provision"))
)
assert SPEC is not None and SPEC.loader is not None
provision = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = provision
FINGERPRINT = "a" * 64


class ProvisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Path(SPEC.origin).is_file():
            raise AssertionError("No system module exists to validate private enrollment")
        SPEC.loader.exec_module(provision)

    def test_enrollment_requires_exact_schema_and_private_regular_file(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "selection.toml"
            data = f'seat = "seat0"\nkeyboard = "usb-FIXTURE-event-kbd"\nserial_sha256 = "{FINGERPRINT}"\n'
            path.write_text(data)
            path.chmod(0o600)
            uid = os.getuid()
            self.assertEqual(provision.read_enrollment(path, uid).keyboard, "usb-FIXTURE-event-kbd")
            for bad in (data.replace("FIXTURE", "x%h"), data + "unused = true\n", data.replace("seat0", "seat/0")):
                with self.subTest(bad=bad):
                    path.write_text(bad)
                    with self.assertRaises(provision.ProvisionError):
                        provision.read_enrollment(path, uid)
            path.write_text(data)
            path.chmod(0o644)
            with self.assertRaises(provision.ProvisionError):
                provision.read_enrollment(path, uid)
            moved = path.with_suffix(".bak")
            path.rename(moved)
            moved.chmod(0o600)
            path.symlink_to(moved)
            with self.assertRaises(provision.ProvisionError):
                provision.read_enrollment(path, uid)

    def test_deep_malformed_toml_reports_invalid_enrollment(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "selection.toml"
            path.write_text("seat = " + "[" * 1000)
            path.chmod(0o600)
            with self.assertRaisesRegex(provision.ProvisionError, "cannot read private enrollment"):
                provision.read_enrollment(path, os.getuid())

    @unittest.skipUnless(Path("/dev/shm").is_dir(), "requires a separate temporary filesystem")
    def test_selection_comes_from_private_runtime_not_capture_home(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory(dir="/dev/shm") as runtime:
            uid = os.getuid() or 65534
            root = Path(runtime)
            private = root / str(uid)
            private.mkdir(mode=0o700)
            pending = private / "stt-hold-enrollment.toml"
            pending.write_text(
                f'seat = "seat0"\nkeyboard = "usb-SELECTED-event-kbd"\nserial_sha256 = "{FINGERPRINT}"\n'
            )
            pending.chmod(0o600)
            if os.getuid() == 0:
                os.chown(private, uid, uid)
                os.chown(pending, uid, uid)
            with (
                patch.object(provision, "RUNTIME_USERS", root, create=True),
                patch.object(provision, "HELPER", root / "absent/stt_hold.py"),
                patch.object(provision, "OWNER", root / "absent-owner"),
                patch.object(provision, "invoking_account", return_value=SimpleNamespace(uid=uid, home=Path(home))),
            ):
                subject = provision.ScopedHold()
                self.assertEqual(subject.enrollment()[1].keyboard, "usb-SELECTED-event-kbd")
                private.chmod(0o755)
                with self.assertRaisesRegex(provision.ProvisionError, "private runtime directory"):
                    subject.enrollment()

    def test_saved_selection_is_bound_to_the_login_even_when_staging_is_absent(self):
        uid = os.getuid() or 65534
        selection = provision.Enrollment("seat0", "usb-SAVED-event-kbd", FINGERPRINT)
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            saved = root / ".enrollment.toml"
            saved.write_bytes(provision.enrollment_bytes(uid, selection))
            saved.chmod(0o644)
            read = provision.read_enrollment

            def read_saved_as_current_user(path, owner, **options):
                return read(path, os.getuid() if path == saved else owner, **options)

            with patch.multiple(
                provision,
                HELPER=root / "stt_hold.py",
                RUNTIME_USERS=root / "no-runtime",
                owner_record=lambda: str(uid),
                invoking_account=lambda env: SimpleNamespace(uid=uid, home=root),
                read_enrollment=read_saved_as_current_user,
            ):
                subject = provision.ScopedHold()
                self.assertEqual(
                    subject.enrollment(),
                    (
                        uid,
                        provision.Enrollment(
                            selection.seat,
                            selection.keyboard,
                            selection.serial_sha256,
                            pending=False,
                            account_sha256=provision.account_fingerprint(uid),
                        ),
                    ),
                )
                saved.chmod(0o600)
                self.assertEqual(subject.enrollment()[1].keyboard, selection.keyboard)
                with patch.object(provision, "account_fingerprint", return_value="b" * 64):
                    with self.assertRaisesRegex(provision.ProvisionError, "belongs to a different login"):
                        subject.enrollment()

    def test_missing_enrolled_link_requires_its_keyboard(self):
        enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        with (
            tempfile.TemporaryDirectory() as scratch,
            patch.multiple(
                provision,
                KEYBOARD_DIR=Path(scratch),
                trusted_directory=lambda path: None,
            ),
        ):
            with self.assertRaisesRegex(provision.NeedsManual, "connect the enrolled physical keyboard"):
                provision.check_keyboard(enrollment)
            subject = provision.ScopedHold()
            with patch.object(subject, "enrollment", return_value=(65534, enrollment)):
                self.assertIn("connect the enrolled physical keyboard", "\n".join(subject.plan()))

    def test_old_running_manager_is_rejected_before_any_install_writes(self):
        subject = provision.ScopedHold()
        enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        with (
            tempfile.TemporaryDirectory() as scratch,
            patch.object(subject, "enrollment", return_value=(65534, enrollment)),
            patch.object(provision, "systemctl") as systemctl,
            patch.object(provision, "check_enrollment_owner"),
            patch.object(provision, "owner_record", return_value="65534"),
            patch.object(provision, "write_file") as write,
        ):
            root = Path(scratch)

            def command(*args):
                answer = "systemd 259" if "--version" in args else "252.38"
                return SimpleNamespace(returncode=0, stdout=answer)

            with (
                patch.multiple(
                    provision, ENABLE_LINK=root / "enable", MARKERS=root / "markers", system_command=command
                ),
                self.assertRaisesRegex(provision.ProvisionError, "running systemd manager must be 253"),
            ):
                subject.reconcile()
            write.assert_not_called()
            systemctl.assert_not_called()

    def test_key_bitmap_requires_a_real_ctrl_alt_chord(self):
        self.assertTrue(provision.supports_chord("1000000000 60000000"))
        self.assertFalse(provision.supports_chord("0 60000000"))
        self.assertFalse(provision.supports_chord("1000000000 40000000"))
        self.assertFalse(provision.supports_chord("not a bitmap"))

    def test_runtime_only_enablement_is_drift(self):
        with (
            tempfile.TemporaryDirectory() as scratch,
            patch.multiple(
                provision,
                ENABLE_LINK=Path(scratch) / "no-persistent-enable-link",
                system_command=lambda *args: SimpleNamespace(returncode=0),
            ),
        ):
            self.assertFalse(provision.units_current())

    def test_unsafe_enrollment_directory_does_not_mean_retired(self):
        with tempfile.TemporaryDirectory() as scratch:
            owner = Path(scratch) / "owner"
            owner.write_text("65534\n")
            with (
                patch.object(provision, "OWNER", owner),
                patch.object(provision, "trusted_directory", side_effect=provision.ProvisionError("unsafe path")),
                self.assertRaisesRegex(provision.ProvisionError, "unsafe path"),
            ):
                provision.ScopedHold().retired_findings()

    def test_default_off_with_symlinked_application_root_and_no_installation(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            elsewhere = root / "volume"
            elsewhere.mkdir()
            (root / "opt").symlink_to(elsewhere, target_is_directory=True)
            with patch.multiple(
                provision,
                HELPER=root / "opt/stt-hold/stt_hold.py",
                OWNER=root / "no-owner",
                UNIT_DIR=root / "units",
                ENABLE_LINK=root / "units/wants/stt-hold.socket",
                MARKERS=root / "markers",
            ):
                self.assertTrue(all(result.ok for result in provision.ScopedHold().retired_findings()))
            (elsewhere / "stt-hold").mkdir()
            with patch.multiple(
                provision,
                HELPER=root / "opt/stt-hold/stt_hold.py",
                OWNER=root / "no-owner",
                UNIT_DIR=root / "units",
                ENABLE_LINK=root / "units/wants/stt-hold.socket",
                MARKERS=root / "markers",
                create=True,
            ):
                self.assertTrue(all(result.ok for result in provision.ScopedHold().retired_findings()))

    def test_writable_owner_file_is_an_unsafe_installation(self):
        with tempfile.TemporaryDirectory() as scratch:
            owner = Path(scratch) / "owner"
            owner.write_text("65534\n")
            owner.chmod(0o664)
            info = owner.lstat()
            with (
                patch.multiple(provision, OWNER=owner, trusted_directory=lambda *args, **kwargs: None),
                patch.object(
                    Path,
                    "lstat",
                    return_value=SimpleNamespace(
                        st_mode=info.st_mode,
                        st_uid=0,
                        st_size=info.st_size,
                    ),
                ),
            ):
                with self.assertRaisesRegex(provision.ProvisionError, "invalid durable enrollment owner"):
                    provision.ScopedHold().retired_findings()

    def test_unreadable_owner_is_reconcilable_drift_not_absence(self):
        with tempfile.TemporaryDirectory() as scratch:
            helper = Path(scratch) / "stt_hold.py"
            with (
                patch.multiple(
                    provision,
                    HELPER=helper,
                    OWNER=helper.parent / "owner",
                    trusted_directory=lambda *args, **kwargs: None,
                    invoking_account=lambda env: SimpleNamespace(uid=65534, home=helper.parent),
                ),
                patch.object(
                    Path,
                    "lstat",
                    return_value=SimpleNamespace(
                        st_mode=provision.stat.S_IFREG | 0o600,
                        st_uid=0,
                        st_size=6,
                    ),
                ),
                patch.object(Path, "read_text", side_effect=PermissionError),
            ):
                subject = provision.ScopedHold()
                for findings in (subject.findings(), subject.retired_findings()):
                    self.assertEqual(
                        [(f.ok, f.manual, f.subject) for f in findings],
                        [
                            (False, False, "readable durable enrollment owner"),
                        ],
                    )

    def test_unowned_matching_marker_survives_first_install(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            marker = root / "65534"
            marker.write_bytes(provision.MARKER)
            subject = provision.ScopedHold()
            with (
                patch.multiple(provision, MARKERS=root, owner_record=lambda: None),
                patch.object(
                    subject,
                    "enrollment",
                    return_value=(
                        65534,
                        provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT),
                    ),
                ),
                patch.object(provision, "system_command") as command,
            ):
                with self.assertRaisesRegex(provision.ProvisionError, "unowned stt-hold"):
                    subject.reconcile()
                self.assertEqual(marker.read_bytes(), provision.MARKER)
                command.assert_not_called()

    def test_first_install_cannot_reuse_a_static_helper_account(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            subject = provision.ScopedHold()
            enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
            with (
                patch.multiple(
                    provision,
                    HELPER=root / "helper",
                    OWNER=root / "owner",
                    UNIT_DIR=root / "units",
                    ENABLE_LINK=root / "enable",
                    MARKERS=root / "markers",
                ),
                patch.object(subject, "enrollment", return_value=(65534, enrollment)),
                patch.object(provision, "helper_account_available", return_value=False),
                patch.object(provision, "system_command") as system,
            ):
                with self.assertRaisesRegex(provision.NeedsManual, "reserved keyboard helper account already exists"):
                    subject.reconcile()
                system.assert_not_called()
            self.assertFalse((root / "owner").exists())

    def test_reapply_revokes_marker_on_static_conflict_without_touching_units(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            owner = root / "owner"
            owner.write_text("65534\n")
            marker = root / "65534"
            marker.write_bytes(provision.MARKER)
            subject = provision.ScopedHold()
            enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
            with (
                patch.multiple(provision, OWNER=owner, MARKERS=root, trusted_directory=lambda path: None),
                patch.object(subject, "enrollment", return_value=(65534, enrollment)),
                patch.object(provision, "helper_account_available", return_value=False),
                patch.object(provision, "owner_record", return_value="65534"),
                patch.object(provision, "system_command") as system,
            ):
                with self.assertRaisesRegex(provision.NeedsManual, "reserved keyboard helper account already exists"):
                    subject.reconcile()
                system.assert_not_called()
            self.assertFalse(marker.exists())
            self.assertEqual(owner.read_text(), "65534\n")

    def test_first_install_rejects_runtime_only_socket_before_claiming_ownership(self):
        subject = provision.ScopedHold()
        enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            helper = root / "app/stt_hold.py"

            def command(*args):
                if "--property=Version" in args:
                    return SimpleNamespace(returncode=0, stdout="259.9\n")
                if "list-units" in args:
                    return SimpleNamespace(returncode=0, stdout=f"{provision.SOCKET} loaded active listening\n")
                if "show" in args:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=(
                            "Id=stt-hold.socket\n"
                            "FragmentPath=/run/systemd/system/stt-hold.socket\n"
                            "DropInPaths=\nNeedDaemonReload=no\nLoadState=loaded\n\n"
                            "Id=stt-hold@provision-check.service\n"
                            "FragmentPath=\nDropInPaths=\nNeedDaemonReload=no\nLoadState=not-found\n"
                        ),
                    )
                return SimpleNamespace(returncode=0, stdout="259.9\n")

            with (
                patch.multiple(
                    provision,
                    HELPER=helper,
                    MARKERS=root / "markers",
                    RUNTIME=root / "runtime",
                    ENABLE_LINK=root / "units/wants/stt-hold.socket",
                    UNIT_DIR=root / "units",
                    check_keyboard=lambda enrollment: None,
                    instance_overrides_absent=lambda: True,
                    trusted_directory=lambda *args, **kwargs: None,
                    system_command=command,
                ),
                patch.object(subject, "enrollment", return_value=(65534, enrollment)),
                patch.object(subject, "files", return_value={}),
                patch.object(subject, "installation_findings", return_value=[provision.Finding(False, "drift")]),
                patch.object(provision, "write_file") as write,
                patch.object(provision, "systemctl") as systemctl,
            ):
                with self.assertRaisesRegex(provision.ProvisionError, "unowned.*systemd"):
                    subject.reconcile()
                write.assert_not_called()
                systemctl.assert_not_called()

    def test_default_off_without_owner_does_not_inspect_an_unrelated_marker_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            helper = Path(directory) / "absent-module/stt_hold.py"
            marker = Path(directory) / "unrelated-parent/markers"
            with (
                patch.multiple(provision, HELPER=helper, MARKERS=marker, OWNER=Path(directory) / "absent-owner"),
                patch.object(provision, "trusted_directory", side_effect=AssertionError("unrelated path checked")),
            ):
                self.assertTrue(all(result.ok for result in provision.ScopedHold().retired_findings()))

    def test_enrollment_withdrawn_during_activation_never_publishes_marker(self):
        subject = provision.ScopedHold()
        enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        for existing, replacement in (
            (False, provision.NeedsManual("withdrawn")),
            (True, (65534, provision.Enrollment("seat1", enrollment.keyboard, FINGERPRINT))),
        ):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                markers = root / "markers"
                markers.mkdir()
                enable = root / "enable"
                socket_unit = root / provision.SOCKET
                if existing:
                    enable.symlink_to(socket_unit)

                with (
                    patch.multiple(
                        provision,
                        HELPER=root / "stt_hold.py",
                        OWNER=root / "owner",
                        MARKERS=markers,
                        RUNTIME=root / "runtime",
                        ENABLE_LINK=enable,
                        UNIT_DIR=root,
                        owner_record=lambda: "65534",
                        check_enrollment_owner=lambda uid: None,
                        system_command=lambda *args: SimpleNamespace(returncode=0, stdout="259.9"),
                        trusted_directory=lambda *args, **kwargs: None,
                        check_keyboard=lambda enrollment: None,
                        check_enable_link=lambda: None,
                        manager_uses_units=lambda: True,
                        instance_overrides_absent=lambda: True,
                        verified_runtime=lambda owned: [],
                        units_current=lambda: True,
                        socket_matches=lambda uid: True,
                        expected_listener=lambda path: True,
                    ),
                    patch.object(
                        subject,
                        "enrollment",
                        side_effect=((65534, enrollment), (65534, enrollment), (65534, enrollment), replacement),
                    ),
                    patch.object(subject, "files", return_value={}),
                    patch.object(subject, "installation_findings", return_value=[provision.Finding(False, "drift")]),
                    patch.object(provision, "systemctl"),
                    patch.object(provision, "stop_runtime") as stop,
                ):
                    with self.assertRaises((provision.NeedsManual, provision.ProvisionError)):
                        subject.reconcile()
                    self.assertEqual(stop.call_count, 2)
                    self.assertFalse((markers / "65534").exists())
                    self.assertEqual(enable.is_symlink(), existing)

    def test_noncanonical_saved_selection_is_rewritten_without_staged_file(self):
        subject = provision.ScopedHold()
        uid = 65534
        selection = provision.Enrollment("seat0", "usb-SAVED-event-kbd", FINGERPRINT, pending=False)
        canonical = provision.enrollment_bytes(uid, selection)
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            root.chmod(0o755)
            saved = root / ".enrollment.toml"
            saved.write_bytes(canonical + b"# valid but not canonical\n")
            with (
                patch.multiple(
                    provision,
                    HELPER=root / "stt_hold.py",
                    OWNER=root / "owner",
                    MARKERS=root,
                    RUNTIME=root / "runtime",
                    UNIT_DIR=root,
                    ENABLE_LINK=root / "enable",
                    owner_record=lambda: str(uid),
                    check_enrollment_owner=lambda uid: None,
                    system_command=lambda *args: SimpleNamespace(returncode=0, stdout="259.9"),
                    trusted_directory=lambda *args, **kwargs: None,
                    check_keyboard=lambda enrollment: None,
                    manager_uses_units=lambda: True,
                    instance_overrides_absent=lambda: True,
                    verified_runtime=lambda owned: [],
                    units_current=lambda: True,
                    socket_matches=lambda uid: True,
                    expected_listener=lambda path: True,
                    check_enable_link=lambda: None,
                    matches=lambda path, content: path.is_file() and path.read_bytes() == content,
                ),
                patch.object(subject, "enrollment", return_value=(uid, selection)),
                patch.object(subject, "files", return_value={}),
                patch.object(
                    subject,
                    "installation_findings",
                    side_effect=lambda *args: [
                        provision.Finding(saved.read_bytes() == canonical, "saved selection"),
                    ],
                ),
                patch.object(provision, "systemctl") as command,
            ):
                subject.reconcile()
                self.assertEqual(saved.read_bytes(), canonical)
                command.reset_mock()
                subject.reconcile()
                command.assert_not_called()

    def test_conflicting_enable_link_is_rejected_before_runtime_mutations(self):
        subject = provision.ScopedHold()
        enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        with tempfile.TemporaryDirectory() as scratch:
            link = Path(scratch) / "stt-hold.socket"
            link.symlink_to("wrong.socket")
            with (
                patch.object(subject, "enrollment", return_value=(60000, enrollment)),
                patch.object(subject, "findings", return_value=[provision.Finding(False, "drift")]),
                patch.object(provision, "check_keyboard"),
                patch.object(provision, "trusted_directory"),
                patch.object(provision, "check_enrollment_owner"),
                patch.object(provision, "owner_record", return_value="60000"),
                patch.object(provision, "system_command", return_value=SimpleNamespace(returncode=0, stdout="259.9")),
                patch.object(provision, "ENABLE_LINK", link),
                patch.object(provision, "stop_runtime", side_effect=AssertionError("listener was stopped")),
            ):
                with self.assertRaisesRegex(provision.ProvisionError, "conflicting persistent socket enablement"):
                    subject.reconcile()
            self.assertEqual(link.readlink(), Path("wrong.socket"))

    def test_root_can_revoke_an_orphan_without_the_enrolled_account(self):
        subject = provision.ScopedHold()
        with patch.object(provision, "owner_record", return_value="60000"):
            for caller, uid in ((0, 60000), (60000, 60000), (60001, None)):
                with (
                    self.subTest(caller=caller),
                    patch.object(
                        provision,
                        "invoking_account",
                        return_value=SimpleNamespace(uid=caller),
                    ),
                ):
                    self.assertEqual(subject.retirement_uid(), uid)

    def test_root_retires_using_saved_identity_after_account_deletion_or_reuse(self):
        uid = 65534
        selected = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        passwd_outcomes = ({"side_effect": KeyError(uid)}, {"return_value": SimpleNamespace(pw_name="replacement")})
        for passwd in passwd_outcomes:
            with self.subTest(passwd=passwd), tempfile.TemporaryDirectory() as scratch:
                root = Path(scratch)
                provider = provision.ScopedHold()
                mark = root / str(uid)
                mark.write_bytes(provision.MARKER)
                owner = root / "owner"
                owner.write_text(f"{uid}\n")
                with (
                    patch.multiple(
                        provision,
                        UNIT_DIR=root,
                        HELPER=root / "stt_hold.py",
                        MARKERS=root,
                        OWNER=owner,
                        RUNTIME=root / "runtime",
                        ENABLE_LINK=root / "enable",
                        trusted_directory=lambda path: None,
                        instance_overrides_absent=lambda: True,
                        verified_runtime=lambda owned: [provision.SOCKET],
                    ),
                    patch.object(provider, "retirement_uid", return_value=uid),
                    patch.object(provision, "open_private", side_effect=lambda path, *args: path.read_bytes()),
                    patch.object(
                        provision, "matches", side_effect=lambda path, expected: path.read_bytes() == expected
                    ),
                    patch.object(provision, "systemctl") as control,
                ):
                    with patch.object(provision.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="original")):
                        for name, content in provision.render_units(uid, selected).items():
                            (root / name).write_bytes(content)
                        provision.saved_enrollment().write_bytes(provision.enrollment_bytes(uid, selected))
                    with patch.object(provision.pwd, "getpwuid", **passwd):
                        provider.remove_installation()
                    control.assert_any_call("stop", provision.SOCKET)
                self.assertFalse(mark.exists())
                self.assertFalse(owner.exists())
                self.assertFalse((root / provision.SOCKET).exists())

    def test_device_seat_drift_is_reported_for_current_units(self):
        subject = provision.ScopedHold()
        enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        with (
            patch.object(subject, "enrollment", return_value=(60000, enrollment)),
            patch.object(subject, "files", return_value={}),
            patch.multiple(
                provision,
                safe_directories=lambda *args: True,
                marker_directory_readable=lambda: True,
                account_fingerprint=lambda uid: FINGERPRINT,
                owner_record=lambda: "60000",
                units_current=lambda: True,
                socket_matches=lambda uid: True,
                marker_paths=lambda: [provision.MARKERS / "60000"],
                matches=lambda *args: True,
            ),
            patch.object(provision, "check_keyboard", side_effect=provision.ProvisionError("wrong seat")),
        ):
            findings = subject.findings()
        self.assertEqual([finding.detail for finding in findings if not finding.ok], ["wrong seat"])

    def test_manager_query_error_does_not_mean_stopped(self):
        with patch.object(provision, "system_command", return_value=SimpleNamespace(returncode=1, stdout="")):
            with self.assertRaisesRegex(provision.ProvisionError, "cannot determine listener and helper state"):
                provision.verified_runtime(owned=True)

    def test_owned_broken_template_can_be_repaired_but_not_stopped_as_active(self):
        socket = provision.SOCKET
        instance = "stt-hold@provision-check.service"
        properties = {
            socket: {"FragmentPath": "", "DropInPaths": "", "LoadState": "not-found"},
            instance: {
                "FragmentPath": str(provision.UNIT_DIR / provision.SERVICE),
                "DropInPaths": "",
                "LoadState": "bad-setting",
                "Names": instance,
                "NeedDaemonReload": "no",
                "PropagatesStopTo": "",
                "BoundBy": "",
                "ConsistsOf": "",
                "RequiredBy": "",
            },
        }
        with (
            patch.object(provision, "manager_properties", return_value=properties),
            patch.object(provision, "system_command", return_value=SimpleNamespace(returncode=0, stdout="")) as command,
        ):
            self.assertEqual(provision.verified_runtime(owned=True), [])
            command.return_value.stdout = f"{instance} bad-setting active running\n"
            with self.assertRaisesRegex(provision.ProvisionError, "unowned or unverifiable"):
                provision.verified_runtime(owned=True)

    def test_changed_effective_unit_with_stop_propagation_is_not_owned(self):
        instance = "stt-hold@provision-check.service"
        socket = provision.SOCKET
        loaded = {
            "FragmentPath": str(provision.UNIT_DIR / socket),
            "DropInPaths": "",
            "LoadState": "loaded",
            "NeedDaemonReload": "no",
            "Names": socket,
            "PropagatesStopTo": "unrelated.service",
            "BoundBy": "",
            "ConsistsOf": "",
            "RequiredBy": "",
        }
        absent = {"FragmentPath": "", "DropInPaths": "", "LoadState": "not-found"}
        with (
            patch.object(provision, "manager_properties", return_value={socket: loaded, instance: absent}),
            patch.object(
                provision,
                "system_command",
                return_value=SimpleNamespace(
                    returncode=0,
                    stdout=f"{socket} loaded active listening\n",
                ),
            ),
        ):
            with self.assertRaisesRegex(provision.ProvisionError, "unowned or unverifiable"):
                provision.verified_runtime(owned=True)

    def test_manager_peer_credentials_do_not_trust_a_listener_just_by_uid(self):
        with tempfile.TemporaryDirectory() as scratch, socket.socket(socket.AF_UNIX) as listener:
            address = Path(scratch) / "stt.sock"
            listener.bind(str(address))
            listener.listen()
            self.assertTrue(provision.expected_listener(address, pid=os.getpid(), uid=os.getuid()))
            self.assertFalse(provision.expected_listener(address, pid=1, uid=os.getuid()))
            self.assertFalse(provision.expected_listener(address, pid=os.getpid(), uid=os.getuid() ^ 1))

    def test_instance_specific_override_is_not_hidden_by_clean_template_probe(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            helper = root / "units"
            helper.mkdir()
            template = helper / provision.SERVICE
            socket_unit = helper / provision.SOCKET
            template.touch()
            overrides = root / "runtime"
            overrides.mkdir()
            with patch.multiple(
                provision,
                UNIT_DIR=helper,
                system_command=lambda *args: SimpleNamespace(
                    returncode=0,
                    stdout=f"{helper} {overrides}" if "--property=UnitPath" in args else "",
                ),
                manager_properties=lambda names: {
                    name: {
                        "FragmentPath": str(socket_unit if name == provision.SOCKET else template),
                        "LoadState": "loaded",
                        "DropInPaths": "",
                        "NeedDaemonReload": "no",
                        "Names": name,
                        "PropagatesStopTo": "",
                        "BoundBy": "",
                        "ConsistsOf": "",
                        "RequiredBy": "",
                    }
                    for name in names
                },
            ):
                self.assertTrue(provision.manager_uses_units())
                drop_in = overrides / "stt-hold@7.service.d"
                drop_in.mkdir()
                (drop_in / "override.conf").write_text("[Service]\nExecStart=\nExecStart=/usr/bin/false\n")
                self.assertFalse(provision.manager_uses_units())
                drop_in.rename(overrides / "keyboard@7.service.d")
                (overrides / "keyboard@.service").symlink_to(template)
                self.assertFalse(provision.manager_uses_units())

    def test_foreign_marker_blocks_mutation_without_durable_owner(self):
        with (
            tempfile.TemporaryDirectory() as scratch,
            patch.object(provision, "MARKERS", Path(scratch)),
            patch.object(provision, "trusted_directory"),
        ):
            stale = Path(scratch) / "60001"
            stale.touch()
            with self.assertRaisesRegex(provision.ProvisionError, "conflicting numeric opt-in marker"):
                provision.check_enrollment_owner(60000)
            self.assertTrue(stale.is_file())

    def test_default_off_does_not_touch_unowned_same_named_files(self):
        with tempfile.TemporaryDirectory() as scratch:
            socket_unit = Path(scratch) / "stt-hold.socket"
            socket_unit.write_text("manually created")
            with patch.multiple(provision, UNIT_DIR=Path(scratch), owner_record=lambda: None):
                self.assertTrue(all(result.ok for result in provision.ScopedHold().retired_findings()))
                self.assertEqual(socket_unit.read_text(), "manually created")

    def test_orphaned_enrollment_reports_conflict_without_stopping_or_deleting_units(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            socket_unit = root / provision.SOCKET
            socket_unit.write_text("existing unit")
            marker = root / "65534"
            marker.write_bytes(provision.MARKER)
            marker.chmod(0o600)
            with patch.multiple(
                provision,
                UNIT_DIR=root,
                MARKERS=root,
                owner_record=lambda: None,
                invoking_account=lambda env: SimpleNamespace(uid=65534),
                safe_directories=lambda *args: True,
                stop_runtime=lambda: self.fail("ambiguous listener was stopped"),
            ):
                subject = provision.ScopedHold()
                self.assertTrue(any(not item.ok and item.manual for item in subject.retired_findings()))
                with self.assertRaisesRegex(provision.NeedsManual, "owner record"):
                    subject.remove_installation()
                self.assertTrue(socket_unit.exists())
                socket_unit.unlink()
                self.assertTrue(any(not item.ok and item.manual for item in subject.retired_findings()))
                with self.assertRaisesRegex(provision.NeedsManual, "owner record"):
                    subject.remove_installation()
            self.assertTrue(marker.exists())

    def test_unsafe_marker_directory_without_owner_is_a_manual_conflict(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            marker = root / "65534"
            marker.write_bytes(provision.MARKER)
            root.chmod(0o775)
            with patch.multiple(
                provision,
                MARKERS=root,
                OWNER=root / "absent-owner",
                invoking_account=lambda env: SimpleNamespace(uid=65534),
                safe_directories=lambda *paths: False,
            ):
                subject = provision.ScopedHold()
                self.assertTrue(any(not finding.ok and finding.manual for finding in subject.retired_findings()))
                with self.assertRaises(provision.NeedsManual):
                    subject.remove_installation()
            self.assertEqual(marker.read_bytes(), provision.MARKER)

    def test_retirement_revokes_marker_without_stopping_overridden_systemd_unit(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            marker = root / "65534"
            marker.write_bytes(provision.MARKER)
            unit = root / provision.SOCKET
            unit.write_text("unit with a loaded override")
            with (
                patch.multiple(
                    provision,
                    UNIT_DIR=root,
                    MARKERS=root,
                    owner_record=lambda: "65534",
                    invoking_account=lambda env: SimpleNamespace(uid=65534),
                    trusted_directory=lambda path: None,
                    instance_overrides_absent=lambda: True,
                    require_owned_fragments=lambda uid: None,
                    system_command=lambda *args: SimpleNamespace(
                        returncode=0,
                        stdout=f"{provision.SOCKET} loaded active listening\n",
                    ),
                    manager_properties=lambda names: {
                        provision.SOCKET: {
                            "FragmentPath": str(unit),
                            "DropInPaths": str(root / "override.conf"),
                            "LoadState": "loaded",
                        },
                        "stt-hold@provision-check.service": {
                            "FragmentPath": "",
                            "DropInPaths": "",
                            "LoadState": "not-found",
                        },
                    },
                ),
                patch.object(provision, "systemctl") as systemctl,
            ):
                with self.assertRaisesRegex(provision.ProvisionError, "unowned or unverifiable"):
                    provision.ScopedHold().remove_installation()
                self.assertFalse(marker.exists())
                self.assertTrue(unit.exists())
                systemctl.assert_not_called()

    def test_retirement_revokes_owner_even_with_unrelated_numeric_marker(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            enroll, foreign = root / "65534", root / "65533"
            for marker in (enroll, foreign):
                marker.write_bytes(provision.MARKER)
            with (
                patch.multiple(
                    provision,
                    UNIT_DIR=root / "units",
                    HELPER=root / "helper/stt_hold.py",
                    OWNER=root / "owner",
                    ENABLE_LINK=root / "enable",
                    RUNTIME=root / "runtime",
                    MARKERS=root,
                    owner_record=lambda: "65534",
                    invoking_account=lambda env: SimpleNamespace(uid=65534),
                    trusted_directory=lambda path: None,
                    verified_runtime=lambda owned: [],
                    instance_overrides_absent=lambda: True,
                ),
                patch.object(provision, "systemctl"),
            ):
                provision.ScopedHold().remove_installation()
                with patch.object(provision, "owner_record", return_value=None):
                    self.assertTrue(all(finding.ok for finding in provision.ScopedHold().retired_findings()))
            self.assertFalse(enroll.exists())
            self.assertEqual(foreign.read_bytes(), provision.MARKER)

    def test_retirement_does_not_adopt_modified_unit_or_remove_foreign_enablement(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            unit = root / provision.SOCKET
            unit.write_text("[Install]\nAlso=ssh.service\n")
            enable = root / "module-wants"
            enable.symlink_to(unit)
            unrelated = root / "ssh-wants"
            unrelated.symlink_to(root / "ssh.service")
            with (
                patch.multiple(
                    provision,
                    UNIT_DIR=root,
                    HELPER=root / "helper/stt_hold.py",
                    OWNER=root / "owner",
                    ENABLE_LINK=enable,
                    RUNTIME=root / "runtime",
                    MARKERS=root / "markers",
                    verified_runtime=lambda owned: [],
                    trusted_directory=lambda path: None,
                    check_enable_link=lambda: None,
                    instance_overrides_absent=lambda: True,
                ),
                patch.object(provision.ScopedHold, "retirement_uid", return_value=65534),
                patch.object(provision, "systemctl") as control,
            ):
                with self.assertRaisesRegex(provision.NeedsManual, "fragments differ"):
                    provision.ScopedHold().remove_installation()
                control.assert_not_called()
            self.assertTrue(enable.is_symlink())
            self.assertTrue(unrelated.is_symlink())

    def test_conflicting_runtime_socket_keeps_retirement_ownership(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            owner = root / "owner"
            owner.write_text("65534\n")
            node = root / "65534.v1.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                peer.bind(str(node))
            node.chmod(0o660)
            with (
                patch.multiple(
                    provision,
                    UNIT_DIR=root,
                    HELPER=root / "helper/stt_hold.py",
                    OWNER=owner,
                    ENABLE_LINK=root / "enable",
                    RUNTIME=root,
                    MARKERS=root / "markers",
                    verified_runtime=lambda owned: [],
                    trusted_directory=lambda path: None,
                    instance_overrides_absent=lambda: True,
                ),
                patch.object(provision.ScopedHold, "retirement_uid", return_value=65534),
                patch.object(provision, "systemctl"),
            ):
                with self.assertRaisesRegex(provision.NeedsManual, "conflicting runtime socket"):
                    provision.ScopedHold().remove_installation()
            self.assertTrue(node.is_socket())
            self.assertEqual(owner.read_text(), "65534\n")

    def test_search_only_marker_directory_cannot_pass_installation_check(self):
        with tempfile.TemporaryDirectory() as scratch:
            markers = Path(scratch)
            markers.chmod(0o711)
            with patch.multiple(provision, MARKERS=markers, safe_directories=lambda *paths: True):
                subject = provision.ScopedHold()
                enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
                result = subject.installation_findings(65534, enrollment, {})
                self.assertEqual(result[-1].subject, "readable opt-in marker directory")

    def test_user_post_apply_check_converges_without_authorizing_root_lifecycle(self):
        uid = 65534
        subject = provision.ScopedHold()
        enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        root = Path("/fixture/runtime")
        path = root / f"{uid}.v1.sock"
        info = SimpleNamespace(
            st_mode=provision.stat.S_IFSOCK | 0o600, st_uid=uid, st_gid=0, st_ino=15, st_dev=os.makedev(0, 27)
        )
        pack = provision.struct.pack
        data = pack("=BBBBIII", socket.AF_UNIX, socket.SOCK_STREAM, 10, 0, 123, 0, 0)
        for kind, value in ((0, os.fsencode(path) + b"\0"), (1, pack("=II", 15, 27)), (7, pack("=I", 0))):
            data += pack("=HH", 4 + len(value), kind) + value + b"\0" * (-len(value) % 4)
        packet = pack("=IHHII", 16 + len(data), 20, 2, 1, 0) + data
        with (
            patch.multiple(
                provision,
                RUNTIME=root,
                trusted_directory=lambda path: None,
                safe_directories=lambda *paths: True,
                marker_directory_readable=lambda: True,
                keyboard_finding=lambda e: provision.Finding(True, "keyboard"),
                helper_account_available=lambda: True,
                units_current=lambda: True,
                marker_paths=lambda: [provision.MARKERS / str(uid)],
                matches=lambda *args: True,
            ),
            patch.object(subject, "files", return_value={}),
            patch.object(subject, "enrollment", return_value=(uid, enrollment)),
            patch.object(provision.os, "geteuid", return_value=uid) as effective_uid,
            patch.object(Path, "lstat", return_value=info),
            patch.object(provision.socket, "socket") as diag,
            patch.object(
                provision, "process_has_socket", side_effect=PermissionError("private PID 1 descriptors")
            ) as pid,
        ):
            diag.return_value.__enter__.return_value.recvmsg.return_value = (packet, [], 0, (0, 0))
            self.assertTrue(all(finding.ok for finding in subject.installation_findings(uid, enrollment)))
            self.assertEqual(provision.main(subject, ["check"], out=io.StringIO(), err=io.StringIO()), 0)
            pid.assert_not_called()
            effective_uid.return_value = 0
            with self.assertRaisesRegex(provision.ProvisionError, "live listener"):
                subject.installation_findings(uid, enrollment)

    def test_stale_socket_with_valid_metadata_cannot_pass_health_check(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            path = root / f"{os.getuid()}.v1.sock"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as original:
                original.bind(str(path))
                original.listen()
                self.assertTrue(provision.listening_socket_path(path, path.lstat(), os.getuid(), os.getpid()))
                self.assertFalse(provision.listening_socket_path(path, path.lstat(), os.getuid() ^ 1, os.getpid()))
                path.unlink()
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as replacement:
                    replacement.bind(str(path))
                path.chmod(0o600)
                info = path.lstat()
                self.assertFalse(provision.listening_socket_path(path, info, os.getuid(), os.getpid()))
                with (
                    patch.multiple(
                        provision,
                        RUNTIME=root,
                        trusted_directory=lambda path: None,
                    ),
                    patch.object(
                        Path,
                        "lstat",
                        return_value=SimpleNamespace(
                            st_mode=info.st_mode,
                            st_uid=info.st_uid,
                            st_gid=0,
                            st_dev=info.st_dev,
                            st_ino=info.st_ino,
                        ),
                    ),
                ):
                    self.assertFalse(provision.socket_matches(os.getuid()))

    def test_socket_query_finds_a_listener_after_sixteen_datagrams(self):
        path = Path("/fixture/socket")
        info = SimpleNamespace(st_ino=15, st_dev=os.makedev(0, 27))
        pack = provision.struct.pack

        def message(*attributes):
            data = pack("=BBBBIII", socket.AF_UNIX, socket.SOCK_STREAM, 10, 0, 0, 0, 0)
            for kind, value in attributes:
                data += pack("=HH", 4 + len(value), kind) + value + b"\0" * (-len(value) % 4)
            return pack("=IHHII", 16 + len(data), 20, 2, 1, 0) + data, [], 0, (0, 0)

        hit = message((0, os.fsencode(path) + b"\0"), (1, pack("=II", 15, 27)), (7, pack("=I", 0)))
        with (
            patch.object(provision.socket, "socket") as opened,
            patch.object(provision, "process_has_socket", return_value=True),
        ):
            receive = opened.return_value.__enter__.return_value.recvmsg
            receive.side_effect = [message()] * 16 + [hit]
            self.assertTrue(provision.listening_socket_path(path, info))
            receive.side_effect = OSError("truncated socket dump")
            with self.assertRaisesRegex(provision.ProvisionError, "live listener"):
                provision.listening_socket_path(path, info)

    def test_unsafe_parent_never_opens_installed_files(self):
        module = provision.ScopedHold()
        enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        with (
            patch.object(module, "enrollment", return_value=(60000, enrollment)),
            patch.object(provision, "safe_directories", return_value=False),
            patch.object(provision, "matches", side_effect=AssertionError("unsafe descendant read")),
        ):
            self.assertFalse(all(result.ok for result in module.findings()))

    def test_default_off_does_not_retire_another_accounts_interrupted_install(self):
        with (
            tempfile.TemporaryDirectory() as scratch,
            patch.object(provision, "MARKERS", Path(scratch)),
            patch.object(provision, "owner_record", return_value="60000"),
        ):
            for uid, would_retire in ((60000, True), (60001, False)):
                with (
                    self.subTest(uid=uid),
                    patch.object(
                        provision,
                        "invoking_account",
                        return_value=SimpleNamespace(uid=uid),
                    ),
                ):
                    findings = provision.ScopedHold().retired_findings()
                    self.assertEqual(any(not result.ok for result in findings), would_retire)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze is unavailable")
    def test_systemd_verifies_rendered_fixture_units(self):
        executable = shutil.which("systemd-analyze")
        version = subprocess.check_output([executable, "--version"], text=True, timeout=5)
        if int(version.split()[1]) < 253:
            self.skipTest("OpenFile requires systemd 253 or newer")
        enrollment = provision.Enrollment("seat0", "usb-FIXTURE-event-kbd", FINGERPRINT)
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            fixture = scratch / "fake-keyboard"
            fixture.write_bytes(b"not a device or raw input")
            files = provision.render_units(65534, enrollment)
            self.assertIn(
                b"OpenFile=/dev/input/by-id/usb-FIXTURE-event-kbd:keyboard:read-only\n", files["stt-hold@.service"]
            )
            self.assertIn(
                b"OpenFile=/dev/input/by-id/usb-FIXTURE-event-kbd:state:read-only\n", files["stt-hold@.service"]
            )
            self.assertIn(b"ListenStream=/run/stt-hold/65534.v1.sock\n", files["stt-hold.socket"])
            for name, data in files.items():
                rendered = data.replace(b"/dev/input/by-id/usb-FIXTURE-event-kbd", os.fsencode(fixture))
                (scratch / name).write_bytes(rendered)
            completed = subprocess.run(
                [
                    executable,
                    "--man=no",
                    "--generators=no",
                    "verify",
                    str(scratch / "stt-hold.socket"),
                    str(scratch / "stt-hold@.service"),
                ],
                text=True,
                capture_output=True,
                timeout=10,
            )
            self.assertEqual((completed.returncode, completed.stderr), (0, ""))


if __name__ == "__main__":
    unittest.main()
