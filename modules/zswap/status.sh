#!/usr/bin/env bash
# zswap module status (module.toml [system] status): the two persisted files installed as
# rendered for this kernel and every live parameter at its shipped value (compressor zstd,
# zpool zsmalloc where the parameter exists, max_pool_percent 25, shrinker on, enabled).
# Prints the live parameters and zswpout/zswpin from /proc/vmstat. Exit 0 = installed and
# live, 3 = drift (each problem on its own `~` line).
# Needs no root; same ZSWAP_ROOT / ZSWAP_<CMD> seams as install.sh.
set -euo pipefail

# shellcheck source=modules/zswap/files.sh  # as scripts/ci.sh runs it: from the repo root
source "$(dirname "${BASH_SOURCE[0]}")/files.sh"

case "${1:-}" in
  "") ;;
  -h|--help) sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "usage: $0" >&2; exit 2 ;;
esac

problems=0
bad() { echo "$1"; problems=$((problems + 1)); }

if [ ! -d "$R$params_dir" ]; then
  echo "~ $params_dir missing: this kernel has no zswap"
  exit 3
fi

render=$(mktemp -d)
trap 'rm -rf "$render"' EXIT
render_table "$render"

for entry in "${files[@]}"; do
  IFS=: read -r src dst mode <<<"$entry"
  case "$(entry_state "$render/$src" "$R$dst" "$mode")" in
    same) ;;
    missing) bad "~ $dst missing" ;;
    differs) bad "~ $dst differs from the rendered modules/zswap/$src" ;;
    mode) bad "~ $dst mode $(stat -c %a "$R$dst") (want $mode)" ;;
  esac
done

for entry in "${params[@]}"; do
  IFS=: read -r name value <<<"$entry"
  [ -n "$(param_wanted "$name")" ] || continue
  now=$(param_now "$name")
  [ "$now" = "$value" ] || bad "~ $params_dir/$name = $now (want $value)"
done

show_state

if [ "$problems" = 0 ]; then
  echo "zswap status: ok"
  exit 0
fi
echo "zswap status: $problems problem(s); apply with: sudo $here/install.sh"
exit 3
