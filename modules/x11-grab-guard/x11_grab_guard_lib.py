"""The ``x11-grab-guard`` module: the shim in ``~/.local/bin`` under the name of every grabber the machine has.

Accessed via: ``modules/x11-grab-guard/x11-grab-guard`` (check / status / plan / install and the retirement's
retire-check / retire-plan / retire, as the desktop user). Spec: docs/specs/ubuntu-tweak-cli.md, *X11 grab guard*.

``~/.local/bin`` comes before the system directories on PATH, so the shim is what a lookup by name finds. A file of
one of these names that is not this module's is never overwritten or removed.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ubuntu_tweaks.module_script import Finding, Module, NeedsManual, write_file

SOURCE = Path(__file__).resolve().parent / "x11-grab-shim.sh"
NAMES = ("import", "xprop", "xwininfo", "xwd", "xkill", "xdotool", "slop", "scrot", "maim", "gnome-screenshot")
OURS = b"# x11-grab-guard (ubuntu-tweaks)"
SYSTEM = (Path("/usr/local/bin"), Path("/usr/bin"), Path("/home/linuxbrew/.linuxbrew/bin"))


class X11GrabGuard(Module):
    name = "x11-grab-guard"

    def __init__(self, home: Path, system: Sequence[Path] = SYSTEM) -> None:
        self._bin = home / ".local/bin"
        self._system = system

    def _wanted(self) -> list[Path]:
        return [self._bin / name for name in NAMES if any((folder / name).exists() for folder in self._system)]

    def _ours(self) -> list[Path]:
        """The installed files that carry this module's mark."""
        return [
            target
            for target in (self._bin / name for name in NAMES)
            if target.is_file() and not target.is_symlink() and OURS in target.read_bytes()
        ]

    def _stale(self) -> list[Path]:
        wanted = self._wanted()
        return [target for target in self._ours() if target not in wanted]

    @staticmethod
    def _in_place(target: Path) -> bool:
        return (
            not target.is_symlink()
            and target.is_file()
            and target.read_bytes() == SOURCE.read_bytes()
            and (target.stat().st_mode & 0o777) == 0o755
        )

    def _foreign(self, target: Path) -> bool:
        return (target.is_symlink() or target.exists()) and target not in self._ours()

    def findings(self) -> list[Finding]:
        findings = []
        for target in self._wanted():
            ok, foreign = self._in_place(target), self._foreign(target)
            detail = "" if ok else "a file this module did not write: move it away" if foreign else "missing or changed"
            findings.append(Finding(ok, f"~/.local/bin/{target.name}", detail, manual=foreign))
        findings.extend(
            Finding(False, f"~/.local/bin/{target.name}", "the program it guards is gone") for target in self._stale()
        )
        return findings

    def plan(self) -> list[str]:
        writes = [
            f"    write ~/.local/bin/{target.name} (mode 755)"
            for target in self._wanted()
            if not self._in_place(target) and not self._foreign(target)
        ]
        return writes + [f"    remove ~/.local/bin/{target.name}" for target in self._stale()]

    def apply(self) -> None:
        for target in self._stale():
            target.unlink()
        foreign = []
        for target in self._wanted():
            if self._foreign(target):
                foreign.append(f"~/.local/bin/{target.name}")
            elif not self._in_place(target):
                write_file(target, SOURCE.read_bytes(), 0o755)
        if foreign:
            raise NeedsManual(f"{', '.join(foreign)}: not written by this module; move it away, then apply again")

    # ---- retirement (the module is disabled) ----

    def retired_findings(self) -> list[Finding]:
        ours = self._ours()
        return [
            Finding(target not in ours, f"~/.local/bin/{name} is absent", "still there" if target in ours else "")
            for name in NAMES
            for target in [self._bin / name]
        ]

    def retire_plan(self) -> list[str]:
        return [f"    remove ~/.local/bin/{target.name}" for target in self._ours()]

    def retire(self) -> None:
        for target in self._ours():
            target.unlink()
