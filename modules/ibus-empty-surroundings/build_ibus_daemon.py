"""Rebuild the Ubuntu daemon for a release supported by ibus-empty-surroundings.

Only the daemon is rebuilt: the distro owns the runtime library, helpers and units.
Sources are authenticated against SHA-256 pins from Ubuntu's signed Resolute and
Resolute Updates source indexes; no fetched content is extracted before all pins match.
"""

from __future__ import annotations

import hashlib
import shlex
import tempfile
from collections.abc import Iterable
from pathlib import Path

from ubuntu_tweaks.module_script import ModuleError, NeedsManual, TempFail
from ubuntu_tweaks.process import Process

SOURCE_ROOT = "https://archive.ubuntu.com/ubuntu/pool/main/i/ibus/"
BASE_VERSION = "1.5.34~rc2-1"
SRU_VERSION = "1.5.34~rc2-1ubuntu0.1"
ORIG_SOURCE = (
    "ibus_1.5.34~rc2.orig.tar.gz",
    4507158,
    "6b94af30b257cb8d54fcbb0e72d56d0f2b7a4a62f4632459ee88ba078d28793d",
)
SOURCE_FILES = {
    BASE_VERSION: (
        ("ibus_1.5.34~rc2-1.dsc", 3677, "3f0f2ef8bb9a50f74d9dbf9923a8aaff7df29bb9a1e20e53be89d5a5b5d88308"),
        ORIG_SOURCE,
        ("ibus_1.5.34~rc2-1.debian.tar.xz", 30268, "ab8cc8440d227ef3a3b6907d7eca8a2374ff61a763739895b001f84c7f820b3f"),
    ),
    SRU_VERSION: (
        ("ibus_1.5.34~rc2-1ubuntu0.1.dsc", 3187, "ee82e4eaee21480a28f920e6da49610fd10ff29a1529fde16d3c3b0920606faa"),
        ORIG_SOURCE,
        (
            "ibus_1.5.34~rc2-1ubuntu0.1.debian.tar.xz",
            31964,
            "9c0c7af16fd66fe7e0a74bb205c784097938ccbfa992f32e618668f47fc6ee09",
        ),
    ),
}
DAEMON_LIBRARY = "/usr/lib/x86_64-linux-gnu/libibus-1.0.so.5"
BUILD_TOOLS = ("binutils", "curl", "dpkg-dev", "gcc-15", "libdbus-1-dev:amd64", "patch", "pkgconf:amd64")
BUILD_HEADERS = {
    "libgio-2.0-dev-bin": "2.88.0-1ubuntu0.1",
    "libglib2.0-dev:amd64": "2.88.0-1ubuntu0.1",
}
SYSTEM_ENV = ["/usr/bin/env", "PATH=/usr/bin:/bin", "LC_ALL=C"]
PACKAGE_FORMAT = r"${binary:Package} ${Version} ${db:Status-Status}\n"
DAEMON_SOURCES = (
    "component dbusimpl ibusimpl inputcontext engineproxy panelproxy factoryproxy global server connection matchrule main"
).split()
DISABLED_COMPONENTS = (
    "gtk2 gtk3 gtk4 xim wayland appindicator ui libnotify setup dconf systemd-services "
    "python2 introspection vala gtk-doc tests emoji-dict unicode-dict"
).split()


def package_versions(process: Process, packages: Iterable[str]) -> dict[str, str]:
    result = process.query(
        [*SYSTEM_ENV, "/usr/bin/dpkg-query", "--admindir=/var/lib/dpkg", "-W", "-f", PACKAGE_FORMAT, *packages],
        timeout=5,
    )
    if result.returncode not in (0, 1):
        raise ModuleError(f"could not read Ubuntu package versions: {result.stderr.strip()}")
    versions = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[2] == "installed":
            versions[fields[0]] = fields[1]
    return versions


def _checked(process: Process, command: list[str], cwd: Path, timeout: float = 40) -> str:
    result = process.query(["/usr/bin/env", "-i", *SYSTEM_ENV[1:], *command], cwd=cwd, timeout=timeout)
    if not result.ok:
        detail = " / ".join((result.stderr or result.stdout).strip().splitlines()[-4:])
        raise ModuleError(f"{Path(command[0]).name} failed ({result.returncode}): {detail}")
    return result.stdout


def _fetch_sources(process: Process, scratch: Path, files: tuple[tuple[str, int, str], ...]) -> None:
    for name, size, expected in files:
        destination = scratch / name
        result = process.query(
            [
                *SYSTEM_ENV,
                "/usr/bin/curl",
                "--disable",
                "--fail",
                "--silent",
                "--show-error",
                "--proto",
                "=https",
                "--max-filesize",
                str(size),
                "--connect-timeout",
                "10",
                "--max-time",
                "45",
                "--output",
                str(destination),
                SOURCE_ROOT + name,
            ],
            timeout=47,
        )
        if result.returncode in (6, 7, 18, 28, 52, 55, 56, 124):
            raise TempFail(f"the Ubuntu source archive did not answer for {name}: {result.stderr.strip()}")
        if not result.ok:
            raise ModuleError(f"could not fetch {name}: {result.stderr.strip()}")
        with destination.open("rb") as source:
            if destination.stat().st_size != size or hashlib.file_digest(source, "sha256").hexdigest() != expected:
                raise ModuleError(f"Ubuntu source checksum mismatch: {name}")


def build_daemon(process: Process, patch_file: Path, release: str) -> bytes:
    files = SOURCE_FILES[release]
    tools = package_versions(process, (*BUILD_TOOLS, *BUILD_HEADERS))
    missing = [name for name in BUILD_TOOLS if name not in tools]
    missing.extend(f"{name}={version}" for name, version in BUILD_HEADERS.items() if tools.get(name) != version)
    if missing:
        raise NeedsManual(f"the daemon build requires these Ubuntu packages: {', '.join(missing)}")
    with tempfile.TemporaryDirectory(prefix="ubuntu-tweak-ibus-") as temporary:
        scratch = Path(temporary)
        _fetch_sources(process, scratch, files)
        source = scratch / "source"
        _checked(process, ["dpkg-source", "--require-strong-checksums", "-x", files[0][0], str(source)], scratch)
        _checked(process, ["patch", "--batch", "--fuzz=0", "-p1", "-i", str(patch_file)], source)
        build = scratch / "build"
        bus = build / "bus"
        bus.mkdir(parents=True)
        _checked(
            process,
            [
                "/usr/bin/env",
                "CC=/usr/bin/gcc-15",
                str(source / "configure"),
                "--prefix=/usr",
                "--libexecdir=/usr/libexec",
                "--sysconfdir=/etc",
                *(f"--disable-{component}" for component in DISABLED_COMPONENTS),
            ],
            build,
            timeout=50,
        )
        marshal = [
            "/usr/bin/glib-genmarshal",
            "--prefix=bus_marshal",
            "--internal",
            "--valist-marshallers",
            str(source / "bus/marshalers.list"),
        ]
        (bus / "marshalers.h").write_text(_checked(process, [*marshal, "--header"], bus))
        (bus / "marshalers.c").write_text('#include "marshalers.h"\n' + _checked(process, [*marshal, "--body"], bus))
        pkgconfig = ["/usr/bin/pkg-config", "gio-unix-2.0", "gthread-2.0"]
        cflags = shlex.split(_checked(process, [*pkgconfig, "--cflags"], bus))
        libs = shlex.split(_checked(process, [*pkgconfig, "--libs"], bus))
        _checked(
            process,
            [
                "/usr/bin/gcc-15",
                "-O0",
                f"-ffile-prefix-map={scratch}=.",
                "-Wall",
                "-I.",
                "-I..",
                f"-I{source / 'src'}",
                "-I../src",
                f"-I{source / 'bus'}",
                "-DHAVE_CONFIG_H",
                '-DG_LOG_DOMAIN="IBUS"',
                '-DPKGDATADIR="/usr/share/ibus"',
                '-DLIBEXECDIR="/usr/libexec"',
                '-DBINDIR="/usr/bin"',
                "-DIBUS_DISABLE_DEPRECATED",
                *cflags,
                *(str(source / "bus" / f"{name}.c") for name in DAEMON_SOURCES),
                "marshalers.c",
                DAEMON_LIBRARY,
                *libs,
                "-o",
                "ibus-daemon",
            ],
            bus,
        )
        if not _checked(process, [str(bus / "ibus-daemon"), "--version"], bus, timeout=5).endswith("1.5.34-rc2\n"):
            raise ModuleError("the built daemon did not report the pinned IBus version")
        return (bus / "ibus-daemon").read_bytes()
