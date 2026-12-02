"""A systemd user service plus timer that a module script installs, checks and retires.

Accessed via: ``modules/auto-dark/auto_dark_lib.py`` and ``modules/autoupdate/autoupdate_lib.py``: both are
``system`` modules with ``root = false`` whose timer is part of their ``check`` / ``plan`` / ``install``.

Assumptions: everything lives in ``~/.config/systemd/user`` and is driven through ``systemctl --user``; nothing needs
root. The engine's ``user-timer`` step (``steps.UserTimerAction``) is the same idea for a fixed command from a
manifest; a module script needs the unit text to depend on its options, to be able to *remove* the pair again
(``[modules.<name>]`` switches a feature off), and to report ``Finding`` lines, which is why it is separate.

Public API:

- ``exec_argument(text) -> str``: one ``ExecStart=`` word, quoted the way systemd reads it (and ``%`` doubled so
  it is never taken for a specifier, ``$`` doubled so it is never taken for a variable).
- ``environment_line(name, value) -> str``: one quoted ``Environment=`` line.
- ``TimerUnits(name, description, command, schedule, environment=(), service=())``: the pair ``<name>.service`` (a oneshot running
  ``command``) and ``<name>.timer`` (the ``[Timer]`` lines of ``schedule``); ``service_text()``, ``timer_text()``.
- ``UserTimer(home, process, name)``: ``findings(units)``, ``plan(units)``, ``apply(units)``. ``units=None`` means
  "the pair must not exist": the timer is stopped and disabled and both files removed.
- ``NeedsManual`` (from ``module_script``) is what ``apply`` raises when the user systemd manager does not answer
  (an ssh session without a login): the files are written, nothing is half-enabled, and ``check`` keeps saying so.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ubuntu_tweaks.module_script import Finding, NeedsManual, read_text_or_none, unified_diff_lines, write_file
from ubuntu_tweaks.process import CommandError, Process

UNIT_DIR = ".config/systemd/user"
_PLAIN_WORD = re.compile(r"[A-Za-z0-9_./:=@+,-]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def environment_line(name: str, value: str) -> str:
    """One ``Environment=`` line: the whole assignment in double quotes, ``%`` doubled (``$`` is not expanded here)."""
    if _CONTROL.search(value) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"not a one-line environment assignment: {name}={value!r}")
    text = f"{name}={value}".replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
    return f'Environment="{text}"'


def exec_argument(text: str) -> str:
    if _CONTROL.search(text):
        raise ValueError(f"a unit command word must be one line without control characters, got {text!r}")
    text = text.replace("%", "%%").replace("$", "$$")  # systemd expands both inside ExecStart=, quotes or not
    if _PLAIN_WORD.fullmatch(text):
        return text
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass(frozen=True)
class TimerUnits:
    name: str
    description: str
    command: tuple[str, ...]
    schedule: tuple[str, ...]  # the lines of [Timer], e.g. ("OnCalendar=*:0/5", "Persistent=true")
    environment: tuple[tuple[str, str], ...] = ()  # (name, value) pairs of the service
    service: tuple[str, ...] = ()  # more lines of [Service], e.g. ("TimeoutStartSec=1h",)

    def service_text(self) -> str:
        words = " ".join(exec_argument(word) for word in self.command)
        env = "".join(f"{environment_line(name, value)}\n" for name, value in self.environment)
        extra = "".join(f"{line}\n" for line in self.service)
        return f"[Unit]\nDescription={self.description}\n\n[Service]\nType=oneshot\n{env}ExecStart={words}\n{extra}"

    def timer_text(self) -> str:
        lines = "".join(f"{line}\n" for line in self.schedule)
        return (
            f"[Unit]\nDescription={self.description} (timer)\n\n[Timer]\n{lines}\n[Install]\nWantedBy=timers.target\n"
        )


class UserTimer:
    def __init__(self, home: Path, process: Process, name: str) -> None:
        self._home = home
        self._process = process
        self._name = name

    @property
    def _directory(self) -> Path:
        return self._home / UNIT_DIR

    @property
    def _service(self) -> str:
        return f"{self._name}.service"

    @property
    def _timer(self) -> str:
        return f"{self._name}.timer"

    def _files(self, units: TimerUnits | None) -> dict[Path, str | None]:
        """Each unit file with the text it must have (``None``: it must not exist)."""
        return {
            self._directory / self._service: units.service_text() if units else None,
            self._directory / self._timer: units.timer_text() if units else None,
        }

    def _state(self, verb: str) -> str:
        result = self._process.query(["systemctl", "--user", verb, self._timer])
        return result.stdout.strip() if result.ok else ""

    def _shown(self, path: Path) -> str:
        return f"~/{path.relative_to(self._home)}"

    def findings(self, units: TimerUnits | None) -> list[Finding]:
        found: list[Finding] = []
        for path, wanted in self._files(units).items():
            subject = self._shown(path) if wanted is not None else f"{self._shown(path)} is absent"
            found.append(Finding(read_text_or_none(path) == wanted, subject))
        enabled = self._state("is-enabled") == "enabled"
        if units is None:
            return [*found, Finding(not enabled, f"{self._timer} is not enabled")]
        active = self._state("is-active") == "active"
        return [
            *found,
            Finding(enabled, f"{self._timer} enabled"),
            Finding(
                active, f"{self._timer} running", "" if active else "enabled alone only starts it at the next login"
            ),
        ]

    def plan(self, units: TimerUnits | None) -> list[str]:
        lines: list[str] = []
        changed = False
        for path, wanted in self._files(units).items():
            current = read_text_or_none(path)
            if current == wanted:
                continue
            changed = True
            if wanted is None:
                lines.append(f"    remove {self._shown(path)}")
            else:
                lines.extend(unified_diff_lines(self._shown(path), current, wanted))
        if units is None:
            if self._state("is-enabled") == "enabled":
                lines.append(f"    systemctl --user disable --now {self._timer}")
        elif changed or self._state("is-enabled") != "enabled" or self._state("is-active") != "active":
            lines.append(f"    systemctl --user enable {self._timer}; restart {self._timer}")
        return lines

    def apply(self, units: TimerUnits | None) -> None:
        if units is None:
            self._retire()
            return
        for path, wanted in self._files(units).items():
            if wanted is not None and read_text_or_none(path) != wanted:
                write_file(path, wanted, 0o644)
        # restart, not start: a timer that already runs keeps its old schedule until it is restarted
        for argv in (["daemon-reload"], ["enable", self._timer], ["restart", self._timer]):
            self._systemctl(argv)

    def _retire(self) -> None:
        if self._state("is-enabled") == "enabled" or self._state("is-active") == "active":
            self._systemctl(["disable", "--now", self._timer])
        removed = False
        for path in self._files(None):
            if path.exists():
                path.unlink()
                removed = True
        if removed:
            self._systemctl(["daemon-reload"])

    def _systemctl(self, arguments: Sequence[str]) -> None:
        try:
            self._process.execute(["systemctl", "--user", *arguments])
        except CommandError as error:
            raise NeedsManual(
                f"the user systemd manager did not do `systemctl --user {' '.join(arguments)}` ({error}); "
                f"run `ubuntu-tweak apply --commit` again from a desktop login session"
            ) from error
