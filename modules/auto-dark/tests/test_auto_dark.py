"""auto-dark module: the sun, the schedule choices, the switch of color-scheme and gtk-theme, the user timer.

Everything runs against a scratch home and a fake desktop (gsettings and systemctl --user in memory): no test
touches the real dconf or the real user manager. The last class runs the real ``tick`` command line against a fake
``gsettings`` program, with a forced clock: the before/after evidence of a switch at sunset and sunrise.
"""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE.parents[1]))
sys.path.insert(0, str(MODULE))
sys.dont_write_bytecode = True

import auto_dark_lib as lib  # noqa: E402
import solar  # noqa: E402

from ubuntu_tweaks.manifest import load_manifest  # noqa: E402
from ubuntu_tweaks.module_script import ModuleError, NeedsManual  # noqa: E402
from ubuntu_tweaks.process import CommandError, CommandResult, FakeProcess  # noqa: E402

CET = timezone(timedelta(hours=1))
BELGRADE = (44.82, 20.46)
CHECKOUT = Path("/opt/ubuntu-tweaks")


class Desktop(FakeProcess):
    """gsettings and ``systemctl --user`` of one scratch desktop."""

    def __init__(self) -> None:
        super().__init__()
        self.keys = {
            (lib.INTERFACE, "color-scheme"): "'default'",
            (lib.INTERFACE, "gtk-theme"): "'Yaru'",
            (lib.NIGHT_LIGHT, "night-light-schedule-from"): "20.0",
            (lib.NIGHT_LIGHT, "night-light-schedule-to"): "6.0",
            (lib.NIGHT_LIGHT, "night-light-last-coordinates"): "(91.0, 181.0)",
        }
        self.enabled: set[str] = set()
        self.active: set[str] = set()
        self.systemd_answers = True
        self.writes: list[tuple[str, str]] = []

    def query(self, argv: Sequence[str], **kwargs: object) -> CommandResult:  # type: ignore[override]
        self.queries.append(tuple(argv))
        if argv[0] == lib.GSETTINGS and argv[1] == "get":
            value = self.keys.get((argv[2], argv[3]))
            return CommandResult(0, value + "\n", "") if value is not None else CommandResult(1, "", "no such key")
        if tuple(argv[:2]) == ("systemctl", "--user") and argv[2] in ("is-enabled", "is-active"):
            members = self.enabled if argv[2] == "is-enabled" else self.active
            state = "enabled" if argv[2] == "is-enabled" else "active"
            return CommandResult(0, state + "\n", "") if argv[3] in members else CommandResult(1, "no\n", "")
        return CommandResult(127, "", "")

    def execute(self, argv: Sequence[str], **kwargs: object) -> None:  # type: ignore[override]
        self.executed.append((tuple(argv), None))
        if argv[0] == lib.GSETTINGS:
            self.keys[(argv[2], argv[3])] = argv[4]
            self.writes.append((argv[3], argv[4]))
            return
        if not self.systemd_answers:
            raise CommandError("Failed to connect to bus: No medium found", 1)
        verb, *units = argv[2:]
        if verb == "enable":
            self.enabled.update(units)
        elif verb == "restart":
            self.active.update(units)
        elif verb == "disable":
            self.enabled.difference_update(units)
            self.active.difference_update(units)


class Scratch(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))  # install and tick report on stdout
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home/alice"
        self.home.mkdir(parents=True)
        self.system = self.root / "system"
        for theme in ("Yaru", "Yaru-dark", "Yaru-blue", "Yaru-blue-dark", "Adwaita", "Adwaita-dark", "Flat"):
            (self.system / "usr/share/themes" / theme).mkdir(parents=True)
        self.desktop = Desktop()
        self.state = self.root / "state"

    def module(self, **options: object) -> lib.AutoDark:
        return lib.AutoDark(
            self.home,
            self.desktop,
            options,
            checkout=CHECKOUT,
            env={"XDG_STATE_HOME": str(self.state)},
            system_root=self.system,
        )

    def theme(self) -> str:
        return self.desktop.keys[(lib.INTERFACE, "gtk-theme")]

    def scheme(self) -> str:
        return self.desktop.keys[(lib.INTERFACE, "color-scheme")]


class SolarTests(unittest.TestCase):
    def minutes(self, moment: datetime | None, hour: int, minute: int) -> float:
        assert moment is not None
        return abs((moment - moment.replace(hour=hour, minute=minute, second=0, microsecond=0)).total_seconds()) / 60

    def test_london_midsummer_matches_the_published_times(self) -> None:
        sun = solar.sun_events(date(2026, 6, 21), 51.5074, -0.1278)
        self.assertLess(self.minutes(sun.rise, 3, 43), 3)  # 04:43 BST
        self.assertLess(self.minutes(sun.set, 20, 21), 3)  # 21:21 BST
        self.assertEqual(sun.rise.tzinfo, UTC)

    def test_san_francisco_in_november_sets_in_the_evening_local_time(self) -> None:
        sun = solar.sun_events(date(2026, 11, 3), 37.77, -122.42)
        local = sun.set.astimezone(timezone(timedelta(hours=-8)))
        self.assertEqual((local.date(), local.hour), (date(2026, 11, 3), 17))

    def test_the_polar_circle_has_a_night_and_a_day_without_events(self) -> None:
        winter = solar.sun_events(date(2026, 12, 21), 69.65, 18.96)
        summer = solar.sun_events(date(2026, 6, 21), 69.65, 18.96)
        self.assertEqual((winter.rise, winter.set, winter.always), (None, None, "night"))
        self.assertEqual((summer.rise, summer.set, summer.always), (None, None, "day"))


class SettingsTests(unittest.TestCase):
    def test_defaults_are_automatic(self) -> None:
        self.assertEqual(lib.parse_settings({}), lib.Settings("auto", None, None, None))

    def test_a_position_and_hours_are_read(self) -> None:
        settings = lib.parse_settings(
            {"schedule": "manual", "latitude": 44.8, "longitude": 20, "dark_from": "21:30", "light_from": "6:05"}
        )
        self.assertEqual(settings.position, (44.8, 20.0))
        self.assertEqual((settings.dark_from, settings.light_from), (21.5, 6 + 5 / 60))

    def test_wrong_options_are_named(self) -> None:
        for options, message in [
            ({"schedule": "sunset"}, "schedule must be one of"),
            ({"latitude": 44.8}, "go together"),
            ({"latitude": 95.0, "longitude": 1}, "latitude must be a number"),
            ({"latitude": True, "longitude": 1}, "latitude must be a number"),
            ({"latitude": float("nan"), "longitude": 1}, "latitude must be a number"),
            ({"latitude": 1, "longitude": float("inf")}, "longitude must be a number"),
            ({"dark_from": "25:00"}, "dark_from must be a time of day"),
            ({"dark_from": 20}, "dark_from must be a time of day"),
            ({"colour": "dark"}, "unknown option"),
        ]:
            with self.subTest(options=options), self.assertRaisesRegex(ModuleError, message):
                lib.parse_settings(options)


class ScheduleTests(Scratch):
    def test_the_hours_of_night_light_are_the_fallback_without_a_position(self) -> None:
        schedule = self.module().schedule()
        self.assertIn("no position known", schedule.description)
        noon = datetime(2026, 11, 3, 12, 0, tzinfo=CET)
        self.assertEqual(schedule.phase_at(noon), lib.Phase.LIGHT)
        self.assertEqual(schedule.phase_at(noon.replace(hour=21)), lib.Phase.DARK)
        self.assertEqual(schedule.phase_at(noon.replace(hour=3)), lib.Phase.DARK)  # the dark hours wrap midnight
        upcoming = schedule.next_switch(noon)
        self.assertEqual((upcoming.phase, upcoming.at.hour, upcoming.at.day), (lib.Phase.DARK, 20, 3))
        after_midnight = schedule.next_switch(noon.replace(hour=3))
        self.assertEqual((after_midnight.phase, after_midnight.at.hour), (lib.Phase.LIGHT, 6))

    def test_manual_hours_win_over_night_light(self) -> None:
        schedule = self.module(schedule="manual", dark_from="18:30", light_from="07:15").schedule()
        evening = datetime(2026, 11, 3, 18, 29, tzinfo=CET)
        self.assertEqual(schedule.phase_at(evening), lib.Phase.LIGHT)
        self.assertEqual(schedule.phase_at(evening + timedelta(minutes=1)), lib.Phase.DARK)
        self.assertEqual(schedule.phase_at(evening.replace(hour=7, minute=14)), lib.Phase.DARK)
        self.assertEqual(schedule.phase_at(evening.replace(hour=7, minute=15)), lib.Phase.LIGHT)

    def test_equal_hours_never_switch(self) -> None:
        schedule = self.module(schedule="manual", dark_from="20:00", light_from="20:00").schedule()
        self.assertEqual(schedule.phase_at(datetime(2026, 11, 3, 23, 0, tzinfo=CET)), lib.Phase.LIGHT)
        self.assertIsNone(schedule.next_switch(datetime(2026, 11, 3, 23, 0, tzinfo=CET)))

    def test_sunset_and_sunrise_at_a_configured_place(self) -> None:
        schedule = self.module(latitude=BELGRADE[0], longitude=BELGRADE[1]).schedule()
        self.assertIn("sunrise and sunset at 44.82, 20.46", schedule.description)
        day = datetime(2026, 11, 3, 12, 0, tzinfo=CET)
        self.assertEqual(schedule.phase_at(day), lib.Phase.LIGHT)
        self.assertEqual(schedule.phase_at(day.replace(hour=17)), lib.Phase.DARK)
        self.assertEqual(schedule.phase_at(day.replace(hour=5)), lib.Phase.DARK)
        sunset = schedule.next_switch(day)
        self.assertEqual((sunset.phase, sunset.at.date(), sunset.at.hour), (lib.Phase.DARK, day.date(), 16))
        sunrise = schedule.next_switch(day.replace(hour=17))
        self.assertEqual((sunrise.phase, sunrise.at.date(), sunrise.at.hour), (lib.Phase.LIGHT, date(2026, 11, 4), 6))

    def test_the_position_night_light_found_is_used_when_the_profile_gives_none(self) -> None:
        self.desktop.keys[(lib.NIGHT_LIGHT, "night-light-last-coordinates")] = "(44.82, 20.46)"
        schedule = self.module().schedule()
        self.assertIn("Night Light found", schedule.description)
        self.assertEqual(schedule.phase_at(datetime(2026, 11, 3, 17, 0, tzinfo=CET)), lib.Phase.DARK)

    def test_gnomes_unknown_position_placeholder_is_not_a_position(self) -> None:
        self.assertEqual(self.desktop.keys[(lib.NIGHT_LIGHT, "night-light-last-coordinates")], "(91.0, 181.0)")
        self.assertIn("no position known", self.module().schedule().description)

    def test_the_polar_night_is_dark_all_day_and_names_the_return_of_the_sun(self) -> None:
        schedule = self.module(latitude=69.65, longitude=18.96).schedule()
        noon = datetime(2026, 12, 21, 12, 0, tzinfo=CET)
        self.assertEqual(schedule.phase_at(noon), lib.Phase.DARK)
        returning = schedule.next_switch(noon)
        self.assertEqual((returning.phase, returning.at.year, returning.at.month), (lib.Phase.LIGHT, 2027, 1))

    def test_the_first_day_of_the_midnight_sun_is_light_all_day(self) -> None:
        schedule = self.module(latitude=69.65, longitude=18.96).schedule()
        day = date(2026, 5, 1)
        while solar.sun_events(day, 69.65, 18.96).always != "day":
            day += timedelta(days=1)
        self.assertNotEqual(solar.sun_events(day - timedelta(days=1), 69.65, 18.96).always, "day")
        for hour in (0, 3, 12, 23):
            self.assertEqual(
                schedule.phase_at(datetime(day.year, day.month, day.day, hour, 30, tzinfo=CET)), lib.Phase.LIGHT
            )

    def test_night_light_hours_that_are_not_a_time_of_day_fall_back_to_the_defaults(self) -> None:
        for junk in ("24.0", "-1.0", "nan", "99"):
            with self.subTest(junk=junk):
                self.desktop.keys[(lib.NIGHT_LIGHT, "night-light-schedule-from")] = junk
                schedule = self.module().schedule()
                self.assertIn("dark from 20:00", schedule.description)
                self.assertEqual(schedule.phase_at(datetime(2026, 11, 3, 21, 0, tzinfo=CET)), lib.Phase.DARK)

    def test_hours_that_round_up_to_a_full_hour_never_make_minute_60(self) -> None:
        self.desktop.keys[(lib.NIGHT_LIGHT, "night-light-schedule-from")] = "23.995"
        schedule = self.module().schedule()
        self.assertIn("dark from 00:00", schedule.description)
        self.assertEqual(schedule.phase_at(datetime(2026, 11, 3, 3, 0, tzinfo=CET)), lib.Phase.DARK)
        self.assertEqual(schedule.phase_at(datetime(2026, 11, 3, 21, 0, tzinfo=CET)), lib.Phase.LIGHT)

    def test_off_has_no_schedule_and_no_units(self) -> None:
        module = self.module(schedule="off")
        self.assertIsNone(module.schedule())
        self.assertIsNone(module.units())


class SwitchTests(Scratch):
    dusk = datetime(2026, 11, 3, 21, 0, tzinfo=CET)
    dawn = datetime(2026, 11, 4, 7, 0, tzinfo=CET)

    def test_dusk_sets_prefer_dark_and_the_dark_yaru_and_dawn_puts_both_back(self) -> None:
        module = self.module()
        message = module.tick(self.dusk)
        self.assertEqual((self.scheme(), self.theme()), ("'prefer-dark'", "'Yaru-dark'"))
        self.assertIn("switched to dark at 21:00", message)
        module.tick(self.dawn)
        self.assertEqual((self.scheme(), self.theme()), ("'default'", "'Yaru'"))

    def test_the_accent_of_the_current_theme_is_kept(self) -> None:
        self.desktop.keys[(lib.INTERFACE, "gtk-theme")] = "'Yaru-blue'"
        module = self.module()
        module.tick(self.dusk)
        self.assertEqual(self.theme(), "'Yaru-blue-dark'")
        module.tick(self.dawn)
        self.assertEqual(self.theme(), "'Yaru-blue'")

    def test_a_theme_without_a_dark_sibling_is_left_alone_but_the_scheme_still_switches(self) -> None:
        self.desktop.keys[(lib.INTERFACE, "gtk-theme")] = "'Flat'"
        self.module().tick(self.dusk)
        self.assertEqual((self.scheme(), self.theme()), ("'prefer-dark'", "'Flat'"))

    def test_a_theme_that_is_dark_already_is_not_rewritten(self) -> None:
        self.desktop.keys[(lib.INTERFACE, "gtk-theme")] = "'Adwaita-dark'"
        self.module().tick(self.dusk)
        self.assertNotIn("gtk-theme", [key for key, _ in self.desktop.writes])

    def test_a_tick_in_the_same_phase_changes_nothing_so_a_manual_switch_holds(self) -> None:
        module = self.module()
        module.tick(self.dusk)
        self.desktop.keys[(lib.INTERFACE, "color-scheme")] = "'default'"  # the user went light by hand at 21:00
        self.desktop.writes.clear()
        message = module.tick(self.dusk + timedelta(minutes=5))
        self.assertEqual(self.desktop.writes, [])
        self.assertIn("nothing to change", message)
        self.assertEqual(self.scheme(), "'default'")
        module.tick(self.dawn)  # the next sunrise is the next switch: it sets what it says
        self.assertEqual(self.scheme(), "'default'")
        module.tick(self.dusk + timedelta(days=1))
        self.assertEqual(self.scheme(), "'prefer-dark'")

    def test_force_sets_the_phase_even_when_it_did_not_change(self) -> None:
        module = self.module()
        module.tick(self.dusk)
        self.desktop.keys[(lib.INTERFACE, "color-scheme")] = "'default'"
        module.tick(self.dusk + timedelta(minutes=5), force=True)
        self.assertEqual(self.scheme(), "'prefer-dark'")

    def test_already_set_keys_are_not_written_again(self) -> None:
        self.desktop.keys[(lib.INTERFACE, "color-scheme")] = "'prefer-dark'"
        self.desktop.keys[(lib.INTERFACE, "gtk-theme")] = "'Yaru-dark'"
        message = self.module().tick(self.dusk)
        self.assertEqual(self.desktop.writes, [])
        self.assertIn("already set", message)

    def test_the_state_file_is_private_and_names_the_phase(self) -> None:
        self.module().tick(self.dusk)
        path = self.state / "ubuntu-tweaks/auto-dark.json"
        self.assertIn('"phase": "dark"', path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_tick_with_the_schedule_off_does_nothing(self) -> None:
        self.assertIn("off", self.module(schedule="off").tick(self.dusk))
        self.assertEqual(self.desktop.writes, [])


class TimerTests(Scratch):
    units = property(lambda self: self.home / ".config/systemd/user")

    def test_install_writes_the_units_enables_and_starts_the_timer_then_sets_the_style(self) -> None:
        module = self.module()
        self.assertFalse(all(f.ok for f in module.findings()))
        module.apply()
        service = (self.units / "auto-dark.service").read_text()
        timer = (self.units / "auto-dark.timer").read_text()
        self.assertIn(f"ExecStart={CHECKOUT}/modules/auto-dark/auto-dark tick", service)
        self.assertIn("OnCalendar=*:0/5", timer)
        self.assertIn("OnStartupSec=20s", timer)
        self.assertIn("auto-dark.timer", self.desktop.enabled)
        self.assertIn("auto-dark.timer", self.desktop.active)
        self.assertTrue(all(f.ok for f in module.findings()), [f.line() for f in module.findings()])
        self.assertTrue((self.state / "ubuntu-tweaks/auto-dark.json").exists())  # the style for now was set

    def test_install_is_idempotent_in_what_it_asks_systemd_for(self) -> None:
        module = self.module()
        module.apply()
        self.assertTrue(module.plan()[-1].strip().startswith("then set the style"))
        self.assertNotIn("systemctl", "\n".join(module.plan()))  # nothing left to enable

    def test_a_changed_checkout_is_drift_in_the_unit_file(self) -> None:
        module = self.module()
        module.apply()
        other_checkout = lib.AutoDark(
            self.home, self.desktop, {}, checkout=Path("/elsewhere"), env={"XDG_STATE_HOME": str(self.state)}
        )
        self.assertFalse(all(f.ok for f in other_checkout.findings()))

    def test_a_changed_option_is_drift_in_the_unit_file(self) -> None:
        self.module(schedule="manual", dark_from="18:30").apply()
        changed = self.module(schedule="manual", dark_from="19:30")
        self.assertFalse(all(f.ok for f in changed.findings()))
        self.assertTrue(any("dark_from" in line for line in changed.plan()))

    def test_the_options_are_in_the_service_unit_and_default_options_add_nothing(self) -> None:
        self.assertNotIn("Environment=", self.module().units().service_text())
        service = self.module(schedule="manual", dark_from="18:30", light_from="07:15").units().service_text()
        self.assertIn(
            'Environment="UBUNTU_TWEAK_MODULE_CONFIG={\\"dark_from\\":\\"18:30\\",\\"light_from\\":\\"07:15\\",'
            '\\"schedule\\":\\"manual\\"}"',
            service,
        )

    def test_every_gsettings_call_names_the_system_program_not_whatever_the_path_finds(self) -> None:
        self.module().apply()
        programs = {argv[0] for argv in self.desktop.queries if "gsettings" in argv[0]}
        programs |= {argv[0] for argv, _ in self.desktop.executed if "gsettings" in argv[0]}
        self.assertEqual(programs, {"/usr/bin/gsettings"})

    def test_a_stopped_timer_is_drift(self) -> None:
        module = self.module()
        module.apply()
        self.desktop.active.clear()
        self.assertFalse(all(f.ok for f in module.findings()))

    def test_schedule_off_removes_the_units_and_stops_the_timer(self) -> None:
        self.module().apply()
        off = self.module(schedule="off")
        self.assertFalse(all(f.ok for f in off.findings()))
        self.assertIn("systemctl --user disable --now auto-dark.timer", "\n".join(off.plan()))
        off.apply()
        self.assertFalse((self.units / "auto-dark.timer").exists())
        self.assertFalse((self.units / "auto-dark.service").exists())
        self.assertNotIn("auto-dark.timer", self.desktop.enabled)
        self.assertTrue(all(f.ok for f in off.findings()), [f.line() for f in off.findings()])

    def test_without_a_user_systemd_manager_the_install_asks_for_a_login_session(self) -> None:
        self.desktop.systemd_answers = False
        with self.assertRaisesRegex(NeedsManual, "desktop login session"):
            self.module().apply()

    def test_without_a_session_bus_the_timer_is_still_installed_and_the_style_waits(self) -> None:
        module = self.module()
        original = self.desktop.execute

        def execute(argv: Sequence[str], **kwargs: object) -> None:
            if argv[0] == lib.GSETTINGS:
                raise CommandError("gsettings: cannot autolaunch a D-Bus session", 1)
            original(argv, **kwargs)

        self.desktop.execute = execute  # type: ignore[method-assign]
        module.apply()
        self.assertIn("auto-dark.timer", self.desktop.active)

    def test_the_outlook_for_ubuntu_tweak_status_is_one_line_with_the_next_switch_or_nothing_when_off(self) -> None:
        line = self.module(latitude=BELGRADE[0], longitude=BELGRADE[1]).outlook()
        self.assertIn("next switch to", line)
        self.assertNotIn("\n", line)
        self.assertIsNone(self.module(schedule="off").outlook())

    def test_the_status_line_names_the_schedule_and_the_next_switch(self) -> None:
        module = self.module(latitude=BELGRADE[0], longitude=BELGRADE[1])
        module.apply()
        (line,) = [f for f in module.findings() if f.subject == "schedule"]
        self.assertTrue(line.ok)
        self.assertIn("sunrise and sunset at 44.82, 20.46", line.detail)
        self.assertIn("next switch to", line.detail)


class ManifestTests(unittest.TestCase):
    def test_the_module_is_on_by_default_user_level_and_ordered_after_thumbnailers(self) -> None:
        manifest = load_manifest(MODULE)
        self.assertTrue(manifest.enabled)
        self.assertFalse(manifest.source.root)
        self.assertEqual(manifest.order, 87)
        self.assertEqual(manifest.source.install, ("auto-dark", "install"))
        self.assertEqual(manifest.source.check, ("auto-dark", "check"))
        self.assertEqual(manifest.source.outlook, ("auto-dark", "outlook"))  # `ubuntu-tweak status` shows its line
        self.assertTrue(manifest.manual)
        self.assertEqual(manifest.deps.apt, ("libglib2.0-bin",))


FAKE_GSETTINGS = """#!/bin/sh
# a gsettings program over a plain file: `get SCHEMA KEY` prints the value, `set SCHEMA KEY VALUE` stores it
store="$FAKE_GSETTINGS_FILE"
case "$1" in
get) grep -F "$2 $3 " "$store" | head -n1 | cut -d' ' -f3- ;;
set) grep -vF "$2 $3 " "$store" > "$store.new"; echo "$2 $3 $4" >> "$store.new"; mv "$store.new" "$store" ;;
esac
"""


class TickCommandLine(unittest.TestCase):
    """The real ``auto-dark tick`` with a forced clock: gsettings before and after a sunset and a sunrise."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        binary = self.root / "bin"
        binary.mkdir()
        fake = binary / "gsettings"
        fake.write_text(FAKE_GSETTINGS)
        fake.chmod(0o755)
        self.store = self.root / "gsettings.txt"
        self.store.write_text(
            "org.gnome.desktop.interface color-scheme 'default'\n"
            "org.gnome.desktop.interface gtk-theme 'Adwaita'\n"
            "org.gnome.settings-daemon.plugins.color night-light-schedule-from 20.0\n"
            "org.gnome.settings-daemon.plugins.color night-light-schedule-to 6.0\n"
            "org.gnome.settings-daemon.plugins.color night-light-last-coordinates (91.0, 181.0)\n"
        )
        self.environment = {
            **os.environ,
            "PATH": f"{binary}:{os.environ['PATH']}",
            "FAKE_GSETTINGS_FILE": str(self.store),
            "UBUNTU_TWEAK_AUTO_DARK_GSETTINGS": str(fake),  # the real one is /usr/bin/gsettings, an absolute path
            "XDG_STATE_HOME": str(self.root / "state"),
            "UBUNTU_TWEAK_AUTO_DARK_ROOT": str(self.root / "system"),
        }
        self.environment.pop("UBUNTU_TWEAK_MODULE_CONFIG", None)
        for theme in ("Adwaita", "Adwaita-dark"):
            (self.root / "system/usr/share/themes" / theme).mkdir(parents=True)

    def tick(self, when: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(MODULE / "auto-dark"), "tick", "--at", when],
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def values(self) -> dict[str, str]:
        return {line.split()[1]: line.split(" ", 2)[2].strip() for line in self.store.read_text().splitlines()}

    def test_sunset_then_sunrise(self) -> None:
        before = self.values()
        evening = self.tick("2026-11-03T21:00:00")
        self.assertEqual(evening.returncode, 0, evening.stderr)
        after_sunset = self.values()
        morning = self.tick("2026-11-04T07:00:00")
        self.assertEqual(morning.returncode, 0, morning.stderr)
        after_sunrise = self.values()
        self.assertEqual((before["color-scheme"], before["gtk-theme"]), ("'default'", "'Adwaita'"))
        self.assertEqual((after_sunset["color-scheme"], after_sunset["gtk-theme"]), ("'prefer-dark'", "'Adwaita-dark'"))
        self.assertEqual((after_sunrise["color-scheme"], after_sunrise["gtk-theme"]), ("'default'", "'Adwaita'"))
        self.assertIn("switched to dark", evening.stdout)
        self.assertIn("switched to light", morning.stdout)

    def test_a_second_tick_in_the_same_phase_leaves_a_manual_choice_alone(self) -> None:
        self.tick("2026-11-03T21:00:00")
        self.store.write_text(self.store.read_text().replace("'prefer-dark'", "'default'"))
        again = self.tick("2026-11-03T21:05:00")
        self.assertIn("nothing to change", again.stdout)
        self.assertEqual(self.values()["color-scheme"], "'default'")

    def test_the_timer_tick_follows_the_options_that_are_in_the_unit_it_runs(self) -> None:
        """The service has no engine around it: its Environment= line is all the options the tick gets."""
        module = lib.AutoDark(
            Path(self.environment["HOME"]),
            lib.Process(),
            {"schedule": "manual", "dark_from": "18:30", "light_from": "07:15"},
            checkout=MODULE.parents[1],
            env={},
        )
        service = module.units().service_text()
        (line,) = [line for line in service.splitlines() if line.startswith("Environment=")]
        name, _, value = line[len('Environment="') : -1].partition("=")
        self.environment[name] = value.replace('\\"', '"')
        evening = self.tick("2026-11-03T18:45:00")  # Night Light alone would say light until 20:00
        self.assertIn("switched to dark", evening.stdout, evening.stderr)
        self.assertEqual(self.values()["color-scheme"], "'prefer-dark'")
        morning = self.tick("2026-11-04T07:00:00")  # Night Light alone would say light from 06:00
        self.assertIn("nothing to change", morning.stdout, morning.stderr)
        self.assertEqual(self.values()["color-scheme"], "'prefer-dark'")

    def test_a_time_that_is_not_iso_is_a_usage_error_not_a_traceback(self) -> None:
        result = self.tick("garbage")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("Traceback", result.stderr)

    def test_bad_arguments_are_a_usage_error(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", str(MODULE / "auto-dark"), "tick", "now"],
            env=self.environment,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
