"""The ``desktop-two`` module: ``~/.local/bin/on-desktop-two``, byte for byte the module's launcher.

Accessed via: ``modules/desktop-two/desktop-two`` (check / status / plan / install, as the desktop user).
Spec: docs/specs/ubuntu-tweak-cli.md, *Desktop two*.
"""

from __future__ import annotations

from pathlib import Path

from ubuntu_tweaks.module_script import Finding, Module, write_file

SOURCE = Path(__file__).resolve().parent / "on-desktop-two"
DESTINATION = ".local/bin/on-desktop-two"


class DesktopTwo(Module):
    name = "desktop-two"

    def __init__(self, home: Path) -> None:
        self._target = home / DESTINATION

    def _in_place(self) -> bool:
        target = self._target
        return (
            target.is_file() and target.read_bytes() == SOURCE.read_bytes() and (target.stat().st_mode & 0o777) == 0o755
        )

    def findings(self) -> list[Finding]:
        ok = self._in_place()
        return [Finding(ok, f"~/{DESTINATION}", "" if ok else "missing or changed")]

    def plan(self) -> list[str]:
        return [] if self._in_place() else [f"    write ~/{DESTINATION} (mode 755)"]

    def apply(self) -> None:
        if not self._in_place():
            write_file(self._target, SOURCE.read_bytes(), 0o755)
