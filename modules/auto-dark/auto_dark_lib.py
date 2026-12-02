"""Shared code of the ``auto-dark`` module: the light and dark mode follow the sun, like macOS "Auto".

Accessed via: ``modules/auto-dark/auto-dark`` (``check`` / ``status`` / ``plan`` / ``install`` as the desktop user
and ``tick``, which the user timer runs). Spec: docs/specs/auto-dark.md.

GNOME 50 has no schedule for the dark style: ``org.gnome.desktop.interface color-scheme`` is set by hand, and the only
schedule in the settings daemon belongs to Night Light. So the module is a small user timer. Every five minutes
``tick`` works out whether the sun is up at the configured place (or whether the clock is inside the dark hours),
and only when that changed since the previous tick it sets ``color-scheme`` and the matching ``gtk-theme``
(Yaru becomes Yaru-dark, Yaru-blue becomes Yaru-blue-dark, and back: the current accent is kept because the variant
is derived from the theme that is set now). A switch the user makes by hand therefore holds until the next sunrise
or sunset, as it does on macOS. Shell, libadwaita and GTK 3 all follow these two keys without a re-login, and
hyperdock listens to ``changed::color-scheme`` on its own.

Options (``[modules.auto-dark]``): ``schedule`` ``"auto"`` (default: sunrise and sunset at ``latitude`` /
``longitude``, else at the position GNOME's Night Light derived, else the Night Light hours), ``"manual"`` (the hours
``dark_from`` / ``light_from`` as ``"HH:MM"``, else the Night Light hours) or ``"off"`` (the timer is removed and
nothing is switched any more).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from enum import StrEnum
from pathlib import Path

from solar import sun_events

from ubuntu_tweaks.module_script import (
    CONFIG_ENV,
    Finding,
    Module,
    ModuleError,
    read_text_or_none,
    state_dir,
    write_file,
)
from ubuntu_tweaks.process import CommandError, Process
from ubuntu_tweaks.user_units import TimerUnits, UserTimer

INTERFACE = "org.gnome.desktop.interface"
NIGHT_LIGHT = "org.gnome.settings-daemon.plugins.color"
STATE_FILE = "auto-dark.json"
TICK_MINUTES = 5
KNOWN_OPTIONS = ("schedule", "latitude", "longitude", "dark_from", "light_from")
SCHEDULES = ("auto", "manual", "off")
# the valid range of a position; GNOME's own "no position yet" placeholder for night-light-last-coordinates is (91, 181)
COORDINATE_BOUNDS = (90.0, 180.0)
# an absolute path: the engine passes the caller's PATH through, and a shell with Homebrew first in it finds a
# gsettings that writes a keyfile instead of dconf (the style would be "switched" and recorded, but never change)
GSETTINGS = "/usr/bin/gsettings"
NIGHT_LIGHT_DEFAULT_HOURS = (20.0, 6.0)
SYSTEM_THEMES = "usr/share/themes"
USER_THEMES = (".themes", ".local/share/themes")
THEME_NAME = re.compile(r"[A-Za-z0-9._+ -]+")
CLOCK = re.compile(r"(\d{1,2}):(\d{2})")


class Phase(StrEnum):
    LIGHT = "light"
    DARK = "dark"


@dataclass(frozen=True)
class Settings:
    schedule: str = "auto"
    position: tuple[float, float] | None = None
    dark_from: float | None = None
    light_from: float | None = None


def _hours(options: Mapping[str, object], key: str) -> float | None:
    value = options.get(key)
    if value is None:
        return None
    match = CLOCK.fullmatch(value) if isinstance(value, str) else None
    if match is None or int(match[1]) > 23 or int(match[2]) > 59:
        raise ModuleError(f'[modules.auto-dark] {key} must be a time of day like "20:30", got {value!r}')
    return int(match[1]) + int(match[2]) / 60


def _coordinate(options: Mapping[str, object], key: str, bound: float) -> float | None:
    value = options.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or abs(value) > bound:
        raise ModuleError(f"[modules.auto-dark] {key} must be a number between -{bound:g} and {bound:g}, got {value!r}")
    return float(value)


def parse_settings(options: Mapping[str, object]) -> Settings:
    unknown = sorted(set(options) - set(KNOWN_OPTIONS))
    if unknown:
        raise ModuleError(
            f"[modules.auto-dark] unknown option(s) {', '.join(unknown)}; known: {', '.join(KNOWN_OPTIONS)}"
        )
    schedule = options.get("schedule", "auto")
    if schedule not in SCHEDULES:
        raise ModuleError(f"[modules.auto-dark] schedule must be one of {', '.join(SCHEDULES)}, got {schedule!r}")
    latitude = _coordinate(options, "latitude", COORDINATE_BOUNDS[0])
    longitude = _coordinate(options, "longitude", COORDINATE_BOUNDS[1])
    if (latitude is None) != (longitude is None):
        raise ModuleError("[modules.auto-dark] latitude and longitude go together: set both or neither")
    return Settings(
        schedule=str(schedule),
        position=None if latitude is None or longitude is None else (latitude, longitude),
        dark_from=_hours(options, "dark_from"),
        light_from=_hours(options, "light_from"),
    )


class GSettings:
    def __init__(self, process: Process, program: str = GSETTINGS) -> None:
        self._process = process
        self._program = program

    def get(self, schema: str, key: str) -> str | None:
        result = self._process.query([self._program, "get", schema, key])
        return result.stdout.strip() if result.ok and result.stdout.strip() else None

    def get_text(self, schema: str, key: str) -> str | None:
        value = self.get(schema, key)
        return value[1:-1] if value and len(value) >= 2 and value[0] == value[-1] == "'" else value

    def set(self, schema: str, key: str, value: str) -> None:
        self._process.execute([self._program, "set", schema, key, value])


@dataclass(frozen=True)
class Event:
    at: datetime
    phase: Phase


EventsForDay = Callable[[date, tzinfo], list[Event]]


def _zone(now: datetime) -> tzinfo:
    zone = now.tzinfo or datetime.now().astimezone().tzinfo
    if zone is None:
        raise ModuleError("auto-dark: the local time zone is unknown")
    return zone


def split_hours(hours: float) -> tuple[int, int]:
    """Hour and minute of a time of day given in fractional hours, rounded once so 23.995 is 00:00, not minute 60."""
    return divmod(round(hours * 60) % (24 * 60), 60)


@dataclass(frozen=True)
class Schedule:
    """When the style changes: the events of one local day, and what holds on a day that has none."""

    events: EventsForDay
    idle: Callable[[date, tzinfo], Phase]
    description: str

    def _window(self, first: date, days: int, zone: tzinfo) -> list[Event]:
        found: list[Event] = []
        for offset in range(days):
            found.extend(self.events(first + timedelta(days=offset), zone))
        return sorted(found, key=lambda event: event.at)

    def phase_at(self, now: datetime) -> Phase:
        zone = _zone(now)
        if not self.events(now.date(), zone):
            return self.idle(now.date(), zone)  # polar day or night: yesterday's last event does not hold today
        past = [e for e in self._window(now.date() - timedelta(days=1), 3, zone) if e.at <= now]
        return past[-1].phase if past else self.idle(now.date(), zone)

    def next_switch(self, now: datetime) -> Event | None:
        zone = _zone(now)
        for start in range(0, 400, 3):
            upcoming = [e for e in self._window(now.date() + timedelta(days=start - 1), 3, zone) if e.at > now]
            if upcoming:
                return upcoming[0]
        return None


def sun_schedule(latitude: float, longitude: float, why: str) -> Schedule:
    def events(day: date, zone: tzinfo) -> list[Event]:
        sun = sun_events(day, latitude, longitude)
        if sun.rise is None or sun.set is None:
            return []
        return [Event(sun.rise.astimezone(zone), Phase.LIGHT), Event(sun.set.astimezone(zone), Phase.DARK)]

    def idle(day: date, _zone: tzinfo) -> Phase:
        return Phase.LIGHT if sun_events(day, latitude, longitude).always == "day" else Phase.DARK

    return Schedule(events, idle, f"sunrise and sunset at {latitude:g}, {longitude:g} ({why})")


def hours_schedule(dark_from: float, light_from: float, why: str) -> Schedule:
    def at(day: date, zone: tzinfo, hours: float) -> datetime:
        hour, minute = split_hours(hours)
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)

    def events(day: date, zone: tzinfo) -> list[Event]:
        if dark_from == light_from:
            return []
        return [Event(at(day, zone, light_from), Phase.LIGHT), Event(at(day, zone, dark_from), Phase.DARK)]

    def idle(_day: date, _zone: tzinfo) -> Phase:
        return Phase.LIGHT

    def clock(hours: float) -> str:
        return "{:02d}:{:02d}".format(*split_hours(hours))

    return Schedule(events, idle, f"dark from {clock(dark_from)}, light from {clock(light_from)} ({why})")


def dark_variant(theme: str, exists: Callable[[str], bool]) -> str | None:
    """The dark sibling of a GTK theme (``Yaru`` -> ``Yaru-dark``, ``Yaru-blue`` -> ``Yaru-blue-dark``), the theme
    itself when it is dark already, ``None`` when there is none installed (the theme is then left alone)."""
    if theme.endswith("-dark"):
        return theme
    return f"{theme}-dark" if exists(f"{theme}-dark") else None


def light_variant(theme: str, exists: Callable[[str], bool]) -> str | None:
    if not theme.endswith("-dark"):
        return theme
    base = theme[: -len("-dark")]
    return base if exists(base) else None


class AutoDark(Module):
    name = "auto-dark"

    def __init__(
        self,
        home: Path,
        process: Process,
        options: Mapping[str, object],
        *,
        checkout: Path,
        env: Mapping[str, str],
        system_root: Path = Path("/"),
        gsettings: str = GSETTINGS,
    ) -> None:
        self._home = home
        self._process = process
        self._options = dict(options)
        self._settings = parse_settings(options)
        self._checkout = checkout
        self._env = env
        self._system_root = system_root
        self._gsettings = GSettings(process, gsettings)
        self._timer = UserTimer(home, process, "auto-dark")

    # ---- what should exist ----

    def units(self) -> TimerUnits | None:
        if self._settings.schedule == "off":
            return None
        script = self._checkout / "modules/auto-dark/auto-dark"
        return TimerUnits(
            name="auto-dark",
            description="ubuntu-tweak auto-dark: light and dark mode follow the sun",
            command=(str(script), "tick"),
            # the timer's tick has no engine around it: the options must be in the unit, which also makes a changed
            # option drift in the unit file
            environment=(
                ((CONFIG_ENV, json.dumps(self._options, sort_keys=True, separators=(",", ":"))),)
                if self._options
                else ()
            ),
            schedule=(
                "OnStartupSec=20s",  # the right style right after login
                f"OnCalendar=*:0/{TICK_MINUTES}",
                "Persistent=true",
                "AccuracySec=30s",
            ),
        )

    def _night_light_hours(self) -> tuple[float, float]:
        def read(key: str, default: float) -> float:
            try:
                value = float(self._gsettings.get(NIGHT_LIGHT, key) or default)
            except ValueError:
                return default
            return value if 0 <= value < 24 else default  # the schema has no range: a hand-set 24.0 or nan is junk

        return read("night-light-schedule-from", NIGHT_LIGHT_DEFAULT_HOURS[0]), read(
            "night-light-schedule-to", NIGHT_LIGHT_DEFAULT_HOURS[1]
        )

    def _night_light_position(self) -> tuple[float, float] | None:
        found = re.fullmatch(
            r"\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\)",
            self._gsettings.get(NIGHT_LIGHT, "night-light-last-coordinates") or "",
        )
        if found is None:
            return None
        latitude, longitude = float(found[1]), float(found[2])
        if abs(latitude) > COORDINATE_BOUNDS[0] or abs(longitude) > COORDINATE_BOUNDS[1]:
            return None  # (91, 181): GNOME has no position yet
        return latitude, longitude

    def schedule(self) -> Schedule | None:
        settings = self._settings
        if settings.schedule == "off":
            return None
        fallback_from, fallback_to = self._night_light_hours()
        dark_from = fallback_from if settings.dark_from is None else settings.dark_from
        light_from = fallback_to if settings.light_from is None else settings.light_from
        if settings.schedule == "manual":
            return hours_schedule(dark_from, light_from, "[modules.auto-dark] schedule = manual")
        if settings.position is not None:
            return sun_schedule(*settings.position, "[modules.auto-dark] latitude and longitude")
        position = self._night_light_position()
        if position is not None:
            return sun_schedule(*position, "the position GNOME's Night Light found")
        return hours_schedule(
            dark_from,
            light_from,
            "no position known, so the hours of dark_from/light_from or of Night Light's schedule",
        )

    # ---- the switch ----

    def _theme_exists(self, name: str) -> bool:
        if not THEME_NAME.fullmatch(name):
            return False
        roots = [self._system_root / SYSTEM_THEMES, *(self._home / relative for relative in USER_THEMES)]
        return any((root / name).is_dir() for root in roots)

    def _state_path(self) -> Path:
        return state_dir(self._home, self._env) / STATE_FILE

    def _last_phase(self) -> str | None:
        text = read_text_or_none(self._state_path())
        if text is None:
            return None
        try:
            phase = json.loads(text).get("phase")
        except (ValueError, AttributeError):
            return None
        return phase if isinstance(phase, str) else None

    def apply_phase(self, phase: Phase, now: datetime) -> list[str]:
        """Set color-scheme and the matching gtk-theme; returns what changed. Unreadable keys are errors."""
        changed: list[str] = []
        scheme = "'prefer-dark'" if phase is Phase.DARK else "'default'"
        if self._gsettings.get(INTERFACE, "color-scheme") != scheme:
            self._gsettings.set(INTERFACE, "color-scheme", scheme)
            changed.append(f"color-scheme {scheme}")
        theme = self._gsettings.get_text(INTERFACE, "gtk-theme")
        if theme:
            pick = dark_variant if phase is Phase.DARK else light_variant
            target = pick(theme, self._theme_exists)
            if target and target != theme and THEME_NAME.fullmatch(target):
                self._gsettings.set(INTERFACE, "gtk-theme", f"'{target}'")
                changed.append(f"gtk-theme '{target}'")
        write_file(self._state_path(), json.dumps({"phase": phase.value, "at": now.isoformat()}) + "\n", 0o600)
        return changed

    def tick(self, now: datetime | None = None, *, force: bool = False) -> str:
        """One timer run: switch when the phase changed since the last run (or ``force``), else do nothing."""
        now = now or datetime.now().astimezone()
        schedule = self.schedule()
        if schedule is None:
            return "auto-dark: schedule is off, nothing to do"
        phase = schedule.phase_at(now)
        if not force and self._last_phase() == phase.value:
            return f"auto-dark: still {phase.value} ({schedule.description}); nothing to change"
        changed = self.apply_phase(phase, now)
        what = ", ".join(changed) if changed else "already set"
        return f"auto-dark: switched to {phase.value} at {now:%H:%M} ({what}); {schedule.description}"

    # ---- Module protocol ----

    def _outlook(self) -> str:
        schedule = self.schedule()
        if schedule is None:
            return "off"
        now = datetime.now().astimezone()
        upcoming = schedule.next_switch(now)
        current = schedule.phase_at(now).value
        following = f"; next switch to {upcoming.phase.value} at {upcoming.at:%Y-%m-%d %H:%M}" if upcoming else ""
        return f"{schedule.description}: {current} now{following}"

    def outlook(self) -> str | None:
        return None if self._settings.schedule == "off" else self._outlook()

    def findings(self) -> list[Finding]:
        found = self._timer.findings(self.units())
        if self._settings.schedule != "off":
            found.append(Finding(True, "schedule", self._outlook()))
        return found

    def plan(self) -> list[str]:
        lines = self._timer.plan(self.units())
        if self._settings.schedule != "off":
            lines.append(f"    then set the style for now: {self._outlook()}")
        return lines

    def apply(self) -> None:
        self._timer.apply(self.units())
        if self._settings.schedule == "off":
            return
        try:
            print(self.tick(force=True))
        except CommandError as error:
            # no session bus here (ssh, a container): the timer's first run after login sets it
            print(f"auto-dark: could not set the style now ({error}); the timer does it at the next tick")
