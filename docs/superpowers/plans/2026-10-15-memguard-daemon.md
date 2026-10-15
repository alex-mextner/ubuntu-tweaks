# memguard daemon + dialog + CLI + kill layers — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship `modules/memguard/`: a root daemon that attributes memory to cgroups, warns through policy hooks, freezes the largest units at critical pressure, shows a macOS-style GTK4 dialog, auto-resumes on recovery, plus the CLI, the kill layers under it, and an installer that retires `mem-sentinel`.

**Architecture:** One stdlib-only python3 daemon (`memguard.py`) composed of small library modules installed to `/usr/local/lib/memguard/` (config, policy, sampling, engine, actions, protocol); the dialog and CLI are separate processes talking NDJSON over `/run/memguard/sock`. The daemon's sampling and heuristics are a port of agent-tools `ops/mem-sentinel/mem_sentinel.py` @ `0fe9f4a` (#888) with the three #889 items added; its 23 pytest cases are ported to `unittest` for parity (ADR requirement). Freeze state lives in the daemon (`/run/memguard/frozen.json`), never in the dialog.

**Tech Stack:** Python 3.14 stdlib (`tomllib`, `socket`, `threading`, `ctypes` for `mlockall`/inotify), systemd (`Type=notify`, cgroup v2 `cgroup.freeze`/`cgroup.kill`), GTK4 + libadwaita via `python3-gi`, bash installers checked by `shellcheck`, `ruff`, `unittest`.

**Spec:** `docs/specs/memguard.md` (amended at d5fc634) and the ADR `docs/specs/2026-10-15-memory-pressure-split-design.md`. Baseline code: `~/dev/agent-tools/ops/mem-sentinel/mem_sentinel.py`, tests `~/dev/agent-tools/tests/test_mem_sentinel.py`, fixture `~/dev/agent-tools/ops/mem-sentinel/fixtures/cache-heavy-scope/`.

**Out of scope (other plans):** `modules/hang-capture/`, `modules/apple-hid-battery/`, `machines/msi-pulse-gl66/`, the rich gated/abortable swap drain of HYP-1706 (branch `memguard-swap-drain`, `memguard_swap.py` — merged by its owner), rig's `50-agents.toml`/cgroup wrapper, agent-tools' `omp-steer --memguard`.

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

## Review Focus

1. A policy file with an invalid regex or unknown `stage`/`do` must not stop the daemon: the previous policy stays in force and the error is logged (Task 3, `test_bad_file_keeps_previous_policy`).
2. A frozen unit that exits (user closes it, oomd kills it) must vanish from `frozen.json` and the dialog without an error on thaw (Task 6, `test_frozen_unit_that_exited_is_dropped`).
3. `SwapTotal = 0` (no swap device, or mid-`swapoff`) must not divide by zero and must never fire (d) (Task 5, `test_no_swap_device_never_fires_d`).
4. A socket client that sends garbage or disconnects mid-line must not take the server or the sampling loop down (Task 8, `test_garbage_client_does_not_stop_server`).
5. When every non-protected unit is frozen and projected avail is still < 30 %, the daemon must log once and stop trying, not re-freeze every tick (Task 6, `test_freeze_set_cannot_reach_target_logs_once`).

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
  memguard                    CLI (argparse subparsers; HYP-1706 adds `swap-drain`)                  → /usr/local/bin/memguard
  memguard-dialog.py          GTK4/Adw user service                                                  → /usr/local/libexec/memguard/dialog
  docker-name                 display exec resolver                                                   → /usr/local/libexec/memguard/
  memguard.service, memguard-dialog.service, memguard.toml, policy.d/{00-protected,10-desktop,20-docker}.toml
  earlyoom.default, oomd/-.slice.conf, oomd/oomd.conf, docker-limited.slice, 92-memguard.sysctl.conf
  swap-drain, swap-drain.service, swap-drain.timer, logrotate, install.sh, status.sh
  tests/test_*.py, tests/fixtures/cache-heavy-scope/{memory.stat,memory.swap.current,memory.current}
```

Entry points prepend `/usr/local/lib/memguard` and their own directory to `sys.path` (as HYP-1706's `memguard` CLI does, line 20), so the tree runs uninstalled from the repo.

---

### Task 1: Spec touch-ups and CI script

**Files:**
- Modify: `docs/specs/memguard.md:106-123,188-199,223,340-343,434,555`
- Create: `scripts/ci.sh` (copy of branch `memguard-swap-drain` `scripts/ci.sh`, 39 lines, unchanged)

- [ ] **Step 1: Edit the spec** — each is one hunk:
  1. `[warn]` block (line 106-115): add `swap_blame_gb = 0.5`, `repeat_cooldown_s = 900`, `repeat_delta_gb = 1`, `kill_min_gb = 0.5` with the baseline's comments (mem_sentinel.py 79-87).
  2. Line 113 comment: `(d) SwapFree < 30 % → largest class` → `(d) SwapFree < 30 % → the class holding the most swap (≥ swap_blame_gb)`.
  3. Hook JSON (192-197): `"rss"` → `"footprint"`, `top[].rss` → `top[].anon`; add `"leader": 4242` after `"pids"`.
  4. Line 188-189: `(default: the desktop notification via the dialog service)` → `(default: `notify-send` with the desktop env borrowed from a user process, as mem-sentinel does)`.
  5. Line 223: `frozen units' `memory.current` is subtracted` → `frozen units' footprint is subtracted`.
  6. After line 343 add: `The daemon exposes one seam for the richer gated drain (HYP-1706): `Daemon.swap_drain_trigger(sample) -> bool`, called once per tick after the stage step; the default returns False.`
  7. Line 434 row: `memguard-cli.py` → `memguard`; add `memguard_{config,policy,sample,engine,actions,proto}.py → /usr/local/lib/memguard/`; `memguard-test.slice` nothing to install (transient).
  8. Line 555: append `; in this policy format that is a class with `ignore = true`: its pids and cgroups are removed from accounting the same way `protect` removes them from actions.`
- [ ] **Step 2: Copy `scripts/ci.sh`**, `chmod +x`, run `scripts/ci.sh`. Expected: `== shellcheck`, `== ruff`, exit 0 (no module tests yet).
- [ ] **Step 3: Commit** `docs(specs): memguard field names, warn cooldown keys, swap-drain seam; add scripts/ci.sh`

---

### Task 2: Config loader (`memguard.toml`)

**Files:**
- Create: `modules/memguard/memguard_config.py`, `modules/memguard/memguard.toml`, `modules/memguard/tests/test_config.py`

**Interfaces:**
- Produces: `DEFAULTS: dict` with sections `daemon`, `warn`, `critical`, `swap` and every key/value of spec lines 99-123 plus the four Task 1 keys and `[swap] drain_min_used_gb = 4, drain_headroom_gb = 8`; `load_config(path: str = "/etc/memguard/memguard.toml") -> dict` (missing file → `DEFAULTS`; unknown sections and unknown keys inside `[swap]` are kept verbatim so HYP-1706's richer `[swap]` passes; a wrong-typed known key raises `ConfigError(key)`); `merge_overrides(base: dict, user_cfg_toml: str) -> dict` applies `[modules.memguard.config]` of `~/.config/ubuntu-tweaks/config.toml` (same section/key shape); `render(cfg) -> str` TOML text with the `# installed by` header, used by `install.sh` (`python3 memguard_config.py --render FILE [--user-config FILE]` → stdout).

- [ ] **Step 1: Write failing tests** `tests/test_config.py`:
```python
class Defaults(unittest.TestCase):
    def test_defaults_match_spec(self):
        self.assertEqual(DEFAULTS["warn"]["low_avail_pct"], 25); self.assertEqual(DEFAULTS["critical"]["psi_full_avg10"], 20)
        self.assertEqual(DEFAULTS["warn"]["repeat_cooldown_s"], 900); self.assertEqual(DEFAULTS["daemon"]["interval_s"], 2)
    def test_missing_file_is_defaults(self): self.assertEqual(load_config("/nonexistent"), DEFAULTS)
    def test_wrong_type_raises(self): # critical.avail_pct = "ten" -> ConfigError
    def test_unknown_swap_keys_survive(self): # [swap] trigger_stable_s = 300 -> cfg["swap"]["trigger_stable_s"] == 300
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
def test_cgroup_glob_matches_scope(self):         # "user.slice/*/app.slice/app-*.scope" matches "user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-firefox-123.scope"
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
- Produces: `GB = 1024**3`; `read_meminfo(proc_root) -> dict[str, int]` (bytes); `read_psi_full_avg10(proc_root) -> float`; `cgroup_footprint(path) -> dict(anon, shmem, swap, cache, footprint)` (baseline 204-220 verbatim); `@dataclass Proc(ppid, comm, anon, cache, swap, uid)`; `proc_snapshot(proc_root, page=None) -> dict[int, Proc]` (statm + `VmSwap` from `status`); `tree_pss(pids, proc_root) -> int` (sum `Pss:` of `smaps_rollup`, falls back to anon when unreadable); `descendants(root, children, stop) -> list[int]`, `ancestors(pid, procs) -> list[int]` (baseline 185-201); `@dataclass Unit(key: str, kind: "cgroup"|"tree", cgroup: str | None, pids: list[int], leader: int, anon, shmem, swap, cache, footprint, uid: int, cls: PolicyClass)`; `@dataclass Machine(total, avail, swap_total, swap_free, psi_full_avg10, fall_per_min)`; `class Sampler(cg_root, proc_root, ring_s=60)` with `sample(now, policy) -> tuple[Machine, dict[str, Unit], dict[int, Proc] | None]`, `growth(key, now, window_s) -> int`, `fall_rate(now) -> float` (bytes/min over the oldest ring sample ≤ `ring_s` old, 0 when dt < 8 s or |Δavail| < 256 MiB), `procs()` (lazy full snapshot, cached per tick).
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
def test_scoped_only_sample_skips_the_proc_scan(self):      # no tree classes -> procs is None (baseline 344-356, first half)
```
- [ ] **Step 2: Run → FAIL. Step 3: Implement** `memguard_sample.py`. **Step 4: Run → PASS.**
- [ ] **Step 5: Commit** `feat(memguard): sampling with cgroup footprint, PSS/VmSwap trees, rings`

---

### Task 5: Heuristics a–f, cooldowns, parity port

**Files:**
- Create: `modules/memguard/memguard_engine.py` (part 1), `tests/test_heuristics.py`

**Interfaces:**
- Produces: `unit_reasons(units: dict[str, Unit], growths: dict[str, int], machine: Machine, warn: dict) -> dict[str, list[str]]` (port of `session_reasons` 231-273 with config dict instead of `CONFIG`; reason strings keep the `(a)`…`(e)` prefixes and wording); `heavy_children(unit, procs, protected_pids: set[int], n=3) -> list[tuple[int, str, int]]` (excludes `unit.leader`, its ancestors, protected pids); `high_keys(units, machine, warn) -> set[str]` (footprint ≥ `class_max_gb` GB and avail < `low_avail_pct`); `is_critical(machine, critical) -> bool`; `class Cooldown(warn)` with `nth(key, codes: tuple[str, ...], footprint: int, recipient, now) -> int | None` (None = hold; first call 1; implements lines 513-529: `notify_cooldown_s`, identical codes + |Δfootprint| < `repeat_delta_gb` GB held `repeat_cooldown_s`; recipient change resets), `expire(live_keys, reason_keys, now)` (lines 475-478), `codes(reasons) -> tuple`.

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
- [ ] **Step 2: Run → FAIL. Step 3: Implement** the functions above in `memguard_engine.py`. **Step 4: Run → PASS.**
- [ ] **Step 5: Commit** `feat(memguard): heuristics a-f and cooldowns, parity with mem-sentinel #888`

---

### Task 6: Stage machine and frozen set

**Files:**
- Modify: `modules/memguard/memguard_engine.py` (part 2)
- Create: `tests/test_stages.py`

**Interfaces:**
- Produces: `@dataclass Frozen(key, cgroup: str | None, pids: list[int], cls: str, bytes: int, since: float, reason: str)`; `@dataclass Event(kind: "freeze"|"thaw"|"critical"|"recovered"|"countdown"|"cancel", key: str | None, remaining: float | None, reason: str)`; `class Stages(critical: dict, interval_s: float, state_path="/run/memguard/frozen.json")` with `frozen: dict[str, Frozen]`, `countdown_until: float | None`, `load() -> list[Frozen]` (re-apply list on restart; entries whose cgroup/pids no longer exist are dropped and returned separately in `load().stale`), `save()` (atomic rename), `freeze_set(units, machine) -> list[str]` (non-protected, non-frozen, largest-first until `projected_avail_pct(machine, chosen) >= freeze_until_avail_pct`; `projected = (avail + Σ footprint(frozen ∪ chosen)) / total`), `step(now, machine, units) -> list[Event]` (critical → freeze events for `freeze_set` + `critical` event once per `cooldown_s`; avail ≥ `freeze_until_avail_pct` for one full tick with frozen ≠ ∅ → `recovered` + countdown start; countdown expiry → `thaw` events smallest-first (largest-last); critical during countdown → `cancel`; `cancel_countdown()`; `resume(key) -> Frozen | None`; `resume_all()`; `prune(live_keys)` drops exited units with a `thaw` event of reason `"exited"`).
- Consumed by Task 8.

- [ ] **Step 1: Write failing tests** `tests/test_stages.py` (`TOTAL = 48*GB`, `critical = DEFAULTS["critical"]`, units a 9 GB, b 5 GB, c 2 GB, p 7 GB protected):
```python
def test_freeze_largest_first_until_projected_30_pct(self):  # avail 3 GB (6%): freeze_set == ["a","b"] (3+9+5 = 17 GB = 35% >= 30; a alone 25%)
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
- Produces: `class Cgroup(cg_root)` with `freeze(unit)`, `thaw(unit)`, `kill(unit)` — cgroups write `1`/`0` to `cgroup.freeze` and `1` to `cgroup.kill`; trees `SIGSTOP`/`SIGCONT`/`SIGKILL` every pid (`ProcessLookupError` ignored); `ProtectedUnit` raised when `unit.cls.protect`; `user_argv(uid, argv, extra_env=None) -> list[str]` (`runuser -u <pw_name> -- env PATH=<home>/.local/bin:<home>/.bun/bin:/usr/local/bin:/usr/bin:/bin HOME=<home> …`, baseline 329-332, uid → `pwd`); `find_desktop_env(uid, proc_root) -> dict` (baseline 564-587); `class Runner(log, timeout_s=40, cap=4096)` with `run_bg(argv, what, stdin: bytes | None, uid, on_done: Callable[[RunResult], None])` (thread; `RunResult(rc, out: str)` with `out` = stdout⧺stderr truncated to `cap` bytes + `"…[truncated]"`); `hook_payload(stage, unit, growth, top, machine, reasons, nth) -> dict` (keys exactly spec 192-197 after Task 1: `schema 1, stage, class, unit, cgroup, pids, leader, footprint, growth_30s, top[{pid, comm, anon}], machine{total, avail, fall_per_min, swap_free_pct, psi_full_avg10}, reasons, nth`); `@dataclass NotifyResult(rc, channel: bool, out)`; `notify(unit, payload, action: Action, runner, desktop_env) -> None` with `on_done` writing the result to the log and to `Notifier.results[key]` (exec None → `notify-send -u normal -a memguard <name> <reasons>` with the borrowed env, channel = rc == 0); display: `resolve_display(unit, cache, runner, desktop_dirs) -> dict(name, detail, icon)` — builtin `desktop-app` (scope name → app id via regexes `app-gnome-(.+)-\d+\.scope`, `app-flatpak-(.+)-\d+\.scope`, `snap\.([^.]+)\.`; `Name=`/`Icon=` from `<id>.desktop` in `desktop_dirs`, fallback id), `cgroup-name`, `exec` (unit JSON on stdin, 2 s timeout, cached 15 s per key, failure keeps the cached value); `docker-name` script: reads the unit JSON, `docker inspect --format '{{.Name}} {{.Config.Image}}' <id>` where id = the scope name's `docker-<id>.scope`, prints `{"name": "Docker: <name>", "detail": "container <id12>", "icon": "docker"}`.

- [ ] **Step 1: Write failing tests** `tests/test_actions.py`:
```python
def test_freeze_writes_cgroup_freeze_1_and_thaw_0(self)
def test_kill_writes_cgroup_kill(self)
def test_tree_freeze_sends_sigstop_to_every_pid(self):      # os.kill patched; calls == [(100, SIGSTOP), (201, SIGSTOP)]
def test_protected_unit_raises(self)
def test_hook_payload_schema_1_fields(self):                # set(payload) == the 13 keys listed in Interfaces; payload["top"][0] == {"pid": 201, "comm": "bun", "anon": 6*GB}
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
- Produces (`memguard.py`): `class Log(path)` — `__call__(msg, prio=LOG_INFO)` enqueues; writer thread writes line + `fdatasync` + `syslog`; `close()` drains; `class SdNotify` copied verbatim from branch `memguard-swap-drain` `modules/memguard/mem-sentinel` 558-576; `class Server(path, group="memguard", handler: Callable[[dict], dict], subscribers: set)` — thread per client, NDJSON, `broadcast(event: dict)`, bad JSON → `{"ok": false, "error": "bad request"}` and the client stays connected; `class Daemon(cfg, policy_dirs, cg_root="/sys/fs/cgroup", proc_root="/proc", log=None, runner=None, cgroup=None, server=None)` with `tick(now=None)` (sample → `unit_reasons` → for each key with reasons and `Cooldown.nth` → `warn` actions; `high_keys` → `high` actions; a `high` unit whose notify `channel` is False → `freeze` same tick (spec 565-567); `Stages.step` → apply `freeze`/`thaw` via `Cgroup`, log, `broadcast`; `critical` event → `logger -p user.crit -t memguard`, `notify-send -u critical` when `subscribers` is empty; heartbeat status line every `heartbeat_s`; `swap_drain_trigger(sample)` seam; `state() -> dict` (the `state` event body: `stage, machine{…}, countdown_remaining, units[{key, class, display, bytes, frozen, stage}]`); `handle(req) -> dict` (`status` → state; `resume <unit>`/`resume-all`/`kill <unit>`/`cancel-countdown`/`test`; unknown unit → `{"ok": false, "error": "unknown unit"}`); `reload()` (re-`load_policy`, `PolicyError` → log, keep old); `run()` (`mlockall` via baseline 619-626, `Stages.load()` re-applies freezes, SIGHUP → reload flag, inotify via `ctypes` `inotify_init1`/`inotify_add_watch` on both policy dirs polled non-blocking each tick, `READY=1` after first tick, `WATCHDOG=1` per tick, `time.sleep(max(0.2, interval_s - elapsed))`); `test` request: `systemd-run --scope --unit memguard-test-<epoch> --slice memguard-test.slice python3 -c 'import time; b = bytearray(64 << 20); time.sleep(600)'`, then the new scope is sampled with a synthetic class `test` and frozen (reason `"memguard test"`), reply `{"ok": true, "unit": key}`.
- `swap_drain_trigger(self, sample) -> bool`: default `return False`; HYP-1706 overrides it.

- [ ] **Step 1: Write failing tests** `tests/test_proto.py` (fake server on a tmp socket: `request` round-trip, `events` yields two lines, unreachable → `ConnectionError`) and `tests/test_daemon.py` (fakebox + fake `Runner` recording argv/stdin, fake `Cgroup` recording calls, in-memory `Server`):
```python
def test_cache_heavy_unit_with_high_avail_never_warns(self)       # parity 139: 900 ticks, runner.calls == [], no critical
def test_gate_closed_when_avail_high_and_flat(self)                # parity 149
def test_proc_scan_runs_only_when_a_payload_needs_it(self)         # parity 344
def test_warn_runs_class_notify_exec_as_unit_uid_with_schema_1(self)   # argv[:3] == ["runuser","-u","ultra"], json.loads(stdin)["schema"] == 1
def test_high_with_no_channel_freezes_same_tick(self)              # runner returns rc 1 -> cgroup.calls == [("freeze", key)]
def test_critical_freezes_and_broadcasts_frozen_event(self)        # events kinds ["frozen", "state"]; logger -p user.crit in runner.calls
def test_critical_without_subscribers_sends_notify_send(self)
def test_resume_thaws_even_below_30_pct_and_may_refreeze(self)
def test_reload_bad_policy_keeps_old(self)
def test_garbage_client_does_not_stop_server(self)                 # Review Focus 4: send b"{{{\n", then b'{"req":"status"}\n' -> ok true
def test_log_writer_is_off_the_sampling_thread(self):              # Log with fdatasync patched to record threading.current_thread() != main
def test_frozen_set_reapplied_on_start(self)                       # frozen.json with key -> run() start path calls cgroup.freeze before first tick
def test_watchdog_ping_per_tick_and_ready_after_first(self):       # SdNotify stub: calls == ["READY=1","WATCHDOG=1","WATCHDOG=1"] after 2 ticks
```
- [ ] **Step 2: Run → FAIL. Step 3: Implement** `memguard_proto.py`, `memguard.py`. **Step 4: Run → PASS.**
- [ ] **Step 5: Commit** `feat(memguard): daemon loop, async log writer, sd_notify watchdog, socket server`

---

### Task 9: CLI `memguard`

**Files:**
- Create: `modules/memguard/memguard` (python, shebang, `# installed by` header), `tests/test_cli.py`

**Interfaces:**
- Consumes: `memguard_proto.request`, `unit_line`.
- Produces: `main(argv=None) -> int`; subparsers `status`, `frozen`, `resume <unit>|all`, `kill <unit>`, `test`; `--sock PATH` hidden option for tests. Output: `status` = one machine line `avail X.X GB (NN%)  swap free NN%  psi full10 N.N  fall N.N GB/min  stage <stage>` then `unit_line` rows ranked by bytes; `frozen` = rows with `age Ns` and `countdown Ns` when running; exit 0; `ConnectionError` → stderr `memguard: daemon unreachable at /run/memguard/sock (is memguard.service active? are you in group memguard?)`, exit 1; reply `error == "unknown unit"` → exit 2. HYP-1706 adds its `swap-drain` subparser to this parser on merge.

- [ ] **Step 1: Write failing tests** `tests/test_cli.py` with a fake daemon thread on a tmp socket replying canned state:
```python
def test_status_prints_machine_line_and_ranked_units(self)
def test_frozen_lists_age_and_countdown(self)
def test_resume_all_sends_resume_all(self)       # fake daemon received {"req": "resume-all"}
def test_kill_unknown_unit_exits_2(self)
def test_unreachable_exits_1(self)
def test_test_prints_the_synthetic_unit(self)    # reply {"ok": true, "unit": "memguard-test.slice/memguard-test-1.scope"} -> stdout contains it, exit 0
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

### Task 11: Units, kill layers, swap-drain, installer, status, migration

**Files:**
- Create: `modules/memguard/module.toml` (spec 417-426 verbatim), `memguard.service`, `earlyoom.default`, `oomd/-.slice.conf`, `oomd/oomd.conf`, `docker-limited.slice`, `92-memguard.sysctl.conf`, `swap-drain`, `swap-drain.service`, `swap-drain.timer`, `logrotate`, `install.sh`, `status.sh`, `tests/test_install.py`
- Modify: `install.sh` (repo root): add `--system <module>` → `sudo modules/<module>/install.sh "$@"` (spec 428-430)

**Contents pinned by the spec:**
- `memguard.service`: Global Constraints unit line; `ExecStart=/usr/bin/python3 -u /usr/local/sbin/memguard`; `RuntimeDirectory=memguard`, `RuntimeDirectoryMode=0750`; `Environment=PYTHONUNBUFFERED=1`; `StandardOutput=null`, `StandardError=journal`; `[Install] WantedBy=multi-user.target`.
- `earlyoom.default`: `EARLYOOM_ARGS="-m 4 -s 10 -r 60 -n --prefer '(^|/)(pytest|python3?|node|bun|cc1plus|chrome|chromium|WebKitWebProcess)$' --avoid '(^|/)(gnome-shell|pipewire|wireplumber|sshd|tailscaled|systemd.*|dbus-.*|Xwayland|ptyxis|memguard.*)$'"` (the `00-protected.toml` comm list).
- `oomd/-.slice.conf`: `[Slice] ManagedOOMSwap=kill`; `oomd/oomd.conf`: `[OOM] SwapUsedLimit=80%`, `DefaultMemoryPressureDurationSec=10s`; per-slice `[oomd] pressure_kill` entries → `/etc/systemd/system/<slice>.d/90-memguard.conf` `ManagedOOMMemoryPressure=kill`.
- `docker-limited.slice`: `[Slice] MemoryAccounting=yes MemoryHigh=6G MemoryMax=8G MemorySwapMax=1G`; installer merges `"cgroup-parent": "docker-limited.slice"` into `/etc/docker/daemon.json` with `python3 -c json` keeping other keys; never restarts docker; `status.sh` prints `docker: restart pending` when the running daemon's `docker info --format '{{.CgroupDriver}} {{.Containers}}'` shows containers outside the slice.
- `92-memguard.sysctl.conf`: `vm.swappiness = 10`, `vm.vfs_cache_pressure = 100`.
- `swap-drain` (bash): reads `[swap] drain_min_used_gb`, `drain_headroom_gb` via `python3 memguard_config.py --get swap.drain_min_used_gb`; `SwapUsed > min && MemAvailable > SwapUsed + headroom` → `swapoff -a && swapon -a`, else `logger -t swap-drain "skip: …"`; `swap-drain.timer` `OnBootSec=15min`, `OnUnitActiveSec=1h`, `Persistent=true`.
- `logrotate`: `/var/log/memguard/*.log { daily rotate 7 compress missingok notifempty copytruncate }`.
- `install.sh` (follows `memguard-swap-drain` install.sh 12-112 structure: `files=( "src:dst:mode" … )`, render dir, `cmp -s` + mode diff, `+`/`~` lines, `--dry-run` exit 3 pending / 0 none, root check): steps in order — (1) `getent group memguard || groupadd --system memguard; usermod -aG memguard "${SUDO_USER}"`; (2) render `memguard.toml` with `merge_overrides` from `/home/$SUDO_USER/.config/ubuntu-tweaks/config.toml`; (3) install the files table (libs 644 to `/usr/local/lib/memguard/`, scripts 755, units 644, `policy.d` 644, user unit to `/etc/systemd/user/`); (4) renames: `/etc/sysctl.d/92-mem-guard.conf` → `92-memguard.conf`, `/etc/systemd/system/-.slice.d/90-oomd-swap.conf` → `90-memguard.conf`, `/etc/systemd/oomd.conf.d/90-mem-guard.conf` → `90-memguard.conf`, `/var/log/hang-probe/sentinel.log` → `/var/log/memguard/sentinel.log` (each `mv -n` when source exists and target not); (5) `sysctl --system`, `systemctl daemon-reload`, `systemctl restart systemd-oomd earlyoom`, `systemctl enable --now swap-drain.timer memguard.service`, `systemctl --global enable memguard-dialog.service`, `runuser -u $SUDO_USER -- systemctl --user start memguard-dialog.service || true`; (6) migration gate: poll up to 60 s for `systemctl show -p StatusText,ActiveState memguard` = `active` and `/run/memguard/sock` present and `runuser -u $SUDO_USER -- memguard status` exit 0 → then `systemctl disable --now mem-sentinel.service; rm -f /etc/systemd/system/mem-sentinel.service /usr/local/sbin/mem-sentinel; systemctl daemon-reload`; otherwise print `memguard not healthy; mem-sentinel kept` and exit 1; (7) remove `~/.cache/omp-supervisor/root-fixes/{mem-guard.sh,mem-sentinel.py,mem-sentinel.service,install-sentinel.sh}` (spec 484-489 items this module absorbed) when present; (8) print the status block.
- `status.sh`: `cmp -s` every table entry against its target (drift → `~ <path>`, exit 3), `systemctl is-active memguard swap-drain.timer earlyoom systemd-oomd`, `is-enabled`, `getent group memguard | grep -q "$SUDO_USER\|$USER"`, `mem-sentinel.service` absent, docker restart pending line; exit 0 all good, 3 drift.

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
```
- [ ] **Step 2: Run → FAIL. Step 3: Write the files and scripts. Step 4: Run → PASS; `shellcheck modules/memguard/*.sh modules/memguard/swap-drain`.**
- [ ] **Step 5: Commit** `feat(memguard): units, kill layers, swap-drain timer, installer with mem-sentinel migration`

---

### Task 12: Integration test, manual checklist, README

**Files:**
- Create: `modules/memguard/tests/integration.sh`, `modules/memguard/README.md`
- Modify: `README.md` (repo root: one module row), `docs/specs/memguard.md` § *Testing* (only if a value changed while implementing)

- [ ] **Step 1: Write `tests/integration.sh`** (root, not run by `ci.sh`; `MEMGUARD_INTEGRATION=1` guard): `dbus-run-session`, scratch `HOME`, `memguard.toml` copy with `[critical] avail_pct = <current avail% − 2>` and `freeze_until_avail_pct = <that + 1>` so a 3 GB allocation trips critical and the recovery lands without a real OOM; starts the daemon from the repo with `--config`, `--policy-dir`, `--sock /tmp/mg-it/sock`, `--state /tmp/mg-it/frozen.json` (add these flags to `memguard.py` `main()` in this task); runs `systemd-run --scope --slice memguard-test.slice python3 -c 'import time; b = bytearray(3 << 30); time.sleep(300)'`; asserts in order: scope `cgroup.freeze` reads `1` within 10 s; a `memguard_proto.events` subscriber received `frozen`; `memguard frozen` lists the scope; `memguard resume all` → `cgroup.freeze` reads `0`; `memguard test` prints a `memguard-test.slice/…` unit and `memguard resume all` clears it; `status.sh` exits 0 after `install.sh`, second `install.sh` prints `nothing to change`. Each assertion prints `ok <name>` / `FAIL <name>` and the script exits non-zero on the first failure; the allocator and daemon are killed in a `trap`.
- [ ] **Step 2: Run it** on this machine: `sudo MEMGUARD_INTEGRATION=1 modules/memguard/tests/integration.sh`. Expected: eight `ok` lines, exit 0.
- [ ] **Step 3: Write `modules/memguard/README.md`**: what it does (one paragraph), install/status commands, the manual checklist verbatim from spec 474-477 (minus the `after-hang` item, which belongs to hang-capture) with the extra line "after `install.sh`: `systemctl status mem-sentinel` reports not-found, `journalctl -u memguard --since -5min` shows `start` and `READY`", and the policy.d extension example (spec 209-215 reworded without agent names: "a user policy may add a class with `display.exec` and `notify.exec`").
- [ ] **Step 4: Run `scripts/ci.sh`** → exit 0. **Step 5: Commit** `test(memguard): integration test under memguard-test.slice; module README`

---

## Self-review notes

- Spec coverage: § daemon (T2,4,5,8), § units of accounting (T4), § policy model (T3,7), § stages (T6,8), kill layers (T11), § dialog (T10), § CLI (T9), § swap hygiene thin part (T11) + seam (T8), § module layout (T11), § testing (T4-12), § migration on-disk items (T11); the 2026-10-11 false-positive requirements (nth re-check: `Cooldown`+`unit_reasons` per tick in T5/T8; slope dead-band T4; PSS trees T4; ignore classes T3/T4) and the 2026-10-13 no-channel → freeze at high (T8). Gaps found and fixed while writing: the spec's `rss`/`memory.current` wording and the missing `[warn]` cooldown keys (T1); `ignore` had no syntax (T1 item 8); the default `notify` route needed a concrete mechanism (T1 item 4); the integration test needed daemon flags for config/policy/sock/state (T12 adds them).
- Type consistency: `Unit`, `Machine`, `PolicyClass`, `Action`, `Frozen`, `Event`, `Cooldown.nth`, `Runner.run_bg`, `NotifyResult`, `request`/`events` are defined once and referenced by those names in later tasks.
- Proportion: plan ≈ 1.0× the spec (570 lines) — bodies are signatures, test names and assertions.
