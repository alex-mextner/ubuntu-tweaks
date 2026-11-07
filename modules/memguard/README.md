# memguard

A memory-pressure guard for a Linux desktop, in the spirit of macOS: a root daemon
(`memguard.service`) samples `/proc/meminfo`, PSI and every cgroup a policy class matches,
warns the owner of a unit that is leaking or growing fast (desktop notification, or a hook
of the class's own), and at critical pressure freezes the biggest offenders with
`cgroup.freeze` instead of letting the kernel thrash — a dialog (`memguard-dialog.service`,
per user) lists what was frozen with Quit / Resume per item and Resume all, and a countdown
thaws everything on its own once memory recovers. `earlyoom` and `systemd-oomd` stay
installed as the last layers under it, the swap-drain timer folds stale swap back into RAM
when it is safe, `tmp-reaper` keeps `/tmp` from filling, and a few sysctls shape reclaim.
Spec: [`docs/specs/memguard.md`](../../docs/specs/memguard.md); plan:
[`docs/superpowers/plans/2026-10-15-memguard-daemon.md`](../../docs/superpowers/plans/2026-10-15-memguard-daemon.md).

## Install and status

```sh
modules/memguard/install.sh --dry-run   # the diff (+ new, ~ changed, > renamed, - removed, * action); exit 3 while changes are pending, 0 when none
sudo modules/memguard/install.sh        # apply; a second run prints "memguard: nothing to change"
modules/memguard/status.sh              # exit 0 = every file, unit and sysctl as shipped and active; 3 = drift, one line each
```

Day to day, as the desktop user (group `memguard`, no password):

```sh
memguard status                 # the machine line and every sampled unit, largest first; rows end with  [<unit key>]
memguard frozen                 # the frozen units, their age and the resume countdown
memguard resume <unit key>|all  # thaw one unit (the key shown in brackets) or everything
memguard kill <unit key>        # SIGKILL the whole unit (every process, leader included); prints the pids
memguard test                   # freeze a synthetic 64 MB scope in memguard-test.slice to try the dialog
memguard swap-drain [--dry-run] [--wait]
```

The daemon reads `/etc/memguard/memguard.toml` (every key with its default; a machine overrides keys with
`[modules.memguard.warn]`, `.critical`, `.daemon` or `.swap` tables in its profile, and
`ubuntu-tweak apply` re-renders the file) and two policy directories: `/etc/memguard/policy.d` (shipped
classes `protected`, `desktop-app`, `snap-app`, `docker`, `docker-limited`) and the desktop
user's `~/.config/memguard/policy.d`, merged by class `name` with the user's file winning.

### The oomd swap-kill layer and `/tmp`

`install.sh` renders `/etc/systemd/system/-.slice.d/90-memguard.conf` from where `/tmp`
lives (`findmnt --target /tmp`): `ManagedOOMSwap=kill` while `/tmp` is on disk, and
`ManagedOOMSwap=auto` (the swap layer off for the root slice; the pressure layer stays) while
`/tmp` is a tmpfs holding more than 2 GB — the installer and `status.sh` print the reason.
A tmpfs `/tmp` fills swap with file pages that belong to no process, so "kill the biggest
swap user" hits an unrelated cgroup with RAM to spare (2026-10-17: an agent scope, 14 GB
free). Apply the `tmp-on-disk` module, reboot, and run `install.sh` again: `status.sh` reports
the installed `auto` drop-in as drift until then, and the re-run switches it to `kill`.
The `zswap` module is the other half of that finding (compressed swap cache).

### Extending the policy

A user policy may add a class with `display.exec` and `notify.exec`: a command that names a
unit for the dialog, and a command that receives the warn hook instead of `notify-send`.
The display command gets the unit JSON on stdin — `schema`, `class`, `unit`, `cgroup`,
`pids`, `leader`, `footprint` — and answers `{"name": …, "detail": …, "icon": …}` on stdout
(2 s timeout, cached 15 s per unit). The warn hook gets that unit JSON plus `stage`,
`growth_30s`, `top`, `machine`, `draining`, `reasons`, `nth` (spec § Policy model; `schema`
is bumped on any incompatible change). Drop a file into `~/.config/memguard/policy.d/` — the
daemon reloads it on its own:

```toml
# ~/.config/memguard/policy.d/50-mytool.toml — scopes started with `systemd-run --user --scope --slice mytool.slice`
[[class]]
name = "mytool"
match = { cgroup = "user.slice/*/*/mytool.slice/*.scope" }     # glob on the cgroup path; also comm, cmdline, uid
display = { resolver = "exec", exec = "my-tool status --memguard" }
actions = [
  { stage = "warn",     do = "notify", exec = "my-tool steer --memguard" },   # exit != 0 = no channel
  { stage = "critical", do = "freeze" },
]
```

`match` takes any of `cgroup` (glob, `*` stays within one path segment, `**` spans; a
hyphenated slice nests — `my-tool.slice` lives under `my.slice/my-tool.slice/` — so name the
slice without a hyphen or spell out the parent), `comm`
and `cmdline` (regexes), `uid`; all given keys must match. Classes are evaluated in three
tiers, first match within a tier wins: `protect = true` classes first (their units are never
frozen or killed), then `ignore = true` classes (their units are dropped — an ordinary class
listed earlier does not rescue a unit from a broader ignore rule), then the ordinary classes
in merged order.
`do` is `notify | freeze | kill`; `exec` is run as the unit's uid with a 40 s timeout, and a
command outside the shipped `libexec` directory is refused for a root-owned unit (a user
policy must not gain root through it); a `warn` hook that exits non-zero counts as "no
channel", and a unit without a channel is frozen at `high` instead of warned.

Only a unit that is itself over a threshold is warned, and once per finding: a finding is the set of
reason codes (a)–(e) the unit is flagged for, and it is told once however long it lasts or grows. A
unit with no reason for `resolve_after_s` (default 300) has resolved it: the default desktop notice is
closed, and a class's `resolved` hook runs; so does a unit that left, or a frozen one whose scope was
replaced. Three more stages exist for a class that wants them, each a `notify` (or `kill_unit`) action:

```toml
actions = [
  { stage = "warn",     do = "notify", exec = "my-tool steer --memguard" },
  { stage = "unheeded", do = "kill_unit", grace_s = 600 },                # still flagged 10 min after the first warning: the whole unit is stopped
  { stage = "resolved", do = "notify", exec = "my-tool clear --memguard" },  # exec is required: the default notice is closed, never repeated
  { stage = "killed",   do = "notify", exec = "my-tool report --memguard" }, # payload adds killed_pids and grace_s; no exec = a critical desktop notice
]
```

`unheeded` is the only stage that stops a unit as a whole (leader and children through
`cgroup.kill`, or pid by pid for a tree, by start times read at the moment of the stop, for pids that
are still the sampled process). The grace period counts from the first tick of an unbroken run of ticks
with a reason: a tick without one starts it over, and a frozen unit's starts over when it thaws. A
protected unit, or a unit of another account than a user-tier class's owner, is refused and logged once;
a failed stop is retried after a minute, and one that found nothing of the unit left (nothing
signalled) on the next tick; a process that exited since the sample does not stop the kill. `grace_s`
is 1 to 86400. A `resolved` action without `exec` is refused when the policy
is loaded. `resolve_after_s` (default 300) is never shorter than `notify_cooldown_s`, so a unit hovering
around a threshold is not told again sooner than the cooldown. The `killed` desktop report replaces the
warning under its id and is not closed afterwards.

## Verify after install

Manual checklist (spec § Testing):

- start a real 20 GB allocator in a terminal scope; the dialog appears with the terminal's
  app name and size, `Quit` ends it, free-memory bar recovers, countdown runs when another
  frozen unit remains.
- after `install.sh`: `systemctl status mem-sentinel` reports not-found,
  `journalctl -u memguard --since -5min` shows `start` and `READY`.
- `head -1 /usr/local/sbin/swap-drain` says `installed by ubuntu-tweaks/memguard` (no
  `mem-guard.sh` left), `systemctl list-timers swap-drain tmp-reaper` shows both.
- `sysctl vm.watermark_boost_factor` = 0.

(The `after-hang` item of the spec's checklist belongs to the `hang-capture` module.)

## Run the integration test

```sh
sudo MEMGUARD_INTEGRATION=1 modules/memguard/tests/integration.sh   # about 3 minutes
modules/memguard/tests/integration.sh --plan                         # every step, nothing executed
```

It starts a daemon from the checkout with `[critical] avail_pct` two points under the current
free memory, allocates 3 GB in a `memguard-test.slice` scope and checks, in order: the
scope's `cgroup.freeze` reads 1 within 10 s, a `memguard_proto.events` subscriber received
`frozen`, `memguard frozen` lists it, `memguard resume all` thaws it, `memguard test`
round-trips. A second daemon with the shipped thresholds then covers the swap-drain
exemption (a hand-written live `swap-drain.json`: `memguard status` says `swapoff in
progress` and a 2 GB allocation by the desktop user runs no warn hook in 30 s, then the same
allocation with the drain gone runs it — the control that the silence meant something) and
`memguard kill` (the whole unit dies, leader included; the reply names both pids). Last, with every
test daemon and scope gone, it runs the real `install.sh` on this machine: `status.sh` exits
0 and a second `install.sh` prints `memguard: nothing to change`. An already installed
`memguard.service` is stopped for the daemon phases (it would sample the same test slice)
and started again by the install step or on exit. Ten `ok` lines, exit 0; the first failure
prints `FAIL <name>: <why>` and exits 1. Everything it starts is stopped on exit by its
literal pid (checked against the start time recorded at spawn) or scope name, never by a
process-name pattern; its files live in a private `mktemp -d` directory; one run at a time.
`scripts/ci.sh` never runs it: it needs root through `sudo` (`SUDO_USER` is the desktop user
whose hook runs; `MEMGUARD_INTEGRATION=1` is the second guard), allocates memory and
installs the module. It was written on a development box without root, so `--plan` — the
exact commands with this machine's numbers — is what was reviewed; the owner runs the real
thing with sudo at install time.
