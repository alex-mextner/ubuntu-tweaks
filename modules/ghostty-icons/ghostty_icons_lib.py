"""Shared code of the ``ghostty-icons`` module: Ghostty's icons where GTK looks for them.

Accessed via: ``modules/ghostty-icons/ghostty-icons`` (check / status / plan / install, as the desktop user).
Spec: docs/specs/ubuntu-tweak-cli.md, *Ghostty icons*.

A Ghostty unpacked into a private prefix (``~/.local/opt/ghostty``) keeps its icons in ``<prefix>/usr/share/icons/hicolor``,
a directory GTK never searches, so the dock and the app grid draw a placeholder. The module copies the icons of the
application ``com.mitchellh.ghostty`` into ``<data home>/icons/hicolor``, removes copies of an earlier Ghostty that the prefix
no longer has, and refreshes that directory's icon cache when one exists (GTK trusts a cache over the directory listing: an
icon missing from it stays invisible); where there is none it only touches the directory. Without a prefix (the Ubuntu
package puts the icons into ``/usr/share/icons`` itself) there is nothing to do.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ubuntu_tweaks.module_script import Finding, Module, write_file
from ubuntu_tweaks.process import Process

ICON_NAME = "com.mitchellh.ghostty"
ICON_SUFFIXES = (".png", ".svg")
CACHE_FILE = "icon-theme.cache"
CACHE_COMMAND = ("gtk-update-icon-cache", "-f", "-t")  # -t: the user's hicolor has no index.theme of its own
THEME_IN_PREFIX = Path("usr/share/icons/hicolor")
THEME_IN_DATA = Path("icons/hicolor")


@dataclass(frozen=True)
class Icon:
    source: Path
    target: Path

    def current(self) -> bool:
        try:
            return self.target.read_bytes() == self.source.read_bytes()
        except FileNotFoundError:
            return False


class GhosttyIcons(Module):
    name = "ghostty-icons"

    def __init__(self, home: Path, prefix: Path, process: Process, data_home: Path | None = None) -> None:
        self._home = home
        self._prefix = prefix
        self._process = process
        self._theme = (data_home or home / ".local/share") / THEME_IN_DATA

    # ---- what should exist ----

    def icons(self) -> list[Icon]:
        source = self._prefix / THEME_IN_PREFIX
        return [
            Icon(path, self._theme / path.relative_to(source))
            for suffix in ICON_SUFFIXES
            for path in sorted(source.glob(f"*/apps/{ICON_NAME}{suffix}"))
            if path.is_file()
        ]

    def _shown(self, path: Path) -> str:
        try:
            return f"~/{path.relative_to(self._home)}"
        except ValueError:
            return str(path)

    def _stale(self, icons: list[Icon]) -> list[Path]:
        """Copies this module made earlier that the prefix no longer has (a removed prefix, a size a release dropped).

        They would otherwise shadow the icons of the Ubuntu package or of a newer release: GTK searches the user's data home first."""
        wanted = {icon.target for icon in icons}
        return [
            path
            for suffix in ICON_SUFFIXES
            for path in sorted(self._theme.glob(f"*/apps/{ICON_NAME}{suffix}"))
            if path not in wanted
        ]

    def _cache_problem(self, icons: list[Icon]) -> str | None:
        """Why GTK would not see every icon through the cache, or ``None``.

        Only a cache that already exists is this module's business: where none exists GTK scans the size directories and
        finds every icon, and a cache created here would hide icons that other tools copy into those directories later
        (GTK trusts a cache while the theme root is not newer than it)."""
        cache = self._theme / CACHE_FILE
        try:
            stamp = cache.stat().st_mtime
            data = cache.read_bytes()
        except FileNotFoundError:
            return None
        # GTK ignores a cache older than the theme directory; an icon dropped into a size directory later (by any
        # application) is not in it either, so every directory of the theme counts
        # (GTK compares whole seconds: the cache file itself touches the directory a moment after its own stamp)
        newest = max((d.stat().st_mtime for d in [self._theme, *self._theme.rglob("*")] if d.is_dir()), default=0)
        if int(newest) > int(stamp):
            return f"{CACHE_FILE} is older than the theme directory, GTK ignores it"
        names = {ICON_NAME, *(str(icon.target.parent.relative_to(self._theme)) for icon in icons)}
        absent = sorted(name for name in names if name.encode() not in data)
        if absent:
            return f"{CACHE_FILE} does not list {', '.join(absent)}"
        return None

    # ---- Module protocol ----

    def findings(self) -> list[Finding]:
        icons = self.icons()
        stale = self._stale(icons)
        if not icons and not stale:
            return [
                Finding(
                    True,
                    f"no Ghostty icons under {self._shown(self._prefix)}",
                    "the package's own icons are in /usr/share/icons",
                )
            ]
        findings = [Finding(icon.current(), self._shown(icon.target)) for icon in icons]
        findings += [Finding(False, self._shown(path), "left from a Ghostty that is no longer there") for path in stale]
        problem = self._cache_problem(icons)
        if (self._theme / CACHE_FILE).exists():
            findings.append(
                Finding(problem is None, f"{self._shown(self._theme / CACHE_FILE)} serves them to GTK", problem or "")
            )
        return findings

    def plan(self) -> list[str]:
        icons = self.icons()
        stale = self._stale(icons)
        lines = [f"    write {self._shown(icon.target)}" for icon in icons if not icon.current()]
        lines += [f"    remove {self._shown(path)}" for path in stale]
        if (self._theme / CACHE_FILE).exists() and (lines or self._cache_problem(icons)):
            lines.append(f"    {' '.join(CACHE_COMMAND)} {self._shown(self._theme)}")
        return lines

    def apply(self) -> None:
        icons = self.icons()
        changed = False
        for icon in icons:
            if not icon.current():
                write_file(icon.target, icon.source.read_bytes(), 0o644)
                changed = True
        for path in self._stale(icons):
            path.unlink()
            changed = True
        if (self._theme / CACHE_FILE).exists():
            if changed or self._cache_problem(icons):
                self._process.execute([*CACHE_COMMAND, str(self._theme)])
        elif changed:
            os.utime(self._theme)  # a running Shell rescans a theme whose directory changed
