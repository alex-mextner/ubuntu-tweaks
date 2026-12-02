# Spec: `service-diet` module (disable and mask the stock services a machine does not use)

Parent spec: `docs/specs/ubuntu-tweak-cli.md` (*Modules*, *Service modules*, *Coverage*). Kind `system`, root, one
Python script `modules/service-diet/service-diet` on the shared scaffolding (`ubuntu_tweaks/module_script.py`). Off by
default (`enabled = false`): which services are dead weight is a fact about one machine (a laptop with a modem needs
`ModemManager`), so a machine opts in from its `profile.toml` / `machine.toml`.

## Evidence (inventory-live.md, this PC)

The PC is a desktop with Ethernet only and no modem. `systemctl is-enabled` / `is-active` shows all of these enabled
and running from the Ubuntu defaults; none of them is declared anywhere in the repository.

| Unit | Enabled / active | Who needs it here | Decision |
|---|---|---|---|
| `ModemManager.service` | yes / yes | nothing: no WWAN/modem hardware; NetworkManager starts it over D-Bus only to look for modems | **disable + mask** (the built-in default list) |
| `avahi-daemon.service`, `.socket` | yes / yes | `cups-browsed.service` (`Wants=avahi-daemon.service`, found with `systemctl list-dependencies --reverse --all`); nss-mdns: `/etc/nsswitch.conf` here has `hosts: files mdns4_minimal [NOTFOUND=return] dns`, so every `name.local` lookup goes through avahi; CUPS `dnssd://` / `ipp://x.local` queues (none here); GNOME's Chromecast/AirPlay discovery. `netprint` runs its own mDNS client and does not use avahi | **explicit opt-in, guarded**: only when listed in `disable`, no network queue exists, nothing enabled or running depends on it and the profile accepts losing `.local` lookups (`allow_mdns_loss = true`); otherwise `needs manual` |
| `cups-browsed.service` | yes / yes | network printer discovery; `lpstat -v` here: `No destinations added`, no queue at all | **only when the profile lists it** and `lpstat -v` shows no network queue |
| `cups.service` (+ socket/path) | yes / yes | the print system itself; costs little (socket-activated) and a printer may come later | **keep** |
| `bluetooth.service` | yes / yes | the owner's Bluetooth devices (Apple Magic keyboard/trackpad/mouse) and the TinyPrint X6h label printer (`~/xp/ha-tinyprint`, Bluetooth LE) | **keep** |
| `snapd.service` (+ socket) | yes / yes | snaps in use (1password, code, firmware-updater, desktop-security-center, the GNOME/KDE runtimes ...) | **keep** |
| `NetworkManager.service` | yes / yes | the only network stack of the desktop | **keep** (guard against a typo in `disable`) |

### The printing check (why `cups` stays and `cups-browsed` is conditional)

The repository and `~/xp` were searched for how the owner prints:

- **netprint** (`~/xp/netprint`) is a device *classifier* (MAC vendor, mDNS/SSDP records ... to category/brand/model);
  it has no printing code, never talks to CUPS, and has its own mDNS parser (no avahi, no `cups` anywhere in its
  sources). A network *printer* is only one of the device categories it can recognise.
- **Tinyprint** (`~/xp/ha-tinyprint`) prints text/QR/images to a TinyPrint **X6h Bluetooth LE** label printer from
  Home Assistant. It does not use CUPS or IPP at all: it needs `bluetooth.service` (hence the `keep`), nothing else.
- `lpstat -v` on this PC lists no queue: there is no network (or any) printer configured today.

So nothing the owner prints with needs `cups-browsed`. It is still the one service that would silently stop a
**future** IPP/AirPrint printer from appearing, so the module never disables it by default: the profile must list
`cups-browsed.service` itself, and each run checks `lpstat -v` first.

## Options

```toml
[modules.service-diet]
enabled = true
# disable = ["ModemManager.service"]   # the default when unset; avahi and cups-browsed are explicit opt-in
# keep    = ["bluetooth.service", "cups.service", "snapd.service", "NetworkManager.service"]   # the default when unset
# allow_mdns_loss = false    # default: avahi stays while nsswitch.conf resolves .local names through it
```

- `disable`: list of unit names **with** suffix, starting with a letter or digit (`.service`, `.socket`, `.timer`,
  `.path`). Unset = `["ModemManager.service"]` only: on a stock Ubuntu desktop `mdns4_minimal` in nsswitch.conf and
  an enabled `cups-browsed` always block the avahi units, so listing them by default would be permanent drift
  (`check` 3 / `install` 10 forever). Avahi and `cups-browsed` are an explicit choice and stay **guarded** even then
  (dependents, network printing, mDNS lookups: *What it refuses*). `[]` = nothing to do. To also drop printer
  discovery and mDNS on a machine without network printers and `.local` hosts:
  `disable = ["ModemManager.service", "avahi-daemon.service", "avahi-daemon.socket", "cups-browsed.service"]` with
  `allow_mdns_loss = true`.
- `keep`: units that win over `disable`. Unset = the four defaults; setting it **replaces** the list (so a machine that
  really wants Bluetooth off writes its own `keep`). A unit is compared by its name without the suffix, so `cups.service`
  in `keep` also protects `cups.socket` and `cups.path`.
- `allow_mdns_loss`: bool, default `false`. `true` accepts that `name.local` lookups stop working once avahi is
  masked (guard 4 below). Wrong type is exit 1.
- An unknown option, a wrong type, a name without a unit suffix, or a `disable` entry that `keep` covers is **exit 1**
  for every command (`check`, `status`, `plan`, `install`) with a message naming the unit and the `keep` list. Nothing
  is touched.

## What it refuses (guards, all before any change)

1. **`keep`**: above, exit 1.
2. **Dependents** (`needs manual`, exit 10): for every unit that would change, `systemctl list-dependencies
   --reverse --all` is read (`--all` expands service dependents too, so a chain is followed; without it only
   targets are). If a unit other than a `.target` that depends on it is **enabled or running** (`is-enabled` /
   `is-active`, in one call each), the unit is left alone and named with its dependent
   (`avahi-daemon.service: cups-browsed.service (enabled and running) depends on it`). Running counts as well as
   enabled: a static or indirectly-enabled unit with `Requires=`/`BindsTo=` on it would be stopped by
   `disable --now`. The limit: only what systemd lists as a dependent is seen; a program that merely talks to the
   daemon (a D-Bus client) is not a unit dependency and is not detected. A dependent that is *itself being
   disabled in the same run* does not count; one that is itself blocked does. "Being disabled" is by **exact unit
   name**: `disable = ["avahi-daemon.socket"]` alone does not let through the enabled `avahi-daemon.service` that
   requires it, and the socket stays. A `.socket`/`.service` pair that are both listed is treated as one: if either
   half is blocked the other is too (a masked socket under a running service is half a job). Units that are already
   masked or not installed need no check. A `list-dependencies` failure is exit 1, not a guess.
3. **Network printing (`cups-browsed.service` and the avahi units)**: `lpstat -v` must either exit 0 and list only
   **local** queues, or say `No destinations added` (what it prints, with exit 1, when CUPS runs and has no queue).
   The test is inverted so an unknown backend fails closed: a device URI is local only for the schemes `usb`,
   `file`, `parallel`, `serial`, `cups-pdf`, and `hp`/`hpfax` **only** with a path starting `/usb/`
   (`hp:/net/...` and `hp:/par/...` are not local); `bjnp` is never local; every other scheme (`dnssd`, `ipp(s)`,
   `http(s)`, `socket`, `lpd`, `smb`, `implicitclass`, `ippusb`, anything new) is a network queue, and so is any
   URI whose host ends in `.local`, whatever the scheme. A line of `lpstat -v` that does not parse is not a proof
   either. Avahi is in this guard because CUPS' `dnssd://` backend and `ipp://printer.local` queues resolve through
   it. Any other failure (CUPS not reachable, `lpstat` missing while `cups.service` is installed) is `needs manual`;
   `lpstat` missing on a machine without `cups.service` means there is no queue to lose.
4. **mDNS name lookups (the avahi units)**: when the `hosts:` line of `/etc/nsswitch.conf` names an mDNS module
   (`mdns4_minimal`, `mdns`, ...; a commented line does not count), masking avahi silently breaks every
   `name.local` lookup (nss-mdns asks the avahi daemon). The units are `needs manual` until the profile says
   `allow_mdns_loss = true`.
5. A real file named like the unit in `/etc/systemd/system` (a hand-written override unit): `systemctl mask` cannot
   replace it, so the unit is `needs manual`.

The other units of the list still get their change in the same run: `install` applies every unit that passed, then
ends with `needs manual: <unit>: <why> (left as it is)` (exit 10) for the rest. `plan` shows the same as `skip UNIT: ...`.

**On this PC `enabled = true` alone therefore masks `ModemManager` only**, and converges: `check` is 0 afterwards.
The avahi and `cups-browsed` units are an explicit opt-in (*Opting in*): `/etc/nsswitch.conf` has `mdns4_minimal`
and `cups-browsed` is enabled and wants avahi, so listing them takes `allow_mdns_loss = true` and the whole group
(`cups-browsed.service` together with both avahi units), after which all four go in one run.

## Action per unit and why it masks

`systemctl disable --now -- UNIT` (removes the `*.wants` links, stops it) and then `systemctl mask -- UNIT` (symlink
`/etc/systemd/system/UNIT -> /dev/null`). `disable` alone is not enough for exactly the listed units: `avahi-daemon`
comes back through its socket (`avahi-daemon.socket`) and through D-Bus activation
(`dbus-org.freedesktop.Avahi.service`), `ModemManager` through D-Bus activation by NetworkManager, so the next
client request would start it again. A unit that is already masked but still running only gets `systemctl stop`.
Mask is applied **only** to the units in `disable`, never to a dependency pulled in by chance, and **no package is
removed or purged**.

## Facts, in `status` order

For every listed unit (installed or not: a unit that is not installed is `ok`, nothing to disable):

1. `UNIT is not enabled`: `systemctl is-enabled` (read-only, no root) is not `enabled` / `enabled-runtime`. The states
   of one call are paired with the units by position, so a call that prints a different number of lines than it was
   given units is exit 1, never a guess;
2. `UNIT is not active`: `systemctl is-active`;
3. `UNIT is masked`: `/etc/systemd/system/UNIT` is a symlink to `/dev/null` (the file system, as `systemctl mask` makes
   it; no root needed to read).

A unit a guard above blocks carries `needs manual: ...` (drift 3, listed as `manual`) on the fact the module cannot
make true: `is masked`, or `is not active` when the unit is already masked but still running.

`systemctl` and `lpstat` are run with `LC_ALL=C` (their output is parsed; `lpstat` translates `device for` and
`No destinations added`), and unit names are passed after `--`.

`check`: 0 all hold, 3 otherwise. `plan`: the `systemctl` commands in order, `skip` lines for blocked units, the undo
line, or `nothing to change`. `install` is idempotent: a second run prints `nothing to change` and calls no `systemctl`
that changes anything.

## Reversal

Nothing is deleted, so undoing is two commands per unit (and removing the unit from `disable`, or turning the module
off; removing it from the profile does **not** undo the masks by itself):

```
sudo systemctl unmask avahi-daemon.socket avahi-daemon.service ModemManager.service cups-browsed.service
sudo systemctl enable --now avahi-daemon.socket avahi-daemon.service ModemManager.service cups-browsed.service
```

## Staging and tests

`SERVICE_DIET_ROOT=DIR` stages the unit directories (`etc/systemd/system`, `usr/lib/systemd/system`,
`lib/systemd/system`) and `etc/nsswitch.conf` below `DIR` (no root needed). `systemctl` and `lpstat` are doubles on
`PATH`; the fake `systemctl` is stateful (is-enabled/is-active/disable/stop/mask, a dependents table, `mask` creates
the staged symlink), and the fake `lpstat` answers in German unless `LC_ALL=C` reaches it. Tests:
`modules/service-diet/tests/test_service_diet.py`: the default list (ModemManager only, converges to `check` 0 with
no avahi/lpstat call), converge, idempotent second run (no changing call), read-only `check`/`status`/`plan`, `keep`
by suffix-less name, option validation (a unit name starts with a letter or digit), `--` before every unit name, an
enabled or running dependent blocking the unit and its socket but not the rest (a stopped, disabled one does not),
`--all` in the dependency listing, a socket alone under its enabled service (exact-name `going`), a dependent that is
being disabled, the local/network queue table (`hp:/net`, `bjnp://`, `.local` hosts, `ippusb`, an unknown scheme are
network; `usb`, `hp:/usb/`, `file`, `parallel`, `serial`, `cups-pdf` are local), unreadable `lpstat` output, a failing
or missing `lpstat` (and no CUPS at all), mDNS in nsswitch.conf with and without `allow_mdns_loss` (a comment does not
count), a translated-locale environment, an `is-enabled` answer with the wrong number of lines, a local unit file,
dependents that cannot be listed failing loud, masked-but-running and blocked (`manual` lands on the `not active` fact).

## Coverage

`etc:/etc/systemd/system/{ModemManager,avahi-daemon,cups-browsed}.service` and `avahi-daemon.socket` are `tracked`
(module.toml); the names are an option, so a profile that masks other units declares them in its own `coverage.toml`.

## Real-root verification (only a real root can do this)

The staged tests prove the decisions and the commands, not systemd's behaviour. On the PC:

```
modules/service-diet/service-diet plan            # read-only, no sudo: what would happen
ubuntu-tweak apply --dry-run --only service-diet  # the same, through the engine
ubuntu-tweak apply --commit --only service-diet   # in a terminal
systemctl is-enabled ModemManager.service avahi-daemon.service avahi-daemon.socket   # masked
systemctl is-active ModemManager.service avahi-daemon.service                        # inactive
nmcli general status; nmcli device                # NetworkManager and Ethernet unaffected
lpstat -v; systemctl status cups.service          # printing stack still up
getent hosts homeassistant.local                  # a .local name you use still resolves (or that you accepted losing it)
```

A second `--commit` reports `0 changed`.

## Opting in

```toml
# machine.toml of this PC: ModemManager only (what `enabled = true` alone does)
[modules.service-diet]
enabled = true
```

Printer discovery and mDNS are explicit, and both are guarded:

```toml
[modules.service-diet]
enabled = true
disable = ["ModemManager.service", "avahi-daemon.service", "avahi-daemon.socket", "cups-browsed.service"]
allow_mdns_loss = true     # only after checking that nothing here resolves a `name.local` host (see below)
```

Without `allow_mdns_loss = true` the avahi units stay `needs manual` on this PC: `/etc/nsswitch.conf` here has
`hosts: files mdns4_minimal [NOTFOUND=return] dns`, i.e. `name.local` lookups go through avahi. Before accepting
the loss, find out whether anything uses such names (a Home Assistant box, a printer, a NAS):

```
grep -rhoE '[A-Za-z0-9-]+\.local\b' ~/xp/ha-tinyprint-config ~/.ssh/config 2>/dev/null | sort -u
resolvectl query homeassistant.local     # or any .local name you use; systemd-resolved has its own mDNS switch
```
