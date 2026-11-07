# memguard daemon + dialog + CLI + kill layers — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship `modules/memguard/`: a root daemon that attributes memory to cgroups, warns through policy hooks, freezes the largest units at critical pressure, shows a macOS-style GTK4 dialog, auto-resumes on recovery, plus the CLI, the kill layers under it, and an installer that retires `mem-sentinel`.

**Architecture:** One stdlib-only python3 daemon (`memguard.py`) composed of small library modules installed to `/usr/local/lib/memguard/` (config, policy, sampling, engine, actions, protocol); the dialog and CLI are separate processes talking NDJSON over `/run/memguard/sock`. The daemon's sampling and heuristics are a port of agent-tools `ops/mem-sentinel/mem_sentinel.py` @ `0fe9f4a` (#888) with the three #889 items added; its 23 pytest cases are ported to `unittest` for parity (ADR requirement). Freeze state lives in the daemon (`/run/memguard/frozen.json`), never in the dialog.

**Tech Stack:** Python 3.14 stdlib (`tomllib`, `socket`, `threading`, `ctypes` for `mlockall`/inotify), systemd (`Type=notify`, cgroup v2 `cgroup.freeze`/`cgroup.kill`), GTK4 + libadwaita via `python3-gi`, bash installers checked by `shellcheck`, `ruff`, `unittest`.

**Spec:** `docs/specs/memguard.md` (amended at d5fc634) and the ADR `docs/specs/2026-10-15-memory-pressure-split-design.md`. Baseline code: `~/dev/agent-tools/ops/mem-sentinel/mem_sentinel.py`, tests `~/dev/agent-tools/tests/test_mem_sentinel.py`, fixture `~/dev/agent-tools/ops/mem-sentinel/fixtures/cache-heavy-scope/`.

**Out of scope (other plans):** `modules/hang-capture/`, `modules/apple-hid-battery/`, `machines/msi-pulse-gl66/`, rig's `50-agents.toml`/cgroup wrapper, agent-tools' `omp-steer --memguard`. The gated/abortable swap drain of HYP-1706 is **merged on `main` as PR #21 (919309b)** and is reused, not rewritten (Task 11); branch `memguard-swap-drain-onspec` @67b165d is never merged — only the non-sentinel pieces named in Task 11 are ported.

## Global Constraints

- Daemon, CLI, dialog: python3 stdlib only (dialog additionally `gi`); no imports from rig/agent-tools; no agent names (`omp`, `tg-ctl`, "session") in code or shipped policy.
- Footprint of a cgroup = `memory.stat` `anon + shmem` + `memory.swap.current`, never `memory.current` (spec § *Units of accounting*); trees = PSS from `smaps_rollup` + `VmSwap` from `/proc/<pid>/status`.
- Per-unit warnings fire only while avail < `low_avail_pct` (25) or fall ≥ `fall_gb_per_min` (6); (c) additionally needs avail < 2×`low_avail_pct` and the grower ≥ 1 GB (baseline lines 239-273).
- Critical: avail < 10 % or PSI full avg10 > 20; freeze largest-first until projected avail ≥ 30 %; recovered = avail ≥ 30 % for one full tick; countdown 30 s; new critical cancels it.
- Never freeze or kill a `protect = true` class; kill advice never names a unit's leader or its ancestors; `kill_min_gb = 0.5`.
- Cooldowns: `notify_cooldown_s = 180`, `repeat_cooldown_s = 900`, `repeat_delta_gb = 1`, `swap_blame_gb = 0.5`; leader change resets the cooldown; escalation (`nth`) re-checks the reason on the current tick.
- Hook/notify exec: run as the unit's uid via `runuser -u <user> -- env PATH=… HOME=…`, off-thread, 40 s timeout, captured stdout+stderr capped at 4096 bytes, stdin JSON `"schema": 1`.
- Unit file: `Type=notify`, `NotifyAccess=main`, `WatchdogSec=30`, `Nice=-10`, `OOMScoreAdjust=-900`, `MemoryMin=256M`, `LimitMEMLOCK=infinity`, `CPUWeight=500`, `IOWeight=500`, `Restart=always`, `RestartSec=5`; NO `After=multi-user.target` (boot-ordering cycle, #888). `READY=1` after the first tick; `WATCHDOG=1` once per tick from the loop.
- Log writes (`fdatasync`) happen on a writer thread, never on the sampling thread.
- Socket `/run/memguard/sock` mode `0660` group `memguard`; NDJSON; events `state|frozen|thawed|countdown`; requests `status|resume|resume-all|kill|cancel-countdown|test`. CLI exit codes 0 ok / 1 daemon unreachable / 2 unknown unit.
- Every installed file starts with `# installed by ubuntu-tweaks/memguard`; `install.sh` idempotent, `--dry-run` exits 3 when changes are pending, 0 when none (convention of branch `memguard-swap-drain` `modules/memguard/install.sh` 41-96).
- Tests: `modules/memguard/tests/test_*.py`, run with `cd modules/memguard && python3 -B -m unittest discover -s tests`; `scripts/ci.sh` = shellcheck + ruff + compile + that.
- Commits: conventional, one per task; never touch `.worktrees/memguard-swap-drain`.
- **Signalling (R5):** no process may be signalled by pattern, `pstree`, `pgrep`/`pkill`, or command substitution anywhere in memguard code or tests — only by cgroup file (`cgroup.freeze`, `cgroup.kill`) or a literal pid read from that unit's `cgroup.procs` (trees: a pid from the sampled `Proc` snapshot whose ancestry was verified against `/proc/<pid>/status`). `grep -nE 'pkill|pgrep|killall|pstree|\$\(' modules/memguard/memguard*.py` must return nothing.
- **Swapoff in progress (R1):** on kernel 7.0 an in-progress `swapoff` shows `SwapFree = 0` and a *shrinking* `SwapTotal` (not `SwapTotal == 0`). "Draining" = (a) `SwapTotal < swap_total_seen` (max seen since daemon start) while `SwapFree == 0`, or (b) `/run/memguard/swap-drain.json` reports an active drain (`memguard_swap.active_drain`, HYP-1706 state file). While draining the MemAvailable dip is never growth, leak or fall; (d) never fires; steer text carries `swapoff in progress — not a leak`.
- **Culprit, not largest (R4):** warn → steer the owning unit with concrete numbers; high → freeze the unit whose reason fired; critical → kill the culprit's heaviest non-leader child first. "Largest-first" is the fallback only when no unit has a live reason.

### Rulings 2026-10-15 (owner, after the 20:33 mass-session-death; RCA § Protection gaps rows 3-5)

Owner intent, verbatim: «Надо было если кто-то занял память вбить виновника а ещё лучше пресечь и заранее поставить на паузу а ещё заранее предупредить агента. И доработать предупреждения чтобы не было ложных».

- **R1 (Task 4/5):** "an in-progress `swapoff` on kernel 7.0 shows SwapFree=0 and SwapTotal shrinking (not SwapTotal==0). Detect 'swapoff in progress' from (a) SwapTotal < the boot-time/last-seen SwapTotal while SwapFree==0, and (b) /run/memguard/swap-drain.json (HYP-1706 state file). While draining: the MemAvailable dip is never growth/leak/fall, (d) never fires, and any steer text carries 'swapoff in progress — not a leak'." Tests: `test_swapoff_in_progress_suppresses_fall_and_d`, `test_swapoff_detected_from_shrinking_swaptotal`, `test_steer_text_mentions_drain_when_draining`.
- **R2 (Task 11):** "must NOT install a plain hourly `swapoff -a && swapon -a` timer. Reuse PR #21's gated drain (memguard_swap.py, swap-drain, swap-drain.service + its own timer, polkit rule, CLI `memguard swap-drain`) as already merged on main — the installer installs those files and REMOVES legacy /usr/local/sbin/swap-drain + /etc/systemd/system/swap-drain.timer (old mem-guard.sh versions, header 'installed by mem-guard.sh'). Port only the non-sentinel fixes from memguard-swap-drain-onspec@67b165d (swapon retry, heartbeat, non-intrusive CLI lock probe) … never merge that branch. Daemon ↔ drain contract: daemon reads /run/memguard/swap-drain.json (active drain) and exposes `swap_drain_trigger(sample)` seam that calls HYP-1706 DrainTrigger when present."
- **R3 (Task 11a):** tmp-reaper (`/usr/local/sbin/tmp-reaper` + service + timer `OnActiveSec=30min`/`OnUnitActiveSec=6h`, dry-run, skip-list, open-file check) and `/etc/sysctl.d/93-memguard-reclaim.conf` `vm.watermark_boost_factor = 0`, sourced from `swap-hygiene2.sh`/`tmp-reaper.sh`; `status.sh` checks both; tests: reaper on a scratch root lists exactly the stale entries and skips open files + skip-list names.
- **R4 (Tasks 6/7):** warn → steer owning unit with concrete numbers (Task 7 notify payload includes `footprint`, `growth_30s`, `machine.avail`, top-3 with pids, `draining: true|false`); high → freeze THE offending unit (the one whose reason fired), never "largest" when a specific culprit exists (Task 6: freeze-set selection prefers units with live reasons, then largest); critical → kill only the culprit's top child (Task 7 `kill` targets the unit's heaviest non-leader pid first; `cgroup.kill` only if the unit has no leader/protected pid). Tests for each.
- **R5 (global):** no process may be signalled by pattern/pstree/command substitution anywhere in memguard code or tests — only by cgroup file (`cgroup.freeze`/`cgroup.kill`) or a literal pid read from `cgroup.procs`; in Global Constraints and in the reviewer lens.
- **Branch base (found during the amendment):** `memguard-impl` forks from 5aa9c87, before PR #21 (919309b) and the CI commit (74bc051); `modules/memguard/` and `scripts/ci.sh` are absent here. Task 0 merges `origin/main` first. The three onspec fixes R2 names are *already on main* (`memguard:37-65 lock_held`, `swap-drain:29-31,217-231 SWAPON_TRIES/heartbeat save(updated=…)`, `memguard_swap.py:80,320`); the only non-sentinel delta left at 67b165d is `class DrainTrigger` + `[swap] trigger*` keys, ported in Task 11 as the seam's backend.

## Review Focus

1. A policy file with an invalid regex or unknown `stage`/`do` must not stop the daemon: the previous policy stays in force and the error is logged (Task 3, `test_bad_file_keeps_previous_policy`).
2. A frozen unit that exits (user closes it, oomd kills it) must vanish from `frozen.json` and the dialog without an error on thaw (Task 6, `test_frozen_unit_that_exited_is_dropped`).
3. `SwapTotal = 0` (no swap device, or mid-`swapoff`) must not divide by zero and must never fire (d) (Task 5, `test_no_swap_device_never_fires_d`).
4. A socket client that sends garbage or disconnects mid-line must not take the server or the sampling loop down (Task 8, `test_garbage_client_does_not_stop_server`).
5. When every non-protected unit is frozen and projected avail is still < 30 %, the daemon must log once and stop trying, not re-freeze every tick (Task 6, `test_freeze_set_cannot_reach_target_logs_once`).
6. **R1:** a `SwapTotal` that shrinks while `SwapFree == 0`, or an active `/run/memguard/swap-drain.json`, must suppress fall/(c)/(d) and tag the steer text `swapoff in progress — not a leak` (Task 5, three tests named in R1).
7. **R4:** when a unit has a live reason it is the one frozen at high/critical and the one whose heaviest child is killed; "largest" is only the fallback (Task 6 `test_freeze_prefers_unit_with_live_reason_over_largest`, Task 7 `test_kill_targets_heaviest_non_leader_child_first`).
8. **R5 lens:** reject any `os.kill`/`subprocess` whose pid or target comes from a regex, `pgrep`, `pstree` or `$(…)`; pids must trace back to `cgroup.procs` or the `Proc` snapshot (grep in Global Constraints).

---

## File structure

```
modules/memguard/
  module.toml                 kind=system, deps (spec § Module layout)
  memguard.py                 daemon: main loop, log writer thread, sd_notify, reload, socket server  → /usr/local/sbin/memguard
  memguard_config.py          memguard.toml defaults + loader + override renderer                    → /usr/local/lib/memguard/
  memguard_policy.py          policy.d loader/merger, class matcher, protect/ignore precedence       → /usr/local/lib/memguard/
  memguard_sample.py          meminfo/PSI/cgroup footprint/process trees, rings, fall rate           → /usr/local/lib/memguard/
  memguard_engine.py          heuristics a–f, cooldowns, stage machine, frozen set                   → /usr/local/lib/memguard/
  memguard_actions.py         freeze/thaw/kill, hook runner, hook JSON, display resolvers           → /usr/local/lib/memguard/
  memguard_proto.py           socket client helpers shared by CLI and dialog                         → /usr/local/lib/memguard/
  memguard                    CLI (argparse subparsers; EXTENDS main's HYP-1706 CLI, keeps `swap-drain`)   → /usr/local/bin/memguard
  memguard-dialog.py          GTK4/Adw user service                                                  → /usr/local/libexec/memguard/dialog
  docker-name                 display exec resolver                                                   → /usr/local/libexec/memguard/
  memguard.service, memguard-dialog.service, memguard.toml, policy.d/{00-protected,10-desktop,20-docker}.toml
  earlyoom.default, oomd/-.slice.conf, oomd/oomd.conf, docker-limited.slice, 92-memguard.sysctl.conf
  memguard_swap.py, swap-drain, swap-drain.service, swap-drain.timer, 50-memguard-swap-drain.rules   (from main PR #21, kept; DrainTrigger ported)
  tmp-reaper, tmp-reaper.service, tmp-reaper.timer, 93-memguard-reclaim.sysctl.conf                  (Task 11a, from root-fixes swap-hygiene2.sh)
  logrotate, install.sh, status.sh
  tests/test_*.py, tests/fixtures/cache-heavy-scope/{memory.stat,memory.swap.current,memory.current}
```

Entry points prepend `/usr/local/lib/memguard` and their own directory to `sys.path` (as HYP-1706's `memguard` CLI does, line 20), so the tree runs uninstalled from the repo.

---

### Task 0: Merge `origin/main` (PR #21 swap-drain, CI) into `memguard-impl`

**Files:** merge only — `modules/memguard/*` (11 files from 919309b), `scripts/ci.sh`, `.github/workflows/ci.yml` arrive; conflicts in `README.md` and `docs/specs/memguard.md` (add/add: main carries HYP-1706's spec revision).

- [ ] **Step 1:** `git merge --no-ff origin/main` (919309b). Resolve `README.md`: keep this branch's text, add main's `memguard swap drain` row (main README:20) to the Tweaks table. Resolve `docs/specs/memguard.md`: keep this branch's file (authority), and replace its § *Swap hygiene* plain-timer bullet (lines 340-343, `swap-drain.timer OnBootSec=15min/OnUnitActiveSec=1h … swapoff -a && swapon -a`) with main's § *Swap hygiene* swap-drain body (main spec 325-440: conditions, watchdog, state file, polkit, CLI); keep *Swap hygiene v2* below it. Nothing else changes.
- [ ] **Step 2:** `cd modules/memguard && python3 -B -m unittest discover -s tests` → the merged HYP-1706 suite passes (`test_swap_drain.py`, `test_cli.py`, `test_polkit.py`); `scripts/ci.sh` exit 0.
- [ ] **Step 3: Commit** is the merge commit: `merge: origin/main (memguard swap-drain HYP-1706 #21, CI #23) into memguard-impl`.

---

### Task 1: Spec touch-ups and CI script

**Files:**
- Modify: `docs/specs/memguard.md:106-123,188-199,223,434,555` and the merged § *Swap hygiene*
- `scripts/ci.sh` arrives with Task 0; verify it runs the module tests (`python3 -B -m unittest discover -s tests` under `modules/memguard`) and add that line if missing.

- [ ] **Step 1: Edit the spec** — each is one hunk:
  1. `[warn]` block (line 106-115): add `swap_blame_gb = 0.5`, `repeat_cooldown_s = 900`, `repeat_delta_gb = 1`, `kill_min_gb = 0.5` with the baseline's comments (mem_sentinel.py 79-87).
  2. Line 113 comment: `(d) SwapFree < 30 % → largest class` → `(d) SwapFree < 30 % → the class holding the most swap (≥ swap_blame_gb)`.
  3. Hook JSON (192-197): `"rss"` → `"footprint"`, `top[].rss` → `top[].anon`; add `"leader": 4242` after `"pids"`; add `"draining": false` after `"machine"` (R4: steer carries drain state) and the sentence `While a swap drain is active the daemon sends no warn hook for growth/fall; a hook that still fires (the (a)/(b) gates) carries "draining": true and its reasons text ends with "swapoff in progress — not a leak".`
  4. Line 188-189: `(default: the desktop notification via the dialog service)` → `(default: `notify-send` with the desktop env borrowed from a user process, as mem-sentinel does)`.
  5. Line 223: `frozen units' `memory.current` is subtracted` → `frozen units' footprint is subtracted`.
  6. At the end of the merged § *Swap hygiene* (before *Swap hygiene v2*) add: `The daemon exposes one seam for the gated drain: `Daemon.swap_drain_trigger(sample) -> bool`, called once per tick after the stage step; it feeds `memguard_swap.DrainTrigger` when that class is importable (ported from 67b165d) and starts `swap-drain.service` through `memguard_swap`'s state-file contract; it returns False when the class is absent. The daemon reads `/run/memguard/swap-drain.json` every tick: an active drain (`active_drain`) marks the sample `draining`.` Also, in *Swap hygiene v2*, replace `Installer: root-fixes/swap-hygiene2.sh` with `Installer: modules/memguard/install.sh (Task 11a); root-fixes/swap-hygiene2.sh was the hand-run original.`
  7. Line 434 row: `memguard-cli.py` → `memguard`; add `memguard_{config,policy,sample,engine,actions,proto}.py → /usr/local/lib/memguard/`; `memguard-test.slice` nothing to install (transient).
  8. Line 555: append `; in this policy format that is a class with `ignore = true`: its pids and cgroups are removed from accounting the same way `protect` removes them from actions.`
- [ ] **Step 2: Run `scripts/ci.sh`.** Expected: `== shellcheck`, `== ruff`, the HYP-1706 tests, exit 0.
- [ ] **Step 3: Commit** `docs(specs): memguard field names, warn cooldown keys, swap-drain seam; add scripts/ci.sh`

---

### Task 2: Config loader (`memguard.toml`)

**Files:**
- Create: `modules/memguard/memguard_config.py`, `modules/memguard/memguard.toml`, `modules/memguard/tests/test_config.py`

**Interfaces:**
- Produces: `DEFAULTS: dict` with sections `daemon`, `warn`, `critical`, `swap` and every key/value of spec lines 99-123 plus the four Task 1 keys; `DEFAULTS["swap"]` **is** `memguard_swap.DEFAULTS` (imported — single source; HYP-1706's `drain_min_used_gb = 4.0`, `drain_headroom_gb = 8.0`, `heavy_*`, `abort_*`, `user`, plus the `trigger*` keys once Task 11 ports them); `load_config(path: str = "/etc/memguard/memguard.toml") -> dict` (missing file → `DEFAULTS`; unknown sections are kept verbatim; `[swap]` is validated by `memguard_swap.load_config` — unknown key → `ConfigError`, because `install.sh` and `swap-drain` reject it anyway; a wrong-typed known key raises `ConfigError(key)`); `merge_overrides(base: dict, user_cfg_toml: str) -> dict` applies `[modules.memguard.config]` of `~/.config/ubuntu-tweaks/config.toml` (same section/key shape); `render(cfg) -> str` TOML text with the `# installed by` header and main's `[swap]` comments (`memguard.toml` from 919309b stays the `[swap]` source text), used by `install.sh` (`python3 memguard_config.py --render FILE [--user-config FILE]`, `--get section.key`).

- [ ] **Step 1: Write failing tests** `tests/test_config.py`:
```python
class Defaults(unittest.TestCase):
    def test_defaults_match_spec(self):
        self.assertEqual(DEFAULTS["warn"]["low_avail_pct"], 25); self.assertEqual(DEFAULTS["critical"]["psi_full_avg10"], 20)
        self.assertEqual(DEFAULTS["warn"]["repeat_cooldown_s"], 900); self.assertEqual(DEFAULTS["daemon"]["interval_s"], 2)
    def test_missing_file_is_defaults(self): self.assertEqual(load_config("/nonexistent"), DEFAULTS)
    def test_wrong_type_raises(self): # critical.avail_pct = "ten" -> ConfigError
    def test_swap_section_validated_by_memguard_swap(self): # [swap] bogus = 1 -> ConfigError (memguard_swap.load_config rejects it); [swap] drain_min_used_gb = 6.0 -> 6.0
    def test_user_override_wins(self): # [modules.memguard.config.critical] avail_pct = 12 -> 12, others default
    def test_render_round_trips(self): self.assertEqual(tomllib.loads(render(cfg)), cfg_without_header)
```
- [ ] **Step 2: Run** `python3 -B -m unittest discover -s tests` from `modules/memguard` → FAIL (ImportError).
- [ ] **Step 3: Implement** `memguard_config.py` and write `memguard.toml` = `render(DEFAULTS)` with the spec's comments.
- [ ] **Step 4: Run tests → PASS. Step 5: Commit** `feat(memguard): config loader with user overrides`

---

### Task 3: Policy loader, merger, class matcher

**Files:**
- Create: `modules/memguard/memguard_policy.py`, `modules/memguard/policy.d/00-protected.toml`, `10-desktop.toml`, `20-docker.toml` (verbatim spec lines 154-174, docker `exec = "/usr/local/libexec/memguard/docker-name"`), `tests/test_policy.py`

**Interfaces:**
- Produces: `@dataclass Match(cgroup: str | None, comm: re.Pattern | None, cmdline: re.Pattern | None, uid: int | None)`; `@dataclass Action(stage: str, do: str, exec: str | None)`; `@dataclass PolicyClass(name, match: Match, display: dict, protect: bool, ignore: bool, actions: list[Action])`; `@dataclass Policy(classes: list[PolicyClass], oomd_pressure_kill: list[str])` with `.cgroup_globs() -> list[str]` (every class `match.cgroup`); `load_policy(dirs: list[str]) -> Policy` (lexical per dir, later dir wins, same `name` replaces; invalid regex / stage not in `warn|high|critical` / do not in `notify|freeze|kill` → `PolicyError(file, reason)`); `@dataclass UnitFacts(cgroup: str | None, comms: list[str], cmdlines: list[str], uid: int | None)`; `classify(policy, facts) -> PolicyClass | None` (protect classes first, then first match in merged order; `None` = not a unit).
- Consumed by Task 4 (enumeration), 5/6 (actions), 8 (reload).

- [ ] **Step 1: Write failing tests** `tests/test_policy.py` (two `TemporaryDirectory`s as system/user dirs):
```python
def test_user_dir_replaces_same_name(self):      # sys 10-desktop.toml name=desktop-app; user 10-desktop.toml same name, actions=[]; -> one class, actions == []
def test_lexical_order_within_dir(self):          # 20-b.toml then 10-a.toml -> classes[0].name == "a"
def test_cgroup_glob_matches_scope(self):         # "user.slice/*/*/app.slice/app-*.scope" matches "user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-firefox-123.scope"
def test_all_given_keys_must_match(self):         # comm matches, uid differs -> None
def test_protect_wins_over_earlier_class(self):   # desktop-app listed first; comm gnome-shell -> class.protect is True
def test_first_match_wins(self):                  # two non-protect classes both match -> the earlier
def test_ignore_class_is_returned_with_ignore_true(self)
def test_bad_file_keeps_previous_policy(self):    # load ok; add file with comm = "(" -> PolicyError raised; caller keeps old object (assert exception type and .file)
def test_shipped_policy_d_loads(self):            # load_policy([repo policy.d]) -> names == ["protected", "desktop-app", "docker"], oomd_pressure_kill == []
```
- [ ] **Step 2: Run → FAIL. Step 3: Implement** `memguard_policy.py`: glob via `fnmatch.fnmatchcase`, `[oomd] pressure_kill` list merged by union.
- [ ] **Step 4: Run → PASS. Step 5: Commit** `feat(memguard): policy.d loader and class matcher`

---

### Task 4: Sampling — meminfo, PSI, cgroup footprint, process trees, rings

**Files:**
- Create: `modules/memguard/memguard_sample.py`, `tests/test_sample.py`, `tests/fixtures/cache-heavy-scope/` (copy of the baseline fixture, 3 files), `tests/fakebox.py` (port of `Box` from `test_mem_sentinel.py` 59-111: fake `/proc` + cgroup tree, `add_proc(pid, ppid, comm, anon, cache=0, swap=0, uid=1000)` also writes `status` with `VmSwap:` kB and `Uid:`, `smaps_rollup` with `Pss:` = anon+cache kB, `cgroup` file; `set_mem(avail, swap_free_pct, swap_total=16 GB)`, `set_psi(full)`, `set_anon(bytes)`, `scope(rel_path)` creates a cgroup dir from the fixture with `cgroup.procs`, `cgroup.freeze`)

**Interfaces:**
- Produces: `GB = 1024**3`; `read_meminfo(proc_root) -> dict[str, int]` (bytes); `read_psi_full_avg10(proc_root) -> float`; `cgroup_footprint(path) -> dict(anon, shmem, swap, cache, footprint)` (baseline 204-220 verbatim); `@dataclass Proc(ppid, comm, anon, cache, swap, uid)`; `proc_snapshot(proc_root, page=None) -> dict[int, Proc]` (statm + `VmSwap` from `status`); `tree_pss(pids, proc_root) -> int` (sum `Pss:` of `smaps_rollup`, falls back to anon when unreadable); `descendants(root, children, stop) -> list[int]`, `ancestors(pid, procs) -> list[int]` (baseline 185-201); `@dataclass Unit(key: str, kind: "cgroup"|"tree", cgroup: str | None, pids: list[int], leader: int, anon, shmem, swap, cache, footprint, uid: int, cls: PolicyClass)`; `@dataclass Machine(total, avail, swap_total, swap_free, psi_full_avg10, fall_gb_per_min, draining: bool, drain: dict | None)`; `class Sampler(cfg, policy, cg_root, proc_root, state_dir="/run/memguard")` with `sample(now) -> Sample(machine, units, procs | None, protected_pids)`, rings (`ring_s`), `fall_rate(now)` with the dead band, and **R1** `swap_total_seen` (max `SwapTotal` since start) + `swapoff_in_progress(meminfo) -> bool` = `SwapFree == 0 and SwapTotal < swap_total_seen` or `memguard_swap.active_drain(read_state(state_dir), wall)` (import guarded; absent module → file check only). While `draining`, the fall ring is keyed on `avail − drain.left_kb·1024` (onspec `mem-sentinel:383-386`) and cleared on each draining↔not transition, so a drain's swap-in never reads as a fall.
- Enumeration: candidate cgroups = `glob.glob` of every `policy.cgroup_globs()` under `cg_root`; an ancestor whose matched descendant exists is dropped (deepest leaf wins); `classify` with facts from `cgroup.procs` comms (`/proc/<pid>/comm`) and uid; `ignore` → skipped; protect → skipped as a unit but its pids go into `protected_pids`. Trees: for classes without `match.cgroup`, scan `/proc` (full snapshot, only when such a class exists), pid matches comm/cmdline/uid and sits in no matched cgroup → `Unit(kind="tree", key=f"pid-{pid}", pids=descendants minus pids already in units)`; `leader` = root pid; for cgroups `leader` = first pid of `cgroup.procs` whose ppid is outside the unit.

- [ ] **Step 1: Write failing tests** `tests/test_sample.py` (baseline cases 122-137 and 299-314 ported, plus the #889 and spec-§553 items):
```python
def test_footprint_from_fixture_excludes_page_cache(self):  # anon 536870912, shmem 2097152, swap 0, footprint 538968064; memory.current > 20 * footprint
def test_swap_counts_toward_footprint(self):                # swap.current = 3 GB -> footprint 536870912 + 2097152 + 3*GB
def test_tree_counts_vmswap_and_pss(self):                  # pid 100 anon 1 GB swap 0.5 GB -> unit.swap == 0.5 GB, footprint == pss + swap
def test_nested_tree_is_not_counted_by_its_parent(self):    # port of baseline 299-314: pids {100,201,202} vs {200,301}
def test_deepest_leaf_wins(self):                           # globs match docker-limited.slice and its child scope -> only the scope is a unit
def test_pid_in_matched_scope_is_not_in_a_tree(self):       # comm-class pid inside app scope -> no "pid-N" unit
def test_protected_pids_are_excluded_and_collected(self)
def test_ignore_class_unit_is_dropped(self)
def test_fall_rate_dead_band(self):                         # avail 36.4 -> 36.6 GB over 60 s -> 0.0; 30 -> 24 GB over 30 s -> 12 GB/min
def test_sampler_marks_draining_from_shrinking_swaptotal(self): # R1(a): set_mem swap_total=16 GB, then swap_total=9 GB, swap_free=0 -> machine.draining True; swap_total back to 16 GB -> False
def test_state_file_drain_marks_draining(self):             # R1(b): swap-drain.json {"draining": {...pid alive, updated now}} -> draining True; stale (updated 40 s ago) -> False
def test_drain_swap_in_is_not_a_fall(self):                 # avail 30 -> 24 GB over 30 s while drain.left_kb drops 6 GB -> fall_rate 0.0
def test_scoped_only_sample_skips_the_proc_scan(self):      # no tree classes -> procs is None (baseline 344-356, first half)
```
- [ ] **Step 2: Run → FAIL. Step 3: Implement** `memguard_sample.py`. **Step 4: Run → PASS.**
- [ ] **Step 5: Commit** `feat(memguard): sampling with cgroup footprint, PSS/VmSwap trees, rings`

---

### Task 5: Heuristics a–f, cooldowns, parity port

**Files:**
- Create: `modules/memguard/memguard_engine.py` (part 1), `tests/test_heuristics.py`

**Interfaces:**
- Produces: `unit_reasons(units: dict[str, Unit], growths: dict[str, int], machine: Machine, warn: dict) -> dict[str, list[str]]` (port of `session_reasons` 231-273 with config dict instead of `CONFIG`; reason strings keep the `(a)`…`(e)` prefixes and wording; **R1:** when `machine.draining`, (c) and (d) are skipped, growth-based (b)/(e) are skipped, and every remaining reason list gets the trailing string `"swapoff in progress — not a leak"`); `steer_text(reasons, draining) -> str` (the human line used by `notify-send`/payload; mentions the drain when `draining`); `heavy_children(unit, procs, protected_pids: set[int], n=3) -> list[tuple[int, str, int]]` (excludes `unit.leader`, its ancestors, protected pids); `high_keys(units, machine, warn) -> set[str]` (footprint ≥ `class_max_gb` GB and avail < `low_avail_pct`); `is_critical(machine, critical) -> bool`; `class Cooldown(warn)` with `nth(key, codes: tuple[str, ...], footprint: int, recipient, now) -> int | None` (None = hold; first call 1; implements lines 513-529: `notify_cooldown_s`, identical codes + |Δfootprint| < `repeat_delta_gb` GB held `repeat_cooldown_s`; recipient change resets), `expire(live_keys, reason_keys, now)` (lines 475-478), `codes(reasons) -> tuple`.

- [ ] **Step 1: Write failing tests** `tests/test_heuristics.py`. Parity table — every baseline case has a row; "n/a" cases are omp-discovery behaviors that memguard replaces with exec hooks, their intent is pinned by the test named:

| baseline (`test_mem_sentinel.py`) | memguard test |
|---|---|
| 122 footprint fixture | Task 4 |
| 133 swap toward footprint | Task 4 |
| 139 cache-heavy, avail 21.6/46, 30 min | `test_cache_heavy_unit_with_high_avail_never_warns` (Task 8 `Daemon.tick` 900 ticks → no hook runs, no critical) |
| 149 no steer when flat, large anon | `test_gate_closed_when_avail_high_and_flat` |
| 159 session_reasons gate | `test_unit_reasons_gate` (same four asserts, `TOTAL = 46*GB`) |
| 176 low avail names heavy child | `test_low_avail_payload_names_heavy_child_not_leader` (Task 7: `top[0].pid == 201`, leader 100 and launcher 90 absent, `reasons[0].startswith("(a) avail 15% < 25%")`) |
| 197 no pid when only root heavy | `test_top_is_empty_when_only_leader_is_heavy` (`heavy_children` → `[]`) |
| 208 (d) blames swap holder | `test_swap_reason_blames_the_unit_holding_swap` (big 9 GB/0 swap, swapper 2 GB/1.5 GB; tiny 0.1 GB → no (d)) |
| 221 counter resets after quiet | `test_counter_resets_after_repeat_cooldown` (Cooldown: nth 1, quiet 910 s, nth 1 again) |
| 237 heavy_children excludes root+ancestors | `test_heavy_children_excludes_leader_and_ancestors` (→ `[201, 202]`) |
| 244 identical repeats rate-limited | `test_identical_repeats_are_held` (1 at t=0; 1 at 901; 11 GB at 901+181 → 3) |
| 260 flat repeat not "still growing" | `test_payload_nth_2_without_growth` (Task 7: `growth_30s == 0`, `nth == 2`) |
| 270 critical near earlyoom | `test_critical_at_8_pct_avail` (`is_critical` True at avail 0.08·total) |
| 278 PSI thrash with headroom | `test_critical_on_psi_35_with_headroom` (True; `unit_reasons` == {}) |
| 286 failed discovery keeps map | `test_display_exec_failure_keeps_cached_name` (Task 7) |
| 299 nested legacy tree | Task 4 |
| 316 hung discovery never blocks tick | `test_hung_hook_never_blocks_a_tick` (Task 7: runner thread blocked 10 s, `notify()` returns < 0.5 s) |
| 344 proc scan only when needed | Task 4 + `test_proc_scan_runs_only_when_a_payload_needs_it` (Task 8) |
| 359 first delivery not held by undeliverable tick | `test_recipient_change_resets_cooldown` (nth(key, codes, fp, recipient=None) then recipient=(key,100) → 1) |
| 375 new session same pid | same test, second half: recipient (key,100) → (key,100,'b') resets to 1 |
| 388 no delivery without session id | `test_notify_exec_nonzero_is_no_channel` (Task 7: rc 1 → `NotifyResult.channel is False`) |
| 399 outermost omp | `test_leader_is_the_pid_whose_parent_is_outside` (Task 4 `Unit.leader`, nested omp pid 50 under 100 → 100) |
| 413 outermost never nested | covered by the same: ancestor walk uses the unit's pid set, not `/proc` chain breaks |

Plus Review Focus 3: `test_no_swap_device_never_fires_d` (`swap_total = 0`, avail 15 % → no `(d)`, no exception), and `test_c_needs_grower_and_headroom_below_50` (fall 8 GB/min, avail 60 % → {}; avail 40 % and growth 1.5 GB → `(c)`).

Plus **R1** (Review Focus 6): `test_swapoff_in_progress_suppresses_fall_and_d` (machine `draining=True`, `swap_free=0`, `swap_total=9 GB`, fall 8 GB/min, avail 20 % → no `(c)`, no `(d)`; `(a)` may stay); `test_swapoff_detected_from_shrinking_swaptotal` (engine-level: `Machine` built from two meminfo samples 16 GB → 9 GB with `SwapFree=0` → `draining` True and reasons carry `"swapoff in progress — not a leak"`; a `SwapTotal` that *grows* back → not draining); `test_steer_text_mentions_drain_when_draining` (`steer_text([...], draining=True)` contains `swapoff in progress — not a leak`; `draining=False` does not).
- [ ] **Step 2: Run → FAIL. Step 3: Implement** the functions above in `memguard_engine.py`. **Step 4: Run → PASS.**
- [ ] **Step 5: Commit** `feat(memguard): heuristics a-f and cooldowns, parity with mem-sentinel #888`

---

### Task 6: Stage machine and frozen set

**Files:**
- Modify: `modules/memguard/memguard_engine.py` (part 2)
- Create: `tests/test_stages.py`

**Interfaces:**
- Produces: `@dataclass Frozen(key, cgroup: str | None, pids: list[int], cls: str, bytes: int, since: float, reason: str)`; `@dataclass Event(kind: "freeze"|"thaw"|"critical"|"recovered"|"countdown"|"cancel", key: str | None, remaining: float | None, reason: str)`; `class Stages(critical: dict, interval_s: float, state_path="/run/memguard/frozen.json")` with `frozen: dict[str, Frozen]`, `countdown_until: float | None`, `load() -> list[Frozen]` (re-apply list on restart; entries whose cgroup/pids no longer exist are dropped and returned separately in `load().stale`), `save()` (atomic rename), `freeze_set(units, machine, reasons: dict[str, list[str]]) -> list[str]` (**R4:** non-protected, non-frozen; candidates ordered culprits-first — units with a live reason this tick, largest of those first — then the rest largest-first; take until `projected_avail_pct(machine, chosen) >= freeze_until_avail_pct`; `projected = (avail + Σ footprint(frozen ∪ chosen)) / total`; `Frozen.reason` = the unit's first reason string, or `"largest"` for fallback picks), `step(now, machine, units, reasons) -> list[Event]` (critical → freeze events for `freeze_set` + `critical` event once per `cooldown_s`; avail ≥ `freeze_until_avail_pct` for one full tick with frozen ≠ ∅ → `recovered` + countdown start; countdown expiry → `thaw` events smallest-first (largest-last); critical during countdown → `cancel`; `cancel_countdown()`; `resume(key) -> Frozen | None`; `resume_all()`; `prune(live_keys)` drops exited units with a `thaw` event of reason `"exited"`).
- Consumed by Task 8.

- [ ] **Step 1: Write failing tests** `tests/test_stages.py` (`TOTAL = 48*GB`, `critical = DEFAULTS["critical"]`, units a 9 GB, b 5 GB, c 2 GB, p 7 GB protected):
```python
def test_freeze_largest_first_until_projected_30_pct(self):  # avail 3 GB (6%): freeze_set == ["a","b"] (3+9+5 = 17 GB = 35% >= 30; a alone 25%)
def test_freeze_prefers_unit_with_live_reason_over_largest(self):  # R4: avail 3 GB; reasons {"c": ["(b) grew ..."]} (c = 2 GB) -> freeze_set starts with "c" (culprit), then "a" to reach 30 %; Frozen["c"].reason startswith "(b)", Frozen["a"].reason == "largest"
def test_culprit_alone_suffices_no_largest_added(self):            # R4: avail 12 GB; reasons {"b": [...]} -> freeze_set == ["b"] (12+5 = 17 GB = 35 %), "a" untouched
def test_protected_never_in_freeze_set(self)
def test_recovered_needs_one_full_tick_then_countdown_30(self):  # tick avail 20 GB -> no event; next tick -> Event recovered, countdown_until == now + 30
def test_countdown_expiry_thaws_largest_last(self):               # thaw order ["b","a"]
def test_critical_during_countdown_cancels(self):                 # events contain cancel, countdown_until is None, frozen unchanged
def test_cancel_countdown_keeps_frozen_until_resume(self)
def test_resume_unknown_returns_none(self)
def test_frozen_json_round_trip_and_stale_entries(self):          # save; new Stages.load() -> same keys; cgroup dir removed -> in stale, not in frozen
def test_frozen_unit_that_exited_is_dropped(self):                # prune({"b"}) -> thaw event key "a" reason "exited", frozen == {"b"}
def test_freeze_set_cannot_reach_target_logs_once(self):          # only protected left: step returns [] on the 2nd critical tick, one Event reason "cannot reach 30 %"
def test_critical_event_rate_limited_by_cooldown_s(self):         # 180 s
```
- [ ] **Step 2: Run → FAIL. Step 3: Implement. Step 4: Run → PASS.**
- [ ] **Step 5: Commit** `feat(memguard): stage machine with persisted frozen set and countdown`

---

### Task 7: Actions — freeze/thaw/kill, hook runner, hook JSON, display resolvers

**Files:**
- Create: `modules/memguard/memguard_actions.py`, `modules/memguard/docker-name`, `tests/test_actions.py`, `tests/fixtures/applications/{org.gnome.Nautilus,firefox}.desktop`

**Interfaces:**
- Produces: `class Cgroup(cg_root)` with `freeze(unit)`, `thaw(unit)`, `kill(unit, procs) -> list[int]` — cgroups write `1`/`0` to `cgroup.freeze`; **R4 kill:** `kill` signals `SIGKILL` to the unit's heaviest non-leader, non-protected pid (`heavy_children(unit, procs, protected)[0]`, a literal pid from `cgroup.procs`/the `Proc` snapshot — **R5**) and returns `[pid]`; it writes `1` to `cgroup.kill` only when the unit has **no** leader and no protected pid (an orphan scope) and then returns the full pid list; a unit whose only heavy pid is the leader gets no signal and `kill` returns `[]` (the dialog/CLI report `nothing to kill below the leader`); trees never use `cgroup.kill`; freeze/thaw of trees `SIGSTOP`/`SIGCONT` every pid (`ProcessLookupError` ignored); `ProtectedUnit` raised when `unit.cls.protect`; `user_argv(uid, argv, extra_env=None) -> list[str]` (`runuser -u <pw_name> -- env PATH=<home>/.local/bin:<home>/.bun/bin:/usr/local/bin:/usr/bin:/bin HOME=<home> …`, baseline 329-332, uid → `pwd`); `find_desktop_env(uid, proc_root) -> dict` (baseline 564-587); `class Runner(log, timeout_s=40, cap=4096)` with `run_bg(argv, what, stdin: bytes | None, uid, on_done: Callable[[RunResult], None])` (thread; `RunResult(rc, out: str)` with `out` = stdout⧺stderr truncated to `cap` bytes + `"…[truncated]"`); `hook_payload(stage, unit, growth, top, machine, reasons, nth) -> dict` (keys exactly spec 192-197 after Task 1 — **14 keys**: `schema 1, stage, class, unit, cgroup, pids, leader, footprint, growth_30s, top[{pid, comm, anon}] (top-3, R4), machine{total, avail, fall_per_min, swap_free_pct, psi_full_avg10}, draining (R4/R1), reasons (text via steer_text), nth`); `@dataclass NotifyResult(rc, channel: bool, out)`; `notify(unit, payload, action: Action, runner, desktop_env) -> None` with `on_done` writing the result to the log and to `Notifier.results[key]` (exec None → `notify-send -u normal -a memguard <name> <steer_text>` with the borrowed env, channel = rc == 0); display: `resolve_display(unit, cache, runner, desktop_dirs) -> dict(name, detail, icon)` — builtin `desktop-app` (scope name → app id via regexes `app-gnome-(.+)-\d+\.scope`, `app-flatpak-(.+)-\d+\.scope`, `snap\.([^.]+)\.`; `Name=`/`Icon=` from `<id>.desktop` in `desktop_dirs`, fallback id), `cgroup-name`, `exec` (unit JSON on stdin, 2 s timeout, cached 15 s per key, failure keeps the cached value); `docker-name` script: reads the unit JSON, `docker inspect --format '{{.Name}} {{.Config.Image}}' <id>` where id = the scope name's `docker-<id>.scope`, prints `{"name": "Docker: <name>", "detail": "container <id12>", "icon": "docker"}`.

- [ ] **Step 1: Write failing tests** `tests/test_actions.py`:
```python
def test_freeze_writes_cgroup_freeze_1_and_thaw_0(self)
def test_kill_targets_heaviest_non_leader_child_first(self):  # R4: scope pids {100 leader, 201 bun 6 GB, 202 node 1 GB} -> os.kill calls == [(201, SIGKILL)], cgroup.kill untouched, returns [201]
def test_kill_uses_cgroup_kill_only_for_leaderless_scope(self)  # R4: scope with no leader pid (all ppids inside) and no protected pid -> cgroup.kill == "1"
def test_kill_never_signals_protected_or_leader(self)         # R4/R5: only heavy pid is the leader -> no os.kill call, returns []
def test_no_pid_comes_from_a_pattern(self):                   # R5: source scan of memguard_actions.py/memguard_engine.py/memguard.py: no "pgrep", "pkill", "killall", "pstree", "$("; every os.kill call site's pid argument names a variable traced to cgroup.procs / Proc (assert on the literal list of call sites)
def test_tree_freeze_sends_sigstop_to_every_pid(self):      # os.kill patched; calls == [(100, SIGSTOP), (201, SIGSTOP)]
def test_protected_unit_raises(self)
def test_hook_payload_schema_1_fields(self):                # set(payload) == the 14 keys listed in Interfaces; payload["top"][0] == {"pid": 201, "comm": "bun", "anon": 6*GB}; len(top) <= 3; payload["draining"] is False
def test_payload_carries_concrete_numbers(self):            # R4: footprint == unit.footprint, growth_30s == growth, machine["avail"] == machine.avail, top pids present
def test_payload_draining_true_marks_text(self):            # R4/R1: machine.draining -> payload["draining"] True and payload["reasons"] text ends with "swapoff in progress — not a leak"
def test_low_avail_payload_names_heavy_child_not_leader(self)   # parity 176
def test_payload_nth_2_without_growth(self)                 # parity 260
def test_runner_caps_output_at_4096(self):                  # argv prints 10000 bytes -> len(out) <= 4096 + len("…[truncated]")
def test_hung_hook_never_blocks_a_tick(self)                # parity 316
def test_notify_exec_nonzero_is_no_channel(self)            # parity 388
def test_user_argv_runs_as_unit_user_with_path_home(self)
def test_desktop_app_resolver_reads_name_and_icon(self):    # app-gnome-org.gnome.Nautilus-4242.scope -> name "Files", icon "org.gnome.Nautilus"
def test_flatpak_and_snap_ids(self)
def test_display_exec_failure_keeps_cached_name(self)       # parity 286
def test_display_exec_cached_15s(self)                      # two resolves within 15 s -> one run
```
- [ ] **Step 2: Run → FAIL. Step 3: Implement** `memguard_actions.py`, `docker-name` (python, stdlib). **Step 4: Run → PASS.**
- [ ] **Step 5: Commit** `feat(memguard): freeze/kill actions, bounded hook runner, hook JSON schema 1, display resolvers`

---

### Task 8: Daemon — tick, log writer, sd_notify, reload, socket server

**Files:**
- Create: `modules/memguard/memguard.py`, `modules/memguard/memguard_proto.py`, `tests/test_daemon.py`, `tests/test_proto.py`

**Interfaces:**
- Produces (`memguard_proto.py`, shared with CLI/dialog): `SOCK = "/run/memguard/sock"`; `request(req: dict, sock=SOCK, timeout=5) -> dict` (one line out, one line in; `ConnectionError` on unreachable); `events(sock=SOCK) -> Iterator[dict]` (sends `{"req": "subscribe"}`, yields every line); `unit_line(u: dict) -> str` (`"<name> — <detail>  <X.X GB>  <class> <stage>"`, shared by CLI `status` and the dialog's accessibility text).
- Produces (`memguard.py`): `class Log(path)` — `__call__(msg, prio=LOG_INFO)` enqueues; writer thread writes line + `fdatasync` + `syslog`; `close()` drains; `class SdNotify` copied verbatim from branch `memguard-swap-drain` `modules/memguard/mem-sentinel` 558-576; `class Server(path, group="memguard", handler: Callable[[dict], dict], subscribers: set)` — thread per client, NDJSON, `broadcast(event: dict)`, bad JSON → `{"ok": false, "error": "bad request"}` and the client stays connected; `class Daemon(cfg, policy_dirs, cg_root="/sys/fs/cgroup", proc_root="/proc", log=None, runner=None, cgroup=None, server=None, state_dir="/run/memguard")` with `tick(now=None)` (sample → `unit_reasons` → for each key with reasons and `Cooldown.nth` → `warn` actions; `high_keys` → `high` actions **on the unit whose reason fired (R4)**; a `high` unit whose notify `channel` is False → `freeze` same tick (spec 565-567); `Stages.step(…, reasons)` → apply `freeze`/`thaw` via `Cgroup`, log, `broadcast`; `critical` event → `logger -p user.crit -t memguard`, `notify-send -u critical` when `subscribers` is empty; a `critical`-stage `kill` action → `Cgroup.kill(unit, procs)` (culprit's heaviest child, R4); heartbeat status line every `heartbeat_s` (includes `draining`); `swap_drain_trigger(sample)` seam; `state() -> dict` (the `state` event body: `stage, machine{…, draining}, countdown_remaining, units[{key, class, display, bytes, frozen, stage, reasons}]`); `handle(req) -> dict` (`status` → state; `resume <unit>`/`resume-all`/`kill <unit>`/`cancel-countdown`/`test`; unknown unit → `{"ok": false, "error": "unknown unit"}`); `reload()` (re-`load_policy`, `PolicyError` → log, keep old); `run()` (`mlockall` via baseline 619-626, `Stages.load()` re-applies freezes, SIGHUP → reload flag, inotify via `ctypes` `inotify_init1`/`inotify_add_watch` on both policy dirs polled non-blocking each tick, `READY=1` after first tick, `WATCHDOG=1` per tick, `time.sleep(max(0.2, interval_s - elapsed))`); `test` request: `systemd-run --scope --unit memguard-test-<epoch> --slice memguard-test.slice python3 -c 'import time; b = bytearray(64 << 20); time.sleep(600)'`, then the new scope is sampled with a synthetic class `test` and frozen (reason `"memguard test"`), reply `{"ok": true, "unit": key}`.
- **Daemon ↔ drain contract (R2):** `swap_drain_trigger(self, sample) -> bool`: `self.drain_trigger = memguard_swap.DrainTrigger(cfg["swap"])` when `memguard_swap` exports it (Task 11 ports it), else `None` → returns False. Per tick: builds `memguard_swap.Snapshot` from the meminfo/PSI already read (kB), calls `trigger.update(now, wall, snap, fall_gb_per_min, state, sample.machine.draining)`; a non-None `why` → log `swap-drain trigger: <why>` and `systemctl start --no-block swap-drain.service` via the `Runner` (root; never `swapoff` directly), return True. The daemon never writes `swap-drain.json`; it reads it through `memguard_swap.read_state`/`active_drain` in the `Sampler` (Task 4).
- **Kill needs pids (ledger #9):** a `critical` `kill` on a cgroup unit may arrive while the full `/proc` scan is off (no tree class); the daemon then reads `proc_snapshot` for that unit's `cgroup.procs` pids only (scoped, never the whole `/proc`) before `Cgroup.kill(unit, procs)`.

- [ ] **Step 1: Write failing tests** `tests/test_proto.py` (fake server on a tmp socket: `request` round-trip, `events` yields two lines, unreachable → `ConnectionError`) and `tests/test_daemon.py` (fakebox + fake `Runner` recording argv/stdin, fake `Cgroup` recording calls, in-memory `Server`):
```python
def test_cache_heavy_unit_with_high_avail_never_warns(self)       # parity 139: 900 ticks, runner.calls == [], no critical
def test_gate_closed_when_avail_high_and_flat(self)                # parity 149
def test_proc_scan_runs_only_when_a_payload_needs_it(self)         # parity 344
def test_warn_runs_class_notify_exec_as_unit_uid_with_schema_1(self)   # argv[:3] == ["runuser","-u",<unit user>], json.loads(stdin)["schema"] == 1
def test_high_with_no_channel_freezes_same_tick(self)              # runner returns rc 1 -> cgroup.calls == [("freeze", key)]
def test_critical_freezes_and_broadcasts_frozen_event(self)        # events kinds ["frozen", "state"]; logger -p user.crit in runner.calls
def test_critical_without_subscribers_sends_notify_send(self)
def test_resume_thaws_even_below_30_pct_and_may_refreeze(self)
def test_reload_bad_policy_keeps_old(self)
def test_garbage_client_does_not_stop_server(self)                 # Review Focus 4: send b"{{{\n", then b'{"req":"status"}\n' -> ok true
def test_log_writer_is_off_the_sampling_thread(self):              # Log with fdatasync patched to record threading.current_thread() != main
def test_frozen_set_reapplied_on_start(self)                       # frozen.json with key -> run() start path calls cgroup.freeze before first tick
def test_watchdog_ping_per_tick_and_ready_after_first(self):       # SdNotify stub: calls == ["READY=1","WATCHDOG=1","WATCHDOG=1"] after 2 ticks
def test_swap_drain_trigger_starts_unit_when_conditions_hold(self)   # R2: fake DrainTrigger returning "why" -> runner.calls has ["systemctl","start","--no-block","swap-drain.service"]; returns True; absent DrainTrigger -> False, no call
def test_tick_while_draining_sends_no_growth_warn(self)                # R1: swap-drain.json active + unit grows 2 GB in 30 s at avail 20 % -> runner.calls == [] ; same without drain -> one warn with "(b)"
def test_critical_kill_action_hits_culprit_child_only(self)            # R4: policy class with stage critical do kill; culprit c has reason, a is larger -> os.kill (c's heaviest child, SIGKILL) only; a never signalled
```
- [ ] **Step 2: Run → FAIL. Step 3: Implement** `memguard_proto.py`, `memguard.py`. **Step 4: Run → PASS.**
- [ ] **Step 5: Commit** `feat(memguard): daemon loop, async log writer, sd_notify watchdog, socket server`

---

### Task 9: CLI `memguard`

**Files:**
- Modify: `modules/memguard/memguard` (main's HYP-1706 CLI: keep its `swap-drain` subparser, `lock_held`, exit codes 10/11/12 and docstring section; add the daemon subcommands), `tests/test_cli.py` (keep every existing `SwapDrainCommand` test; add the class below)

**Interfaces:**
- Consumes: `memguard_proto.request`, `unit_line`.
- Produces: `main(argv=None) -> int`; subparsers `status`, `frozen`, `resume <unit>|all`, `kill <unit>`, `test` added beside the existing `swap-drain`; `--sock PATH` hidden option for tests. Output: `status` = one machine line `avail X.X GB (NN%)  swap free NN%  psi full10 N.N  fall N.N GB/min  stage <stage>[  swapoff in progress]` then `unit_line` rows ranked by bytes; `frozen` = rows with `age Ns` and `countdown Ns` when running; `kill` prints the pid(s) the daemon signalled or `nothing to kill below the leader`; exit 0; `ConnectionError` → stderr `memguard: daemon unreachable at /run/memguard/sock (is memguard.service active? are you in group memguard?)`, exit 1; reply `error == "unknown unit"` → exit 2. The `swap-drain` subcommand's codes (0/1/2/10/11/12) are unchanged.

- [ ] **Step 1: Write failing tests** `tests/test_cli.py` with a fake daemon thread on a tmp socket replying canned state:
```python
def test_status_prints_machine_line_and_ranked_units(self)
def test_frozen_lists_age_and_countdown(self)
def test_resume_all_sends_resume_all(self)       # fake daemon received {"req": "resume-all"}
def test_kill_unknown_unit_exits_2(self)
def test_unreachable_exits_1(self)
def test_test_prints_the_synthetic_unit(self)    # reply {"ok": true, "unit": "memguard-test.slice/memguard-test-1.scope"} -> stdout contains it, exit 0
def test_status_marks_swapoff_in_progress(self)  # R1: state.machine.draining true -> machine line ends with "swapoff in progress"
def test_swap_drain_subcommand_still_works(self) # R2: the pre-existing SwapDrainCommand tests pass unchanged after the parser grows
```
- [ ] **Step 2: Run → FAIL. Step 3: Implement. Step 4: Run → PASS; also `ruff check memguard`.**
- [ ] **Step 5: Commit** `feat(memguard): user CLI status/frozen/resume/kill/test`

---

### Task 10: Dialog (GTK4 + libadwaita user service)

**Files:**
- Create: `modules/memguard/memguard-dialog.py`, `modules/memguard/memguard-dialog.service`, `tests/test_dialog_model.py`

**Interfaces:**
- Consumes: `memguard_proto.events`, `request`, `memguard_config.load_config` (for `resume_countdown_s` display).
- Produces: `class DialogModel` (pure, no GTK): `apply(event: dict) -> None` for `state|frozen|thawed|countdown`; `rows -> list[Row(key, name, detail, icon, bytes, frozen_since)]` largest first, frozen only; `free_fraction -> float`, `free_text -> "7.9 GB of 48 GB"`, `countdown -> float | None`, `visible -> bool` (rows non-empty); `class DialogWindow(Adw.Window)` built from the model: title `Your system has run out of memory`, subtitle verbatim spec 261-262, one `Adw.ActionRow` per row with icon, `name — detail`, `X.X GB`, buttons `Quit` (`request({"req": "kill", "unit": key})`) and `Resume`; footer `Gtk.LevelBar` + `free_text`, `auto-resume in N s` label, buttons `Cancel countdown`, `Resume all`; `set_urgency_hint`-equivalent via `Gtk.Window.present()` on each `frozen` event; closes when `visible` becomes False; reconnects to the socket with 2 s backoff. `memguard-dialog.service`: `[Unit] Description=memguard dialog`, `After=graphical-session.target`, `PartOf=graphical-session.target`; `[Service] ExecStart=/usr/local/libexec/memguard/dialog`, `Restart=on-failure`; `[Install] WantedBy=graphical-session.target`.

- [ ] **Step 1: Write failing tests** `tests/test_dialog_model.py` (no GTK import; fake daemon thread for the protocol cases):
```python
def test_state_event_builds_rows_largest_first_frozen_only(self)
def test_frozen_event_adds_row_and_sets_visible(self)
def test_thawed_event_removes_row_and_hides_when_empty(self)
def test_countdown_event_sets_remaining(self)        # {"event": "countdown", "remaining": 27} -> 27
def test_free_text_and_fraction(self)                # avail 7.9 GB total 48 GB -> "7.9 GB of 48 GB", 0.1646
def test_cancel_countdown_and_resume_over_fake_daemon(self)   # fake daemon records {"req":"cancel-countdown"}, {"req":"resume","unit":"k"}
```
- [ ] **Step 2: Run → FAIL. Step 3: Implement** model + window (`gi.require_version("Gtk", "4.0")`, `("Adw", "1")`; GTK imported only in `main()`), unit file. **Step 4: Run → PASS**; manual smoke: `python3 memguard-dialog.py --sock /tmp/fake` against `tests/fake_daemon.py` shows the window.
- [ ] **Step 5: Commit** `feat(memguard): GTK4/libadwaita out-of-memory dialog as a user service`

---

### Task 11: Units, kill layers, swap-drain reuse (R2), installer, status, migration

**Files:**
- Create: `modules/memguard/module.toml` (spec 417-426 verbatim), `memguard.service`, `earlyoom.default`, `oomd/-.slice.conf`, `oomd/oomd.conf`, `docker-limited.slice`, `92-memguard.sysctl.conf`, `logrotate`, `status.sh`, `tests/test_install.py`
- Modify (from main PR #21, merged in Task 0): `install.sh` (grows from its 12-112 structure into the full module installer), `memguard_swap.py` (port `DrainTrigger`), `memguard.toml` (`[swap] trigger*` keys), `tests/test_swap_drain.py` (DrainTrigger cases). Keep unchanged: `swap-drain`, `swap-drain.service`, `swap-drain.timer` (10 min, gated), `50-memguard-swap-drain.rules`, `.gitignore`.
- Modify: `install.sh` (repo root): add `--system <module>` → `sudo modules/<module>/install.sh "$@"` (spec 428-430)

**Contents pinned by the spec:**
- `memguard.service`: Global Constraints unit line; `ExecStart=/usr/bin/python3 -u /usr/local/sbin/memguard`; `RuntimeDirectory=memguard`, `RuntimeDirectoryMode=0750`; `Environment=PYTHONUNBUFFERED=1`; `StandardOutput=null`, `StandardError=journal`; `[Install] WantedBy=multi-user.target`.
- `earlyoom.default`: `EARLYOOM_ARGS="-m 4 -s 10 -r 60 -n --prefer '(^|/)(pytest|python3?|node|bun|cc1plus|chrome|chromium|WebKitWebProcess)$' --avoid '(^|/)(gnome-shell|pipewire|wireplumber|sshd|tailscaled|systemd.*|dbus-.*|Xwayland|ptyxis|memguard.*)$'"` (the `00-protected.toml` comm list).
- `oomd/-.slice.conf`: `[Slice] ManagedOOMSwap=kill`; `oomd/oomd.conf`: `[OOM] SwapUsedLimit=80%`, `DefaultMemoryPressureDurationSec=10s`; per-slice `[oomd] pressure_kill` entries → `/etc/systemd/system/<slice>.d/90-memguard.conf` `ManagedOOMMemoryPressure=kill`.
- `docker-limited.slice`: `[Slice] MemoryAccounting=yes MemoryHigh=6G MemoryMax=8G MemorySwapMax=1G`; installer merges `"cgroup-parent": "docker-limited.slice"` into `/etc/docker/daemon.json` with `python3 -c json` keeping other keys; never restarts docker; `status.sh` prints `docker: restart pending` when the running daemon's `docker info --format '{{.CgroupDriver}} {{.Containers}}'` shows containers outside the slice.
- `92-memguard.sysctl.conf`: `vm.swappiness = 10`, `vm.vfs_cache_pressure = 100`.
- **swap-drain (R2) — reuse, never a plain timer.** The drain is PR #21's `swap-drain` (python, gated: `min_used`/`headroom`/`psi`/`fall`/`cooldown`/`heavy-lock`/`heavy-run`, watchdog abort, state file `/run/memguard/swap-drain.json`) with its own `swap-drain.timer` (`OnBootSec=10min`, `OnUnitActiveSec=10min`) and `swap-drain.service` (`SuccessExitStatus=10 11 12`, `TimeoutStopSec=90`). No `swapoff -a && swapon -a` anywhere in the module (`grep -rn 'swapoff -a' modules/memguard` → nothing). Port steps from `memguard-swap-drain-onspec@67b165d` — each one a verified presence or a cherry-picked hunk, never a branch merge: (p1) **swapon retry**: `swap-drain` `SWAPON_TRIES, SWAPON_RETRY_S = 5, 2.0`, `SWAPON_TIMEOUT_S = 8`, the `for attempt in range(1, SWAPON_TRIES + 1)` loop in `Drain.drain_device` and `--swapon-retry-s` — **already on main** `swap-drain:29-31,217-233,326`; verify `test_swapon_failure_is_retried` passes, no edit. (p2) **heartbeat**: `self.save(updated=time.time(), left_kb=0)` before each swapon attempt so `active_drain` (`STALE_S = 30`) never calls a recovering drain dead — **already on main** `swap-drain:219-220`; verify, no edit. (p3) **non-intrusive CLI lock probe**: `memguard` `lock_held(path, proc_locks="/proc/locks")` reading `/proc/locks` instead of taking the flock, exit 11 `drain already in progress (lock held)` — **already on main** `memguard:37-65`, test `test_deciding_drain_lock_held_is_reported_without_starting_another`; verify, no edit. (p4) **`DrainTrigger`** (the only non-sentinel code missing on main): copy `class DrainTrigger` (67b165d `memguard_swap.py:260-290`: `update(now, wall, snap, fall_gb_per_min, state, draining) -> str | None`, stable-window `trigger_stable_s`, rate limit `trigger_retry_min`, off while `draining`) and the three `DEFAULTS` keys `trigger = True`, `trigger_stable_s = 300`, `trigger_retry_min = 10` with their `memguard.toml` comments (67b165d `memguard.toml:28-31`); do **not** copy the docstring's sentinel wording or anything from `mem-sentinel`/`mem-sentinel.service`/`test_sentinel.py`. Tests (port from 67b165d `test_swap_drain.py` the `DrainTrigger` cases only): `test_trigger_fires_after_stable_window`, `test_trigger_resets_on_skip_or_drain`, `test_trigger_rate_limited`. The daemon's seam (Task 8) is the only caller.
- **Legacy removal (R2):** the hand-installed `/usr/local/sbin/swap-drain` and `/etc/systemd/system/swap-drain.timer` from `root-fixes/mem-guard.sh` (first line contains `installed by mem-guard.sh`) are *removed*, not overwritten in place: `install.sh` step (0) — for each of the two paths, if the file exists and `head -1` matches `installed by mem-guard.sh`: `systemctl disable --now swap-drain.timer`, `rm -f` both, log `- <path> (legacy mem-guard.sh)`, `daemon-reload`; a legacy `swap-drain.service` with that header is removed the same way. Only then does the files table install PR #21's versions and `systemctl enable --now swap-drain.timer`. `status.sh` fails (exit 3, `~ legacy swap-drain`) when any installed `swap-drain*` still carries the old header.
- `logrotate`: `/var/log/memguard/*.log { daily rotate 7 compress missingok notifempty copytruncate }`.
- `install.sh` (grows main's PR #21 `install.sh` 12-112: `files=( "src:dst:mode" … )`, render dir, `cmp -s` + mode diff, `+`/`~` lines, `--dry-run` exit 3 pending / 0 none, root check, the `@USER@` polkit render and the `memguard_swap.load_config` pre-check stay): steps in order — (0) legacy removal above; (1) `getent group memguard || groupadd --system memguard; usermod -aG memguard "${SUDO_USER}"`; (2) render `memguard.toml` with `merge_overrides` from `/home/$SUDO_USER/.config/ubuntu-tweaks/config.toml`; (3) install the files table (libs 644 to `/usr/local/lib/memguard/` incl. `memguard_swap.py`, scripts 755 incl. `swap-drain`, `tmp-reaper`, units 644 incl. `swap-drain.{service,timer}`, `tmp-reaper.{service,timer}`, polkit rule 644, `policy.d` 644, user unit to `/etc/systemd/user/`, sysctl `92-memguard.conf` and `93-memguard-reclaim.conf`); (4) renames: `/etc/sysctl.d/92-mem-guard.conf` → `92-memguard.conf`, `/etc/systemd/system/-.slice.d/90-oomd-swap.conf` → `90-memguard.conf`, `/etc/systemd/oomd.conf.d/90-mem-guard.conf` → `90-memguard.conf`, `/var/log/hang-probe/sentinel.log` → `/var/log/memguard/sentinel.log` (each `mv -n` when source exists and target not); (5) `sysctl --system`, `systemctl daemon-reload`, `systemctl restart systemd-oomd earlyoom`, `systemctl enable --now swap-drain.timer tmp-reaper.timer memguard.service` (a rewritten `swap-drain.timer` is restarted so the 10-min schedule applies), `systemctl --global enable memguard-dialog.service`, `runuser -u $SUDO_USER -- systemctl --user start memguard-dialog.service || true`; (6) migration gate: poll up to 60 s for `systemctl show -p StatusText,ActiveState memguard` = `active` and `/run/memguard/sock` present and `runuser -u $SUDO_USER -- memguard status` exit 0 → then `systemctl disable --now mem-sentinel.service; rm -f /etc/systemd/system/mem-sentinel.service /usr/local/sbin/mem-sentinel; systemctl daemon-reload`; otherwise print `memguard not healthy; mem-sentinel kept` and exit 1; (7) remove `~/.cache/omp-supervisor/root-fixes/{mem-guard.sh,mem-sentinel.py,mem-sentinel.service,install-sentinel.sh}` (spec 484-489 items this module absorbed) when present — `swap-hygiene2.sh`/`tmp-reaper.sh` stay until Task 11a's status check is green on this machine, then are removed by the same step; (8) print the status block (adds `tmp-reaper --dry-run | tail -15`, never a real reap, as `swap-hygiene2.sh` does).
- `status.sh`: `cmp -s` every table entry against its target (drift → `~ <path>`, exit 3), `systemctl is-active memguard swap-drain.timer tmp-reaper.timer earlyoom systemd-oomd`, `is-enabled`, `sysctl -n vm.watermark_boost_factor` = `0`, legacy-header check, `getent group memguard | grep -q "$SUDO_USER\|$USER"`, `mem-sentinel.service` absent, docker restart pending line; exit 0 all good, 3 drift.

- [ ] **Step 1: Write failing tests** `tests/test_install.py` (bash scripts exercised against a fake root via `DESTDIR`-style env `MEMGUARD_ROOT=<tmp>` honored by both scripts for every absolute path, and `MEMGUARD_SYSTEMCTL=<stub>` recording calls):
```python
def test_dry_run_exits_3_when_pending_and_0_when_installed(self)
def test_second_run_reports_nothing_to_change(self)
def test_renames_old_files_once(self)                  # 92-mem-guard.conf -> 92-memguard.conf; second run no-op
def test_mem_sentinel_removed_only_after_memguard_healthy(self)   # stub systemctl: memguard inactive -> sentinel files kept, exit 1; active -> removed
def test_daemon_json_merge_keeps_other_keys(self)      # {"runtimes": {...}} + cgroup-parent
def test_status_detects_drift_exit_3(self)
def test_every_shipped_file_has_installed_by_header(self)
def test_oomd_pressure_kill_dropins(self)              # policy [oomd] pressure_kill = ["omp.slice"] -> rendered omp.slice.d/90-memguard.conf
def test_legacy_mem_guard_swap_drain_is_removed(self)   # R2: fake root has /usr/local/sbin/swap-drain + swap-drain.timer with "# installed by mem-guard.sh" -> stub systemctl saw disable --now swap-drain.timer; files replaced by PR #21 content; second run no-op
def test_no_plain_swapoff_timer_shipped(self)           # R2: no shipped file contains "swapoff -a"; swap-drain.timer OnUnitActiveSec=10min
def test_drain_trigger_keys_render_and_load(self)       # R2(p4): rendered memguard.toml has trigger = true, trigger_stable_s = 300, trigger_retry_min = 10 and memguard_swap.load_config accepts it
```
- [ ] **Step 2: Run → FAIL. Step 3: Write the files and scripts (p4 port first, then units, then installer). Step 4: Run → PASS; `shellcheck modules/memguard/*.sh`; the HYP-1706 tests still pass.**
- [ ] **Step 5: Commit** `feat(memguard): units, kill layers, reuse HYP-1706 swap-drain (+DrainTrigger), installer with legacy removal and mem-sentinel migration`

---

### Task 11a: Swap hygiene v2 — tmp-reaper and watermark boost off (R3)

**Files:**
- Create: `modules/memguard/tmp-reaper` (bash, from `~/.cache/omp-supervisor/root-fixes/tmp-reaper.sh` verbatim apart from the `# installed by ubuntu-tweaks/memguard` header), `tmp-reaper.service`, `tmp-reaper.timer`, `93-memguard-reclaim.sysctl.conf` (from `swap-hygiene2.sh` 18-50), `tests/test_tmp_reaper.py`
- Modify: nothing — **Task 11a runs before Task 11** (its four files must exist when Task 11's `install.sh` table and `test_every_shipped_file_has_installed_by_header` reference them); the installer/status rows for `tmp-reaper*` and `93-memguard-reclaim.conf` are written in Task 11. Spec § *Swap hygiene v2* installer sentence: Task 1 item 6 covers it.

**Contents pinned by the spec (357-371) and the source scripts:**
- `tmp-reaper`: `TMP_REAPER_ROOT` (default `/tmp`), `TMP_REAPER_HOURS` (12), `TMP_REAPER_UID` (1000); `--dry-run` prints `<bytes>  <entry>` per candidate and `tmp-reaper: dry-run: would delete N entries, B bytes (idle > 12h) under /tmp`; real run `rm -rf --` each and one `logger -t tmp-reaper` summary. Skip list `KEEP_RE='^(\.X11-unix|\.ICE-unix|\.font-unix|systemd-|snap-|tmux-|ssh-|dbus-|\.omp|omp-|hp-|h546|hang-|memguard)'`, mountpoints, trees containing inodes of another uid, trees with any mtime (or non-dir atime) within `HOURS`, and anything held open: one `find /proc/[0-9]*/{fd,cwd,map_files} -maxdepth 1 -type l -printf '%l\n'` pass (`(deleted)` suffix stripped), path or `path/` prefix match. Signals nothing (R5 trivially: it deletes files, never processes).
- `tmp-reaper.service`: `Type=oneshot`, `ExecStart=/usr/local/sbin/tmp-reaper`, `Nice=10`, `IOSchedulingClass=idle`; `tmp-reaper.timer`: `OnActiveSec=30min`, `OnUnitActiveSec=6h`, `AccuracySec=5min`, `WantedBy=timers.target` (`OnActiveSec`, not `OnBootSec`: spec 368-371).
- `93-memguard-reclaim.sysctl.conf` → `/etc/sysctl.d/93-memguard-reclaim.conf`: `vm.watermark_boost_factor = 0` with the two comment lines from `swap-hygiene2.sh` 19-20.

- [ ] **Step 1: Write failing tests** `tests/test_tmp_reaper.py` (scratch root via `TMP_REAPER_ROOT=<tmp>`, `TMP_REAPER_UID=<os.getuid()>`, `TMP_REAPER_HOURS=1`; ages set with `os.utime`; run as the test user — the `/proc` scan sees its own processes, which is the set that matters):
```python
def test_lists_exactly_the_stale_entries(self):        # stale-a/ (file mtime -3h), stale-b (file -3h), fresh/ (-10min), fresh-file -> dry-run lists exactly {stale-a, stale-b} with their du -sb sizes and the summary line "would delete 2 entries"
def test_skip_list_names_are_never_candidates(self):   # stale dirs named tmux-1000, .omp-x, omp-run, memguard-y, hang-z, dbus-q (all -3h) -> none listed
def test_open_file_keeps_the_entry(self):              # stale held/ with a file the test keeps open (fd) and stale mapped/ with a file it mmap's -> neither listed; after close/unmap -> both listed
def test_other_uid_inode_keeps_the_tree(self):         # skipped unless root; stale dir containing a file chowned to uid+1 -> not listed
def test_real_run_deletes_only_candidates(self):       # without --dry-run: stale removed, fresh and skip-list names remain; summary "deleted 2 entries"
def test_dir_atime_is_ignored(self):                   # stale dir whose own atime is now (listed by the scan) but contents -3h -> listed
def test_units_and_sysctl_contents(self):              # timer OnActiveSec=30min, OnUnitActiveSec=6h; service Nice=10 IOSchedulingClass=idle; sysctl file == "vm.watermark_boost_factor = 0" line present; every file has the installed-by header
```
- [ ] **Step 2: Run → FAIL. Step 3: Write the files. Step 4: Run → PASS; `shellcheck modules/memguard/tmp-reaper`.**
- [ ] **Step 5: Commit** `feat(memguard): tmp-reaper timer and watermark boost off (swap hygiene v2)`

---

### Task 12: Integration test, manual checklist, README

**Files:**
- Create: `modules/memguard/tests/integration.sh`, `modules/memguard/README.md`
- Modify: `README.md` (repo root: extend main's `memguard swap drain` row into the module row), `docs/specs/memguard.md` § *Testing* (only if a value changed while implementing)

- [ ] **Step 1: Write `tests/integration.sh`** (root, not run by `ci.sh`; `MEMGUARD_INTEGRATION=1` guard): `dbus-run-session`, scratch `HOME`, `memguard.toml` copy with `[critical] avail_pct = <current avail% − 2>` and `freeze_until_avail_pct = <that + 1>` so a 3 GB allocation trips critical and the recovery lands without a real OOM; starts the daemon from the repo with `--config`, `--policy-dir`, `--sock /tmp/mg-it/sock`, `--state /tmp/mg-it/frozen.json` (add these flags to `memguard.py` `main()` in this task); runs `systemd-run --scope --slice memguard-test.slice python3 -c 'import time; b = bytearray(3 << 30); time.sleep(300)'`; asserts in order: scope `cgroup.freeze` reads `1` within 10 s; a `memguard_proto.events` subscriber received `frozen`; `memguard frozen` lists the scope; `memguard resume all` → `cgroup.freeze` reads `0`; `memguard test` prints a `memguard-test.slice/…` unit and `memguard resume all` clears it; `status.sh` exits 0 after `install.sh`, second `install.sh` prints `nothing to change`. Each assertion prints `ok <name>` / `FAIL <name>` and the script exits non-zero on the first failure; the allocator and daemon are killed in a `trap`.
- [ ] **Step 2: Run it** on this machine: `sudo MEMGUARD_INTEGRATION=1 modules/memguard/tests/integration.sh`. Expected: eight `ok` lines, exit 0. Then two extra `ok` lines: (R1) `swap-drain.json` written by hand as an active drain (pid = the test's own sleeper, `updated` now) → `memguard status` machine line shows `swapoff in progress` and no warn hook ran during 30 s with a 2 GB allocation; (R4) `memguard kill <scope>` on the test scope (leader `python3`, one `sleep` child) → the child is gone, the leader survives, reply lists the child's pid.
- [ ] **Step 3: Write `modules/memguard/README.md`**: what it does (one paragraph), install/status commands, the manual checklist verbatim from spec 474-477 (minus the `after-hang` item, which belongs to hang-capture) with the extra lines "after `install.sh`: `systemctl status mem-sentinel` reports not-found, `journalctl -u memguard --since -5min` shows `start` and `READY`", "`head -1 /usr/local/sbin/swap-drain` says `installed by ubuntu-tweaks/memguard` (no `mem-guard.sh` left), `systemctl list-timers swap-drain tmp-reaper` shows both", "`sysctl vm.watermark_boost_factor` = 0", and the policy.d extension example (spec 209-215 reworded without agent names: "a user policy may add a class with `display.exec` and `notify.exec`").
- [ ] **Step 4: Run `scripts/ci.sh`** → exit 0. **Step 5: Commit** `test(memguard): integration test under memguard-test.slice; module README`

---

## Self-review notes

- Spec coverage: § daemon (T2,4,5,8), § units of accounting (T4), § policy model (T3,7), § stages (T6,8), kill layers (T11), § dialog (T10), § CLI (T9), § swap hygiene = HYP-1706 drain reused (T0/T11) + seam/DrainTrigger (T8/T11) + v2 tmp-reaper/watermark (T11a), § module layout (T11), § testing (T4-12), § migration on-disk items (T11); the 2026-10-11 false-positive requirements (nth re-check: `Cooldown`+`unit_reasons` per tick in T5/T8; slope dead-band T4; PSS trees T4; ignore classes T3/T4), the 2026-10-13 no-channel → freeze at high (T8), and the 2026-10-15 rulings R1 (T4/T5/T7/T8/T9), R2 (T0/T8/T11), R3 (T11a), R4 (T6/T7/T8), R5 (Global Constraints, Review Focus 8, T7 `test_no_pid_comes_from_a_pattern`). Gaps found and fixed while writing: the spec's `rss`/`memory.current` wording and the missing `[warn]` cooldown keys (T1); `ignore` had no syntax (T1 item 8); the default `notify` route needed a concrete mechanism (T1 item 4); the integration test needed daemon flags for config/policy/sock/state (T12 adds them); the branch predates PR #21 (T0 merge); the three onspec fixes were already on main (T11 p1-p3 are verifications, p4 is the only port).
- Type consistency: `Unit`, `Machine(draining, drain)`, `PolicyClass`, `Action`, `Frozen`, `Event`, `Cooldown.nth`, `steer_text`, `freeze_set(units, machine, reasons)`, `Cgroup.kill(unit, procs) -> list[int]`, `Runner.run_bg`, `NotifyResult`, `request`/`events`, `memguard_swap.{DEFAULTS, load_config, read_state, active_drain, Snapshot, DrainTrigger}` are defined once and referenced by those names in later tasks.
- Proportion: plan ≈ 0.8× the spec (598 lines) — bodies are signatures, test names and assertions. Pre-flight conflict ledger: `.superpowers/sdd/2026-10-15-memguard-daemon/progress.md` (git-ignored).
