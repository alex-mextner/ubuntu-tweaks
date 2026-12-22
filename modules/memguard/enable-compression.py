#!/usr/bin/python3 -B
"""One command for memory pressure on this machine: the memguard fix, its sysctl and zram swap.

    modules/memguard/enable-compression.py --dry-run    print what would change (no root needed)
    sudo modules/memguard/enable-compression.py         apply it

Steps, in order; the first failure stops the run:

1. checks: root, the kernel ships zram, the profile enables the module with `zram = true`, and its
   `[modules.memguard.swap]` keeps the heavy-run protection (heavy_locks and heavy_gate). The profile is found and read as
   `ubuntu-tweak apply` does, so a later apply renders the same files;
2. back up every installed file the run replaces into /var/backups/memguard-compression/<time>/;
3. install.sh: the diff of every change, the files, the sysctl, the
   systemd-zram-generator package and the /dev/zram0 swap;
4. check the result and print before/after; exit 1 when a protection is not active.

Repeatable: a second run changes nothing. A zram device that is already in use is never torn down; a
changed size or algorithm then applies after a reboot. Spec: docs/specs/memguard.md § Compressed swap.
"""

from __future__ import annotations

import argparse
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
sys.path.insert(0, str(HERE))

import memguard_swap as ms  # noqa: E402

PRIORITY = 100
ALGORITHM = "zstd"
MEMGUARD_TOML = Path("/etc/memguard/memguard.toml")
STAMP = Path("/etc/memguard/installed.sha256")
SWAP_DRAIN = Path("/usr/local/sbin/swap-drain")
LIBRARY = Path("/usr/local/lib/memguard/memguard_swap.py")
BACKUP_ROOT = Path("/var/backups/memguard-compression")
UNITS = ("swap-drain.timer", "earlyoom.service", "systemd-oomd.service")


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


def module_config(profile_dir: Path | None, home: Path) -> str:
    """The JSON `ubuntu-tweak apply` hands to memguard's installer for this machine."""
    sys.path.insert(0, str(REPO))
    from ubuntu_tweaks import identity  # noqa: PLC0415 - needs REPO on sys.path
    from ubuntu_tweaks.errors import UbuntuTweakError  # noqa: PLC0415
    from ubuntu_tweaks.profile import Profile, module_config_json  # noqa: PLC0415

    try:
        profile = Profile.resolve(
            profile_dir,
            locate=lambda: identity.locate(home=home, env=os.environ, persist=False, verify_origin=False),
        )
        config = profile.load_config()
    except UbuntuTweakError as error:
        raise Stop(f"cannot read the profile: {error}") from error
    if config.table("modules", "memguard").get("enabled") is False:
        raise Stop(f"the profile {profile.root} disables the memguard module. Nothing was changed.")
    options = json.loads(module_config_json(config, "memguard") or "{}")
    swap = options.get("swap", {})
    missing = [key for key in ("heavy_locks", "heavy_gate") if not swap.get(key)]
    if missing:
        raise Stop(
            f"the profile {profile.root} sets no [modules.memguard.swap] {', '.join(missing)}: installing without "
            "it would let a drain start during a heavy run. Nothing was changed."
        )
    if options.get("zram") is not True:
        raise Stop(
            f"the profile does not declare compressed swap. Add to {profile.machine_toml}:\n"
            "[modules.memguard]\nzram = true\nNothing was changed."
        )
    return json.dumps(options, sort_keys=True)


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
def swaps() -> list[ms.SwapDevice]:
    return ms.parse_swaps(Path("/proc/swaps").read_text())


def unit_state(unit: str) -> str:
    argv = ["/usr/bin/systemctl", "is-active", unit]
    return subprocess.run(argv, capture_output=True, text=True, check=False).stdout.strip()


def heavy_protection() -> str:
    """ "ok: ..." when the installed swap-drain has its locks and its live-runner scan works."""
    if not all(path.exists() for path in (SWAP_DRAIN, LIBRARY, MEMGUARD_TOML)):
        return "NOT installed"
    loader = importlib.machinery.SourceFileLoader("installed_swap_drain", str(SWAP_DRAIN))
    drain = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    saved_path, saved_library = sys.path[:], sys.modules.pop("memguard_swap", None)
    try:  # swap-drain must import the installed library, not this checkout's or an earlier read of it
        loader.exec_module(drain)
        cfg = drain.ms.load_config(str(MEMGUARD_TOML))
        if not cfg["heavy_locks"] or not cfg["heavy_gate"]:
            return "NOT set (no heavy_locks / heavy_gate in memguard.toml)"
        # as root the scan drops to the desktop user through runuser, exactly as the unit's drain does
        live, limit = drain.heavy_runners(cfg)
    except Exception as error:  # noqa: BLE001 - whatever breaks the installed code means "not protected"
        return f"BROKEN: {error}"
    finally:
        sys.path[:] = saved_path
        sys.modules.pop("memguard_swap", None)
        if saved_library is not None:
            sys.modules["memguard_swap"] = saved_library
    return f"ok: locks {', '.join(cfg['heavy_locks'])}; live scan sees {len(live)} heavy run(s), limit {limit}"


def zram_state(devices: list[ms.SwapDevice]) -> str:
    device = next((d for d in devices if d.name == "/dev/zram0"), None)
    if device is None:
        return "none"
    algorithms = read(Path("/sys/block/zram0/comp_algorithm")) or ""
    algorithm = algorithms.partition("[")[2].partition("]")[0]
    return f"{device.size_kb >> 10} MiB, {algorithm}, priority {device.prio}"


def state() -> dict[str, str]:
    devices = swaps()
    shown = {
        "swappiness": Path("/proc/sys/vm/swappiness").read_text().strip(),
        "zram": zram_state(devices),
        "swap": f"{sum(d.used_kb for d in devices) >> 10} of {sum(d.size_kb for d in devices) >> 10} MiB used ("
        + ", ".join(f"{d.name} prio {d.prio}" for d in devices)
        + ")",
        "heavy-run guard": heavy_protection(),
    }
    for unit in UNITS:
        shown[unit] = unit_state(unit)
    return shown


def show(before: dict[str, str], after: dict[str, str] | None) -> None:
    print("\n=== " + ("before -> after" if after else "now") + " ===")
    for key, value in before.items():
        print(f"{key}:\n    before: {value}\n    after:  {after[key]}" if after else f"{key}: {value}")


def failures(before: dict[str, str], after: dict[str, str], wanted_swappiness: str) -> list[str]:
    found = []
    if after["swappiness"] != wanted_swappiness:
        found.append(f"vm.swappiness is {after['swappiness']}, not {wanted_swappiness}")
    if not after["zram"].endswith(f"{ALGORITHM}, priority {PRIORITY}"):
        found.append(f"zram0 is not running as configured ({after['zram']}); a reboot applies the configuration")
    if not after["heavy-run guard"].startswith("ok:"):
        found.append(f"heavy-run guard: {after['heavy-run guard']}")
    # the drain timer must run; the OOM killers must not have stopped (this command does not install them)
    found += [
        f"{unit} is {after[unit]}"
        for unit in UNITS
        if after[unit] != "active" and (unit == "swap-drain.timer" or before[unit] == "active")
    ]
    return found


# ------------------------------------------------------------------------------- steps
def apply(profile_dir: Path | None, home: Path, dry_run: bool) -> int:
    if not dry_run and os.geteuid() != 0:
        raise Stop("run with sudo (or --dry-run to only see the changes)")
    check_kernel(Path("/lib/modules") / os.uname().release, Path("/sys/class/zram-control"))
    env = {**os.environ, "UBUNTU_TWEAK_MODULE_CONFIG": module_config(profile_dir, home)}
    # root must find the system tools, not a same-named one from the caller's PATH
    env["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    install = str(HERE / "install.sh")
    before = state()

    preview = run(install, "--dry-run", env=env, ok=(0, 3), capture=True)
    if dry_run:
        print("".join(line for line in preview.splitlines(True) if not line.startswith("memguard: dry run")), end="")
        print(f"\nThe real run would also back up every replaced file under {BACKUP_ROOT}/.")
        show(before, None)
        print("\ndry run, nothing changed; apply with: sudo " + str(Path(__file__).resolve()))
        return 0

    back_up(replaced_by_install(preview), BACKUP_ROOT / time.strftime("%Y%m%d-%H%M%S"))
    run(install, env=env)

    after = state()
    show(before, after)
    wanted = next(
        line.split("=")[1].strip()
        for line in (HERE / "92-memguard.sysctl.conf").read_text().splitlines()
        if line.startswith("vm.swappiness")
    )
    problems = failures(before, after, wanted)
    for problem in problems:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    return 1 if problems else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="print the changes, make none (no root needed)")
    parser.add_argument(
        "--profile", type=Path, help="profile directory (default: the one `ubuntu-tweak` finds for the sudo user)"
    )
    args = parser.parse_args(argv)
    home = Path(pwd.getpwnam(os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name).pw_dir)
    try:
        return apply(args.profile, home, args.dry_run)
    except (Stop, OSError) as error:
        print(f"enable-compression: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
