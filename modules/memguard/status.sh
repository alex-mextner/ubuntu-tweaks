#!/usr/bin/env bash
# memguard module status (module.toml [system] status; spec § Module layout): every shipped
# file installed with the rendered content and mode (the -.slice oomd drop-in as /tmp's
# placement dictates: ManagedOOMSwap=auto while /tmp is a tmpfs holding > 2 GB, kill once on
# disk — a drop-in rendered for the other state is drift), the units enabled and active, the
# dialog globally enabled, the owner in group memguard, vm.watermark_boost_factor = 0, no
# legacy mem-guard.sh swap-drain, no mem-sentinel once the owner's policy dir has a class,
# docker's cgroup-parent set. Exit 0 = installed and active, 3 = drift (each problem on its
# own `~`/`?` line). Informational lines: `oomd swap-kill: …`, `docker: restart pending`
# (containers outside docker-limited.slice; the installer never restarts docker),
# `mem-sentinel: kept (no user policy)` (migration pending, install.sh step 6) and `! rm is
# not GNU` (tmp-reaper's --one-file-system is a no-op under uutils).
# Needs no root for a readable install; same MEMGUARD_ROOT / MEMGUARD_<CMD> seams as install.sh.
set -euo pipefail

# shellcheck source=modules/memguard/files.sh  # as scripts/ci.sh runs it: from the repo root
source "$(dirname "${BASH_SOURCE[0]}")/files.sh"

case "${1:-}" in
  "") ;;
  -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "usage: $0" >&2; exit 2 ;;
esac

problems=0
bad() { echo "$1"; problems=$((problems + 1)); }

render=$(mktemp -d)
trap 'rm -rf "$render"' EXIT
render_table "$render"

for entry in "${files[@]}"; do
  IFS=: read -r src dst mode <<<"$entry"
  case "$(entry_state "$render/$src" "$R$dst" "$mode")" in
    same) ;;
    missing) bad "? $dst (missing)" ;;
    unreadable) bad "? $dst (not readable without sudo and the install stamp does not vouch for it)" ;;
    differs) bad "~ $dst" ;;
    mode) bad "~ $dst (mode $(stat -c %a "$R$dst"), want $mode)" ;;
  esac
done
for p in "${stale_dropins[@]}"; do
  bad "~ $p (oomd drop-in, slice no longer in the policy)"
done

for p in "${legacy_paths[@]}"; do
  is_legacy "$R$p" && bad "~ legacy swap-drain: $p still carries the mem-guard.sh header"
done

for u in "${units_active[@]}"; do
  state=$(tool systemctl is-active "$u" 2>/dev/null || true)
  [ "$state" = active ] || bad "~ $u ${state:-not-found}"
done
for u in "${units_enabled[@]}"; do
  state=$(tool systemctl is-enabled "$u" 2>/dev/null || true)
  [ "$state" = enabled ] || bad "~ $u ${state:-not-found}"
done
state=$(tool systemctl --global is-enabled "$dialog_unit" 2>/dev/null || true)
[ "$state" = enabled ] || bad "~ $dialog_unit not globally enabled (${state:-not-found})"
[ -e "$R/run/memguard/sock" ] || bad "? /run/memguard/sock (missing: the daemon is not serving)"

if ! tool getent group memguard >/dev/null 2>&1; then
  bad "~ group memguard missing"
elif ! tool getent group memguard | grep -qE "[:,]$owner(,|\$)"; then
  bad "~ $owner not in group memguard"
fi

boost=$(tool sysctl -n vm.watermark_boost_factor 2>/dev/null || echo "?")
[ "$boost" = 0 ] || bad "~ vm.watermark_boost_factor = $boost (want 0)"
echo "oomd swap-kill: ManagedOOMSwap=$swap_mode ($swap_mode_reason)"

# mem-sentinel: drift once the owner's policy dir contributes a class (the installer then
# removes it); before that it is kept on purpose (install.sh step 6) and only reported
sentinel_left=0
for p in /etc/systemd/system/mem-sentinel.service /usr/local/sbin/mem-sentinel; do
  [ -e "$R$p" ] && sentinel_left=1
done
if [ "$sentinel_left" = 1 ]; then
  user_classes=$(python3 -B "$here/memguard_policy.py" --count "$owner_home/.config/memguard/policy.d" 2>/dev/null) || user_classes=0
  if [ "${user_classes:-0}" -lt 1 ]; then
    echo "mem-sentinel: kept (no user policy)"
  else
    for p in /etc/systemd/system/mem-sentinel.service /usr/local/sbin/mem-sentinel; do
      [ -e "$R$p" ] && bad "~ mem-sentinel still installed: $p"
    done
  fi
fi

if [ -d "$R/etc/docker" ]; then
  daemon_json="$R/etc/docker/daemon.json"
  docker_state=0
  python3 - "$daemon_json" <<'EOF' || docker_state=$?
import json, sys
try:
    with open(sys.argv[1]) as f:
        data = json.load(f)
except FileNotFoundError:
    data = {}
except PermissionError:
    sys.exit(3)
except ValueError:
    sys.exit(2)
sys.exit(0 if isinstance(data, dict) and data.get("cgroup-parent") == "docker-limited.slice" else 1)
EOF
  if [ "$docker_state" = 3 ]; then
    echo "? /etc/docker/daemon.json (not readable without sudo; compared when run as root)"
  elif [ "$docker_state" != 0 ]; then
    bad "~ /etc/docker/daemon.json: no cgroup-parent docker-limited.slice"
  elif ids=$(tool docker ps -q 2>/dev/null) && [ -n "$ids" ]; then
    # containers started before the daemon picked up cgroup-parent sit outside the slice
    mapfile -t parents < <(echo "$ids" | xargs "${MEMGUARD_DOCKER:-docker}" inspect --format '{{.HostConfig.CgroupParent}}' 2>/dev/null || true)
    outside=0
    for parent in "${parents[@]}"; do
      [ "$parent" = docker-limited.slice ] || outside=$((outside + 1))
    done
    [ "$outside" = 0 ] || echo "docker: restart pending ($outside of ${#parents[@]} containers outside docker-limited.slice)"
  fi
fi

tool rm --version 2>/dev/null | head -1 | grep -q GNU ||
  echo "! rm is not GNU coreutils: tmp-reaper's --one-file-system is a no-op (uutils ignores it)"

if [ "$problems" = 0 ]; then
  echo "memguard status: ok"
  exit 0
fi
echo "memguard status: $problems problem(s); apply with: ubuntu-tweak apply --commit (it hands the profile's [modules.memguard] options to install.sh; a bare install.sh renders the shipped values)"
exit 3
