#!/usr/bin/env bash
# memguard module installer (spec docs/specs/memguard.md § Module layout, § Migration): the
# daemon and its libs, the CLI, the dialog (user unit), memguard.toml (the shipped file with the
# profile's [modules.memguard] options laid over it), policy.d, the kill layers (systemd-oomd
# drop-ins — the -.slice swap-kill rendered `auto` while /tmp is a tmpfs holding > 2 GB,
# `kill` once it is on disk —, earlyoom, docker-limited.slice + daemon.json cgroup-parent),
# swap hygiene (sysctl, the gated swap-drain and its 10-min timer, tmp-reaper), polkit rule,
# logrotate, and /etc/memguard/installed.sha256 (the stamp a rootless --check trusts for the
# polkit rule it cannot read).
#
#   sudo modules/memguard/install.sh        show every change, then apply it
#   modules/memguard/install.sh --dry-run   only show it (no root needed); exit 3 = changes pending
#   modules/memguard/install.sh --check     the same comparison for ubuntu-tweak (no footer, no
#                                           root): exit 0 = installed files, units and group
#                                           match the repo, 3 = drift
#
# The profile's options arrive as JSON in UBUNTU_TWEAK_MODULE_CONFIG (memguard_options.py): in the
# install and in --check alike; a bad option exits 1 before anything is written.
#
# Steps, in order: (0) remove root-fixes/mem-guard.sh's hand-installed swap-drain files (by
# header, never overwritten in place; its timer and a running service stopped first) (1) group
# memguard + the owner's membership (2) render and compare the files table (3) renames of the
# mem-guard files (4) install (5) sysctl, daemon-reload, restart what changed, enable the
# units, the dialog's user unit (6) once memguard.service is active, /run/memguard/sock exists,
# `memguard status` answers and the owner's ~/.config/memguard/policy.d contributes at least
# one class (the agent policy): disable and remove mem-sentinel — else it is kept and said so
# (7) remove the absorbed root-fixes scripts (8) status.
# Idempotent: a second run prints "nothing to change". Docker is never restarted (status.sh
# reports the pending restart). Legend: + new, ~ changed, > renamed, - removed, * action.
#
# Tests run this as a plain user against a fake root: MEMGUARD_ROOT=<dir> prefixes every
# target path, MEMGUARD_<CMD>=<stub> replaces systemctl/groupadd/usermod/getent/sysctl/
# runuser/docker/findmnt, MEMGUARD_HEALTH_TIMEOUT_S shortens the migration gate (files.sh).
set -euo pipefail

# shellcheck source=modules/memguard/files.sh  # as scripts/ci.sh runs it: from the repo root
source "$(dirname "${BASH_SOURCE[0]}")/files.sh"

dry=0
check=0
case "${1:-}" in
  --dry-run) dry=1 ;;
  --check) dry=1; check=1 ;;
  "") ;;
  -h|--help) sed -n '2,31p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "usage: $0 [--dry-run|--check]" >&2; exit 2 ;;
esac
if [ -z "$R" ] && [ "$dry" = 0 ] && [ "$(id -u)" != 0 ]; then
  echo "run with sudo (or --dry-run to only see the changes)" >&2
  exit 1
fi

# Syntax-check every shipped python file and load the shipped config before touching anything.
python3 -B - "$here" "${files[@]}" <<'EOF'
import ast, sys
here = sys.argv[1]
for entry in sys.argv[2:]:
    name = entry.split(":")[0]
    with open(f"{here}/{name}") as f:
        text = f.read()
    if name.endswith(".py") or text.startswith("#!/usr/bin/env python3"):
        ast.parse(text, name)
sys.path.insert(0, here)
import memguard_config
memguard_config.load_config(f"{here}/memguard.toml")
EOF

render=$(mktemp -d)
trap 'rm -rf "$render"' EXIT
render_table "$render"
for who in "$user" "$owner"; do
  tool getent passwd "$who" >/dev/null || { echo "memguard: user '$who' does not exist" >&2; exit 1; }
done
[ "$check" = 1 ] || echo "memguard: desktop user: $user"
# the per-user overrides this installer used to read are gone: say so instead of dropping them silently
old_cfg="$owner_home/.config/ubuntu-tweaks/config.toml"
if [ -f "$old_cfg" ] && python3 -B -c 'import sys, tomllib; d = tomllib.load(open(sys.argv[1], "rb")); sys.exit(0 if d.get("modules", {}).get("memguard", {}).get("config") else 1)' "$old_cfg" 2>/dev/null; then
  echo "memguard: ! $old_cfg [modules.memguard.config] is no longer read; move those keys to the profile's [modules.memguard.<section>] tables (docs/specs/memguard.md, Per-machine options)" >&2
fi
pending=0
note() { echo "$1"; pending=1; }

# module.toml [deps] apt: the kill layers and the dialog's GTK bindings must be installed
# (ubuntu-tweak apply installs them; a direct run checks), else step 5 would restart a unit
# that does not exist, halfway through the changes.
missing_pkgs=()
for pkg in $(python3 -B -c 'import sys, tomllib; print(" ".join(tomllib.load(open(sys.argv[1], "rb"))["deps"]["apt"]))' "$here/module.toml"); do
  tool dpkg -s "$pkg" >/dev/null 2>&1 || missing_pkgs+=("$pkg")
done
if [ "${#missing_pkgs[@]}" -gt 0 ]; then
  if [ "$dry" = 0 ]; then
    echo "missing packages (module.toml [deps] apt): sudo apt install ${missing_pkgs[*]}" >&2
    exit 1
  fi
  note "* apt packages missing (module.toml [deps] apt): sudo apt install ${missing_pkgs[*]}"
fi

# (0) legacy mem-guard.sh files: removed, not overwritten (R2)
legacy=()
for p in "${legacy_paths[@]}"; do
  if is_legacy "$R$p"; then
    note "- $p (legacy mem-guard.sh)"
    legacy+=("$p")
  fi
done

# (1) group memguard (socket and /run/memguard access) and the owner's membership
need_group=0
need_member=0
if ! tool getent group memguard >/dev/null 2>&1; then
  note "* group memguard: groupadd --system; usermod -aG memguard $owner (the session sees it after re-login)"
  need_group=1
  need_member=1
elif ! tool getent group memguard | grep -qE "[:,]$owner(,|\$)"; then
  note "* $owner: usermod -aG memguard (the session sees it after re-login)"
  need_member=1
fi

# (3) renames of the hand-installed files (spec § Migration); before the table, so the new
# name is never shadowed by a stale old one. The table then brings the content up to date.
renames=(
  "/etc/sysctl.d/92-mem-guard.conf:/etc/sysctl.d/92-memguard.conf"
  "/etc/systemd/system/-.slice.d/90-oomd-swap.conf:/etc/systemd/system/-.slice.d/90-memguard.conf"
  "/etc/systemd/oomd.conf.d/90-mem-guard.conf:/etc/systemd/oomd.conf.d/90-memguard.conf"
  "/var/log/hang-probe/sentinel.log:/var/log/memguard/sentinel.log"
)
moves=()
for entry in "${renames[@]}"; do
  IFS=: read -r old new <<<"$entry"
  if [ -e "$R$old" ] && [ ! -e "$R$new" ]; then
    note "> $old -> $new"
    moves+=("$entry")
  fi
done
# the file a target will hold once the pending renames are done (compared in the dry run)
installed_path() {
  local dst=$1 entry old new
  for entry in "${moves[@]}"; do
    IFS=: read -r old new <<<"$entry"
    [ "$new" = "$dst" ] && { echo "$R$old"; return; }
  done
  echo "$R$dst"
}

# (2) the files table; the -.slice drop-in's ManagedOOMSwap is rendered from /tmp's placement
[ "$check" = 1 ] || echo "oomd swap-kill (-.slice ManagedOOMSwap=$swap_mode): $swap_mode_reason"
changed=()
for entry in "${files[@]}"; do
  IFS=: read -r src dst mode <<<"$entry"
  out="$render/$src"
  cur=$(installed_path "$dst")
  # a legacy file is removed in step 0, not diffed against: its replacement is a new file
  [[ " ${legacy[*]} " == *" $dst "* ]] && cur="$R$dst.removed-in-step-0"
  case "$(entry_state "$out" "$cur" "$mode")" in
    same) continue ;;
    unreadable)
      # a file this run cannot read, and the install stamp does not vouch for it: unverified is drift
      note "? $dst: not readable without sudo and the install stamp does not vouch for it"
      continue ;;
    missing) note "+ $dst (new, mode $mode, $(wc -l <"$out") lines from modules/memguard/$src)" ;;
    differs)
      note "~ $dst"
      diff -u --label "$dst (installed)" --label "$dst (new)" "$cur" "$out" || true
      [ "$(stat -c %a "$cur")" = "$mode" ] || echo "  mode $(stat -c %a "$cur") -> $mode" ;;
    mode) note "~ $dst (mode $(stat -c %a "$cur") -> $mode)" ;;
  esac
  changed+=("$entry")
done

# docker: cgroup-parent merged into daemon.json (other keys kept), only where docker is set up.
# A daemon.json that is not a JSON object is refused here, before anything is changed: the
# merge would fail halfway through the run, and docker itself would not start on it either.
daemon_json="$R/etc/docker/daemon.json"
docker_merge=0
# exit 0 set, 1 to merge, 2 malformed (refused), 3 unreadable without sudo (compared on the real run)
docker_parent_state() {
  python3 - "$daemon_json" <<'EOF'
import json, sys
try:
    with open(sys.argv[1]) as f:
        data = json.load(f)
except FileNotFoundError:
    data = {}
except PermissionError:
    sys.exit(3)
except ValueError as e:
    print(f"not valid JSON: {e}", file=sys.stderr)
    sys.exit(2)
if not isinstance(data, dict):
    print(f"not a JSON object but {type(data).__name__}", file=sys.stderr)
    sys.exit(2)
sys.exit(0 if data.get("cgroup-parent") == "docker-limited.slice" else 1)
EOF
}
if [ -d "$R/etc/docker" ]; then
  docker_state=0
  docker_parent_state || docker_state=$?
  case "$docker_state" in
    0) ;;
    1) note '* /etc/docker/daemon.json: merge "cgroup-parent": "docker-limited.slice" (docker is not restarted)'
       docker_merge=1 ;;
    3) echo "? /etc/docker/daemon.json: not readable without sudo (compared on the real run)" ;;
    *) echo "/etc/docker/daemon.json cannot be merged into (see above); fix it by hand, nothing was changed" >&2
       exit 1 ;;
  esac
fi

# oomd drop-ins of slices the policy no longer lists
for p in "${stale_dropins[@]}"; do
  note "- $p (oomd drop-in, slice no longer in the policy)"
done

# units: system units enabled and active, the kill layers active, the dialog enabled for
# every user session. The legacy timer is disabled in step 0, so its replacement is always
# (re-)enabled. `active_now` remembers which units run: `enable --now` leaves a running unit's
# old process in place, so a changed one is restarted as well.
enable=()
active_now=()
for u in "${units_enabled[@]}"; do
  state=$(tool systemctl is-enabled "$u" 2>/dev/null || true)
  [ "$(tool systemctl is-active "$u" 2>/dev/null || true)" != active ] || active_now+=("$u")
  if [ "$u" = swap-drain.timer ] && [ "${#legacy[@]}" -gt 0 ]; then
    note "* $u (replaces the legacy timer): systemctl enable --now"
    enable+=("$u")
  elif [ "$state" != enabled ]; then
    note "* $u (${state:-not-found}): systemctl enable --now"
    enable+=("$u")
  elif [[ " ${active_now[*]} " != *" $u "* ]]; then
    note "* $u (enabled, inactive): systemctl start"
    enable+=("$u")
  fi
done
start=()
for u in "${units_active[@]}"; do
  [[ " ${units_enabled[*]} " == *" $u "* ]] && continue
  if [ "$(tool systemctl is-active "$u" 2>/dev/null || true)" != active ]; then
    note "* $u (inactive): systemctl start"
    start+=("$u")
  fi
done
dialog_enable=0
state=$(tool systemctl --global is-enabled "$dialog_unit" 2>/dev/null || true)
if [ "$state" != enabled ]; then
  note "* $dialog_unit (${state:-not-found}): systemctl --global enable"
  dialog_enable=1
fi

# mem-sentinel: replaced by the daemon, removed only once the daemon is healthy (step 6)
sentinel=()
for p in /etc/systemd/system/mem-sentinel.service /usr/local/sbin/mem-sentinel; do
  [ -e "$R$p" ] && sentinel+=("$p")
done
[ "${#sentinel[@]}" = 0 ] || note "* mem-sentinel.service: disable and remove once memguard is healthy"

# root-fixes scripts this module absorbed (spec § Migration); swap-hygiene2.sh and
# tmp-reaper.sh only once swap hygiene v2 is live here (watermark boost off, tmp-reaper.timer on)
fixes_dir="$owner_home/.cache/omp-supervisor/root-fixes"
fixes_rel="/home/$owner/.cache/omp-supervisor/root-fixes"
absorbed=()
for f in mem-guard.sh mem-sentinel.py mem-sentinel.service install-sentinel.sh; do
  if [ -e "$fixes_dir/$f" ]; then
    note "- $fixes_rel/$f (absorbed)"
    absorbed+=("$f")
  fi
done
v2_live() {
  [ "$(tool sysctl -n vm.watermark_boost_factor 2>/dev/null || echo 1)" = 0 ] &&
    [ "$(tool systemctl is-active tmp-reaper.timer 2>/dev/null || true)" = active ]
}
v2_fixes=()
for f in swap-hygiene2.sh tmp-reaper.sh; do
  [ -e "$fixes_dir/$f" ] && v2_fixes+=("$f")
done
if [ "${#v2_fixes[@]}" -gt 0 ] && v2_live; then
  for f in "${v2_fixes[@]}"; do note "- $fixes_rel/$f (absorbed)"; done
fi

if [ "$pending" = 0 ]; then
  echo "memguard: nothing to change"
  [ "$dry" = 1 ] && exit 0
elif [ "$dry" = 1 ]; then
  [ "$check" = 1 ] || echo "memguard: dry run, nothing changed; apply with: ubuntu-tweak apply --commit (a bare sudo $here/install.sh renders the shipped options, not the profile's)"
  exit 3
fi

if [ "$pending" = 1 ]; then
  reload=0
  restart_memguard=0
  restart_swap_timer=0
  restart_tmp_timer=0
  restart_oomd=0
  restart_earlyoom=0
  dialog_changed=0
  run_sysctl=0

  # (0) legacy removal: stop the hourly timer through its unit, wait out a drain it may have
  # started (the service file is about to go), then drop the files
  if [ "${#legacy[@]}" -gt 0 ]; then
    tool systemctl disable --now swap-drain.timer >/dev/null 2>&1 || true
    tool systemctl stop swap-drain.service >/dev/null 2>&1 || true
    for p in "${legacy[@]}"; do
      rm -f "$R$p"
      echo "removed $p"
    done
    reload=1
  fi
  for p in "${stale_dropins[@]}"; do
    rm -f "$R$p"
    echo "removed $p"
    reload=1
    restart_oomd=1
  done

  # (1) group
  [ "$need_group" = 0 ] || tool groupadd --system memguard
  [ "$need_member" = 0 ] || tool usermod -aG memguard "$owner"

  # directories: the trusted libexec dir (Debian's /usr/local is root:staff 2775, the daemon runs
  # only commands from this root-owned dir), the log dir, the owner's policy dir
  install -d -m 0755 "$R/usr/local/libexec/memguard"
  [ -n "$R" ] || chown root:root "$R/usr/local/libexec/memguard"
  install -d -m 0755 "$R/var/log/memguard"
  owner_group=$(id -gn "$owner")
  for d in "$owner_home/.config" "$owner_home/.config/memguard" "$owner_home/.config/memguard/policy.d"; do
    [ -d "$d" ] || install -d -m 0755 -o "$owner" -g "$owner_group" "$d"
  done

  # (3) renames
  for entry in "${moves[@]}"; do
    IFS=: read -r old new <<<"$entry"
    mv -n "$R$old" "$R$new"
    echo "moved $old -> $new"
  done

  # (4) the table
  for entry in "${changed[@]}"; do
    IFS=: read -r src dst mode <<<"$entry"
    install -D -m "$mode" "$render/$src" "$R$dst"
    echo "installed $dst"
    case "$dst" in /etc/systemd/system/*|/etc/systemd/user/*) reload=1 ;; esac
    case "$dst" in
      /etc/systemd/system/swap-drain.timer) restart_swap_timer=1 ;;
      /etc/systemd/system/tmp-reaper.timer) restart_tmp_timer=1 ;;
      /etc/systemd/system/memguard.service|/usr/local/sbin/memguard|/usr/local/lib/memguard/*|/etc/memguard/memguard.toml)
        restart_memguard=1 ;;
      /etc/systemd/system/-.slice.d/*|/etc/systemd/oomd.conf.d/*|/etc/systemd/system/*.slice.d/*) restart_oomd=1 ;;
      /etc/default/earlyoom) restart_earlyoom=1 ;;
      /etc/sysctl.d/*) run_sysctl=1 ;;
    esac
    # the running dialog keeps old code until restarted: its unit, its program, or the
    # protocol module it imports (shared with the daemon, so a protocol change restarts both)
    case "$dst" in
      /etc/systemd/user/*|/usr/local/libexec/memguard/dialog|/usr/local/lib/memguard/memguard_proto.py|/etc/memguard/memguard.toml)
        dialog_changed=1 ;;
    esac
  done

  # docker: merge, never restart. Written atomically (temp + rename, the file's own mode kept)
  # next to a daemon.json.memguard-bak copy of what was there.
  if [ "$docker_merge" = 1 ]; then
    python3 - "$daemon_json" <<'EOF'
import json, os, shutil, sys, tempfile
path = sys.argv[1]
try:
    with open(path) as f:
        data = json.load(f)
    shutil.copy2(path, path + ".memguard-bak")
    mode = os.stat(path).st_mode & 0o777
except FileNotFoundError:
    data, mode = {}, 0o644
data["cgroup-parent"] = "docker-limited.slice"
# a private (0600), uniquely named temp file: never a world-readable copy, never shared with
# a concurrent run; the mode is widened to the original's only on the finished file
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".daemon.json.memguard-")
try:
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=4)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)
except BaseException:
    os.unlink(tmp)
    raise
EOF
    echo "merged /etc/docker/daemon.json cgroup-parent (previous file: daemon.json.memguard-bak; restart docker when its containers may stop)"
  fi

  # (5) apply: sysctl, units
  [ "$run_sysctl" = 0 ] || tool sysctl --system >/dev/null
  [ "$reload" = 0 ] || tool systemctl daemon-reload
  [ "$restart_oomd" = 0 ] || tool systemctl restart systemd-oomd
  [ "$restart_earlyoom" = 0 ] || tool systemctl restart earlyoom
  for u in "${start[@]}"; do
    tool systemctl start "$u"          # a kill layer found stopped with its files unchanged
  done
  for u in "${units_enabled[@]}"; do
    case "$u" in
      memguard.service) want_restart=$restart_memguard ;;
      # a rewritten timer keeps its old schedule until restarted
      swap-drain.timer) want_restart=$restart_swap_timer ;;
      tmp-reaper.timer) want_restart=$restart_tmp_timer ;;
    esac
    if [[ " ${enable[*]} " == *" $u "* ]]; then
      tool systemctl enable --now "$u"      # also starts an enabled unit that is down
      # ... but leaves a running one as it was: a changed unit that was active is restarted
      [ "$want_restart" = 0 ] || [[ " ${active_now[*]} " != *" $u "* ]] || tool systemctl restart "$u"
    else
      [ "$want_restart" = 0 ] || tool systemctl restart "$u"
    fi
  done
  if [ "$dialog_enable" = 1 ]; then
    tool systemctl --global enable "$dialog_unit"
    tool systemctl --user -M "$owner@" start "$dialog_unit" >/dev/null 2>&1 || true
  elif [ "$dialog_changed" = 1 ]; then
    tool systemctl --user -M "$owner@" daemon-reload >/dev/null 2>&1 || true
    tool systemctl --user -M "$owner@" restart "$dialog_unit" >/dev/null 2>&1 || true
  fi

  # (6) migration gate: mem-sentinel goes only once the daemon demonstrably works
  if [ "${#sentinel[@]}" -gt 0 ]; then
    healthy=0
    deadline=$(( $(date +%s) + ${MEMGUARD_HEALTH_TIMEOUT_S:-60} ))
    while :; do
      if [ "$(tool systemctl show -p ActiveState --value memguard.service 2>/dev/null || true)" = active ] &&
         [ -e "$R/run/memguard/sock" ] &&
         tool runuser -u "$owner" -- "$R/usr/local/bin/memguard" status >/dev/null 2>&1; then
        healthy=1
        break
      fi
      [ "$(date +%s)" -lt "$deadline" ] || break
      sleep 1
    done
    if [ "$healthy" = 0 ]; then
      echo "memguard not healthy; mem-sentinel kept (memguard.service active, /run/memguard/sock and \`memguard status\` all needed)"
      exit 1
    fi
    # the daemon is only half the migration: mem-sentinel watched agent sessions, which
    # the shipped policy does not know. Until the owner's ~/.config/memguard/policy.d
    # contributes a class (rig drops 50-agents.toml there), both stay.
    user_classes=$(python3 -B "$here/memguard_policy.py" --count "$owner_home/.config/memguard/policy.d") || user_classes=0
    if [ "${user_classes:-0}" -lt 1 ]; then
      echo "mem-sentinel kept: no user policy class yet (install the agent policy, then run install.sh again)"
      sentinel=()
    fi
  fi
  if [ "${#sentinel[@]}" -gt 0 ]; then
    tool systemctl disable --now mem-sentinel.service >/dev/null 2>&1 || true
    for p in "${sentinel[@]}"; do
      rm -f "$R$p"
      echo "- $p (mem-sentinel)"
    done
    tool systemctl daemon-reload
  fi

  # (7) the absorbed root-fixes scripts
  if [ "${#v2_fixes[@]}" -gt 0 ] && v2_live; then
    absorbed+=("${v2_fixes[@]}")
  fi
  for f in "${absorbed[@]}"; do
    rm -f "$fixes_dir/$f"
    echo "removed $fixes_rel/$f"
  done
fi

# (8) status
echo "=== memguard status ==="
if [ "$need_member" = 1 ]; then
  # supplementary groups are fixed at login: the running desktop session, its user manager
  # and the dialog it starts cannot reach /run/memguard (0750) or the socket (0660) yet
  echo "! $owner joined group memguard: the current session (and its $dialog_unit) gains access at the next login;"
  echo "  the daemon, the timers and the CLI through runuser are unaffected"
fi
for u in "${units_active[@]}"; do
  echo "$u: $(tool systemctl is-enabled "$u" 2>/dev/null || true) $(tool systemctl is-active "$u" 2>/dev/null || true)"
done
echo "$dialog_unit (user): $(tool systemctl --global is-enabled "$dialog_unit" 2>/dev/null || true)"
echo "swap-drain.timer next: $(tool systemctl show -p NextElapseUSecRealtime --value swap-drain.timer 2>/dev/null || true)"
echo "oomd swap-kill: ManagedOOMSwap=$swap_mode ($swap_mode_reason)"
echo "memguard status (as $owner):"
tool runuser -u "$owner" -- "$R/usr/local/bin/memguard" status || true
echo "swap-drain decision now (as $owner, executes nothing):"
tool runuser -u "$owner" -- "$R/usr/local/bin/memguard" swap-drain --dry-run || true
echo "tmp-reaper --dry-run (what the timer would delete; nothing is deleted now):"
if [ -n "$R" ]; then
  TMP_REAPER_ROOT="$R/tmp" "$R/usr/local/sbin/tmp-reaper" --dry-run | tail -15 || true
else
  "$R/usr/local/sbin/tmp-reaper" --dry-run | tail -15 || true
fi
echo "verify: $here/status.sh; journalctl -u memguard -t swap-drain -t tmp-reaper --since -20min"
