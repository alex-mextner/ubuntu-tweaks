#!/usr/bin/env bash
# memguard integration test: a daemon started from this checkout, a real 3 GB allocation in
# memguard-test.slice, then the real install on this machine. Root only; scripts/ci.sh never
# runs it (it shellchecks it).
#
#   sudo MEMGUARD_INTEGRATION=1 modules/memguard/tests/integration.sh   run (about 3 min)
#   modules/memguard/tests/integration.sh --plan                         print every step
#
# --plan needs no root and executes nothing privileged: it prints, per step, the exact
# commands the real run executes and the `ok` line it expects, with this machine's numbers.
# The script was written on a box without sudo, so the plan is what was reviewed; the owner
# runs the real thing at install time.
#
# Ten `ok <name>` lines and exit 0; the first failing assertion prints `FAIL <name>: <why>`
# and exits 1. An already installed memguard.service is stopped for the daemon phases (it
# would sample the same test slice with the owner's thresholds) and started again by the
# install step, or by the EXIT trap. The steps, in order:
#   phase 1 — daemon A: [critical] avail_pct = current avail % - 2, freeze_until_avail_pct =
#   that + 1, so 3 GB trips critical and the projection recovers once that scope is frozen;
#   its policy dir holds only the protected class, so the builtin `test` class (scopes in
#   memguard-test.slice) is the only freezable one and no real desktop app is a candidate.
#     freeze         the scope's cgroup.freeze reads 1 within 10 s
#     event          a memguard_proto.events subscriber received `frozen` for the scope
#     frozen         `memguard frozen` lists the scope
#     resume         `memguard resume all` thaws it: cgroup.freeze reads 0
#     test           `memguard test` prints a memguard-test.slice/… unit; `memguard frozen` lists it
#     test-resume    `memguard resume all` clears it
#   phase 2 — daemon B: the shipped thresholds except [warn] low_avail_pct = avail % / 2 + 5,
#   which opens the (c) fall heuristic's `avail < 2 × low_avail_pct` gate on a machine with
#   plenty of free memory while `low` itself stays false, plus a warn hook on the test scopes.
#   These scopes run as the desktop user (SUDO_USER): a hook for a root-owned unit is refused.
#     r1-drain       swap-drain.json written by hand as a live drain (pid = our own sleeper,
#                    `updated` now): `memguard status` says `swapoff in progress` and a 2 GB
#                    allocation runs no warn hook in 30 s; then, that allocator gone and the
#                    drain ended, the same allocation runs the hook with a (c) reason for its
#                    own unit within 25 s (the control that the silence meant something)
#     r4-kill        `memguard kill <scope>` on a leader with one 1 GB child: the whole unit
#                    goes (a user's kill, unlike the automatic critical → kill, spares no
#                    leader), the reply names both pids
#   install — the real one, on this machine, once every test daemon and scope is gone:
#     status         install.sh exits 0, then status.sh exits 0
#     install-again  a second install.sh prints `memguard: nothing to change`
# Cleanup (EXIT trap): every process this script started is signalled by its literal pid —
# only while the pid still carries the start time recorded at spawn — and every scope it
# created is stopped by its unit name, never pkill/pgrep (R5); the private mktemp directory
# is removed. One run at a time (flock on /run/lock/memguard-integration.lock).
set -euo pipefail

PLAN=0
INNER=0
case "${1:-}" in
  --plan) PLAN=1 ;;
  "") ;;
  --inner) INNER=1 ;;   # the dbus-run-session re-exec of a real run: $2 is the directory the outer run made
  -h|--help) sed -n '2,45p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "usage: $0 [--plan]" >&2; exit 2 ;;
esac

here=$(cd "$(dirname "$0")" && pwd)
MOD=$(dirname "$here")
CG=/sys/fs/cgroup
OWNER=${SUDO_USER:-}

# ------------------------------------------------------------------ preconditions (both modes)
read -r mem_total_kb mem_avail_kb < <(awk '/^MemTotal:/ {t=$2} /^MemAvailable:/ {a=$2} END {print t, a}' /proc/meminfo)
avail_pct=$((mem_avail_kb * 100 / mem_total_kb))
crit_pct=$((avail_pct - 2))
until_pct=$((crit_pct + 1))
low_pct=$((avail_pct / 2 + 5))   # (c)'s gate avail < 2 × low_avail_pct holds with 10 points to spare; `low` (avail < low_avail_pct) stays false
three_gb_pct=$((3 * 1024 * 1024 * 100 / mem_total_kb))

precondition() {
  # 3 GB must move avail by more than the 2-point margin, and after it 15 % of MemTotal must
  # remain: phase 2 holds 2 GB (then 1 GB) under daemon B's shipped thresholds (critical at
  # avail < 10 %; the installed daemon is paused for the daemon phases) with 5 points to spare.
  local problems=()
  [ "$three_gb_pct" -ge 3 ] || problems+=("MemTotal $((mem_total_kb / 1024 / 1024)) GB: 3 GB is under 3 % of it, the allocation would not trip avail_pct = $crit_pct")
  [ "$avail_pct" -ge 20 ] || problems+=("MemAvailable is $avail_pct % of MemTotal, need >= 20 %")
  [ "$mem_avail_kb" -ge $((8 * 1024 * 1024)) ] || problems+=("MemAvailable $((mem_avail_kb / 1024)) MB, need >= 8 GB")
  [ $(((mem_avail_kb - 3 * 1024 * 1024) * 100 / mem_total_kb)) -ge 15 ] \
    || problems+=("MemAvailable $((mem_avail_kb / 1024)) MB minus 3 GB is under 15 % of MemTotal: the installed daemon could go critical during phase 2")
  [ -f "$CG/cgroup.controllers" ] || problems+=("no cgroup v2 at $CG")
  case "$OWNER" in
    "" | root) problems+=("SUDO_USER must name the desktop user (run through sudo, not as a root login)") ;;
  esac
  # a memory limit on the slices the scopes land in (a container, a VM profile, a drop-in)
  # would OOM-kill or throttle the allocators while /proc/meminfo looks fine
  local slice prop limit
  for slice in memguard.slice memguard-test.slice; do
    for prop in MemoryMax MemoryHigh; do
      limit=$(systemctl show -p "$prop" --value "$slice" 2>/dev/null || echo infinity)
      case "$limit" in
        "" | infinity) ;;
        *) [ "$limit" -ge $((4 * 1024 * 1024 * 1024)) ] 2>/dev/null \
             || problems+=("$slice $prop=$limit: under 4 GB, the test allocations would be killed or throttled") ;;
      esac
    done
  done
  local tool
  for tool in systemd-run systemctl dbus-run-session setpriv python3; do
    command -v "$tool" >/dev/null || problems+=("$tool not found")
  done
  if [ "${#problems[@]}" -gt 0 ]; then
    printf 'precondition: %s\n' "${problems[@]}" >&2
    return 1
  fi
}

# ------------------------------------------------------------------ guards, the private directory
if [ "$PLAN" = 1 ]; then
  TMP=/tmp/mg-it.XXXXXX          # what mktemp -d would print
  [ -n "$OWNER" ] || OWNER='<SUDO_USER>'
else
  if [ "${MEMGUARD_INTEGRATION:-}" != 1 ]; then
    echo "integration test not run: it allocates 3 GB, installs memguard and needs root;" >&2
    echo "  sudo MEMGUARD_INTEGRATION=1 $0   (or --plan to see the steps)" >&2
    exit 2
  fi
  [ "$(id -u)" = 0 ] || { echo "run as root: sudo MEMGUARD_INTEGRATION=1 $0" >&2; exit 1; }
  # one private, root-owned directory (never a fixed /tmp path a local user could pre-create),
  # made after the preconditions so a refused run leaves nothing, and handed to the
  # dbus-run-session re-exec as an argument — never read from the environment, since the
  # EXIT trap removes it recursively: an inherited name would be an arbitrary rm -rf as root
  if [ "$INNER" = 1 ]; then
    TMP=${2:-}
    case "$TMP" in
      /tmp/mg-it.??????) ;;
      *) echo "--inner: not a directory this script made: '$TMP'" >&2; exit 2 ;;
    esac
    [ -d "$TMP" ] && [ "$(stat -c %u "$TMP")" = 0 ] || { echo "--inner: $TMP is not a root-owned directory" >&2; exit 2; }
  else
    precondition || exit 1
    # one run at a time: every daemon's builtin test class matches every scope in
    # memguard-test.slice, so two runs would freeze and resume each other's allocators. The
    # lock fd is inherited through the exec below and held until the inner run exits.
    exec 9>/run/lock/memguard-integration.lock
    flock -n 9 || { echo "another integration run holds /run/lock/memguard-integration.lock" >&2; exit 1; }
    TMP=$(mktemp -d /tmp/mg-it.XXXXXX)
  fi
fi

# ------------------------------------------------------------------ names
TEST_SLICE=memguard-test.slice
TEST_SLICE_PATH=memguard.slice/memguard-test.slice     # a hyphenated slice nests under memguard.slice
SOCK_A=$TMP/sock
SOCK_B=$TMP/sock-b
EVENTS=$TMP/events.ndjson
HOOK_DIR=$TMP/hook                                     # owned by $OWNER: the hook runs as the unit's uid
HOOK=$HOOK_DIR/hook.sh
PAYLOADS=$HOOK_DIR/payloads.ndjson                     # one line per hook run: the JSON it got on stdin
ALLOC_UNIT=mg-it-alloc-$$
ALLOC_KEY=$TEST_SLICE_PATH/$ALLOC_UNIT.scope
ALLOC_PROGRAM='import time; b = bytearray(3 << 30); time.sleep(300)'
R1_UNIT=mg-it-r1-$$
R1C_UNIT=mg-it-r1-control-$$
# 2 GB in 256 MB steps over ~6 s: the unit's own growth ring sees it grow (the (c) reason
# names the fastest-growing unit, and a unit born at full size has no growth)
R1_PROGRAM='import time
c = []
for _ in range(8):
    c.append(bytearray(256 << 20))
    time.sleep(0.75)
time.sleep(300)'
R4_UNIT=mg-it-kill-$$
R4_KEY=$TEST_SLICE_PATH/$R4_UNIT.scope
# the leader prints its child's pid, reaps it once killed, and lives on
R4_PROGRAM='import subprocess, sys, time
c = subprocess.Popen([sys.executable, "-c", "import time; b = bytearray(1 << 30); time.sleep(300)"])
print(c.pid, flush=True)
c.wait()
time.sleep(300)'

# ------------------------------------------------------------------ helpers
plan() {
  # --plan: print this step's commands and its expected line, return 0 so the caller skips it
  [ "$PLAN" = 1 ] || return 1
  printf '%s\n' "$@"
  echo
}
ok() { echo "ok $1"; }
fail() {
  # the daemon logs live in $TMP, which the EXIT trap removes: show their tails now
  echo "FAIL $1: $2" >&2
  local log
  for log in "$TMP"/daemon-*.log; do
    [ -f "$log" ] || continue
    echo "--- $log (last 30 lines)" >&2
    tail -30 "$log" >&2
  done
  exit 1
}
wait_for() {
  # wait_for <seconds> <name> <why> <cmd...>: the command must succeed within the budget
  local budget=$1 name=$2 why=$3 i
  shift 3
  for ((i = 0; i < budget * 5; i++)); do
    if "$@"; then return 0; fi
    sleep 0.2
  done
  fail "$name" "$why after $budget s"
}
cli() { python3 "$MOD/memguard" "$@"; }
cli_a() { local cmd=$1; shift; cli "$cmd" "$@" --sock "$SOCK_A"; }
cli_b() { local cmd=$1; shift; cli "$cmd" "$@" --sock "$SOCK_B"; }
freeze_reads() { [ "$(cat "$CG/$1/cgroup.freeze" 2>/dev/null)" = "$2" ]; }
state_events() { grep -c -F '"event": "state"' "$EVENTS" 2>/dev/null || true; }
pid_gone() { ! kill -0 "$1" 2>/dev/null; }
file_has() { [ -s "$1" ]; }
no_frozen() { [ -z "$(cli_a frozen)" ]; }
status_calm() {
  # the daemon is past the critical episode: stage ok or warn on the machine line
  case "$(cli_a status | sed -n 1p)" in
    *"stage ok"* | *"stage warn"*) return 0 ;;
    *) return 1 ;;
  esac
}
status_b_draining() { [[ "$(cli_b status | sed -n 1p)" == *"swapoff in progress"* ]]; }
status_b_not_draining() { ! status_b_draining; }
# A scope in the test slice. In --scope mode systemd-run registers the scope and then execs
# the command itself (systemd-run(1): "executed by systemd-run itself as parent process"), so
# `scope_run … &; $!` is the workload's own pid, inside the scope, and a child of this shell
# (checked: `$!` of `systemd-run --scope sleep 3 &` reads comm=sleep in the new scope and
# `wait` returns when it ends). `as_user` runs the program as $OWNER: setpriv execs too, so
# the scope's leader is the user's python3 and a warn hook runs as that user.
scope_run() {
  local unit=$1 program=$2
  systemd-run --scope --collect --quiet --unit "$unit" --slice "$TEST_SLICE" python3 -c "$program"
}
scope_run_as_user() {
  local unit=$1 program=$2
  systemd-run --scope --collect --quiet --unit "$unit" --slice "$TEST_SLICE" \
    setpriv --reuid="$OWNER" --regid="$(id -g "$OWNER")" --init-groups python3 -c "$program"
}

# Every process we started, as "pid:starttime" (field 22 of /proc/<pid>/stat, in clock
# ticks since boot): bash reaps a dead background child on SIGCHLD, so its pid can be
# recycled before we `wait` for it — a signal goes out only while the pid still carries the
# start time we recorded, i.e. is still that process. The R4 grandchild is never listed.
pids=()
scopes=()     # every scope we created, stopped on EXIT by unit name
proc_start() {
  # the comm field may hold spaces: count from the closing parenthesis (starttime is the
  # 20th field after it)
  sed 's/^.*) //' "/proc/$1/stat" 2>/dev/null | awk '{print $20}'
}
track() {
  local st
  st=$(proc_start "$1")
  [ -n "$st" ] || return 0      # already gone: nothing to signal later
  pids+=("$1:$st")
}
forget_pid() {
  local keep=() entry
  for entry in "${pids[@]}"; do [ "${entry%%:*}" = "$1" ] || keep+=("$entry"); done
  pids=("${keep[@]}")
}
tracked_start() {
  local entry
  for entry in "${pids[@]}"; do
    if [ "${entry%%:*}" = "$1" ]; then echo "${entry#*:}"; return 0; fi
  done
  return 1
}
signal_if_same() {
  # signal_if_same <sig> <pid> <starttime>: the signal only reaches the process we started
  [ "$(proc_start "$2")" = "$3" ] || return 0
  kill "-$1" "$2" 2>/dev/null || true
}
cleanup() {
  local rc=$? entry pid st unit
  for entry in "${pids[@]}"; do signal_if_same TERM "${entry%%:*}" "${entry#*:}"; done
  for entry in "${pids[@]}"; do
    pid=${entry%%:*}
    st=${entry#*:}
    for _ in 1 2 3 4 5 6 7 8 9 10; do [ "$(proc_start "$pid")" = "$st" ] || break; sleep 0.3; done
    signal_if_same KILL "$pid" "$st"
    wait "$pid" 2>/dev/null || true
  done
  # the `memguard test` scope is named by the daemon (memguard-test-<epoch>); if the reply was
  # lost after the daemon created it, it is not in `scopes` yet: every such scope created
  # since our request is ours. A frozen scope is thawed first so `systemctl stop` is quick.
  if [ -n "${test_req_at:-}" ]; then
    local dir ts
    for dir in "$CG/$TEST_SLICE_PATH"/memguard-test-*.scope; do
      [ -d "$dir" ] || continue
      ts=${dir##*/memguard-test-}
      ts=${ts%.scope}
      [ "$ts" -ge "$test_req_at" ] 2>/dev/null || continue
      scopes+=("$(basename "$dir")")
    done
  fi
  for unit in "${scopes[@]}"; do
    echo 0 >"$CG/$TEST_SLICE_PATH/$unit/cgroup.freeze" 2>/dev/null || true
    systemctl stop "$unit" 2>/dev/null || true
    systemctl reset-failed "$unit" 2>/dev/null || true
  done
  [ "$restart_memguard" = 0 ] || systemctl start memguard.service 2>/dev/null || true
  [ "$restart_timer" = 0 ] || systemctl start swap-drain.timer 2>/dev/null || true
  rm -rf "$TMP"
  exit "$rc"
}
stop_pid() {
  # graceful stop of one of our processes (daemons: SIGTERM ends the loop and closes the socket)
  local st
  st=$(tracked_start "$1") && signal_if_same TERM "$1" "$st"
  wait "$1" 2>/dev/null || true
  forget_pid "$1"
}
kill_pid() {
  local st
  st=$(tracked_start "$1") && signal_if_same KILL "$1" "$st"
  wait "$1" 2>/dev/null || true
  forget_pid "$1"
}
start_daemon() {
  # start_daemon <config> <policy-dir> <sock> <state-dir> <log>: sets daemon_pid once the
  # socket exists (no command substitution: the daemon must stay this shell's child for `wait`)
  python3 "$MOD/memguard.py" --config "$1" --policy-dir "$2" --sock "$3" --state-dir "$4" --log "$5" \
    >"$5.stdout" 2>&1 &
  daemon_pid=$!
  track "$daemon_pid"
  local i
  for ((i = 0; i < 50; i++)); do
    [ -S "$3" ] && return 0
    kill -0 "$daemon_pid" 2>/dev/null || { cat "$5.stdout" >&2; fail daemon "daemon exited before opening $3"; }
    sleep 0.2
  done
  fail daemon "no socket at $3 after 10 s"
}
write_drain_state() {
  # a live drain as swap-drain would write it: our sleeper's pid, `updated` now
  python3 - "$1" "$2" <<'EOF'
import json, os, sys, time
path, pid = sys.argv[1], int(sys.argv[2])
now = time.time()
state = {"state": "draining", "pid": pid, "started": now - 5, "updated": now,
         "device": "/swap.img", "size_kb": 8 * 1024 * 1024, "left_kb": 1024 * 1024}
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(state, f)
os.replace(tmp, path)
EOF
}

DAEMON_A_CMD="python3 $MOD/memguard.py --config $TMP/critical.toml --policy-dir $TMP/policy1.d --sock $SOCK_A --state-dir $TMP/state-a --log $TMP/daemon-a.log &"
DAEMON_B_CMD="python3 $MOD/memguard.py --config $TMP/warn.toml --policy-dir $TMP/policy2.d --sock $SOCK_B --state-dir $TMP/state-b --log $TMP/daemon-b.log &"
SCOPE_CMD="systemd-run --scope --collect --quiet --slice $TEST_SLICE"
AS_USER="setpriv --reuid=$OWNER --regid=<gid> --init-groups"

# ------------------------------------------------------------------ steps
step_setup() {
  plan "# setup (MemTotal $((mem_total_kb / 1024)) MB, MemAvailable $((mem_avail_kb / 1024)) MB = $avail_pct %; 3 GB = $three_gb_pct % of MemTotal; desktop user $OWNER)" \
    "\$ TMP=\$(mktemp -d /tmp/mg-it.XXXXXX); chmod 755 \$TMP; mkdir -p \$TMP/home \$TMP/policy1.d \$TMP/policy2.d \$TMP/state-a \$TMP/state-b; export HOME=\$TMP/home" \
    "\$ exec dbus-run-session -- $0        # a scratch session bus, nothing reaches the desktop" \
    "\$ cat > $TMP/critical.toml   # [daemon] interval_s = 2; [critical] avail_pct = $crit_pct, freeze_until_avail_pct = $until_pct; [swap] trigger = false" \
    "\$ cat > $TMP/warn.toml       # [daemon] interval_s = 2; [warn] low_avail_pct = $low_pct; [swap] trigger = false   (the rest shipped)" \
    "\$ cp $MOD/policy.d/00-protected.toml $TMP/policy1.d/   # protected only: the builtin test class is the sole freezable one" \
    "\$ cp $MOD/policy.d/00-protected.toml $TMP/policy2.d/; cat > $TMP/policy2.d/90-it-hook.toml   # class it-hook: $TEST_SLICE_PATH/*.scope, warn -> notify exec = $HOOK, critical -> freeze" \
    "\$ mkdir $HOOK_DIR; cat > $HOOK         # #!/bin/sh: cat >> $PAYLOADS; chmod 755 $HOOK; chown -R $OWNER $HOOK_DIR" && return
  chmod 755 "$TMP"
  mkdir -p "$TMP/home" "$TMP/policy1.d" "$TMP/policy2.d" "$TMP/state-a" "$TMP/state-b" "$HOOK_DIR"
  cat >"$TMP/critical.toml" <<EOF
[daemon]
interval_s = 2
[critical]
avail_pct = $crit_pct
freeze_until_avail_pct = $until_pct
[swap]
trigger = false
EOF
  cat >"$TMP/warn.toml" <<EOF
[daemon]
interval_s = 2
[warn]
low_avail_pct = $low_pct
[swap]
trigger = false
EOF
  cp "$MOD/policy.d/00-protected.toml" "$TMP/policy1.d/"
  cp "$MOD/policy.d/00-protected.toml" "$TMP/policy2.d/"
  cat >"$TMP/policy2.d/90-it-hook.toml" <<EOF
[[class]]
name = "it-hook"
match = { cgroup = "$TEST_SLICE_PATH/*.scope" }
display = { resolver = "cgroup-name" }
actions = [
  { stage = "warn",     do = "notify", exec = "$HOOK" },
  { stage = "critical", do = "freeze" },
]
EOF
  cat >"$HOOK" <<EOF
#!/bin/sh
cat >> $PAYLOADS
echo >> $PAYLOADS
EOF
  chmod 755 "$HOOK"
  chown -R "$OWNER" "$HOOK_DIR"
}

step_daemon_a() {
  plan "# phase 1: daemon A and an events subscriber" \
    "\$ $DAEMON_A_CMD" \
    "\$ python3 -c 'import memguard_proto; for ev in memguard_proto.events(\"$SOCK_A\"): append to $EVENTS' &" \
    "  wait <= 10 s for $SOCK_A; then 3 s (one baseline sample)" && return
  start_daemon "$TMP/critical.toml" "$TMP/policy1.d" "$SOCK_A" "$TMP/state-a" "$TMP/daemon-a.log"
  daemon_a=$daemon_pid
  python3 - "$MOD" "$SOCK_A" "$EVENTS" <<'EOF' &
import json, sys
sys.path.insert(0, sys.argv[1])
import memguard_proto
with open(sys.argv[3], "a") as out:
    for ev in memguard_proto.events(sys.argv[2]):
        out.write(json.dumps(ev) + "\n")
        out.flush()
EOF
  subscriber=$!
  track "$subscriber"
  wait_for 5 event "subscriber got no acknowledgement" file_has "$EVENTS"
  sleep 3
}

step_freeze() {
  plan "# freeze" \
    "\$ $SCOPE_CMD --unit $ALLOC_UNIT python3 -c '$ALLOC_PROGRAM' &" \
    "  wait <= 10 s: $CG/$ALLOC_KEY/cgroup.freeze reads 1" \
    "-> ok freeze" && return
  scope_run "$ALLOC_UNIT" "$ALLOC_PROGRAM" &
  alloc_pid=$!
  track "$alloc_pid"
  scopes+=("$ALLOC_UNIT.scope")
  wait_for 10 freeze "$ALLOC_KEY/cgroup.freeze did not read 1 (log: $TMP/daemon-a.log)" freeze_reads "$ALLOC_KEY" 1
  ok freeze
}

step_event() {
  plan "# event" \
    "  wait <= 5 s: $EVENTS has a line with \"event\": \"frozen\" and \"unit\": \"$ALLOC_KEY\"" \
    "-> ok event" && return
  frozen_event() { grep -F '"event": "frozen"' "$EVENTS" | grep -q -F "\"unit\": \"$ALLOC_KEY\""; }
  wait_for 5 event "no frozen event for $ALLOC_KEY in $EVENTS" frozen_event
  ok event
}

step_frozen() {
  plan "# frozen" \
    "\$ memguard frozen --sock $SOCK_A        # a row ending in  [$ALLOC_KEY]" \
    "-> ok frozen" && return
  local out
  out=$(cli_a frozen) || fail frozen "memguard frozen exited $?"
  grep -q -F -- "[$ALLOC_KEY]" <<<"$out" || fail frozen "memguard frozen did not list $ALLOC_KEY: $out"
  ok frozen
}

step_resume() {
  plan "# resume (sent right after a tick's state event, so the next tick — which would re-freeze while the 3 GB is still held — is a full interval away)" \
    "  wait <= 5 s: one more \"event\": \"state\" line in $EVENTS" \
    "\$ memguard resume all --sock $SOCK_A    # prints: resumed $ALLOC_KEY" \
    "  $CG/$ALLOC_KEY/cgroup.freeze reads 0" \
    "-> ok resume" \
    "\$ kill -KILL <allocator pid>; wait <= 10 s for $CG/$ALLOC_KEY to disappear and memguard status to say stage ok|warn" && return
  local before out
  before=$(state_events)
  next_tick() { [ "$(state_events)" -gt "$before" ]; }
  wait_for 5 resume "no state event (is anything frozen?)" next_tick
  out=$(cli_a resume all) || fail resume "memguard resume all exited $?"
  [ "$out" = "resumed $ALLOC_KEY" ] || fail resume "unexpected reply: $out"
  freeze_reads "$ALLOC_KEY" 0 || fail resume "$ALLOC_KEY/cgroup.freeze still 1 after resume all"
  ok resume
  kill_pid "$alloc_pid"
  scope_gone() { [ ! -d "$CG/$ALLOC_KEY" ]; }
  wait_for 10 resume "$CG/$ALLOC_KEY still exists after the allocator was killed" scope_gone
  wait_for 15 resume "memguard status still critical after the allocation ended" status_calm
}

step_test() {
  plan "# test" \
    "\$ memguard test --sock $SOCK_A          # prints: test unit $TEST_SLICE_PATH/memguard-test-<ts>.scope frozen; …" \
    "\$ memguard frozen --sock $SOCK_A        # lists that unit" \
    "-> ok test" \
    "\$ memguard resume all --sock $SOCK_A    # prints: resumed $TEST_SLICE_PATH/memguard-test-<ts>.scope" \
    "\$ memguard frozen --sock $SOCK_A        # prints nothing" \
    "-> ok test-resume" \
    "\$ systemctl stop memguard-test-<ts>.scope" && return
  local out key unit
  test_req_at=$(date +%s)   # the daemon names the scope memguard-test-<epoch>: cleanup finds it even if the reply is lost
  out=$(cli_a test) || fail test "memguard test exited $?"
  case "$out" in
    "test unit $TEST_SLICE_PATH/memguard-test-"*".scope frozen;"*) ;;
    *) fail test "unexpected reply: $out" ;;
  esac
  key=${out#test unit }
  key=${key%% *}
  unit=$(basename "$key")
  scopes+=("$unit")
  out=$(cli_a frozen) || fail test "memguard frozen exited $?"
  grep -q -F -- "[$key]" <<<"$out" || fail test "memguard frozen did not list $key: $out"
  ok test
  out=$(cli_a resume all) || fail test-resume "memguard resume all exited $?"
  [ "$out" = "resumed $key" ] || fail test-resume "unexpected reply: $out"
  wait_for 5 test-resume "memguard frozen still lists a unit" no_frozen
  ok test-resume
  systemctl stop "$unit" 2>/dev/null || true
}

step_stop_a() {
  plan "# stop phase 1" \
    "\$ kill -TERM <subscriber pid> <daemon A pid>; wait" && return
  stop_pid "$subscriber"
  stop_pid "$daemon_a"
}

step_install() {
  plan "# install (the real one)" \
    "\$ $MOD/install.sh > $TMP/install-1.out           # exit 0" \
    "\$ $MOD/status.sh > $TMP/status.out                # exit 0" \
    "-> ok status" \
    "\$ $MOD/install.sh > $TMP/install-2.out           # prints: memguard: nothing to change" \
    "-> ok install-again" \
    "\$ rm -rf $TMP                                  # the EXIT trap" && return
  local rc
  "$MOD/install.sh" >"$TMP/install-1.out" 2>&1 || { rc=$?; cat "$TMP/install-1.out"; fail status "install.sh exited $rc (output above)"; }
  "$MOD/status.sh" >"$TMP/status.out" 2>&1 || { rc=$?; cat "$TMP/status.out"; fail status "status.sh exited $rc after install.sh (output above)"; }
  ok status
  "$MOD/install.sh" >"$TMP/install-2.out" 2>&1 || { rc=$?; cat "$TMP/install-2.out"; fail install-again "second install.sh exited $rc (output above)"; }
  grep -q -F "memguard: nothing to change" "$TMP/install-2.out" \
    || { cat "$TMP/install-2.out"; fail install-again "second install.sh did not print 'memguard: nothing to change' (output above)"; }
  ok install-again
}

step_daemon_b() {
  plan "# phase 2: daemon B (shipped thresholds, low_avail_pct = $low_pct, warn hook on the test scopes)" \
    "\$ $DAEMON_B_CMD" \
    "  wait <= 10 s for $SOCK_B; then 3 s" && return
  start_daemon "$TMP/warn.toml" "$TMP/policy2.d" "$SOCK_B" "$TMP/state-b" "$TMP/daemon-b.log"
  daemon_b=$daemon_pid
  sleep 3
}

step_r1() {
  plan "# r1-drain" \
    "\$ sleep 120 &                                         # the 'drain' pid the state file names" \
    "\$ write $TMP/state-b/swap-drain.json   # {state: draining, pid: <sleeper>, updated: now, left_kb: 1048576}" \
    "  wait <= 10 s: memguard status --sock $SOCK_B machine line contains 'swapoff in progress'" \
    "\$ $SCOPE_CMD --unit $R1_UNIT $AS_USER python3 -c '<2 GB in 256 MB steps over 6 s, then sleep>' &" \
    "  15 s; rewrite swap-drain.json (updated now); 15 s" \
    "  $PAYLOADS does not exist (no warn hook ran in the 30 s)" \
    "\$ kill -KILL <allocator pid>; wait <= 10 s for $CG/$TEST_SLICE_PATH/$R1_UNIT.scope to disappear" \
    "\$ kill -KILL <sleeper pid>; rm $TMP/state-b/swap-drain.json" \
    "  wait <= 10 s: the machine line no longer says 'swapoff in progress' (the fall ring restarts here)" \
    "\$ $SCOPE_CMD --unit $R1C_UNIT $AS_USER python3 -c '<the same 2 GB>' &" \
    "  wait <= 25 s: $PAYLOADS has a line with \"unit\": \"$TEST_SLICE_PATH/$R1C_UNIT.scope\" and a \"(c) MemAvailable falling\" reason (the hook ran as $OWNER)" \
    "-> ok r1-drain" \
    "\$ kill -KILL <control allocator pid>" && return
  sleep 120 &
  local sleeper=$! r1_pid r1c_pid
  track "$sleeper"
  write_drain_state "$TMP/state-b/swap-drain.json" "$sleeper"
  wait_for 10 r1-drain "memguard status machine line lacks 'swapoff in progress'" status_b_draining
  scope_run_as_user "$R1_UNIT" "$R1_PROGRAM" &
  r1_pid=$!
  track "$r1_pid"
  scopes+=("$R1_UNIT.scope")
  sleep 15
  write_drain_state "$TMP/state-b/swap-drain.json" "$sleeper"
  sleep 15
  [ ! -e "$PAYLOADS" ] || fail r1-drain "a warn hook ran during the drain: $(cat "$PAYLOADS")"
  kill_pid "$r1_pid"
  r1_scope_gone() { [ ! -d "$CG/$TEST_SLICE_PATH/$R1_UNIT.scope" ]; }
  wait_for 10 r1-drain "$R1_UNIT.scope still exists after its allocator was killed" r1_scope_gone
  kill_pid "$sleeper"
  rm -f "$TMP/state-b/swap-drain.json"
  wait_for 10 r1-drain "memguard status still says 'swapoff in progress' with the state file gone" status_b_not_draining
  scope_run_as_user "$R1C_UNIT" "$R1_PROGRAM" &
  r1c_pid=$!
  track "$r1c_pid"
  scopes+=("$R1C_UNIT.scope")
  control_hooked() {
    # grep -c reads every line: no early exit, so pipefail cannot turn a match into a failure
    [ "$(grep -F "\"unit\": \"$TEST_SLICE_PATH/$R1C_UNIT.scope\"" "$PAYLOADS" 2>/dev/null | grep -c -F "(c) MemAvailable falling")" -gt 0 ]
  }
  wait_for 25 r1-drain "no (c) warn hook for $R1C_UNIT.scope without a drain either: the silence proved nothing" control_hooked
  ok r1-drain
  kill_pid "$r1c_pid"
}

step_r4() {
  plan "# r4-kill" \
    "\$ $SCOPE_CMD --unit $R4_UNIT python3 -c '<leader: Popen a 1 GB python child, print its pid, wait for it>' > $TMP/r4-child.pid &" \
    "  wait <= 10 s for the child's pid; 5 s (two samples)" \
    "\$ memguard kill $R4_KEY --sock $SOCK_B    # prints: killed <leader pid> <child pid> (the whole unit: cgroup.kill)" \
    "  wait <= 5 s: kill -0 <child pid> fails; kill -0 <leader pid> fails" \
    "-> ok r4-kill" && return
  local child out
  scope_run "$R4_UNIT" "$R4_PROGRAM" >"$TMP/r4-child.pid" &
  leader=$!
  track "$leader"
  scopes+=("$R4_UNIT.scope")
  wait_for 10 r4-kill "the leader printed no child pid" file_has "$TMP/r4-child.pid"
  child=$(cat "$TMP/r4-child.pid")
  sleep 5
  out=$(cli_b kill "$R4_KEY") || fail r4-kill "memguard kill exited $?"
  [[ "$out" == "killed "* ]] || fail r4-kill "unexpected reply: $out (child $child)"
  for pid in "$leader" "$child"; do
    [[ " ${out#killed } " == *" $pid "* ]] || fail r4-kill "reply does not name pid $pid: $out"
  done
  wait_for 5 r4-kill "child $child still alive" pid_gone "$child"
  wait_for 5 r4-kill "leader $leader still alive (a user's kill takes the whole unit)" pid_gone "$leader"
  ok r4-kill
}

step_stop_b() {
  plan "# stop phase 2" \
    "\$ kill -TERM <daemon B pid>; kill -KILL <leader pid>; systemctl stop $R4_UNIT.scope" && return
  stop_pid "$daemon_b"
  kill_pid "$leader"
  systemctl stop "$R4_UNIT.scope" 2>/dev/null || true
}

step_pause_installed() {
  # an earlier install's memguard.service would sample the same test slice (the builtin
  # test class is in every daemon) with the owner's thresholds and could freeze our scopes
  # under daemons A and B; its swap-drain.timer could start a real swapoff, which the
  # sampler detects from SwapTotal/SwapFree alone and which would then mask the R1 control.
  # Both are stopped for the daemon phases; install.sh starts them again and the EXIT trap
  # starts them on any earlier exit. The producers are stopped first, then a drain already
  # running (stopping its timer does not stop the service) refuses the run: the EXIT trap
  # restores what was stopped.
  plan "# an installed memguard.service and swap-drain.timer, if active, are stopped until install.sh (re)starts them; a running swap-drain.service refuses the run" \
    "\$ systemctl is-active memguard.service && systemctl stop memguard.service" \
    "\$ systemctl is-active swap-drain.timer && systemctl stop swap-drain.timer" \
    "\$ systemctl is-active swap-drain.service && exit 1" && return
  if systemctl is-active --quiet memguard.service; then
    restart_memguard=1
    systemctl stop memguard.service
  fi
  if systemctl is-active --quiet swap-drain.timer; then
    restart_timer=1
    systemctl stop swap-drain.timer
  fi
  if systemctl is-active --quiet swap-drain.service; then
    fail precondition "a swap drain is running (swap-drain.service): retry once it is done"
  fi
}
restart_memguard=0
restart_timer=0

# ------------------------------------------------------------------ main
if [ "$PLAN" = 1 ]; then
  echo "memguard integration test — plan (nothing executed)"
  echo
  precondition || echo "(the real run would stop here)" >&2
else
  if [ "$INNER" = 0 ]; then
    # the exec below replaces this shell on success; until then (a precondition that fails,
    # an exec that cannot start) the private directory is this shell's to remove
    trap 'rm -rf "$TMP"' EXIT
  fi
  precondition || exit 1
  if [ "$INNER" = 0 ]; then
    # a scratch session bus and HOME: no notification, dialog or cache reaches the desktop
    mkdir -p "$TMP/home"
    HOME=$TMP/home exec dbus-run-session -- "$0" --inner "$TMP"
  fi
  trap cleanup EXIT
fi

step_setup
step_pause_installed
step_daemon_a
step_freeze
step_event
step_frozen
step_resume
step_test
step_stop_a
step_daemon_b
step_r1
step_r4
step_stop_b
step_install
[ "$PLAN" = 1 ] || echo "memguard integration: 10 ok"
