"""Shared code of the ``claude-code-settings`` module: one key of Claude Code's user settings file.

Accessed via: ``modules/claude-code-settings/claude-code-settings`` (check / status / plan / install, as the desktop user).
Spec: docs/specs/ubuntu-tweak-cli.md, *Claude Code settings*.

Claude Code deletes every session transcript older than ``cleanupPeriodDays`` (30 by default) when it starts, which
purges restored history within minutes. The module keeps ``cleanupPeriodDays`` at ``RETENTION_DAYS`` in
``<config dir>/settings.json`` and touches nothing else: every other key keeps its value and its place. A file that is
not one JSON object (or repeats a key, which a rewrite would silently collapse) is refused and reported, never repaired.
"""

from __future__ import annotations

import json
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from ubuntu_tweaks.module_script import Finding, Module, ModuleError, NeedsManual, write_file

SETTING = "cleanupPeriodDays"
RETENTION_DAYS = 3650  # the owner's rule: ten years, i.e. never
DEFAULT_INDENT = "  "  # what Claude Code writes itself
DEFAULT_MODE = 0o644  # the mode Claude Code gives the file it creates
INDENT = re.compile(r"^([ \t]+)\S", re.MULTILINE)


class InvalidSettings(ModuleError):
    """The settings file cannot be rewritten without losing or guessing at the owner's data."""


@dataclass(frozen=True)
class Loaded:
    """What the settings file holds: ``data`` is ``{}`` for a file that does not exist (``text`` is then ``None``)."""

    text: str | None
    data: dict[str, object]

    def current(self) -> bool:
        value = self.data.get(SETTING)
        return type(value) is int and value == RETENTION_DAYS  # not True, not 3650.0, not "3650"


def _object_without_repeats(pairs: list[tuple[str, object]]) -> dict[str, object]:
    seen: set[str] = set()
    for key, _ in pairs:
        if key in seen:
            raise ValueError(f"the key {key!r} appears twice")
        seen.add(key)
    return dict(pairs)


def _shown(value: object) -> str:
    """A value for ``plan``: scalars as JSON, anything bigger only by its type, so a plan never dumps settings."""
    scalar = value is None or isinstance(value, (bool, int, float, str))
    text = json.dumps(value) if scalar else ""
    return text if scalar and len(text) < 40 else type(value).__name__


class ClaudeCodeSettings(Module):
    name = "claude-code-settings"

    def __init__(self, config_dir: Path) -> None:
        link = config_dir / "settings.json"
        # a link into the dotfiles repository stays a link and its target is never rewritten here: that file is tracked, so
        # an edit would leave the checkout dirty and stop the dotfiles module from fast-forwarding (the key belongs in the profile)
        self._dangling_link = not link.exists() and (link.is_symlink() or config_dir.is_symlink())
        self._path = link.resolve() if link.is_symlink() else link
        self._tracked = link.is_symlink() and any((parent / ".git").exists() for parent in self._path.parents)

    def _load(self) -> Loaded:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if self._dangling_link:
                raise InvalidSettings(f"{self._path} is where a link points and nothing is there (a broken link or a missing disk)") from None
            return Loaded(None, {})
        except UnicodeDecodeError as error:
            raise InvalidSettings(f"{self._path} is not valid UTF-8 text ({error.reason})") from error
        if not text.strip():
            return Loaded(text, {})
        try:
            data = json.loads(text, object_pairs_hook=_object_without_repeats)
        except json.JSONDecodeError as error:
            raise InvalidSettings(
                f"{self._path} is not valid JSON ({error.msg}, line {error.lineno} column {error.colno})"
            ) from error
        except ValueError as error:
            raise InvalidSettings(f"{self._path} is not usable JSON ({error})") from error
        if not isinstance(data, dict):
            raise InvalidSettings(f"{self._path} is valid JSON but not an object ({type(data).__name__})")
        return Loaded(text, data)

    def _refusal(self, error: InvalidSettings) -> str:
        return f"{error}; fix or remove it, then run apply again"

    def _rendered(self, loaded: Loaded) -> str:
        text = loaded.text or ""
        match = INDENT.search(text)
        indent = match.group(1) if match else DEFAULT_INDENT
        newline = text.endswith("\n") if text.strip() else True
        document = json.dumps({**loaded.data, SETTING: RETENTION_DAYS}, indent=indent, ensure_ascii=False)
        return document + ("\n" if newline else "")

    def _mode(self) -> int:
        try:
            return stat.S_IMODE(self._path.stat().st_mode)
        except FileNotFoundError:
            return DEFAULT_MODE

    def findings(self) -> list[Finding]:
        subject = f"{self._path} has {SETTING} = {RETENTION_DAYS}"
        try:
            loaded = self._load()
        except InvalidSettings as error:
            return [Finding(False, subject, str(error), manual=True)]
        if loaded.current():
            return [Finding(True, subject)]
        if self._tracked:
            return [Finding(False, subject, self._tracked_advice(), manual=True)]
        if loaded.text is None:
            return [Finding(False, subject, "the file does not exist")]
        if SETTING not in loaded.data:
            return [Finding(False, subject, f"{SETTING} is not set")]
        return [Finding(False, subject, f"it is {_shown(loaded.data[SETTING])}")]

    def _tracked_advice(self) -> str:
        return f"{self._path} is a file of a git checkout (your profile): add {SETTING} = {RETENTION_DAYS} to it and commit"

    def plan(self) -> list[str]:
        try:
            loaded = self._load()
        except InvalidSettings as error:
            return [f"    {self._refusal(error)}"]
        if loaded.current():
            return []
        if self._tracked:
            return [f"    {self._tracked_advice()}"]
        if loaded.text is None:
            return [f"    create {self._path} with {SETTING} = {RETENTION_DAYS}"]
        if SETTING not in loaded.data:
            return [f"    add {SETTING} = {RETENTION_DAYS} to {self._path}"]
        return [f"    set {SETTING} {_shown(loaded.data[SETTING])} -> {RETENTION_DAYS} in {self._path}"]

    def apply(self) -> None:
        try:
            loaded = self._load()
        except InvalidSettings as error:
            raise NeedsManual(self._refusal(error)) from error
        if loaded.current():
            return
        if self._tracked:
            raise NeedsManual(self._tracked_advice())
        write_file(self._path, self._rendered(loaded), self._mode())
