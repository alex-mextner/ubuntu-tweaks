# Spec: `apt-updates` module (automatic apt updates off, or security-only)

Parent spec: `docs/specs/ubuntu-tweak-cli.md` (*Service modules*). Kind `system`, root, one Python script
`modules/apt-updates/apt-updates`. **Off by default** (`enabled = false`): a machine opts in with
`[modules.apt-updates] enabled = true`.

## Decision record

- **The owner's wish** (a Claude Code session of 2026-06-27 in a Mac home-directory project, read from
  `~/.claude/history.jsonl`): *"и выключи апдейты и запросы апдейтов в ubuntu параллельно тогда"* ("and switch off
  the updates and the update prompts in Ubuntu meanwhile"). It came right after he asked whether updating the OS
  (the eMMC upgrade) is safe, so the motive was: no surprise package churn and no nag while a risky upgrade is
  being prepared. It was a one-off, on a Mac-era session, not a standing policy for every machine.
- **Why opt-in:** "no automatic updates" also means no security patches. The live state on this PC is the Ubuntu
  default (`unattended-upgrades.service` enabled, `20auto-upgrades` = `Update-Package-Lists "1"` /
  `Unattended-Upgrade "1"`, dconf `com.ubuntu.update-notifier no-show-notifications=false`, 11 unattended runs in
  the apt history). Switching that off silently by default would be a behaviour the owner did not ask for on a
  fresh machine; so the module is documented and ready, and the owner enables it.
- **Security-only fallback:** `policy = "security"` keeps the safety net (security pocket only, no auto-reboot) while
  keeping the stock origins and forbidding auto-reboot (a stock Ubuntu already leaves `-updates` and `-backports` off).

## What it does

One file, `/etc/apt/apt.conf.d/99ubuntu-tweaks-periodic`. The stock `20auto-upgrades` is **never edited**: apt reads
`apt.conf.d` in name order and a later assignment wins, so the higher-numbered `99` drop-in overrides it (and a
package update that rewrites `20auto-upgrades` cannot undo the policy).

| `policy` | drop-in content |
|---|---|
| `"off"` (default) | `Update-Package-Lists "0"`, `Unattended-Upgrade "0"`, `Download-Upgradeable-Packages "0"`, `AutocleanInterval "0"` |
| `"security"` | `Update-Package-Lists "1"`, `Unattended-Upgrade "1"`, `Unattended-Upgrade::Automatic-Reboot "false"` |

`security` deliberately does **not** touch `Allowed-Origins` or `Download-Upgradeable-Packages`. Ubuntu's stock
`/etc/apt/apt.conf.d/50unattended-upgrades` (read on this machine) already allows exactly `${distro_id}:${distro_codename}`
(the release pocket), `-security`, `ESMApps:...-apps-security` and `ESM:...-infra-security`, with `-updates` and
`-backports` commented out; clearing it would drop the release pocket (security fixes needing new dependencies get held
back) and ESM on Pro machines. So the only differences from stock are: the periodic jobs are forced on, and
`Automatic-Reboot` is forced `false`.

`unattended-upgrades.service` and the `apt-daily*.timer` units stay as installed under `"off"` (the conffile
wins, the timers fire and do nothing). Only with `mask_timers = true` (and `policy = "off"`; ignored for
`"security"`) the module runs `systemctl mask --now apt-daily.timer apt-daily-upgrade.timer` (`--now` stops timers that
are already running) and records the timers it masked in `/var/lib/ubuntu-tweaks/apt-updates/masked-by-module`. When the
option is dropped or `policy` becomes `"security"`, `install` unmasks exactly the recorded timers **and starts them**
(`unmask` alone leaves a timer that `mask --now` stopped inactive until the next boot); a timer you masked yourself is
never unmasked. After every `install` the record is rewritten to the recorded timers that are still masked (a hand
unmask drops the claim, also when nothing else changes) and it is written even when `systemctl mask` fails, from the
real state after the call. Under `"security"`, a timer that is masked but not recorded makes `check` report drift
(`manual`) with the exact `systemctl unmask ... && systemctl start ...` command, and `install` ends in `needs manual` (exit 10), because
security updates would otherwise never run while `check` looked fine.

## Options

```toml
[modules.apt-updates]
enabled = true
policy = "off"         # "off" (default) | "security"
mask_timers = false    # bool; only with policy = "off"
```

An unknown option or wrong type is exit 1 naming the option.

## Facts (`status` order)

1. `/etc/apt/apt.conf.d/99ubuntu-tweaks-periodic` equals the text of the chosen policy (`missing` when absent).
2. The stock `20auto-upgrades` content, informational (always ok): shows what the drop-in overrides.
3. With `mask_timers`: both timers report `masked`. Otherwise: no timer recorded as masked by this module is still masked; under `security` no foreign-masked timer exists (`manual`) and both timers are `active` (`systemctl is-active`; fixed by `systemctl start`, not manual). A stale record is a drift fact too.

`check` is exit 0 / 3, `plan` prints the unified diff, the backup line (a foreign file of that name is copied to
`/var/backups/ubuntu-tweaks/apt-updates/<UTC timestamp>/` first) and `systemctl mask ...`; `install` is idempotent
(`nothing to change`, no `systemctl mask`/`unmask` call on a second run). `APT_UPDATES_ROOT=DIR` stages all paths.

## User-level half (not done by the module)

The desktop nag is per user (dconf, no root) and belongs to the desktop profile's `settings/ubuntu-desktop.ini`; the
integrator wires these lines when the owner opts in:

```ini
[com.ubuntu.update-notifier]
no-show-notifications = true
```

and the software-updater autostart is hidden by the profile's autostart-hide mechanism for
`/etc/xdg/autostart/update-notifier.desktop` (a `Hidden=true` copy in `~/.config/autostart/`). Neither is in this
module because the module is root and system-wide.

## Coverage

`etc:/etc/apt/apt.conf.d/99ubuntu-tweaks-periodic` is `tracked`, and so are `etc:/etc/systemd/system/apt-daily.timer` and `apt-daily-upgrade.timer` (the `/dev/null` links `mask` creates, only with `mask_timers`); see module.toml.

All facts and actions come from one `inspect()` (one `systemctl` read per timer) shared by `check`, `plan` and `install`.

## Real-root verification

Only a real root can verify: `apt-config dump | grep -E 'Periodic|Allowed-Origins'` shows the drop-in values winning
over `20auto-upgrades`; `sudo unattended-upgrade --dry-run -d` under `"security"` lists the stock origins (release pocket, -security, ESM security);
`systemctl is-enabled apt-daily.timer` is `masked` with `mask_timers`.

## Owner commands

```sh
# opt in (profile.toml / machine.toml): [modules.apt-updates] enabled = true, policy = "off"
ubuntu-tweak apply --dry-run --only apt-updates      # the diff
ubuntu-tweak apply --commit --only apt-updates       # in a terminal (root session)
# roll back: delete the drop-in (or restore the backup) and, if masked:
sudo rm /etc/apt/apt.conf.d/99ubuntu-tweaks-periodic
sudo systemctl unmask apt-daily.timer apt-daily-upgrade.timer && sudo systemctl start apt-daily.timer apt-daily-upgrade.timer
```

## Tests

`modules/apt-updates/tests/test_apt_updates.py`: off converges and leaves the stock file, second install is a no-op,
`mask_timers` masks both (`--now`) and drift is detected, off+mask then security / off unmasks and starts the recorded timers, a stopped timer is started under security, the record drops hand-unmasked timers and survives a failed mask, an owner-masked timer is reported and never unmasked, security policy text plus backup of a foreign file, `mask_timers`
ignored for security, `status` facts, bad options exit 1.
