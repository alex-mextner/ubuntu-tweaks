"""Planner: warn while the stray GKeyfile settings store exists.

Accessed via: planner discovery (``planners/__init__.py``); ``status`` and ``apply`` (also ``--dry-run``) print
the ``warnings`` below.

Why: a ``gsettings`` / Gio process on the keyfile backend (Homebrew's gsettings, ``GSETTINGS_BACKEND=keyfile``)
writes ``~/.config/glib-2.0/settings/keyfile`` instead of dconf, so the desktop never sees the change
(``gsettings_tools``). Nothing is planned here: the opt-in module ``stray-gsettings-keyfile`` backs the file up and
removes it, so this only says it is there and which module to enable. No warning while that module is enabled
(it reports the file as drift itself).
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ubuntu_tweaks.actions import Action
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.gsettings_tools import KEYFILE_STORE, stray_keyfile
from ubuntu_tweaks.manifest import module_defaults
from ubuntu_tweaks.settings import SettingsBackend

MODULE = "stray-gsettings-keyfile"


def build(ctx: Context, backend: SettingsBackend) -> Sequence[Action]:
    return []


def warnings(ctx: Context, backend: SettingsBackend, *, home: Path | None = None) -> list[str]:
    if stray_keyfile(home if home is not None else Path.home()) is None:
        return []
    manifests = ctx.manifests()
    present = any(manifest.name == MODULE for manifest in manifests)
    if present and ctx.profile.load_config(module_defaults(manifests)).module_enabled(MODULE):
        return []
    advice = (
        f"module {MODULE} backs the file up and removes it (`[modules.{MODULE}] enabled = true` in profile.toml)"
        if present
        else "move it away once nothing needs it"
    )
    return [
        f"~/{KEYFILE_STORE} exists: a process on GSettings' keyfile backend (Homebrew's gsettings, "
        "GSETTINGS_BACKEND=keyfile) wrote settings there, and the desktop never reads them. "
        f"Use /usr/bin/gsettings; {advice}"
    ]
