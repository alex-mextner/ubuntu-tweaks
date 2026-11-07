# Spec: memguard — macOS-like memory-pressure guard, hang capture, swap hygiene

Source of truth for the `memguard`, `hang-capture`, `apple-hid-battery` and `machines/*` modules. Every user
request is recorded verbatim under *Requests*; *Requirements* is what they mean for the
implementation. Change this file in the same commit as any behavior change. The module
model (`modules/<name>/module.toml`, actions with `check()`/`run()`, `apply --commit`,
`status`, `doctor`, profile options per module) is defined in
`docs/specs/ubuntu-tweak-cli.md`; this spec only adds what a system-level module needs.

## Requests (verbatim, in order)

1. «все что ты настроил надо чтобы было распределено между rig и ubuntu-tweaks … чтобы в
   будущем ничего не потерялось при переносе на новую систему … rig больше про агентов и
   разработку, а твики про систему в целом, про приведение ее в адекватное состояние и
   похожее на макос. в частности надо сделать чтобы как на маке паузились аппки и
   показывалось окошко где можно что-то закрыть или продолжить. или мб сможешь найти еще
   более удачные идеи и реализации. и пусть оно умеет будет расширяемым, чтобы rig в него
   мог агентов закинуть которые много ресурсов жрут например.»
2. «например omp-supervisor и omp-steer кажется должно быть в agent-tools»
3. «важно чтобы все что мы настраиваем в систему сохранялось в репозитории ubuntu-tweaks»

### Decisions approved by the owner (2026-10-11)

1. At critical pressure: freeze the biggest offenders (`cgroup.freeze`), show a macOS-style
   dialog (Quit / Resume per item, Resume all), auto-resume with a countdown once memory
   recovers (> 30 % free).
2. The omp cgroup wrapper lives in rig (`harness_wrappers` gets a `cgroup:` option), NOT
   here.
3. Spec first, then plan, then code.

## Why

Two thrash incidents on a 48 GB laptop (MSI Pulse GL66), 2026-10-10 15:xx and 2026-10-11
13:34–13:54, evidence in `OPEN-ISSUES.md` #6/#7 of the hand-rolled fixes (see *Migration*):

- Agent sessions ran concurrent full test suites, three `review diff` fan-outs (up to 12 fat
  agent CLIs) and pytest with testcontainers (6 docker containers). 26 GB vanished in 2 min
  (MemAvailable 28.5 → 2.3 GB, 13:34:40 → 13:36:32).
- Swap (16 GB) had been 100 % full for 13 h from the previous day's spike. Linux never swaps
  pages back in on its own, so the spike had zero swap headroom.
- The kernel OOM killer never fired: reclaim kept "making progress" by evicting file pages
  (binaries, `node_modules`, fixtures), MemAvailable floored at ~1.9 GB, every process waited
  on disk. That is thrash, not OOM — 18 min of it, kernel alive, manual reset.
- systemd-oomd watched exactly one cgroup, `user@1000.service`, at 50 % pressure for 20 s,
  and swap not at all (`-.slice` ships `ManagedOOMSwap=auto` = off). Every session and
  everything it spawned lived in one cgroup (`app.slice/ptyxis-spawn-*.scope`), so the only
  possible kill was "all sessions + the terminal". oomd itself was starved of CPU/IO once the
  thrash began and never completed its window.
- Earlier (10-07..10-09) 9 hard hangs from a RAM-module/BIOS issue left no trace: nothing
  was armed (no lockup → panic, no kdump, no hardware watchdog, journald syncing every 35 s).

macOS handles the first case with "Your system has run out of application memory": apps are
paused and the user picks what to quit. That is the behavior requested here.

## Requirements

### Scope and non-goals

- This repo makes the *system* behave: attribute memory to cgroups, warn, freeze, show the
  dialog, kill as a last resort, capture hangs, keep swap usable. It is public and generic.
- No agent knowledge lives here. Nothing in this repo knows what `omp`, `omp-steer`,
  `tg-ctl` or a "session" is. Agent-specific behavior arrives through the policy extension
  point (`policy.d`): the policy file and agent CLIs are agent-tools', rig provisions them
  (see *Cross-repo split*).
- Hardware-specific fixes are not tweaks; they are a per-machine profile (`machines/`).
- Not covered: the kernel panic/GPU investigation itself (OPEN-ISSUES #2, #5), shutdown
  debugging (#4).

### Architecture

Five layers, each useful alone; any one would have shortened the 10-11 incident.

| Layer | Component | Owner |
|---|---|---|
| L1 admission | pre-command hooks refuse heavy local runs | agent-tools |
| L2 containment | per-session scopes with `MemoryHigh/Max`, `docker-limited.slice` | rig (sessions), here (docker) |
| L3 steer/freeze | `memguard` daemon: warn → freeze → dialog → auto-resume; on Linux the single memory-steer channel (agent steers leave through `policy.d` hooks) | here |
| L4 kill | systemd-oomd swap/pressure kill, earlyoom | here |
| L5 forensics | hang-capture: lockup → panic → kdump, watchdog, probe, after-hang | here |

#### The `memguard` daemon

`/usr/local/sbin/memguard`, python3 stdlib only, root, unit `memguard.service`
(`Nice=-10`, `OOMScoreAdjust=-900`, `MemoryMin=256M`, `LimitMEMLOCK=infinity` with
`mlockall`, `CPUWeight=500`, `IOWeight=500`, `Restart=always`): it must keep sampling while
everything else thrashes. One daemon per state directory: `start` takes a non-blocking
`flock` on `/run/memguard/daemon.lock`; a second daemon exits 1 with `memguard: another
daemon holds <lock>`. A bare `memguard` with no verb from a non-root shell prints the usage
and exits 2 instead of trying to be a daemon. 2 s tick; one pass over `/proc` plus `memory.stat`/`memory.swap.current` of every
accounted cgroup; `/proc/meminfo` and `/proc/pressure/memory` each tick. The baseline is
agent-tools `ops/mem-sentinel/mem_sentinel.py` at 0fe9f4a (PR #888), not the earlier
hand-rolled copy. Its corrections carry over: a unit's footprint is `anon + shmem` from
`memory.stat` plus `memory.swap.current`, never `memory.current`, which counts reclaimable
page cache. Per-unit warnings fire only while the machine is short (avail < `low_avail_pct`
or falling at `fall_gb_per_min`). (d) blames the unit holding the most swap. Kill advice
never names a unit's leader or a protected pid. A repeat waits out a cooldown and re-checks
its reason. The open agent-tools #889 items carry over too: per-process `VmSwap` for trees,
bounded hook output, log fsync off the sampling thread. The unit is `Type=notify` with
`WatchdogSec=30` and pings once per tick. Heuristics and defaults are renamed from
`MEM_SENTINEL_*` env vars to `/etc/memguard/memguard.toml`:

```toml
[daemon]
interval_s = 2
ring_s = 60                   # per-cgroup history window
heartbeat_s = 30              # status line cadence in the log (0 = off)
log = "/var/log/memguard/memguard.log"

[warn]                        # heuristics a–e of mem-sentinel, per class
low_avail_pct = 25            # (a) avail < 25 % and the largest class holds
top_share_pct = 30            #     ≥ 30 % of used memory or ≥ 8 GB
top_abs_gb = 8
growth_gb = 4                 # (b) class grew ≥ 4 GB within growth_window_s
growth_window_s = 30
fall_gb_per_min = 6           # (c) MemAvailable falling ≥ 6 GB/min → fastest-growing class
swapfree_pct = 30             # (d) SwapFree < 30 % → the class holding the most swap (≥ swap_blame_gb)
swap_blame_gb = 0.5           #     (d) names only a class that itself holds this much swap: on a full
                              #     swap the largest class is often not the one swapped out
class_max_gb = 16             # (e) one class ≥ 16 GB
notify_cooldown_s = 180       # per class and per notify target
resolve_after_s = 300         # a unit with no reason this long has resolved its finding; one notice per finding
kill_min_gb = 0.5             # a child below this anon RSS is not worth naming as the process to kill

[critical]                    # heuristic f
avail_pct = 10                # avail < 10 % (~1 min above earlyoom's 4 %)
psi_full_avg10 = 20           # or PSI memory full avg10 > 20 % (thrash has begun)
freeze_until_avail_pct = 30   # freeze biggest classes until avail ≥ 30 %
resume_countdown_s = 30       # auto-resume countdown once recovered; dialog can cancel
cooldown_s = 180              # broadcast / notify rate limit at critical
```

The profile's `[modules.memguard]` tables (one per section above, see *Per-machine options*) override
these keys; the install step renders the merged file. `memguard-dialog` reads the same file for display.

#### Units of accounting

A **unit** is a cgroup under `/sys/fs/cgroup`; memory is its footprint (`anon + shmem` from `memory.stat` plus `memory.swap.current`), membership is
`cgroup.procs`. Enumerated each tick, deepest leaf wins, every pid counted once:

- user session: `user.slice/user-<uid>.slice/user@<uid>.service/app.slice/app-*.scope`
  (GNOME launches every app in one: `app-gnome-<app-id>-<pid>.scope`, flatpak
  `app-flatpak-<app-id>-<pid>.scope`, snap `snap.<name>.*.scope`) and any scope under a slice
  a policy class matches (e.g. rig's `omp.slice/omp-*.scope`);
- system: `system.slice/docker-*.scope` (and `docker.slice/docker-limited.slice/docker-*.scope`
  — a hyphenated slice nests under its parent), `system.slice/*.service` only when a class names it;
- legacy fallback: a pid named by a class (`comm`/`cmdline` regex) that sits in no matched
  scope is accounted as a process tree (pid + descendants not already inside a matched
  scope). This is mem-sentinel's "legacy omp pid" path and stays for sessions started
  outside a scope. Freezing a tree is `SIGSTOP`/`SIGCONT` on every pid, which is why scopes
  are preferred (`cgroup.freeze` is atomic and children cannot escape).

#### Policy model

Policy is TOML in `/etc/memguard/policy.d/*.toml` (shipped by this module) and
`~/.config/memguard/policy.d/*.toml` (per user; rig drops `50-agents.toml` here). Files
merge in lexical order across both directories, the user directory after the system one;
a `[[class]]` with the same `name` replaces the earlier one (later/user wins). Parsed with
`tomllib`; the daemon re-reads on `SIGHUP` and on inotify of both directories.

```toml
[[class]]
name = "desktop-app"
match = { cgroup = "user.slice/*/*/app.slice/app-*.scope" }     # glob on the cgroup path
display = { resolver = "desktop-app" }                         # icon + name from .desktop
actions = [
  { stage = "warn",     do = "notify" },                       # desktop notification
  { stage = "critical", do = "freeze" },
]

[[class]]
name = "snap-app"                                              # snap.<name>.*.scope; app-* must
match = { cgroup = "user.slice/*/*/app.slice/snap.*.scope" }    # not widen to *.scope (terminal
display = { resolver = "desktop-app" }                         # spawn scopes would be frozen)
actions = [
  { stage = "warn",     do = "notify" },
  { stage = "critical", do = "freeze" },
]

[[class]]
name = "docker"
match = { cgroup = "system.slice/docker-*.scope" }
display = { resolver = "exec", exec = "/usr/local/libexec/memguard/docker-name" }
actions = [
  { stage = "critical", do = "freeze" },
]

[[class]]
name = "docker-limited"                                        # cgroup-parent set by install
match = { cgroup = "docker.slice/docker-limited.slice/docker-*.scope" }   # a hyphenated slice nests under docker.slice/
display = { resolver = "exec", exec = "/usr/local/libexec/memguard/docker-name" }
actions = [
  { stage = "critical", do = "freeze" },
]

[[class]]
name = "protected"
match = { comm = "^(gnome-shell|pipewire|wireplumber|sshd|tailscaled|systemd.*|dbus-.*|Xwayland|ptyxis|memguard.*)$" }
protect = true                                                 # never frozen or killed
```

- `match`: any of `cgroup` (glob, relative to `/sys/fs/cgroup`, `glob.glob(recursive=True)`
  semantics: `*` stays within one path segment, `**` spans segments, so `app-*.scope` never
  matches a `vte-spawn-*.scope` nested in `app-org.gnome.Terminal.slice`), `comm` (regex on
  `/proc/<pid>/comm`), `cmdline` (regex on the joined cmdline), `uid`. All given keys must
  match. First matching class in merged order wins for a unit; `protect = true` classes are
  evaluated first and remove their pids and cgroups from every other class. Precisely:
  classify evaluates protect classes first, then ignore classes, then the remaining classes
  in merged order (first match wins). A `cgroup` pattern may not contain a `..` segment or
  otherwise leave the cgroup root (policy error): the root daemon writes `cgroup.freeze` /
  `cgroup.kill` under the matched paths, so the sampler also drops a match whose real path is
  outside the root and the writer never follows a symlink. Each class carries its `tier`
  (`system` for `/etc/memguard/policy.d`, `user` for the per-user directory) and the owner
  uid of its file: a user-tier class's `exec` (notify hook or display resolver) runs only as
  that owner — it may match another user's unit, but never acts as that user.
- `display`: how the dialog names a unit. Builtin `desktop-app` resolves the app id from the
  scope name (`app-gnome-<id>-…`, `app-flatpak-<id>-…`, `snap.<name>`) to its `.desktop` name
  and icon; builtin `cgroup-name` shows the scope name; `exec` runs the command with the
  unit JSON (below) on stdin and expects `{"name": …, "detail": …, "icon": …}` on stdout
  (2 s timeout, result cached per unit for 15 s, as mem-sentinel caches `omp-live status`).
- `[[class.actions]]`: ordered by stage `warn | high | critical`; `do = notify | freeze |
  kill`. `warn` fires on heuristics a–e for that unit; `high` fires when the unit alone
  exceeds `class_max_gb` *and* avail < `low_avail_pct`; `critical` is machine-wide (f).
  `notify` takes `exec = "<cmd>"` (default: `notify-send` with the desktop env borrowed from a
  user process, as mem-sentinel does). The JSON on stdin is the extension point:

  ```json
  {"schema": 1, "stage": "warn", "class": "agents", "unit": "omp.slice/omp-4242-1760181234.scope",
   "cgroup": "/sys/fs/cgroup/user.slice/…/omp-4242-1760181234.scope",
   "pids": [4242, 4310], "leader": 4242, "footprint": 9123456789, "growth_30s": 4521000000,
   "top": [{"pid": 4310, "comm": "node", "anon": 3100000000}],
   "machine": {"total": 51539607552, "avail": 9000000000, "fall_per_min": 6800000000,
               "swap_free_pct": 12, "psi_full_avg10": 4.0}, "draining": false,
   "reasons": ["(b) grew 4.2 GB in 30 s"]}
  ```

  `reasons` is a JSON list of strings, one per heuristic that fired, each starting with its
  `(a)`…`(e)` code. While a swap drain is active the daemon sends no warn hook for growth/fall; a hook that
  still fires (the (a) and (e)-by-footprint gates) carries `"draining": true` and its last
  reasons entry is `"swapoff in progress — not a leak"`.

  Rate-limited by `notify_cooldown_s` per unit; a repeat carries `"nth": 2`. Executed as
  the unit's uid (`runuser -u <user>` with the user's `PATH`/`HOME`, as mem-sentinel does),
  off-thread, 40 s timeout, result logged. This JSON is a public interface for private
  consumers (agent-tools): `schema` is bumped on any incompatible change. A hook that does
  not know the version exits non-zero, and that counts as "no channel" (see the 2026-10-13
  requirement below).
- `kill` (the automatic action, R4) sends `SIGKILL` to the unit's heaviest non-leader,
  non-protected child; `cgroup.kill` only for an orphan scope (no leader started from outside,
  no protected pid). No shipped policy uses it; it exists so a user policy can make a class
  fail fast instead of freezing.
- **One notice per finding, grace, report (ticket #143).** Heuristics (a)–(e) flag individual units, so only
  an offending unit is ever warned. A *finding* is the set of codes a unit is flagged for; it is told
  once, however long it lasts or grows (`"nth"` rises only when a code not told yet appears, after
  `notify_cooldown_s`). A unit with no reason for `resolve_after_s` has resolved its finding: the default
  desktop notice is closed (`notify-send -p` keeps its id; a repeat replaces it with `-r`; `gdbus
  CloseNotification` closes it; an id is only reused or closed in the desktop session — the borrowed display
  env — it was shown in, since a restarted session numbers its notices afresh), and a class's `{ stage = "resolved", do = "notify", exec = … }` hook gets
  the payload with `"stage": "resolved"` (an action without `exec` is refused when the policy loads: the
  default notice is closed, never repeated); a unit that left gets the same, and so does a frozen unit whose
  scope was replaced at its path (its record is dropped as `exited`; the report is the old unit's, never the
  successor's at the same key). A class opts into the last
  stage with `{ stage = "unheeded", do = "kill_unit", grace_s = N }` (1 to 86400): a finding still live
  `N` s after it began takes the whole unit (leader and children, `Cgroup.kill_unit`) with it, once; a
  protected unit, or one of another uid than a user-tier class's owner, is refused and logged once, a
  failed kill is retried after 60 s. A cgroup is killed by `cgroup.kill` when it is still the sampled
  directory and the sampled pids that still exist are all members; a pid that exited since the sample
  (a busy scope always loses some) is no reason to refuse, a unit none of whose pids is left is `[]`
  and retried on the next tick; a tree is stopped pid by pid by start times read at that moment, only for
  pids that are still the sampled process (same parent and command). The grace period counts from the first
  tick of an unbroken run of ticks with a reason: a tick without one starts it over, and a frozen unit's
  restarts when it thaws. `resolve_after_s` (300) is never
  shorter than `notify_cooldown_s`. The `killed` desktop report replaces the warning under its id and
  releases it, so the later cleanup never closes the report. The daemon logs
  `unheeded <unit> class=… grace=… pids=…` and tells the class's `{ stage = "killed", do = "notify" }`
  hooks (payload `"stage": "killed"` plus `killed_pids` and `grace_s`; without such an action a critical
  desktop notice). Forwarding that report to Telegram is the hook's job (agent-tools' `50-agents.toml`).

How the agent side plugs in (content and CLIs owned by agent-tools, dropped by `rig apply`;
documented here as the reference use of the extension point):
`~/.config/memguard/policy.d/50-agents.toml` matches
`cgroup = "user.slice/*/*/omp.slice/omp-*.scope"`, `display.exec = "tg-ctl omp-live status
--memguard"` (name "agent session: CRYPT", detail = cwd/title), `warn → notify.exec =
"omp-steer --memguard"` (delivers mem-sentinel's steer text into the owning session),
`critical → freeze`. The daemon never sees those names.

#### Stages

| Stage | Trigger (defaults above) | Action |
|---|---|---|
| warn | a–e on a unit | the unit's `warn` actions (notify); status line in the log |
| high | unit ≥ `class_max_gb` and avail < `low_avail_pct` | the unit's `high` actions; default policy: notify again with `nth` |
| critical | avail < 10 % or PSI full avg10 > 20 | freeze non-protected units largest-first until projected avail ≥ 30 % (frozen units' footprint is subtracted from "used" — freezing does not free memory, it stops the growth and the thrash); open the dialog; `logger -p user.crit`; GNOME notification if no dialog |
| recovered | avail ≥ 30 % for one full tick while units are frozen | start the countdown (30 s); on expiry `cgroup.freeze = 0` largest-last; a new critical cancels the countdown |

Freeze = `echo 1 > <cgroup>/cgroup.freeze`; trees = `SIGSTOP` all pids. The daemon keeps
the frozen set in `/run/memguard/frozen.json` and re-applies it on restart, so a daemon or
dialog crash never silently thaws a hog. Freezes and thaws are logged with unit, class,
bytes and reason, and emitted on the socket.

Kill layers below the daemon, from `mem-guard.sh` (the swap-kill now gated on `/tmp`):

- **systemd-oomd**: `/etc/systemd/system/-.slice.d/90-memguard.conf` `ManagedOOMSwap=kill`
  while `/tmp` is on disk, `ManagedOOMSwap=auto` (swap layer off for the root slice, pressure
  layer untouched) while `/tmp` is a tmpfs holding > 2 GB — `install.sh` renders the drop-in
  from `findmnt -bno FSTYPE,USED --target /tmp` and prints the reason, `status.sh` prints it
  and reports a drop-in rendered for the other state as drift (see *Prerequisite: /tmp on
  disk + zswap*); `/etc/systemd/oomd.conf.d/90-memguard.conf` `SwapUsedLimit=80%`,
  `DefaultMemoryPressureDurationSec=10s`. `ManagedOOMMemoryPressure=kill` is set per slice by
  whoever owns the slice (rig's `omp.slice` at 40 %); the policy may list slices under
  `[oomd] pressure_kill = ["…"]` and the install step writes the drop-ins. A name must be a
  plain `*.slice` unit name (`[A-Za-z0-9_.:@-]+.slice`; anything else is a policy error, since
  the name becomes a root-written path); a slice the system manager does not know
  (`systemctl show -p LoadState` ≠ `loaded`: a user manager's, like `omp.slice`) gets no
  system drop-in, only a warning — its owner carries the setting.
- **docker-limited.slice**: `MemoryHigh=6G`, `MemoryMax=8G`, `MemorySwapMax=1G`;
  `/etc/docker/daemon.json` `cgroup-parent` merged in (other keys kept); docker is never
  restarted by the installer (it would stop containers) — `status` reports the pending restart.
- **earlyoom** (`/etc/default/earlyoom`): `-m 4 -s 10 -r 60 -n`, `--prefer`
  `(^|/)(pytest|python3?|node|bun|cc1plus|chrome|chromium|WebKitWebProcess)$`, `--avoid`
  the protected comm list. It acts on MemAvailable alone, i.e. in the thrash case where
  pressure-based oomd stalls.

### Dialog

`memguard-dialog`: user systemd service (`~/.config/systemd/user/memguard-dialog.service`,
`WantedBy=graphical-session.target`), python3 + `python3-gi`, GTK4 + libadwaita so it
matches GNOME. It talks to the daemon over the unix socket `/run/memguard/sock` (mode
`0660`, group `memguard`; the install step creates the group and adds the installing user).
Protocol: newline-delimited JSON; daemon → client events `state` (full snapshot: stage,
machine, units with class, display, bytes, frozen flag, countdown remaining), `frozen`,
`thawed`, `countdown`; client → daemon requests `status`, `resume <unit>`, `resume-all`,
`kill <unit>`, `cancel-countdown`, `test`.

The window (like macOS "Your system has run out of application memory"):

```
  Your system has run out of memory
  Memory was recovered by pausing the largest apps. Quit what you don't need, or
  resume them once memory is free.

  [icon] agent session: CRYPT    — ~/projects/archiving       9.1 GB   [Quit] [Resume]
  [icon] Docker: fake-gcs         — container 3f2a…            2.4 GB   [Quit] [Resume]
  [icon] Chrome                   — 37 windows                 5.8 GB   [Quit] [Resume]

  Free memory  [████████░░░░░░░░░░]  7.9 GB of 48 GB          auto-resume in 27 s
                                                     [Cancel countdown]  [Resume all]
```

- Rows are the frozen units largest first, name and detail from the class `display`.
  `Quit` = `kill <unit>`: the user's decision, so the whole unit goes — `cgroup.kill` after the
  same membership/identity re-checks as the orphan path (a unit holding a protected pid is
  never `cgroup.kill`ed: every other member is `SIGKILL`ed by literal pid; a tree is `SIGKILL`ed
  per pid with the record's start-time check) — unlike the automatic `critical → kill`, which
  spares the leader. (Confirmation only for `protect`-less classes whose display says it
  has unsaved state: not in v1 — one click, as macOS). `Resume` thaws that unit even while
  avail < 30 %; the daemon may refreeze it on the next critical tick (logged, row returns).
- The footer bar is live from `state` events; the countdown shows once recovered; `Cancel
  countdown` keeps everything frozen until the user resumes by hand.
- The dialog is `Adw.Window`, modal-less, always on top via the shell's urgency hint,
  reopens on the next `frozen` event, closes itself when the frozen set is empty.
- No dialog running (no session, tty login): the daemon sends a GNOME notification
  (`notify-send -u critical`, desktop env borrowed from a user process as mem-sentinel does)
  with the names and "run `memguard resume`"; frozen units stay frozen until the countdown.
- Frozen scopes remain frozen across dialog restarts (the daemon owns the state, the dialog
  only renders it). Every freeze, thaw, quit and countdown event is logged in
  `/var/log/memguard/memguard.log` and the journal.

### CLI

`memguard` (user, `/usr/local/bin/memguard`, same socket, no root):

| Command | What it does |
|---|---|
| `status` | machine line (avail, swap free, PSI, fall rate) + units ranked by bytes with class and stage |
| `frozen` | frozen units with age and countdown |
| `resume <unit>` / `resume all` | thaw |
| `kill <unit>` | `SIGKILL` the whole unit — every process, leader included (`cgroup.kill`, or per pid when a protected pid lives inside / for a tree); prints the pids covered, or `nothing to kill: the unit's processes are gone` |
| `test` | asks the daemon to run the dialog path on a synthetic unit (a 64 MB scope the daemon creates, freezes and lists) — no memory pressure needed |

Exit codes: 0 ok, 1 daemon unreachable, 2 unknown unit.

### Capture and forensics (`hang-capture`)

Baseline: today's `diag.sh`, `capture.sh`, `hang-probe.sh`, `after-hang.sh`, the two sysctl
files. Installed by `modules/hang-capture/install.sh` (root, idempotent):

- `/etc/sysctl.d/90-lockup-capture.conf`: `kernel.hardlockup_panic=1`,
  `kernel.softlockup_panic=1`, `kernel.hung_task_panic=0` (a > 120 s D-state is routine
  during USB writeback), `kernel.panic=60`; `/etc/sysctl.d/91-hang-evidence.conf`:
  `kernel.unknown_nmi_panic=1`, `panic_on_io_nmi=1`, `panic_on_unrecovered_nmi=1`,
  `panic_on_rcu_stall=1`, `kernel.sysrq=1`, `vm.dirty_expire_centisecs=200`,
  `vm.dirty_writeback_centisecs=100`.
- kdump: `doctor` requires `kdump-tools` and `kexec_crash_loaded=1`; a missing `crashkernel=`
  is reported, not fixed (bootloader edit stays manual).
- iTCO hardware watchdog: Ubuntu denylists `iTCO_wdt`, so `modules-load.d` is ignored; the
  explicit unit `/etc/systemd/system/hw-watchdog.service` (`modprobe iTCO_wdt`,
  `Before=sysinit.target`) plus `/etc/systemd/system.conf.d/90-hw-watchdog.conf`
  `RuntimeWatchdogSec=120s`, `RebootWatchdogSec=5min`. `status` reports
  `/sys/class/watchdog/watchdog0/bootstatus` (32 = the last reset came from the watchdog).
- journald: `/etc/systemd/journald.conf.d/90-hang.conf` `Storage=persistent`,
  `SyncIntervalSec=1s`, `RateLimitIntervalSec=30s`, `RateLimitBurst=100000`.
- `/etc/sysctl.d/90-dirty-writeback.conf`: `vm.dirty_background_bytes=67108864`,
  `vm.dirty_bytes=536870912` (byte limits scale with the slowest disk, not RAM; 12 GB of
  dirty pages for a USB 2.0 disk stalled the box on 10-07).
- RAS: `rasdaemon`, `nvme-cli`, `smartmontools`, `memtest86+`, `msr-tools`; `igen6_edac` /
  `ie31200_edac` loaded when present.
- Sampler: `/usr/local/sbin/hang-probe` + `hang-probe.service` (`Nice=-5`,
  `Restart=always`), one fdatasync'd line every 3 s into `/var/log/hang-probe/probe.log`
  (load, avail, swapfree, top-3 RSS, temps, fans, watts, SCI/GPE/NMI/MCE deltas, C-state usage,
  PCIe/USB runtime PM, i915 PSR/DC, top-3 CPU, last kernel lines) plus `turbostat.log` and
  `udev.log`; never touches the NVIDIA GPU (waking it from D3cold is a suspected trigger).
  logrotate daily ×7.
- `/usr/local/sbin/after-hang`: boots, watchdog bootstatus, `/var/crash`, pstore, last
  kernel/journal lines of the previous boot, lockup/panic/MCE/Xid grep, last probe samples,
  RAS errors. `ubuntu-tweak status` prints its one-line summary when the previous boot ended
  without a clean shutdown.

### Swap hygiene

- `/etc/sysctl.d/92-memguard.conf`: `vm.swappiness=10`, `vm.vfs_cache_pressure=100`.
- **swap-drain** (HYP-1706): `modules/memguard/swap-drain` → `/usr/local/sbin/swap-drain`,
  run as the root oneshot `swap-drain.service`; shared code (config, readers, decision, state
  file) in `memguard_swap.py` → `/usr/local/lib/memguard/`. Linux never swaps pages back in on
  its own; on 2026-10-14 swap sat at 98–100 % with 27–30 GB RAM free, and the hand-made hourly
  `swapoff -a && swapon -a` (root-fixes `mem-guard.sh` section c) left it full most of the hour
  and showed SwapFree 0 for 1–6.5 min per run.

  Conditions, all keys under `[swap]` in `/etc/memguard/memguard.toml` (the shipped file lists
  every key with its default); every skip logs the failing condition:
  - `min_used`: SwapUsed ≥ `drain_min_used_gb` (4) or SwapFree < `drain_below_free_pct` (50 %).
  - `headroom`: MemAvailable − SwapUsed(device) ≥ max(`drain_headroom_gb` 8 GB,
    `drain_headroom_pct` 20 % of MemTotal), per device, re-checked before each device.
  - `psi`: memory `some avg60` < 5 and `full avg10` < 1. `fall`: MemAvailable not falling
    faster than 1 GB/min, sampled over `fall_window_s` (15 s) by the oneshot itself.
  - `cooldown`: `drain_cooldown_min` (20) since the last drain finished, done or aborted.
  - `heavy-run` (off by default): a heavy-operation gate's own `/proc` live-runner scan (a
    script exposing `scan_live_runners()` and `_max_live()`, named by `heavy_gate` or found
    through the `cmd` of the JSON file `heavy_hook`; run as the desktop user, never as
    root, because the gate is a user-writable file; as root (the service) the scan and the
    lock provisioning go through `runuser` exec'd by the absolute path found on
    `/usr/local/sbin:/usr/sbin:/sbin:/usr/local/bin:/usr/bin:/bin`: the scan's child gets an
    explicit `PATH` without any sbin directory and a bare `runuser` is looked up there (it lives
    in `/usr/sbin` on Ubuntu, ticket #24); no `runuser` at all is a scan failure that skips the
    drain) reports fewer runners than its limit
    (or `heavy_max_live`). A scan that cannot run skips the drain too (fail
    closed: the drain is the disruptive side); `heavy_gate = ""` (the default) turns the scan off.
  - `heavy-lock`: a shared non-blocking `flock` on every `heavy_locks` path (default none;
    the lock files heavy runs are queued with) succeeds. The drain
    holds it until it ends, so a queued `flock <lockfile> <cmd>` waits for the
    drain instead of starting in the middle of it. A lock file missing after a boot is
    created first, as `user` and never as root (with `fs.protected_regular=2` a root-owned
    file in `/tmp` would lock the user out), so the drain can hold it; a lock that cannot be
    created or opened (a symlink, not a regular file) skips the drain. Locks are never
    opened through a symlink. The unit has no `PrivateTmp=`.
  - One exclusive lock `/run/memguard/swap-drain.lock` covers every caller (in the root-owned
    state dir, not sticky `/run/lock`, where any user could pre-create it); a second request
    prints `drain already in progress (started HH:MM, N MB left on DEV)` instead of the
    kernel's EINVAL.

  Mechanism: `swapoff <dev>` one device at a time (never `-a`), at nice 19, then `swapon <dev>`
  at once (with its priority if it was set). A watchdog in the supervisor reads meminfo/PSI
  every second and sends SIGTERM to `swapoff` when MemAvailable < max(`abort_avail_gb` 6 GB,
  `abort_avail_pct` 12 %), PSI `full avg10` > `abort_psi_full_avg10` (5) or the drain has run
  `abort_after_min` (15) minutes; `systemctl stop swap-drain` does the same. The kernel's
  `try_to_unuse` stops on the pending signal and `reinsert_swap_info` puts the device back
  with the rest of its pages still in swap, so an abort loses nothing (result `aborted`).
  The supervisor keeps normal priority so its watchdog gets the CPU; `swapoff` gets no
  `SCHED_IDLE` because it holds the mmap lock of the process it is filling while it reads,
  and a starved idle-class holder would stall that process. `IOSchedulingClass` is moot (the
  NVMe queue scheduler is `none`). Before a drain it logs used/avail/PSI and the top five
  leaf cgroups by `memory.swap.current`; after it, result, duration and the same figures.

  Triggers:
  - **`swap-drain.timer`** every 10 min (`OnBootSec`/`OnUnitActiveSec=10min`); most runs are a
    one-line skip. It replaces the hand-installed hourly timer under the same unit name.
  - The after-spike trigger (start once the conditions have held for a while after a spike)
    belongs to the memguard daemon, not to this module. An interim version that ran inside a
    copy of mem-sentinel is kept at tag `memguard-sentinel-trigger` (commit 6acc8de:
    `DrainTrigger`, the sentinel's drain awareness and its `Type=notify` watchdog) for the
    daemon port; the branch ships no mem-sentinel, since the interim agent-tools
    `ops/mem-sentinel` stays installed until then.
  - **On demand**: `memguard swap-drain [--dry-run] [--wait]` (`/usr/local/bin/memguard`)
    starts the unit and prints the decision (`--wait`: also the result). The polkit rule
    `/etc/polkit-1/rules.d/50-memguard-swap-drain.rules` lets the desktop user (`user`) start
    and stop exactly `swap-drain.service`, no sudo, no password; any other unit or verb falls
    through to the default policy. `--dry-run` decides locally and executes nothing. The desktop
    user is never hardcoded: `install.sh` takes `$SUDO_USER`, else the `$PKEXEC_UID` account,
    else `user` of `memguard.toml` (a non-root `--dry-run`/`--check` uses the invoking user;
    no user at all exits 1 with `memguard.toml: user is not set and no SUDO_USER/PKEXEC_UID`),
    and writes it into the installed `/etc/memguard/memguard.toml` (`user = "..."`) for the
    polkit rule and swap-drain's heavy scan; `--check` compares against that rendering.

  - **Per-machine options** (`[modules.memguard.<section>]`, section = `daemon`, `warn`, `critical` or `swap`, in the
    profile's `profile.toml` or `machines/<host>/machine.toml`).
    The shipped `modules/memguard/memguard.toml` holds defaults written for no machine in particular (heavy-run gate and
    heavy locks off); a machine states its own values in the profile instead of editing the shipped file. The engine
    hands the table to `install.sh` as JSON in `UBUNTU_TWEAK_MODULE_CONFIG`, and `memguard_options.py` replaces the
    assignment of each named key in its section of the rendered file, keeping its trailing comment, in the install and in
    `--check` alike (so changing an option is drift, and dropping one is drift). Unknown sections or keys, a value of the wrong
    type (a fraction for a whole-number key), a number outside 0 to 10^9, text that is not valid, and `swap.user` (resolved by the
    installer as above) exit 1 before anything is compared or written; the rendered file must also load through
    `memguard_config.load_config`, the loader the daemon uses at run time (its `[swap]` is the one `swap-drain` applies).
    The earlier per-user `~/.config/ubuntu-tweaks/config.toml` `[modules.memguard.config]` is gone: overrides live in the
    profile (spec `ubuntu-tweak-cli.md` § *Profile layout*), and `install.sh` warns on stderr when the old table still
    exists. The profile's options reach the file only through `ubuntu-tweak apply`: a bare `sudo install.sh` renders the
    shipped values, so the hints `install.sh` and `status.sh` print name `ubuntu-tweak apply --commit`.

    ```toml
    [modules.memguard.swap]
    heavy_locks = ["/tmp/3d-cli-heavy.lock"]
    heavy_gate = "auto"
    heavy_hook = "~/.omp/agent/hooks/heavy-op-memory-gate.pre-bash.json"
    ```
  - *Reconciled with the laptop's installed copy* (23 Oct 2026, `ssh home`): the installed `memguard_swap.py`,
    `swap-drain`, `memguard`, units and `/etc/memguard/memguard.toml` equal this module's after ruff formatting, except
    that the laptop's copies still carry its own values (`heavy_locks = ["/tmp/3d-cli-heavy.lock"]`, `heavy_gate =
    "auto"`, `heavy_hook = "~/.omp/agent/hooks/heavy-op-memory-gate.pre-bash.json"`, the laptop owner as `user`) as built-in
    defaults, where this module ships them off and resolves the user. The module is the superset; the laptop's values
    are what a machine sets through the options above.

  Exit codes (`swap-drain` and `memguard swap-drain`): 0 drained/started, 1 error, 2 usage or
  config, 10 skipped, 11 already in progress, 12 aborted (10–12 are `SuccessExitStatus`).

- **Why a manual `swapoff /swap_new.img` returned EINVAL** (2026-10-14 19:27:58, 12 s into the
  timer's `swapoff -a`): `SYSCALL_DEFINE1(swapoff)` only matches areas that still have
  `SWP_WRITEOK`; the first swapoff clears it at once, so a second one finds nothing and
  returns `-EINVAL`, while `/proc/swaps` keeps listing the area (`SWP_USED`) until the first
  finishes. Hence the single lock and the "already in progress" message.
- **SwapFree 0 % during a drain**: `si_swapinfo` reports SwapTotal = pages still on the
  device and SwapFree = 0 while `swapoff` runs. That steered the largest session with (d)
  (2026-10-14 19:28:20, steer #30), blocked the heavy-op gate (`SwapFree < 30 %`) and showed
  the swap-in as a 6 GB/min fall. The drain publishes `/run/memguard/swap-drain.json`:

  | key | meaning |
  |---|---|
  | `state` | `draining` while a swapoff runs, else `idle` |
  | `pid`, `started`, `updated` | the swap-drain process; `updated` is refreshed every second |
  | `device`, `size_kb`, `left_kb` | device being drained, its size, pages still in swap |
  | `swap_total_after_kb`, `swap_free_after_kb` | SwapTotal/SwapFree once the device is back on and empty |
  | `last_decision` | `{at, action, reason, detail}` of the latest run |
  | `last`, `last_drain_finished` | `{result, devices, duration_s, finished, detail}`; the cooldown's clock |

  A reader trusts `draining` only while `pid` is alive and `updated` is under 30 s old
  (`memguard_swap.active_drain`), then judges swap on `swap_*_after_kb`
  (`memguard_swap.effective_swap_kb`) and leaves the device's pages still in swap out of any
  MemAvailable fall rate (the swap-in lowers both equally). Consumers: the heavy-op gate
  (a gate that reads the state file; it lives outside this repo) and the memguard daemon's (d) check.
- **Alternatives**: no `/proc/sys/vm` knob swaps pages back in (`drop_caches` drops clean page
  cache, `compact_memory` defragments, `swappiness`/`watermark_scale_factor` shape future
  reclaim only). `vm.swappiness` stays 10: lowering it does not return swapped pages and does
  not stop `memory.high` reclaim inside omp scopes (`MemoryHigh=12G`) from swapping. Per-process
  swap-in (`MADV_WILLNEED`, touching `/proc/<pid>/mem`) keeps swap slots allocated until a
  fault and is unproven. zswap keeps the swap slots, so SwapFree does not improve. **zram as
  primary swap** (zstd, priority 100, `/swap_new.img` as fallback at -1) is the follow-up:
  spikes land in compressed RAM and draining it needs no disk reads; the gates must then count
  zram + disk swap.
- **Tests**: `python3 -B -m unittest discover -s modules/memguard/tests` — fixture decisions via
  `swap-drain --dry-run --meminfo/--psi/--swaps/--now/--state-dir` (the 2026-10-14 19:27 state
  drains; 1507 MB used, headroom, PSI, fall, cooldown, lock held, heavy lock held, heavy
  runners at the limit skip), the watchdog with stub `swapoff`/`swapon` (low avail, PSI,
  SIGTERM → `aborted`, device still on; swapon retried, a failed swapoff stays failed),
  `memguard swap-drain` against a fake `systemctl` (skip reason, `--wait` result, in progress,
  polkit refusal), and the polkit rule under node.
- **Verify after install** (`sudo modules/memguard/install.sh`; `--dry-run` shows the diff and
  exits 3 while changes are pending, 0 when none):
  - `systemctl is-enabled swap-drain.timer` → `enabled`; `systemctl list-timers swap-drain`
    shows the next run within 10 min.
  - As the desktop user, `memguard swap-drain` prints a decision with no password prompt;
    `systemctl start --no-ask-password ssh.service` is still refused (`Interactive
    authentication required`).
  - `journalctl -t swap-drain` has one line per decision (`skip <reason>: …` or
    `drain start: …`, then `drain done|aborted in Ns …`).

The daemon exposes one seam for the gated drain: `Daemon.swap_drain_trigger(sample) -> bool`,
called once per tick after the stage step; it feeds `memguard_swap.DrainTrigger` when that
class is importable (ported from 67b165d) and starts `swap-drain.service` through
`memguard_swap`'s state-file contract; it returns False when the class is absent. The daemon
reads `/run/memguard/swap-drain.json` every tick: an active drain (`active_drain`) marks the
sample `draining`.

#### Swap hygiene v2 (2026-10-15 refill cycle)

Swap was 100 % full again (≈15.4 GB user-1000 + 1.8 GB system.slice) with ~25 GB free and
no cgroup `memory.high`/`memory.max` forcing it: the biggest omp scope sat at 2.7 GB of 12 GB,
the parent slices are unlimited. Cause: short spikes (allocstall ≈30k, PSI memory some
avg300 > 0, kswapd scanning ≈4.6k pages/s) start global reclaim — helped by
`vm.watermark_boost_factor=15000` and MGLRU — which swaps out idle anon heaps and `/tmp`
tmpfs pages (Shmem ≈5.3 GB resident, ≈2 GB of tmpfs already in swap; `/tmp` is a 24 GB
tmpfs with >19k agent scratch entries). `swap-drain` only moves those pages back into RAM;
nothing is freed, so the next spike pushes them out again (503 GB out / 464 GB in over 4 days
of uptime). Installer: `modules/memguard/install.sh` (Task 11a); `root-fixes/swap-hygiene2.sh`
was the hand-run original.

- `/etc/sysctl.d/93-memguard-reclaim.conf`: `vm.watermark_boost_factor = 0`. Boost reclaim
  raised kswapd's target after fragmentation events and reclaimed with 25 GB free; the
  normal min/low/high watermarks still apply.
- `/usr/local/sbin/tmp-reaper` + `tmp-reaper.service` (oneshot, `Nice=10`, idle I/O) +
  `tmp-reaper.timer` (`OnActiveSec=30min`, `OnUnitActiveSec=6h`). Deletes entries directly
  under `/tmp` owned by uid 1000 whose whole tree is idle for > `TMP_REAPER_HOURS` (12 h,
  mtime, plus atime for non-directories — directory atime is refreshed by the scan itself),
  skipping names matching
  `^(\.X11-unix|\.ICE-unix|\.font-unix|systemd-|snap-|tmux-|ssh-|dbus-|\.omp|omp-|hp-|h546|hang-|memguard)`,
  mountpoints, trees containing inodes of another uid, and anything a process holds via an
  fd, cwd or mmap (`/proc/*/{fd,cwd,map_files}` scan). One summary line (count, bytes) to the
  journal; `--dry-run` lists candidates. `OnActiveSec` rather than `OnBootSec`: a monotonic
  `OnBootSec` already elapsed on a days-old boot fires the moment the timer is enabled, i.e.
  inside the installer; the installer only prints `tmp-reaper --dry-run | tail -15` so the
  first real deletion happens 30 min later at the timer.

### Real-root verification of the system installers (ticket #26)

Tests run both installers against a fake root and never as root:

- `install.sh` of memguard accepts `MEMGUARD_ROOT=DIR` for a **staged install** too (no root
  needed, writes the files and `etc/memguard/installed.sha256` under `DIR`, never calls
  `systemctl` or `runuser`). `modules/memguard/tests/test_install_check.py` checks the seven files and
  modes, the stamp lines (mode, sha256 of the rendered file, path), idempotency, drift repair, and
  that `--check` exits 0 afterwards, also with `/etc/polkit-1/rules.d` unreadable (the stamp vouches).
- `apple-hid-battery/install.sh` runs under `APPLE_HID_ROOT` / `APPLE_HID_KVER` with stub
  `make`, `strip`, `depmod`, `modprobe`, `rmmod` (`modules/apple-hid-battery/tests/test_install.py`).
- `planners/system_modules.py` is tested with `FakeProcess` (`tests/test_system_modules.py`).

Only a real root on a disposable machine (container or VM with systemd for memguard, a VM with
kernel headers and Secure Boot off for the HID module; never the workstation) can verify:

1. memguard: files end up `root:root`; `/etc/polkit-1/rules.d` stays unreadable for the desktop
   user and `install.sh --check` as that user still exits 0 through the stamp; `getent passwd`
   resolves the detected desktop user; `systemctl daemon-reload`, `enable --now swap-drain.timer` and
   `restart` work; the closing `runuser -u <user> -- memguard swap-drain --dry-run` runs; polkitd
   accepts the rule.
2. apple-hid-battery: `make -C … KDIR=/lib/modules/<k>/build` builds the real `.ko`; `depmod -a`,
   `modprobe` load it and `/sys/kernel/livepatch/livepatch_hid_battery_offset/enabled` reads `1`
   (an unsigned module needs Secure Boot off).

Manual checklist, as root in the disposable machine, from a checkout of this repo:

- [ ] `sudo modules/memguard/install.sh` exits 0 and prints `installed` for the seven files plus
      `installed /etc/memguard/installed.sha256`.
- [ ] `ls -l /etc/memguard/installed.sha256 /usr/local/sbin/swap-drain` shows `root root`;
      `cat /etc/memguard/installed.sha256` has seven `mode sha256 path` lines.
- [ ] `modules/memguard/install.sh --check` as an unprivileged user exits 0
      (`memguard: nothing to change`); `echo $?` prints 0.
- [ ] `sudo modules/memguard/install.sh` again prints `memguard: nothing to change`.
- [ ] `systemctl is-enabled swap-drain.timer` prints `enabled`; `systemctl list-timers swap-drain`
      shows the next run.
- [ ] `sudo modules/apple-hid-battery/install.sh` exits 0, then
      `modules/apple-hid-battery/install.sh --check` exits 0 and
      `cat /sys/kernel/livepatch/livepatch_hid_battery_offset/enabled` prints `1`
      (skip on a kernel >= 7.3: the check then wants the module absent).
- [ ] `sudo modules/apple-hid-battery/install.sh` again prints `apple-hid-battery: nothing to change`.

Ticket #26 stays open until that checklist has run on a disposable root.

### Per-machine profile: `machines/msi-pulse-gl66/`

Requirements of this laptop, each a file in the profile and a check in its `status.sh`:

- **Secure Boot = Disabled** (machine requirement). 2026-10-11 ~19:05 the BIOS update
  E1581IMS.308 → .313 succeeded, but "Load Optimized Defaults" re-enabled Secure Boot →
  kernel lockdown → every unsigned out-of-tree module stopped loading: nvidia 595.99.02 DKMS
  (no display, GDM down), `livepatch_hid_battery_offset.ko`, apfs DKMS. `doctor` checks
  `mokutil --sb-state` reports disabled and that every module under
  `/lib/modules/$(uname -r)/updates/**` appears in `lsmod`; `BIOS.md` and `doctor` both warn:
  after any BIOS "load defaults", re-check Secure Boot before rebooting into the desktop.
- **`nvidia-runtime-pm.modprobe.conf`** (`NVreg_DynamicPowerManagement=0x00`) is the HDMI
  fix of 2026-10-09 17:01 (sessions "🖥️ HDMI" / "🖥️ DISPL"): HDMI-A-1 is wired to the RTX
  3060 and the GSP fails `GFW_BOOT` on runtime-D3 exit, so the GPU must never enter D3.
  Needs `update-initramfs -u -k all` after install; `status.sh` checks the initramfs carries
  the file (`lsinitramfs | grep`).
- **Kernel pin to 7.0.0-15** (`kernel-15.sh`) is the current state, not an experiment: apt
  hold on the `-15` image/headers/modules, `GRUB_DEFAULT` set to the `-15` menu id,
  `GRUB_TIMEOUT=0` + `GRUB_TIMEOUT_STYLE=hidden`. `status.sh` checks `uname -r`, the holds
  and `/etc/default/grub`.
- **`BIOS.md`**: .313 installed 2026-10-11, the update procedure (USB FAT32, M-Flash), the
  RAM memtest result and one-stick plan, and the Secure Boot warning above.
- **Inventory, origin unknown**: system files found on disk with no session trail, absorbed
  into `machines/msi-pulse-gl66/inventory/` verbatim; `status.sh` checks presence only (no
  `cmp`, no install): `/etc/modules-load.d/apfs.conf` + DKMS `linux-apfs-rw` 0.3.18,
  `/etc/modules-load.d/msr.conf`, `/etc/sysctl.d/60-inotify.conf`,
  `/etc/sysctl.d/60-multihome-arp.conf`, `/etc/systemd/logind.conf.d/lid-switch.conf`,
  `/etc/systemd/system/ha-compose.service`, `/etc/systemd/system/gnome-shell-leak-guard.service`
  (+ `.timer`, script `/usr/local/sbin/gnome-shell-leak-guard`),
  `/etc/default/grub.d/kdump-tools.cfg`. `90-usb-stability.rules` is *not* on disk: it was
  never applied.
- **`/tmp` on disk and zswap** (modules `tmp-on-disk` and `zswap`, finding 2026-10-17, see
  *Prerequisite: /tmp on disk + zswap*): on this laptop both are part of the profile — the
  44 GB box ran a 23 GB tmpfs `/tmp` full of agent scratch with no compression. `status.sh`
  of each module is the check; memguard's swap-kill layer stays `auto` until `tmp-on-disk`
  has taken effect.

### `apple-hid-battery` — Magic Keyboard / Trackpad battery livepatch

Apple Magic Keyboard Touch ID (`004C:0321`, `hid_apple`) and Magic Trackpad 2 (`004C:0265`,
`hid_magicmouse`) over Bluetooth report 100 % / 0 % battery because
`hidinput_query_battery_capacity()` in `hid-input.c` reads `buf[1]`, while Apple's report
`0x90` is `[id, flags, charge]`. Upstream fix d07644524b65 (7.3) is absent in Ubuntu
7.0.0-15/-38. The C source and Makefile, recovered from the session that diagnosed it, are in the
repo verbatim.

- Fix: kernel livepatch (klp object `hid`) replacing that one function; it locates the
  battery field in the report and reads `buf[1 + report_offset / 8]`, scaled by
  `battery_min/max`. Nothing else in the kernel changes; no ABI change.
- Build: `install.sh` builds on the host, only for kernels that have `linux-headers-<k>` and no
  module yet (it copies the C file and Makefile to a temp dir, `make KDIR=<headers>`,
  `strip --strip-debug`); a kernel without headers is skipped with a message, except the
  running one, which is an error. A `.ko` built elsewhere (a pod) can be dropped into
  `/lib/modules/<k>/updates/` and the installer then skips that kernel.
- Install (`install.sh`, root): `.ko` → `/lib/modules/<k>/updates/livepatch_hid_battery_offset.ko`
  for each kernel with `depmod -a <k>`, `/etc/modules-load.d/livepatch-hid-battery-offset.conf`,
  then `depmod -a <running>` and `modprobe` into the running kernel (a loaded but disabled
  livepatch is `rmmod`-ed first, since `modprobe` does not re-enable it; the installer fails
  when `enabled` is still not `1`). Idempotent: a second run prints "nothing to change".
  Rollback: `echo 0 > /sys/kernel/livepatch/livepatch_hid_battery_offset/enabled`, then
  `rmmod`. Unsigned → requires Secure Boot disabled (above).
- `install.sh --check` (read-only, no root; the module's `check` in `module.toml`): the running
  kernel has the `.ko`, the modules-load entry names the module, and
  `/sys/kernel/livepatch/livepatch_hid_battery_offset/enabled` is `1` → 0; otherwise 3 with the
  reasons. It does not compare the `.ko` with the C source: rebuilding after a source change
  means deleting the stale `.ko` first. `APPLE_HID_ROOT` / `APPLE_HID_KVER` redirect it for tests.
- Self-remove: on a kernel ≥ 7.3 (upstream fix present) the module is a no-op —
  `install.sh` removes that kernel's `.ko` (and runs `depmod -a <k>`); the modules-load entry
  goes only when no installed kernel carries the module any more (it is global, so booting a
  fixed kernel while an old one keeps the module logs one harmless "module not found" from
  `systemd-modules-load`). `--check` on a fixed kernel only requires its own `.ko` to be gone.
- Per machine: `enabled = false` in `module.toml`; a machine with Apple HID devices sets
  `[modules.apple-hid-battery] enabled = true` in `machines/<host>/machine.toml`.

### Principle: every system change lands here the same day

Any change an agent session makes to this machine's system — a file under `/etc`, a module
in `/lib/modules`, a GRUB or BIOS setting — must be committed to this repo the same day, as
a module or a `machines/` profile entry, together with the session's transcript path.
Sessions working from `/tmp` are why three fixes (HDMI runtime PM, the HID livepatch, the
kernel pin) were lost and had to be recovered from transcripts. `ubuntu-tweak doctor` is
the check: a file on disk with a `# installed by` header and no module is drift.

### Module layout

Modules of kind `system` are root install steps, not GNOME settings. They extend the module
model of `ubuntu-tweak-cli.md` with one source kind and one action:

```toml
# modules/memguard/module.toml
description = "macOS-like memory-pressure guard: gated swap-drain, memguard CLI, polkit rule"
[source]
kind = "system"                # install.sh run as root, idempotent, prints what it changed
install = "install.sh"         # ubuntu-tweak apply --commit runs: sudo install.sh
check = "install.sh --check"   # read-only: exit 0 = installed and matching, 3 = drift
```

The `system` action (`planners/system_modules.py`, see `ubuntu-tweak-cli.md`) runs `check`
to decide, and `sudo install.sh` to fix. Until the CLI lands, `sudo modules/<m>/install.sh`
is the same step by hand.

| Module | Files → target |
|---|---|
| `modules/memguard/` | `memguard.py` → `/usr/local/sbin/memguard`; `memguard_{config,policy,sample,engine,actions,proto}.py` → `/usr/local/lib/memguard/`; `memguard_swap.py` → `/usr/local/lib/memguard/`; `memguard.service` → `/etc/systemd/system/`; `memguard.toml` → `/etc/memguard/memguard.toml`; `policy.d/10-desktop.toml`, `20-docker.toml`, `00-protected.toml` → `/etc/memguard/policy.d/`; `memguard-dialog.py` → `/usr/local/libexec/memguard/dialog`; `memguard-dialog.service` → `/etc/systemd/user/`; `memguard` → `/usr/local/bin/memguard`; `memguard-test.slice` nothing to install (transient); `docker-name` → `/usr/local/libexec/memguard/`; `earlyoom.default` → `/etc/default/earlyoom`; `oomd/-.slice.conf` → `/etc/systemd/system/-.slice.d/90-memguard.conf`; `oomd/oomd.conf` → `/etc/systemd/oomd.conf.d/90-memguard.conf`; `docker-limited.slice` → `/etc/systemd/system/`; `92-memguard.sysctl.conf` → `/etc/sysctl.d/92-memguard.conf`; `swap-drain{,.service,.timer}` → `/usr/local/sbin/`, `/etc/systemd/system/`; `tmp-reaper{,.service,.timer}` → `/usr/local/sbin/`, `/etc/systemd/system/`; `93-memguard-reclaim.sysctl.conf` → `/etc/sysctl.d/93-memguard-reclaim.conf`; `50-memguard-swap-drain.rules` → `/etc/polkit-1/rules.d/`; `logrotate` → `/etc/logrotate.d/memguard` |
| `modules/hang-capture/` | `90-lockup-capture.conf`, `90-dirty-writeback.conf`, `91-hang-evidence.conf` → `/etc/sysctl.d/`; `hw-watchdog.service` → `/etc/systemd/system/`; `90-hw-watchdog.conf` → `/etc/systemd/system.conf.d/`; `90-hang.conf` → `/etc/systemd/journald.conf.d/`; `hang-probe.sh` → `/usr/local/sbin/hang-probe`; `hang-probe.service` → `/etc/systemd/system/`; `after-hang.sh` → `/usr/local/sbin/after-hang`; `logrotate` → `/etc/logrotate.d/hang-probe` |
| `modules/apple-hid-battery/` | `livepatch_hid_battery_offset.c`, `Makefile` (source, in repo); `install.sh` builds the `.ko` per kernel with headers and installs it → `/lib/modules/<k>/updates/livepatch_hid_battery_offset.ko`, `/etc/modules-load.d/livepatch-hid-battery-offset.conf`; `install.sh --check` |
| `modules/tmp-on-disk/` | `tmp-on-disk.conf` → `/etc/tmpfiles.d/tmp-on-disk.conf` (`q /tmp 1777 root root 10d`); `install.sh` masks `tmp.mount` (takes effect at the next boot; the running tmpfs is never unmounted); `status.sh` exit 0 once the file and the mask are in place, `! /tmp is still tmpfs: reboot required` informational |
| `modules/zswap/` | rendered per kernel: `/etc/tmpfiles.d/zswap.conf` (`w` lines: `compressor zstd`, `zpool zsmalloc` only where `/sys/module/zswap/parameters/zpool` exists, `max_pool_percent 25`, `shrinker_enabled Y`, `enabled Y` last), `/etc/modules-load.d/zswap-deps.conf` with the backends (`zstd`, `zsmalloc`) that are loadable modules (`modinfo -F filename` ≠ `(builtin)`; no file when none is); `install.sh` applies the parameters live in that order; `status.sh` compares files and live values, prints them with `zswpout`/`zswpin` from `/proc/vmstat` |
| `machines/msi-pulse-gl66/` | per-machine profile, applied only when `dmidecode -s system-product-name` matches `profile.toml` `match`: `90-usb-stability.rules` → `/etc/udev/rules.d/` (keep hubs, JMS578 bridge, both xHCI awake; never applied so far); `usb-storage-quirks.modprobe.conf`, `nvidia-runtime-pm.modprobe.conf` → `/etc/modprobe.d/` + `update-initramfs -u -k all`; `kernel-15.sh` (applied, current state: pins 7.0.0-15); `BIOS.md`; `inventory/` (see *Per-machine profile*) |

Every installed file carries a header `# installed by ubuntu-tweaks/<module>`; `status.sh`
compares each with `cmp -s` (drift = modified) and checks units active/enabled.

### Cross-repo split

| Piece | Repo | Form |
|---|---|---|
| memguard daemon, policy format, dialog, CLI, oomd/earlyoom/docker-limited, swap hygiene | ubuntu-tweaks | `modules/memguard/` |
| hang capture, probe, after-hang | ubuntu-tweaks | `modules/hang-capture/` |
| USB/NVIDIA/BIOS/kernel-pin for this laptop | ubuntu-tweaks | `machines/msi-pulse-gl66/` |
| Apple Magic Keyboard / Trackpad battery livepatch | ubuntu-tweaks | `modules/apple-hid-battery/` |
| omp cgroup wrapper: `harness_wrappers` `cgroup:` option — scope `omp-<N>` in `omp.slice`, `MemoryHigh=12G`, `MemoryMax=20G`, `MemorySwapMax=2G`, `REVIEW_MAX_CONCURRENCY=2` env (`~/.config/environment.d/50-omp.conf`), `PI_INSTALL_DIR` redirect, in-scope re-exec guard, throwaway-scope probe | rig | replaces `~/.local/bin/omp` |
| user unit `omp.slice` (`MemoryAccounting=yes`, `ManagedOOMMemoryPressure=kill`, `ManagedOOMMemoryPressureLimit=40%`) | rig | `~/.config/systemd/user/omp.slice` on `rig apply` |
| `50-agents.toml` content (match `omp.slice/omp-*.scope`, display via `tg-ctl omp-live status --memguard`, warn → `omp-steer --memguard`, critical → freeze, `ignore` for short-lived dev daemons) | agent-tools | catalog file; dropped into `~/.config/memguard/policy.d/` by `rig apply` |
| `omp-steer` (with `--memguard`: hook JSON on stdin, exit ≠ 0 when the session has no channel), `who-ran`, `omp-supervisor` (`watch.sh`), `WATCHDOG.md`, hooks `runpod-offload-gate` and `heavy-op-memory-gate` (thresholds relative to MemTotal, machine-wide heavy-runner count) | agent-tools | CLIs and hooks |
| `tg-ctl omp-live status --memguard` (display hook) | tg-cli | CLI flag |
| `sysmon`, the cross-platform dev resource monitor (macOS LaunchAgent, Linux `systemd --user`) | rig | exists (rig-cli#622); on a Linux host with memguard installed it sends no session memory steers of its own |
| `ops/mem-sentinel`, the interim per-session sentinel | agent-tools | installed until memguard with the #888 port is installed, then deleted (agent-tools#892) |

### Testing

- Unit (`python3 -m unittest`, TDD): policy merge (two dirs, later/user wins by `name`),
  class matching (cgroup glob, comm/cmdline regex, uid, protect precedence, first-match),
  heuristics a–f on recorded `meminfo`/`memory.stat` sequences, the stage machine
  (warn → critical → freeze set largest-first until projected 30 % → recovered → countdown
  → thaw; critical during countdown cancels it), countdown cancel/resume over the socket
  protocol with a fake daemon, display resolvers with a fake `.desktop` dir.
- Integration (`dbus-run-session`, scratch `HOME`, a test slice `memguard-test.slice`):
  `memguard.toml` with `critical.avail_pct` and `freeze_until_avail_pct` set so that a
  synthetic scope allocating 3 GB (`python3 -c 'bytearray(3<<30); sleep'` under
  `systemd-run --scope --slice memguard-test.slice`) trips critical on a machine with
  normal free memory — never a real OOM. Asserts: the scope's `cgroup.freeze` reads 1, the
  dialog service receives `frozen`, `memguard frozen` lists it, `memguard resume all`
  thaws it, `memguard test` round-trips. `status.sh` exits 0 after `install.sh`, a second
  `install.sh` reports nothing changed.
- Manual checklist: start a real 20 GB allocator in a terminal scope; the dialog appears
  with the terminal's app name and size, `Quit` ends it, free-memory bar recovers,
  countdown runs when another frozen unit remains; `after-hang` after a forced
  `echo c > /proc/sysrq-trigger` finds the vmcore.

### Migration from the hand-rolled files

Once `ubuntu-tweak apply --commit --only memguard,hang-capture` (or
`install.sh --system …`) succeeds on this machine:

- removed from `~/.cache/omp-supervisor/root-fixes/`: `mem-guard.sh`, `mem-sentinel.py`,
  `mem-sentinel.service`, `install-sentinel.sh`, `hang-probe.sh`, `diag.sh`, `capture.sh`,
  `after-hang.sh`, `90-lockup-capture.sysctl.conf`, `90-dirty-writeback.sysctl.conf`,
  `90-usb-stability.rules` (never applied: absent from `/etc/udev/rules.d/`, stays an
  experiment in the profile), `usb-storage-quirks.modprobe.conf`,
  `nvidia-runtime-pm.modprobe.conf`, `kernel-15.sh` (all absorbed above);
- `OPEN-ISSUES.md` moves to `machines/msi-pulse-gl66/OPEN-ISSUES.md`; `apply.sh` and
  `shutdown-debug.sh` stay there until OPEN-ISSUES #4 is closed;
- `~/.local/bin/omp`, `~/.config/systemd/user/omp.slice`,
  `~/.config/environment.d/50-omp.conf` are replaced by rig's wrapper and units;
- on disk: `mem-sentinel.service` disabled and removed, `/usr/local/sbin/mem-sentinel`
  removed (agent-tools then deletes `ops/mem-sentinel/`, agent-tools#892) — only once
  `memguard.service` is active, its socket answers `memguard status`, *and* the owner's
  `~/.config/memguard/policy.d` contributes at least one class (the agent policy mem-sentinel
  stood in for); until then `install.sh` prints `mem-sentinel kept: no user policy class yet
  (install the agent policy, then run install.sh again)` and exits 0, `status.sh` reports
  `mem-sentinel: kept (no user policy)` as information, not drift,
  `/etc/sysctl.d/92-mem-guard.conf` → `92-memguard.conf`,
  `/etc/systemd/system/-.slice.d/90-oomd-swap.conf` and `/etc/systemd/oomd.conf.d/90-mem-guard.conf`
  → the `90-memguard.conf` pair, `/var/log/hang-probe/sentinel.log` → `/var/log/memguard/`;
  the `install.sh` of each module performs these renames (idempotent) so nothing is lost on
  a new system and nothing is duplicated on this one.

## Decisions

- **Placement (2026-10-15)**: the owner's rule is "rig/agent-tools = development; ubuntu-tweaks
  = only Ubuntu; OS-level but applicable to macOS = maybe rig". Every mechanism here is
  Linux- or GNOME-only (cgroup v2, `cgroup.freeze`, PSI, `swapoff`, polkit, oomd, earlyoom,
  GTK4), and macOS has the same behavior built in, so the daemon stays here. The macOS-
  applicable part, watching memory and nudging agents, is rig `sysmon`. Agent policy and CLIs
  are agent-tools'. No component writes `/usr/local/sbin/mem-sentinel` except agent-tools'
  installer, until memguard replaces it. Details, alternatives and the quorum:
  [`2026-10-15-memory-pressure-split-design.md`](2026-10-15-memory-pressure-split-design.md).
- **Freeze, not kill, at critical**: freezing stops growth and the thrash instantly and is
  reversible; the user decides what dies, as on macOS. Kill layers stay armed below it for
  the case where the daemon itself cannot run.
- **Cgroups as the unit of accounting**: GNOME, flatpak, snap, docker and rig already put
  every app in its own scope; freezing a scope is atomic. Process trees are a fallback only.
- **TOML policy with `exec` hooks**, not a plugin API: rig needs names and a steer channel,
  both are one command each; the daemon stays stdlib and agent-agnostic.
- **GTK4 + libadwaita dialog as a user service**, not a GNOME Shell extension: it survives
  Shell restarts, works on any Wayland session, and `python3-gi` is already required by the
  CLI spec.
- **State in the daemon, not the dialog**: a frozen hog must stay frozen if the dialog
  crashes; auto-resume protects against a dialog nobody sees.
- **Daemon and dialog in python3**: the baseline `mem-sentinel.py` is python and the CLI
  spec already chose python; stdlib `tomllib`, sockets and `/proc` parsing need nothing else.
- **Per-machine profiles under `machines/`**, matched by DMI product name, so hardware
  workarounds never apply to another box.
- **oomd per-slice pressure kill stays with the slice owner**: this repo cannot know which
  slices exist; the policy's `[oomd]` list is the hook for others.
- **Secure Boot stays Disabled on msi-pulse-gl66**: nvidia DKMS, the HID livepatch and apfs
  DKMS are unsigned out-of-tree modules; MOK-signing every rebuild adds more failure points
  than value. Checked by `doctor`, documented in `BIOS.md`.
- **Every system change lands in this repo the same day**: three fixes (HDMI/runtime PM,
  the HID livepatch, the kernel pin) were made from `/tmp` sessions and had to be recovered
  from transcripts. A change with no module or `machines/` file is a bug.

## Open questions

1. GNOME 50's own `low-memory-monitor` / `xdg-desktop-portal` memory monitor signal: should
   the daemon also publish `org.freedesktop.LowMemoryMonitor` levels so apps that listen
   (Shell, browsers) trim themselves before we freeze?
2. Should `Quit` in the dialog try a graceful close first (`SIGTERM`, then `SIGKILL` after
   5 s) for `desktop-app` units? macOS force-quits; graceful risks the unfrozen app
   allocating again.
3. Does `docker-limited.slice` (8G) need per-compose-project sub-slices, or is one cap
   enough once sessions are capped at 20G each?
4. `apple-hid-battery` on a kernel where `hid_apple`/`hid_magicmouse` are signed in-tree but
   the livepatch is not: is it worth enrolling a MOK for this one module, or wait for 7.3?

### Sentinel false positives observed 2026-10-11 (requirements for memguard daemon)

- 19:5x: "WARNING #2, still growing" was sent with growth +0.0 GB, tree shrinking 9.8 -> 7.5 GB, avail 36.6 GB (79 %). Escalation (`nth`) MUST re-check the triggering reason on the current tick; a repeat notify without a live reason is a bug.
- `fall_per_min` showed 6.8 GB/min while avail moved 36.4 -> 36.6 GB: compute the slope over the 60 s ring, report 0 when |delta avail| < 256 MB.
- Tree accounting by RSS double-counts shared pages of omp + its subagents (7.5 GB for a tree whose top-3 sum to 0.7 GB): use PSS (`/proc/<pid>/smaps_rollup`) for process trees; cgroups use the `memory.stat` footprint (not `memory.current`, agent-tools#884).
- The 2.4 GB spike was `tasklib.classify_server` (task-cli local model, on-demand, lives ~minutes): policy needs `ignore = { comm = "..." }` entries for known short-lived daemons; agent-tools' `50-agents.toml` (dropped by rig) carries one for classify_server; in this policy format that is a class with `ignore = true`: its pids and cgroups are removed from accounting the same way `protect` removes them from actions.

### 2026-10-13 22:04 critical: headless sessions are unreachable by steer

- PSI full avg10 54 %, swap 24 % used, avail falling 5 GB/min with 21 GB still free: 9
  sessions; the heavy ones were `omp -p --auto-approve --no-session` batch runs (a `bun test`
  suite, two `review diff`, `docker run nixos/nix --memory=5g`). The broadcast reached TUI
  sessions only; `who-ran --live --steer` reported "no live omp owner" for every heavy pid —
  headless omp has no TUI bridge, so the steer channel is blind to exactly the sessions that
  run unattended batch work.
- Requirement: a unit whose `notify.exec` exits non-zero (no channel) escalates to `freeze` on
  the same tick already at stage `high`, not only at `critical`; the dialog lists it like any
  other unit. rig: the cgroup wrapper must wrap `omp -p` runs too (same scope and limits), and
  `50-agents.toml` must treat a failed `notify.exec` as "unreachable".
- The sentinel did fire at 40 % free (on 10-11 nothing fired at all): the heuristics work; the
  delivery channel was the gap.

## Prerequisite: /tmp on disk + zswap (2026-10-17 finding)

- Facts: Ubuntu 26.04 mounts `/tmp` as a 23 GB tmpfs (static `tmp.mount`); it held 19 GB of agent
  scratch → Shmem 9.8 GB resident, the rest swapped out of the 16 GB swapfile → swap permanently
  95-100 % used by *file* pages, not process pages. zswap off, no zram: zero compression. The
  mem-guard.sh oomd layer (`-.slice ManagedOOMSwap=kill`, `SwapUsedLimit=80%`) therefore fired at
  20:02:13 and swap-killed an agent session scope (omp-2247002) with 14 GB of RAM free.
- Measure 1 (now, no reboot): `~/.cache/omp-supervisor/root-fixes/memory-now.sh` enables zswap
  (zstd, 25 % pool, persisted via `/etc/tmpfiles.d/zswap.conf` + `/etc/modules-load.d/zswap-deps.conf`),
  sets the `-.slice` drop-in to `ManagedOOMSwap=auto`, and runs the safe `tmp-reaper` (6 h).
  Permanent form: `modules/zswap/` (same parameters, rendered per kernel — `zpool` only where
  the parameter exists, modules-load only for backends that are loadable modules; live apply
  in the order compressor → zpool → max_pool_percent → shrinker → enabled; `status.sh`
  prints the live parameters and `zswpout`/`zswpin`). Its `install.sh` overwrites the
  memory-now.sh files with the module's rendering (same content, `# installed by` header).
- Measure 2 (next reboot): `systemctl mask tmp.mount` → `/tmp` is a plain 1777 directory on the
  root fs; `/etc/tmpfiles.d/tmp-on-disk.conf` (`q /tmp 1777 root root 10d`) age-cleans it.
  Permanent form: `modules/tmp-on-disk/` (`install.sh` masks the unit and installs the file;
  the running tmpfs is never unmounted — `status.sh` says `reboot required` while `/tmp` is
  still tmpfs, as information, not drift).
- Rule for the memguard installer (implemented in `modules/memguard/files.sh`
  `swap_kill_mode`): while `/tmp` is a tmpfs holding > 2 GB (`findmnt -bno FSTYPE,USED
  --target /tmp`), render `ManagedOOMSwap=auto` (never `kill`) for `-.slice` and print the
  reason; render `kill` when `/tmp` is on disk (any non-tmpfs filesystem) or a tmpfs holding
  ≤ 2 GB. memory-now.sh's `90-oomd-swap.conf` is renamed to `90-memguard.conf` by the
  existing migration step and then brought to the rendered content. After the reboot the
  installed `auto` drop-in is drift for `status.sh`; re-running `install.sh` switches it to
  `kill` and restarts systemd-oomd. Swap-kill on a swap full of tmpfs kills the wrong thing
  by construction.
