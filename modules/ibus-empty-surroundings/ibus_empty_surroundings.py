"""Reconcile the first-empty-snapshot IBus workaround through ubuntu-tweak apply.

The user drop-in chooses the built daemon only on the known Ubuntu ABI. Apply and
retirement reload unit definitions; neither restarts or stops the running input method.
"""

from __future__ import annotations

import fcntl
import grp
import hashlib
import os
import platform
import pwd
import re
import shutil
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import build_ibus_daemon as builder
from ubuntu_tweaks.module_script import Finding, Module, ModuleError, NeedsManual, TempFail, read_owned_file, write_file
from ubuntu_tweaks.process import CommandResult, Process

MODULE_DIR = Path(__file__).resolve().parent
UNIT = "org.freedesktop.IBus.session.GNOME.service"
DROPIN_NAME = "90-ubuntu-tweaks-ibus-empty-surroundings.conf"
STOCK_UNIT = Path("/usr/lib/systemd/user") / UNIT
STOCK_UNIT_SHA256 = "1ad3746a9ddc25043661f936d34272bbbfb0b3854d346b11c4a83532bc6ea450"
SYSTEMCTL = ["/usr/bin/systemctl", "--user"]
DAEMON_RELATIVE = Path(".local/libexec/ubuntu-tweaks/ibus-empty-surroundings/ibus-daemon")
GENERATOR_NAME = "90-ubuntu-tweaks-ibus-empty-surroundings"
CONFIG_RELATIVE = Path(".config/systemd")
LEGACY_RELATIVE = CONFIG_RELATIVE / "user" / f"{UNIT}.d" / DROPIN_NAME
TEMPLATE_RELATIVE = LEGACY_RELATIVE.with_suffix(".conf.in")
PENDING_RETIREMENT = b"Managed by ubuntu-tweak: reload pending after IBus retirement\n"
IBUS_LIBRARY = "libibus-1.0-5:amd64"
GLIB_LIBRARY = "libglib2.0-0t64:amd64"
ABI_PACKAGES = ("ibus", GLIB_LIBRARY, IBUS_LIBRARY)


def expected_abi(release: str) -> dict[str, str]:
    return {
        "ibus": release,
        GLIB_LIBRARY: "2.88.0-1ubuntu0.1",
        IBUS_LIBRARY: release,
    }


LEGACY_ABI_QUERY = " ".join(name.partition(":")[0] for name in ABI_PACKAGES)
MARKER = re.compile(r"# Managed by ubuntu-tweak: ibus-empty-surroundings (?:(\S+) )?([a-f0-9]{64}) ([a-f0-9]{64})\n")


def dropin_text(
    release: str,
    recipe: str,
    digest: str,
    *,
    guard_vendor: bool = True,
    legacy_query: bool = False,
    check_status: bool = True,
) -> str:
    check_status = check_status and not legacy_query
    suffix = " installed" if check_status else ""
    versions = " ".join(f"{name} {version}{suffix}" for name, version in expected_abi(release).items())
    vendor_check = (
        f'[ -f "{STOCK_UNIT}" ] && [ "$$(/usr/bin/sha256sum < "{STOCK_UNIT}")" = "{STOCK_UNIT_SHA256}  -" ] && '
        '[ -f "$$c" ] && '
        if guard_vendor
        else ""
    )
    abi_query = LEGACY_ABI_QUERY if legacy_query else " ".join(ABI_PACKAGES)
    format_flag = '-f "$$3" ' if check_status else ""
    format_argument = builder.PACKAGE_FORMAT.replace("$", "$$").replace("\\", "\\\\")
    arguments = f" '{format_argument}'" if check_status else ""
    # Hold the verified inode open across exec when apply or retirement unlinks its name.
    choose_candidate = (
        f'; then {{ if [ "$$(/usr/bin/sha256sum <&3)" = "{digest}  -" ]; '
        'then exec /proc/self/fd/3 --panel disable; fi; } 3< "$$c"; fi; '
        if check_status
        else f' && [ "$$(/usr/bin/sha256sum < "$$c")" = "{digest}  -" ]; then d=$$c; fi; '
    )
    return (
        f"# Managed by ubuntu-tweak: ibus-empty-surroundings {release} {recipe} {digest}\n"
        "[Service]\nExecStart=\n"
        "ExecStart=sh -c 'd=/usr/bin/ibus-daemon; "
        f'c="$$1/{DAEMON_RELATIVE}"; '
        'if [ "$XDG_SESSION_TYPE" = wayland ] && '
        f'{vendor_check}[ -x "$$c" ] && [ ! -L "$$c" ] && '
        f'[ "$$(LC_ALL=C /usr/bin/dpkg-query --admindir=/var/lib/dpkg -W {format_flag}{abi_query} 2>/dev/null | '
        '/usr/bin/tr -s "[:space:]" " ")" '
        f'= "{versions} " ]{choose_candidate}'
        f'exec "$$d" --panel disable $([ "$XDG_SESSION_TYPE" = "x11" ] && echo "--xim")\' ibus %h {recipe}{arguments}\n'
    )


def matches_prior_dropin(text: str, release: str | None, recipe: str, digest: str) -> bool:
    prior = dropin_text(release or builder.BASE_VERSION, recipe, digest, guard_vendor=False, legacy_query=True)
    if release is not None:
        return text in (
            prior,
            dropin_text(release, recipe, digest, legacy_query=True),
            dropin_text(release, recipe, digest, check_status=False),
        )
    # The first two private previews used the same base ABI but no version in the marker.
    prior = prior.replace(f"ibus-empty-surroundings {builder.BASE_VERSION} ", "ibus-empty-surroundings ", 1)
    return text == prior or text == prior.removesuffix(f" {recipe}\n") + "\n"


def generator_text() -> str:
    return (
        "#!/bin/sh\n"
        f'source="$HOME/{TEMPLATE_RELATIVE}"\n'
        f'vendor="{STOCK_UNIT}"\n'
        '[ -f "$source" ] && [ ! -L "$source" ] && [ -f "$vendor" ] || exit 0\n'
        f'[ "$(/usr/bin/sha256sum < "$vendor")" = "{STOCK_UNIT_SHA256}  -" ] || exit 0\n'
        f'dest="$1/{UNIT}.d"\n'
        '/usr/bin/mkdir -p "$dest" || exit 1\n'
        f'exec /usr/bin/install -m 600 "$source" "$dest/{DROPIN_NAME}"\n'
    )


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


class IbusEmptySurroundings(Module):
    name = "ibus-empty-surroundings"

    def __init__(self, home: Path, uid: int, process: Process | None = None) -> None:
        self.home = home
        self.uid = uid
        self.process = process or Process()
        self.daemon = home / DAEMON_RELATIVE
        self.dropin = home / TEMPLATE_RELATIVE
        self.legacy_dropin = home / LEGACY_RELATIVE
        self.generator = home / CONFIG_RELATIVE / "user-generators" / GENERATOR_NAME
        self.pending = self.dropin.with_suffix(".retire-pending")

    def supported_release(self) -> str | None:
        os_release = platform.freedesktop_os_release()
        if (
            os_release.get("ID") != "ubuntu"
            or os_release.get("VERSION_CODENAME") != "resolute"
            or platform.machine() != "x86_64"
            or not STOCK_UNIT.is_file()
        ):
            return None
        try:
            if hashlib.sha256(STOCK_UNIT.read_bytes()).hexdigest() != STOCK_UNIT_SHA256:
                return None
        except FileNotFoundError:
            return None
        installed = builder.package_versions(self.process, ABI_PACKAGES)
        release = installed.get("ibus", "")
        if release not in builder.SOURCE_FILES or installed != expected_abi(release):
            return None
        return release

    def build_daemon(self, release: str) -> bytes:
        return builder.build_daemon(self.process, MODULE_DIR / "first-empty-snapshot.patch", release)

    def _recipe(self, release: str) -> str:
        digest = hashlib.sha256(release.encode())
        for asset in (Path(__file__), Path(builder.__file__), MODULE_DIR / "first-empty-snapshot.patch"):
            digest.update(asset.read_bytes())
        return digest.hexdigest()

    @contextmanager
    def _mutation_lock(self) -> Iterator[None]:
        # The home inode is shared by both commands even before an override exists.
        descriptor = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise TempFail("another IBus apply or retirement is in progress") from error
            yield
        finally:
            os.close(descriptor)

    def _private_group(self, gid: int) -> bool:
        try:
            account = pwd.getpwuid(self.uid)
            group = grp.getgrgid(gid)
        except KeyError:
            return False
        return account.pw_gid == gid and group.gr_name == account.pw_name and set(group.gr_mem) <= {account.pw_name}

    def _safe_parents(self, path: Path, *, create: bool = False) -> None:
        directory = self.home
        for part in ("", *path.parent.relative_to(self.home).parts):
            directory /= part
            try:
                info = directory.lstat()
            except FileNotFoundError:
                if create:
                    directory.mkdir(mode=0o700)
                continue
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != self.uid
                or info.st_mode & 0o002
                or (info.st_mode & 0o020 and not self._private_group(info.st_gid))
            ):
                raise NeedsManual(f"refusing unsafe parent directory {directory}; preserve it and resolve the conflict")

    def _generator_installed(self) -> bool:
        if not _exists(self.generator):
            return False
        self._safe_parents(self.generator)
        try:
            if read_owned_file(self.generator, self.uid, 4096) == generator_text().encode():
                return True
        except ModuleError as error:
            raise NeedsManual(str(error)) from error
        raise NeedsManual(f"refusing unrecognized existing generator {self.generator}; preserve it before retrying")

    def _owned(self) -> tuple[str, str, bool] | None:
        """Recognize only the complete managed drop-in and its digest, not a filename or marker alone."""
        binary_present = _exists(self.daemon)
        paths = [path for path in (self.dropin, self.legacy_dropin) if _exists(path)]
        if not binary_present and not paths:
            return None
        self._safe_parents(self.daemon)
        if len(paths) > 1:
            raise NeedsManual(f"both IBus definitions exist; preserve them and resolve the conflict: {paths}")
        if not paths:
            raise NeedsManual(f"refusing unrecognized existing binary {self.daemon}; preserve it before retrying")
        definition = paths[0]
        self._safe_parents(definition)
        try:
            text = read_owned_file(definition, self.uid, 4096).decode()
            marker = MARKER.match(text)
            if marker is None or (marker[1] is not None and marker[1] not in builder.SOURCE_FILES):
                raise NeedsManual(f"refusing unrecognized existing drop-in {self.dropin}; preserve it before retrying")
            release, recipe, expected = marker.groups()
            guarded = release is not None and text == dropin_text(release, recipe, expected)
            if not guarded and not matches_prior_dropin(text, release, recipe, expected):
                raise NeedsManual(f"refusing unrecognized existing drop-in {self.dropin}; preserve it before retrying")
            if binary_present and hashlib.sha256(read_owned_file(self.daemon, self.uid, 2**20)).hexdigest() != expected:
                raise NeedsManual(f"refusing changed daemon {self.daemon}; preserve it before retrying")
        except (ModuleError, UnicodeError) as error:
            raise NeedsManual(str(error)) from error
        modes_match = (
            definition == self.dropin
            and (definition.stat().st_mode & 0o7777 == 0o600)
            and (guarded and binary_present and self.daemon.stat().st_mode & 0o7777 == 0o700)
        )
        return recipe, expected, modes_match

    def _manager_unit(self) -> tuple[CommandResult, dict[str, str]]:
        result = self.process.query(
            [
                *SYSTEMCTL,
                "show",
                "--property=LoadState",
                "--property=FragmentPath",
                "--property=DropInPaths",
                "--property=ExecStart",
                UNIT,
            ],
            timeout=5,
        )
        return result, dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

    def _assert_stock_launch(self) -> None:
        result, props = self._manager_unit()
        if not result.ok:
            raise NeedsManual(f"cannot check the effective IBus launch command: {result.stderr.strip()}")
        fragment = props.get("FragmentPath", "")
        if not fragment or Path(fragment).resolve() != STOCK_UNIT.resolve():
            raise NeedsManual(f"refusing to override the effective IBus unit: {fragment or 'unit not loaded'}")
        for entry in props.get("DropInPaths", "").split():
            dropin = Path(entry)
            if dropin == self.legacy_dropin:
                continue  # The ownership check refuses to replace any edited legacy file.
            try:
                actual = dropin.resolve(strict=True)
                data = read_owned_file(actual, actual.stat().st_uid, 65536)
                if dropin.name == DROPIN_NAME and self.dropin.is_file():
                    if data == read_owned_file(self.dropin, self.uid, 4096):
                        continue
            except (ModuleError, OSError) as error:
                raise NeedsManual(f"cannot inspect IBus drop-in {dropin}: {error}") from error
            if re.search(rb"(?m)^[ \t]*ExecStart[ \t]*=", data):
                state = props.get("LoadState", "unknown")
                raise NeedsManual(
                    f"refusing to replace the IBus launch command set by {dropin} (unit load state: {state})"
                )

    def _manager_state(self, recipe: str | None = None, digest: str | None = None) -> tuple[bool | None, str]:
        result, props = self._manager_unit()
        state = props.get("LoadState")
        if state == "not-found":
            return recipe is None, "unit not found"
        if not result.ok:
            return None, result.stderr.strip()
        if recipe is not None and state != "loaded":
            return False, f"unit load state: {state or 'unknown'}"
        paths = props.get("DropInPaths", "").split()
        loaded = any(Path(path).name == DROPIN_NAME for path in paths)
        if recipe is None:
            return not loaded, ""
        start = props.get("ExecStart", "")
        return loaded and digest is not None and recipe in start and digest in start, ""

    def _reload_manager(self, recipe: str | None = None, digest: str | None = None) -> None:
        result = self.process.query([*SYSTEMCTL, "daemon-reload"], timeout=10)
        if not result.ok:
            raise NeedsManual(
                f"systemctl --user daemon-reload failed: {result.stderr.strip()}; rerun apply in your desktop session"
            )
        matches, detail = self._manager_state(recipe, digest)
        if matches is not True:
            raise NeedsManual(
                f"the user manager did not load the expected {UNIT} command after daemon-reload"
                + (f": {detail}" if detail else "; check for another override")
            )

    def _pending_retirement(self) -> bool:
        if not _exists(self.pending):
            return False
        self._safe_parents(self.pending)
        try:
            if read_owned_file(self.pending, self.uid, len(PENDING_RETIREMENT)) == PENDING_RETIREMENT:
                return True
        except ModuleError as error:
            raise NeedsManual(str(error)) from error
        raise NeedsManual(f"refusing unrecognized retirement record {self.pending}; preserve it before retrying")

    def _installed(self, recipe: str) -> str | None:
        owned = self._owned()
        if not self._generator_installed() or not self.generator.stat().st_mode & stat.S_IXUSR:
            return None
        if owned is None or owned[0] != recipe or not owned[2]:
            return None
        return owned[1]

    def findings(self) -> list[Finding]:
        release = self.supported_release()
        if release is None:
            return self.retired_findings()
        return self._install_findings(self._recipe(release))

    def _install_findings(self, recipe: str) -> list[Finding]:
        try:
            digest = self._installed(recipe)
            self._assert_stock_launch()
        except NeedsManual as error:
            return [Finding(False, self.name, str(error), manual=True)]
        if digest is None:
            return [Finding(False, "user IBus binary and managed drop-in")]
        matches, detail = self._manager_state(recipe, digest)
        return [Finding(matches is True, "managed IBus drop-in loaded by user manager", detail)]

    def plan(self) -> list[str]:
        release = self.supported_release()
        if release is None:
            return self.retire_plan()
        recipe = self._recipe(release)
        findings = self._install_findings(recipe)
        if findings[0].manual:
            return [findings[0].detail]
        if findings[0].ok:
            return []
        if self._installed(recipe) is not None:
            reload = "reload the IBus unit definition with systemctl --user daemon-reload; do not restart IBus"
            return [f"{reload} ({findings[0].detail})" if findings[0].detail else reload]
        return [
            f"verify pinned Ubuntu IBus {release} sources, build only ibus-daemon as this user",
            f"write {self.daemon}, {self.dropin}, and {self.generator}; stock on unsupported ABI",
            "reload with systemctl --user daemon-reload without restarting IBus; the next GNOME session uses the new command",
        ]

    def _verify_dropin(self, text: str) -> None:
        with tempfile.TemporaryDirectory(prefix="ubuntu-tweak-ibus-unit-") as temporary:
            copy = Path(temporary)
            shutil.copyfile(STOCK_UNIT, copy / UNIT)
            write_file(copy / f"{UNIT}.d" / DROPIN_NAME, text, 0o600)
            result = self.process.query(
                [
                    "/usr/bin/env",
                    f"SYSTEMD_UNIT_PATH={copy}:",
                    "/usr/bin/systemd-analyze",
                    "--user",
                    "verify",
                    "--man=no",
                    str(copy / UNIT),
                ],
                timeout=10,
            )
            if not result.ok:
                raise ModuleError(f"systemd rejected the candidate IBus unit: {result.stderr.strip()}")

    def apply(self) -> None:
        with self._mutation_lock():
            self._apply()

    def _apply(self) -> None:
        if self._pending_retirement():
            self._retire()
        release = self.supported_release()
        if release is None:
            self._retire()
            return
        self._safe_parents(self.dropin)
        self._safe_parents(self.daemon)
        self._safe_parents(self.generator)
        self._assert_stock_launch()
        recipe = self._recipe(release)
        installed = self._installed(recipe)
        if installed is not None:
            if self._manager_state(recipe, installed)[0] is not True:
                self._reload_manager(recipe, installed)
            return
        try:
            daemon = self.build_daemon(release)
            digest = hashlib.sha256(daemon).hexdigest()
            text = dropin_text(release, recipe, digest)
            current = self.supported_release()
            if current == release:
                self._verify_dropin(text)
                current = self.supported_release()
        except (ModuleError, NeedsManual, TempFail, OSError):
            if self.supported_release() is not None:
                raise
            current = None
        if current is None:
            self._retire()
            return
        if current != release:
            raise NeedsManual("the compatible IBus release changed during the build; rerun apply")
        self._assert_stock_launch()
        self._remove_owned_files()
        self._safe_parents(self.dropin, create=True)
        self._safe_parents(self.daemon, create=True)
        self._safe_parents(self.generator, create=True)
        write_file(self.generator, generator_text(), 0o700)
        write_file(self.dropin, text, 0o600)
        write_file(self.daemon, daemon, 0o700)
        self._reload_manager(recipe, digest)

    def retired_findings(self) -> list[Finding]:
        try:
            if self._pending_retirement():
                return [Finding(False, "IBus retirement has not been confirmed by the user manager")]
            stock = self._owned() is None and not self._generator_installed() and self._manager_state()[0] is not False
            return [Finding(stock, "stock IBus definition (no managed override)")]
        except NeedsManual as error:
            return [Finding(False, self.name, str(error), manual=True)]

    def retire_plan(self) -> list[str]:
        findings = self.retired_findings()
        if findings[0].manual:
            return [findings[0].detail]
        if findings[0].ok:
            return []
        return [
            f"remove only managed IBus files ({self.daemon}, {self.dropin}, {self.generator}); "
            "load the stock definition without restarting IBus"
        ]

    def _remove_owned_files(self) -> bool:
        generator = self._generator_installed()
        owned = self._owned()
        if owned is not None:
            self.daemon.unlink(missing_ok=True)
            (self.dropin if _exists(self.dropin) else self.legacy_dropin).unlink()
        if generator:
            self.generator.unlink()
        return owned is not None or generator

    def retire(self) -> None:
        with self._mutation_lock():
            self._retire()

    def _retire(self) -> None:
        pending = self._pending_retirement()
        if pending or self._owned() is not None or self._generator_installed() or self._manager_state()[0] is False:
            if not pending:
                self._safe_parents(self.pending, create=True)
                write_file(self.pending, PENDING_RETIREMENT, 0o600)
            self._remove_owned_files()
            self._reload_manager()
            self.pending.unlink()
