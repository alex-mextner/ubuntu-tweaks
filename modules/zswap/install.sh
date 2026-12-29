#!/usr/bin/env bash
# zswap module installer (spec docs/specs/memguard.md § Prerequisite: /tmp on disk + zswap):
# a zstd-compressed cache in RAM in front of the swapfile, so most swap-ins never touch the
# disk — the macOS "compressed memory" behaviour. Finding 2026-10-17: zswap was off, the 16 GB
# swapfile full of uncompressed tmpfs pages. Applied live (sysfs, in the order the kernel
# needs: compressor and zpool before enabled) and persisted: /etc/tmpfiles.d/zswap.conf
# (`w` lines, applied at boot) and /etc/modules-load.d/zswap-deps.conf for the backends that
# are loadable modules on this kernel (zstd here; zsmalloc is built in).
#
#   sudo modules/zswap/install.sh        show every change, then apply it
#   modules/zswap/install.sh --dry-run   only show it (no root needed); exit 3 = changes pending
#
# Idempotent: a second run prints "nothing to change". Legend: + new, ~ changed, * action.
# Revert by hand: echo N > /sys/module/zswap/parameters/enabled; rm the two files.
#
# Tests run this as a plain user: ZSWAP_ROOT=<dir> prefixes every path (/sys, /proc, /etc),
# ZSWAP_<CMD>=<stub> replaces modprobe/modinfo (files.sh).
set -euo pipefail

# shellcheck source=modules/zswap/files.sh  # as scripts/ci.sh runs it: from the repo root
source "$(dirname "${BASH_SOURCE[0]}")/files.sh"

dry=0
case "${1:-}" in
  --dry-run) dry=1 ;;
  "") ;;
  -h|--help) sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac
if [ -z "$R" ] && [ "$dry" = 0 ] && [ "$(id -u)" != 0 ]; then
  echo "run with sudo (or --dry-run to only see the changes)" >&2
  exit 1
fi
if [ ! -d "$R$params_dir" ]; then
  echo "$params_dir: missing — this kernel has no zswap (CONFIG_ZSWAP)" >&2
  exit 1
fi

render=$(mktemp -d)
trap 'rm -rf "$render"' EXIT
render_table "$render"

pending=0
note() { echo "$1"; pending=1; }

# the files
changed=()
for entry in "${files[@]}"; do
  IFS=: read -r src dst mode <<<"$entry"
  out="$render/$src"
  case "$(entry_state "$out" "$R$dst" "$mode")" in
    same) continue ;;
    missing) note "+ $dst (new, mode $mode, $(wc -l <"$out") lines rendered from modules/zswap/files.sh)" ;;
    differs)
      note "~ $dst"
      diff -u --label "$dst (installed)" --label "$dst (new)" "$R$dst" "$out" || true
      [ "$(stat -c %a "$R$dst")" = "$mode" ] || echo "  mode $(stat -c %a "$R$dst") -> $mode" ;;
    mode) note "~ $dst (mode $(stat -c %a "$R$dst") -> $mode)" ;;
  esac
  changed+=("$entry")
done

# the live parameters, in table order; a parameter the kernel lacks is skipped and said so
writes=()
for entry in "${params[@]}"; do
  IFS=: read -r name value <<<"$entry"
  if [ ! -e "$R$params_dir/$name" ]; then
    echo "  $params_dir/$name: absent on this kernel, skipped"
    continue
  fi
  now=$(param_now "$name")
  [ "$now" = "$value" ] && continue
  note "* $params_dir/$name: $now -> $value"
  writes+=("$name:$value")
done

if [ "$pending" = 0 ]; then
  echo "zswap: nothing to change"
elif [ "$dry" = 1 ]; then
  echo "zswap: dry run, nothing changed; apply with: sudo $here/install.sh"
else
  for entry in "${changed[@]}"; do
    IFS=: read -r src dst mode <<<"$entry"
    install -D -m "$mode" "$render/$src" "$R$dst"
    echo "installed $dst"
  done
  # the backends first: `compressor=zstd` needs the crypto module present, `enabled=Y` a zpool
  if [ "${#writes[@]}" -gt 0 ]; then
    for name in "${deps[@]}"; do
      is_module "$name" && { tool modprobe "$name"; echo "modprobe $name"; }
    done
  fi
  for entry in "${writes[@]}"; do
    IFS=: read -r name value <<<"$entry"
    echo "$value" >"$R$params_dir/$name"
    echo "$params_dir/$name <- $value"
  done
fi

echo "=== zswap status ==="
show_state
echo "verify: $here/status.sh"
[ "$pending" = 0 ] || [ "$dry" = 0 ] || exit 3
