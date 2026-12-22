#!/usr/bin/python3 -B
"""One command for memory pressure on this machine: the memguard fix, its sysctl and zram swap.

    modules/memguard/enable-compression.py --dry-run    print what would change (no root needed)
    sudo modules/memguard/enable-compression.py         apply it

Steps, in order; the first failure stops the run:

1. checks: root, the kernel ships zram, no other zram tool, and the profile's `[modules.memguard.swap]`
   keeps the heavy-run protection (heavy_locks and heavy_gate). The options are read exactly as
   `ubuntu-tweak apply` reads them, so a later apply renders the same files;
2. back up every installed file the run replaces into /var/backups/memguard-compression/<time>/;
3. install.sh (shows the diff of every change), then `sysctl -p` of 92-memguard.conf;
4. write /etc/systemd/zram-generator.conf, apt install systemd-zram-generator, start /dev/zram0 swap;
5. check the result and print before/after; exit 1 when a protection is not active.

Repeatable: a second run changes nothing. A zram device that is already in use is never torn down; a
changed size or algorithm then applies after a reboot. Spec: docs/specs/memguard.md § Compressed swap.
"""

from __future__ import annotations

import argparse
import difflib
import importlib.machinery
import importlib.util
import json
import os
import pwd
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent

PACKAGE = "systemd-zram-generator"
GENERATOR = Path("/usr/lib/systemd/system-generators/zram-generator")
ZRAM_CONF = Path("/etc/systemd/zram-generator.conf")
ZRAM_MAX_MB = 24576
ALGORITHM = "zstd"
PRIORITY = 100
ZRAM_CONF_TEXT = f"""# installed by ubuntu-tweaks/memguard (enable-compression.py) -> {ZRAM_CONF}
# Compressed swap in RAM, used before the disk swap file (higher priority). Spec: docs/specs/memguard.md.
[zram0]
zram-size = min(ram / 2, {ZRAM_MAX_MB})
compression-algorithm = {ALGORITHM}
swap-priority = {PRIORITY}
"""
SYSCTL_CONF = Path("/etc/sysctl.d/92-memguard.conf")
MEMGUARD_TOML = Path("/etc/memguard/memguard.toml")
STAMP = Path("/etc/memguard/installed.sha256")
SWAP_DRAIN = Path("/usr/local/sbin/swap-drain")
BACKUP_ROOT = Path("/var/backups/memguard-compression")
PROTECTION_UNITS = ("swap-drain.timer", "earlyoom.service", "systemd-oomd.service")


class Stop(Exception):
    """A check or a step failed; the message is shown as is."""


def run(*argv: str, env: dict[str, str] | None = None, ok: tuple[int, ...] = (0,), capture: bool = False) -> str:
    sys.stdout.flush()
    result = subprocess.run(argv, env=env, text=True, stdout=subprocess.PIPE if capture else None, check=False)
    if result.returncode not in ok:
        raise Stop(f"`{' '.join(argv)}` failed with exit code {result.returncode}")
    return result.stdout or ""


def read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


# ------------------------------------------------------------------------------- checks
def check_kernel(modules: Path, control: Path) -> None:
    if control.is_dir() or any(modules.rglob("zram.ko*")):
        return
    raise Stop(f"this kernel has no zram support (no {control} and no zram module under {modules})")


def module_config(profile_dir: Path) -> str:
    """The JSON `ubuntu-tweak apply` hands to memguard's installer for this profile and machine."""
    sys.path.insert(0, str(REPO))
    from ubuntu_tweaks.errors import UbuntuTweakError  # noqa: PLC0415 - needs REPO on sys.path
    from ubuntu_tweaks.profile import Profile, module_config_json  # noqa: PLC0415

    try:
        raw = module_config_json(Profile.resolve(profile=profile_dir).load_config(), "memguard")
    except UbuntuTweakError as error:
        raise Stop(f"cannot read the profile {profile_dir}: {error}") from error
    swap = json.loads(raw or "{}").get("swap", {})
    missing = [key for key in ("heavy_locks", "heavy_gate") if not swap.get(key)]
    if missing:
        raise Stop(
            f"the profile {profile_dir} sets no [modules.memguard.swap] {', '.join(missing)}: installing without "
            "it would let a drain start during a heavy run. Nothing was changed."
        )
    return raw


def replaced_by_install(preview: str) -> list[Path]:
    """The existing files `install.sh --dry-run` marks as changed (`~ path`), plus its stamp."""
    changed = [Path(line[2:]) for line in preview.splitlines() if line.startswith("~ ")]
    pending = changed or any(line.startswith(("+ ", "? ")) for line in preview.splitlines())
    return [*changed, STAMP] if pending else changed


def back_up(paths: list[Path], into: Path) -> None:
    for path in paths:
        if not path.exists():
            continue
        target = into / path.relative_to(path.anchor)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(path, target)
        print(f"backup: {path} -> {target}")


# ------------------------------------------------------------------------------- state
def swap_table() -> list[tuple[str, int, int, int]]:
    rows = []
    for line in Path("/proc/swaps").read_text().splitlines()[1:]:
        name, _kind, size, used, priority = line.split()[-5:]
        rows.append((name, int(size), int(used), int(priority)))
    return rows


def unit_state(unit: str) -> str:
    return subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, check=False).stdout.strip()


def heavy_protection() -> str:
    """ "ok: ..." when the installed swap-drain has its locks and its live-runner scan works."""
    if not SWAP_DRAIN.exists() or not MEMGUARD_TOML.exists():
        return "NOT installed"
    loader = importlib.machinery.SourceFileLoader("installed_swap_drain", str(SWAP_DRAIN))
    drain = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    saved = sys.path[:]
    try:
        loader.exec_module(drain)
        cfg = drain.ms.load_config(str(MEMGUARD_TOML))
        if not cfg["heavy_locks"] or not cfg["heavy_gate"]:
            return "NOT set (no heavy_locks / heavy_gate in memguard.toml)"
        # as root the scan drops to the desktop user through runuser, exactly as the unit's drain does
        live, limit = drain.heavy_runners(cfg)
    except Exception as error:  # noqa: BLE001 - whatever breaks the installed code means "not protected"
        return f"BROKEN: {error}"
    finally:
        sys.path[:] = saved
    return f"ok: locks {', '.join(cfg['heavy_locks'])}; live scan sees {len(live)} heavy run(s), limit {limit}"


def state() -> dict[str, str]:
    swaps = swap_table()
    zram = [row for row in swaps if row[0].startswith("/dev/zram")]
    disksize = read(Path("/sys/block/zram0/disksize"))
    algorithm = read(Path("/sys/block/zram0/comp_algorithm"))
    shown = {
        "swappiness": Path("/proc/sys/vm/swappiness").read_text().strip(),
        "zram": "none"
        if not zram
        else f"{int(disksize or 0) >> 20} MiB, {algorithm.split('[')[-1].split(']')[0] if algorithm else '?'}",
        "swap": f"{sum(r[2] for r in swaps) >> 10} of {sum(r[1] for r in swaps) >> 10} MiB used ("
        + ", ".join(f"{name} prio {priority}" for name, _size, _used, priority in swaps)
        + ")",
        "heavy-run guard": heavy_protection(),
    }
    for unit in PROTECTION_UNITS:
        shown[unit] = unit_state(unit)
    return shown


def show(before: dict[str, str], after: dict[str, str] | None) -> None:
    print("\n=== " + ("before -> after" if after else "now") + " ===")
    for key, value in before.items():
        print(f"{key}:\n    before: {value}\n    after:  {after[key]}" if after else f"{key}: {value}")


def failures(after: dict[str, str], wanted_swappiness: str) -> list[str]:
    found = []
    if after["swappiness"] != wanted_swappiness:
        found.append(f"vm.swappiness is {after['swappiness']}, not {wanted_swappiness}")
    if after["zram"] == "none":
        found.append("no zram swap is active")
    if not after["heavy-run guard"].startswith("ok:"):
        found.append(f"heavy-run guard: {after['heavy-run guard']}")
    found += [f"{unit} is {after[unit]}" for unit in PROTECTION_UNITS if after[unit] != "active"]
    return found


# ------------------------------------------------------------------------------- steps
def zram_diff() -> str:
    current = read(ZRAM_CONF)
    if current == ZRAM_CONF_TEXT:
        return ""
    return "".join(
        difflib.unified_diff(
            (current or "").splitlines(keepends=True),
            ZRAM_CONF_TEXT.splitlines(keepends=True),
            f"{ZRAM_CONF} ({'installed' if current is not None else 'absent'})",
            f"{ZRAM_CONF} (new)",
        )
    )


def apply(profile_dir: Path, dry_run: bool) -> int:
    if not dry_run and os.geteuid() != 0:
        raise Stop("run with sudo (or --dry-run to only see the changes)")
    check_kernel(Path("/lib/modules") / os.uname().release, Path("/sys/class/zram-control"))
    if Path("/etc/default/zramswap").exists():
        raise Stop("zram-tools is configured (/etc/default/zramswap); remove it first: two tools would own zram0")
    env = {**os.environ, "UBUNTU_TWEAK_MODULE_CONFIG": module_config(profile_dir)}
    # root must find the system tools, not a same-named one from the caller's PATH
    env["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    install = str(HERE / "install.sh")
    before = state()

    print("=== memguard files ===")
    preview = run(install, "--dry-run", env=env, ok=(0, 3), capture=True)
    print("".join(line for line in preview.splitlines(True) if not line.startswith("memguard: dry run")), end="")
    diff = zram_diff()
    print("=== zram ===")
    print(diff or f"{ZRAM_CONF}: already as wanted")
    print(f"package {PACKAGE}: {'installed' if GENERATOR.exists() else 'will be installed with apt'}")
    if dry_run:
        print(
            f"\nThe real run would also: back up replaced files under {BACKUP_ROOT}/, run `sysctl -p {SYSCTL_CONF}`,"
            f"\nand start swap on /dev/zram0 (min(RAM / 2, {ZRAM_MAX_MB}) MiB, {ALGORITHM}, priority {PRIORITY})."
        )
        show(before, None)
        print("\ndry run, nothing changed; apply with: sudo " + str(Path(__file__).resolve()))
        return 0

    back_up(
        replaced_by_install(preview) + ([ZRAM_CONF] if diff else []),
        BACKUP_ROOT / time.strftime("%Y%m%d-%H%M%S"),
    )
    run(install, env=env)
    run("/usr/sbin/sysctl", "-p", str(SYSCTL_CONF), env=env)

    if diff:
        ZRAM_CONF.write_text(ZRAM_CONF_TEXT, encoding="utf-8")
        ZRAM_CONF.chmod(0o644)
        print(f"installed {ZRAM_CONF}")
    if not GENERATOR.exists():
        run(
            "/usr/bin/apt-get",
            "-o",
            "DPkg::Lock::Timeout=120",
            "install",
            "-y",
            "--no-remove",
            "--no-install-recommends",
            PACKAGE,
            env={**env, "DEBIAN_FRONTEND": "noninteractive"},
        )
    if any(name == "/dev/zram0" for name, *_ in swap_table()):
        if diff:
            print("/dev/zram0 is in use and stays as it is; the new configuration applies after a reboot")
    else:
        run("/usr/sbin/modprobe", "zram", env=env)
        run("/usr/bin/systemctl", "daemon-reload", env=env)
        run("/usr/bin/systemctl", "start", "dev-zram0.swap", env=env)

    after = state()
    show(before, after)
    wanted = next(
        line.split("=")[1].strip()
        for line in (HERE / "92-memguard.sysctl.conf").read_text().splitlines()
        if line.startswith("vm.swappiness")
    )
    problems = failures(after, wanted)
    for problem in problems:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    return 1 if problems else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="print the changes, make none (no root needed)")
    parser.add_argument("--profile", type=Path, help="profile directory (default: ~/.files/ubuntu of the sudo user)")
    args = parser.parse_args(argv)
    home = Path(pwd.getpwnam(os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name).pw_dir)
    try:
        return apply(args.profile or home / ".files" / "ubuntu", args.dry_run)
    except (Stop, OSError) as error:
        print(f"enable-compression: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
