"""Shared code of the ``oom-banner`` module: no false "Application Stopped" banner for capped transient scopes.

Accessed via: ``modules/oom-banner/oom-banner`` (check / status / plan / install and the retirement's
retire-check / retire-plan / retire, as the desktop user). Spec: docs/specs/ubuntu-tweak-cli.md, *OOM banner*.

gsd-housekeeping (plugins/housekeeping/gsd-systemd-notify.c) posts a critical "Device memory is nearly full" banner
for any user service or scope whose ``Result`` becomes ``oom-kill``; it never looks at the machine's memory and has no
setting. With ``OOMPolicy=continue`` a unit does not end as ``oom-kill`` when the kernel kills one of its processes.
The drop-in directory uses systemd's name-prefix form, so ``run-.scope.d`` applies to every ``run-*.scope`` of
``systemd-run --scope``. It also wins over a caller's ``-p OOMPolicy=`` (verified on systemd 259): a command that
needs another policy takes a ``--unit=`` name outside ``run-``. systemd cannot tell a unit's own cap from
machine-wide exhaustion, so a kill in a ``run-*`` scope is never announced; every other unit keeps the banner.
"""

from __future__ import annotations

from pathlib import Path

from ubuntu_tweaks.module_script import (
    Finding,
    Module,
    NeedsManual,
    read_text_or_none,
    unified_diff_lines,
    write_file,
)
from ubuntu_tweaks.process import CommandError, Process

DROPIN = ".config/systemd/user/run-.scope.d/50-ubuntu-tweaks-oom-banner.conf"
DROPIN_TEXT = "# Managed by ubuntu-tweak (modules/oom-banner); delete this file to undo.\n[Scope]\nOOMPolicy=continue\n"


def _put(path: Path, text: str | None) -> None:
    if text is None:
        path.unlink(missing_ok=True)
    else:
        write_file(path, text, 0o644)


class OomBanner(Module):
    name = "oom-banner"

    def __init__(self, home: Path, process: Process) -> None:
        self._path = home / DROPIN
        self._shown = f"~/{DROPIN}"
        self._process = process

    def findings(self) -> list[Finding]:
        return [Finding(read_text_or_none(self._path) == DROPIN_TEXT, self._shown)]

    def plan(self) -> list[str]:
        current = read_text_or_none(self._path)
        if current == DROPIN_TEXT:
            return []
        return [*unified_diff_lines(self._shown, current, DROPIN_TEXT), "    systemctl --user daemon-reload"]

    def apply(self) -> None:
        self._converge(DROPIN_TEXT)

    # ---- retirement (the module is disabled) ----

    def retired_findings(self) -> list[Finding]:
        return [Finding(read_text_or_none(self._path) is None, self._shown)]

    def retire_plan(self) -> list[str]:
        if read_text_or_none(self._path) is None:
            return []
        return [f"    rm {self._shown}", "    systemctl --user daemon-reload"]

    def retire(self) -> None:
        self._converge(None)

    def _converge(self, wanted: str | None) -> None:
        """Bring the drop-in to ``wanted`` (``None``: absent) and reload the user manager."""
        previous = read_text_or_none(self._path)
        if previous == wanted:
            return
        _put(self._path, wanted)
        try:
            self._process.execute(["systemctl", "--user", "daemon-reload"])
        except CommandError as error:
            # put the file back: `check` reads only it, so keeping the change would hide the missing reload for good
            _put(self._path, previous)
            raise NeedsManual(f"{error}: apply again from the desktop session") from error
