# Auto dark mode (`auto-dark`)

Part of the `ubuntu-tweak` CLI ([docs/specs/ubuntu-tweak-cli.md](ubuntu-tweak-cli.md), *Init pipeline*, step 8d).

User request of 3 Nov, ticket #20: «сделать по умолчанию переключение темного и светлого режима». Read as macOS "Auto":
the system switches the light and dark mode at sunset and sunrise, it is on after the install through `ubuntu-tweak`, and
the schedule can be configured. `kind = "system"`, `root = false`, order 87, on by default.

## What GNOME 50 has, and the choice

Checked on GNOME Shell 50.1 (Ubuntu): there is **no** automatic dark style. `org.gnome.desktop.interface` has
`color-scheme` (`default`, `prefer-dark`, `prefer-light`), `accent-color`, `gtk-theme`, `icon-theme`, and no schedule. The only
schedule in the settings daemon is Night Light's (`org.gnome.settings-daemon.plugins.color`: `night-light-schedule-automatic`,
`-from`, `-to`, `night-light-last-coordinates`), and it only warms the screen. The `ego` source kind (install Night Theme
Switcher from extensions.gnome.org) is reserved in the manifest schema but not implemented, and a freshly installed
extension is only loaded at the next login on Wayland, which would break "without a re-login". So the module does not need an
extension: **a user timer plus a small script** (`modules/auto-dark/auto-dark`, stdlib only).

## What `tick` does

The timer (`~/.config/systemd/user/auto-dark.timer`, `OnCalendar=*:0/5`, `OnStartupSec=20s`, `Persistent=true`) runs
`auto-dark tick` as a oneshot. A tick

1. resolves the schedule (below) and works out the phase for now: `dark` or `light`;
2. compares it with the phase the previous tick recorded in `~/.local/state/ubuntu-tweaks/auto-dark.json`;
3. only when it **changed** (or there is no record yet) sets `org.gnome.desktop.interface color-scheme` (`'prefer-dark'` /
   `'default'`) and `gtk-theme`; otherwise it does nothing.

Step 3 is why a switch the user makes by hand holds until the next sunrise or sunset, as on macOS. `gtk-theme` is derived from the
theme that is set now, so the accent stays: `Yaru` ↔ `Yaru-dark`, `Yaru-blue` ↔ `Yaru-blue-dark` (any theme `X` whose `X-dark` is
installed under `/usr/share/themes`, `~/.themes` or `~/.local/share/themes`; a theme with no dark sibling is left alone while
`color-scheme` still switches). On Ubuntu the Settings app changes `gtk-theme` together with `color-scheme` (the ticket's research of Ubuntu >= 22.04; not re-verified on 26.04) for the same reason: GTK 4 and
libadwaita follow `color-scheme` alone, GTK 3 apps on Yaru follow `gtk-theme`, GNOME Shell follows `color-scheme`; all three change
without a re-login. hyperdock listens to `changed::color-scheme` itself (`contrast.js`, `extension.js`) and repaints its adaptive
contrast and glass on the fly.

## Schedule

`[modules.auto-dark]` in `profile.toml` (or `machines/<host>/machine.toml`):

```toml
[modules.auto-dark]
schedule = "auto"        # auto (default) | manual | off
latitude = 44.8          # optional, with longitude: where sunset is. A city is its coordinates.
longitude = 20.5
dark_from = "20:00"      # optional "HH:MM": the hours of "manual", and the fallback of "auto"
light_from = "06:00"
```

| `schedule` | Dark from → light from |
|---|---|
| `auto` (default) | sunset → sunrise at `latitude`/`longitude`; else at the position GNOME's Night Light derived (`night-light-last-coordinates`, valid only when it is a real position: GNOME's placeholder `(91, 181)` means unknown); else the hours `dark_from`/`light_from`, which default to Night Light's `night-light-schedule-from`/`-to` (20:00 → 06:00 out of the box) |
| `manual` | `dark_from` → `light_from`, defaulting to Night Light's hours |
| `off` | the module stops: the timer is disabled and its units removed; nothing is switched any more |

Sunrise and sunset are the NOAA solar equation (`modules/auto-dark/solar.py`, stdlib, about a minute at temperate latitudes; the
sun's upper limb on the horizon). In the polar summer the style stays light all day (the first day of it too: yesterday's sunset does not hold on a day
without events), in the polar night dark, and the next switch is the return of the sun. Night Light hours that are not a time of day
(the schema has no range: `24.0`, a negative number, `nan`) are ignored for the defaults, and a fraction that rounds up to 24:00 is 00:00. Unknown option names, a wrong time of day, a latitude outside ±90, a latitude or longitude that is not a finite number (`nan`, `inf`), a longitude without its latitude and an
unknown `schedule` fail the module's check with the option named.

**Geolocation.** The module does not talk to GeoClue itself: the position GNOME already derived is read from Night Light's
`night-light-last-coordinates`, which the settings daemon fills while Night Light is enabled. With Night Light off (as on a fresh
Ubuntu) there is no position, so `auto` falls back to the hours 20:00 → 06:00 until `latitude`/`longitude` are set or Night Light
is turned on. A city given by name needs an offline city database and is not supported; give its coordinates.

`disable` is `schedule = "off"` (it removes the timer). `[modules.auto-dark] enabled = false` only stops *managing* the module, as
for every module (spec, *Profile layout*): the timer that is installed keeps running.

## Reconciled, not hand-made

`apply` plans one `system-module` action (`root = false`, no sudo): its `check` compares both unit files byte for byte, requires
the timer enabled **and running**, and reports the schedule; its `install` writes the units, `systemctl --user daemon-reload`,
`enable`, `restart` of the timer and one forced `tick`, so the style is right at once and not five minutes later. The unit's
`ExecStart` names the script in the **stable checkout** (spec, *Checkout*), and an `Environment=UBUNTU_TWEAK_MODULE_CONFIG=` line carries the
profile's `[modules.auto-dark]` options (only when there are any), because the timer's tick has no engine around it to pass them:
changing an option is drift in the unit file like a changed checkout. The module calls `/usr/bin/gsettings`, not whatever
`PATH` finds: a shell with Homebrew first in `PATH` resolves a build that writes a keyfile instead of dconf, and the switch
would be recorded without ever happening. Without a user systemd manager (an ssh session with
no desktop login) the install ends `needs manual: run apply again from a desktop login session`. Without a session bus the units
are still installed and the first tick after login sets the style.

**Keys that flip.** `color-scheme` and `gtk-theme` change twice a day by design, so a profile bundle that declares them
(`settings/appearance.ini`) would fight the timer at every `apply`: leave them out while the module is on, or set
`schedule = "off"`. The module's `[[coverage]]` rule marks both keys `tracked` (owned by the module), and `capture` must not bring
them back into a bundle: add them to `[capture] exclude` in the profile.

## Seeing it

- `modules/auto-dark/auto-dark status`: every fact, one line each, with `schedule: sunrise and sunset at … : dark now; next
  switch to light at 2026-11-04 06:19`.
- `modules/auto-dark/auto-dark tick --at 2026-11-03T21:00:00` runs one tick with a forced local clock (and `--force` to set the
  phase even when it did not change): the before/after of a sunset or sunrise without waiting. Against the real desktop that
  changes the real style, so it is for a scratch session; the module's tests run it against a fake `gsettings`.
- `systemctl --user list-timers auto-dark`, `journalctl --user -u auto-dark.service`.
- `ubuntu-tweak doctor` checks the module's `[deps] apt` (`libglib2.0-bin`, which ships `gsettings`); `ubuntu-tweak status` shows
  it as Missing while the timer or its files drift, and always prints the `auto-dark outlook` line (the manifest's `outlook`) under
  *What the modules do next* (plain: `Outlook:`; JSON: `outlook`): the schedule, the phase now and the time of the next switch.

## Tests

`modules/auto-dark/tests/test_auto_dark.py`: the solar equation against published London/San Francisco/Tromsø times; every
option error; the options in the unit and drift on a changed one; the tick run from the unit's own `Environment=` against a
fake `gsettings`; the absolute `gsettings` path; the first day of the midnight sun; Night Light hours out of range; the schedule choices (config position, Night Light position, GNOME's `(91, 181)` placeholder, hours across midnight,
polar night); the switch of `color-scheme` and `gtk-theme` at dusk and dawn with the accent kept, a theme without a dark sibling, a
manual switch that holds until the next boundary; the timer's install, drift, removal, no-user-manager and no-session-bus cases;
and the real `auto-dark tick --at …` command line against a fake `gsettings`.

## What is not covered here

Screenshots of the desktop (Shell, Settings, Nautilus, a GTK 3 app) and of hyperdock in both modes need the real desktop switched,
which is the owner's acceptance step on the live machine: `modules/auto-dark/auto-dark tick --at 2026-11-03T21:00 --force`, screenshot,
`… tick --at 2026-11-04T07:00 --force`, screenshot. The icon theme is not switched (Ubuntu keeps `Yaru` icons in both modes).
