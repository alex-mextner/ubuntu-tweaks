#!/usr/bin/env bash
# tmp-on-disk module installer (spec docs/specs/memguard.md § Prerequisite: /tmp on disk + zswap):
# masks tmp.mount so /tmp is a directory on the root fs from the next boot, and pins the
# age-clean rule /etc/tmpfiles.d/tmp-on-disk.conf (`q /tmp 1777 root root 10d`) that replaces
# the tmpfs size cap. Finding 2026-10-17: the 23 GB tmpfs /tmp held 19 GB of agent scratch,
# i.e. in RAM and in a permanently full swap, which made oomd's swap-kill fire with RAM free.
#
#   sudo modules/tmp-on-disk/install.sh        show every change, then apply it
#   modules/tmp-on-disk/install.sh --dry-run   only show it (no root needed); exit 3 = changes pending
#
# Nothing moves until the reboot: the running tmpfs stays mounted (unmounting it would pull
# the scratch from under every session), so the installer reports "reboot required" while
# /tmp is still a tmpfs. Idempotent: a second run prints "nothing to change".
# Legend: + new, ~ changed, * action.
# Revert by hand: systemctl unmask tmp.mount; rm /etc/tmpfiles.d/tmp-on-disk.conf; reboot.
#
# Tests run this as a plain user: TMPONDISK_ROOT=<dir> prefixes every target path,
# TMPONDISK_<CMD>=<stub> replaces systemctl/findmnt (files.sh).
set -euo pipefail

# shellcheck source=modules/tmp-on-disk/files.sh  # as scripts/ci.sh runs it: from the repo root
source "$(dirname "${BASH_SOURCE[0]}")/files.sh"

dry=0
case "${1:-}" in
  --dry-run) dry=1 ;;
  "") ;;
  -h|--help) sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "usage: $0 [--dry-run]" >&2; exit 2 ;;
esac
if [ -z "$R" ] && [ "$dry" = 0 ] && [ "$(id -u)" != 0 ]; then
  echo "run with sudo (or --dry-run to only see the changes)" >&2
  exit 1
fi

pending=0
note() { echo "$1"; pending=1; }

changed=()
for entry in "${files[@]}"; do
  IFS=: read -r src dst mode <<<"$entry"
  case "$(entry_state "$here/$src" "$R$dst" "$mode")" in
    same) continue ;;
    missing) note "+ $dst (new, mode $mode, $(wc -l <"$here/$src") lines from modules/tmp-on-disk/$src)" ;;
    differs)
      note "~ $dst"
      diff -u --label "$dst (installed)" --label "$dst (new)" "$R$dst" "$here/$src" || true
      [ "$(stat -c %a "$R$dst")" = "$mode" ] || echo "  mode $(stat -c %a "$R$dst") -> $mode" ;;
    mode) note "~ $dst (mode $(stat -c %a "$R$dst") -> $mode)" ;;
  esac
  changed+=("$entry")
done

mask=0
state=$(tool systemctl is-enabled "$mount_unit" 2>/dev/null || true)
if [ "$state" != masked ]; then
  note "* systemctl mask $mount_unit (now: ${state:-not-found})"
  mask=1
fi

if [ "$pending" = 0 ]; then
  echo "tmp-on-disk: nothing to change"
elif [ "$dry" = 1 ]; then
  echo "tmp-on-disk: dry run, nothing changed; apply with: sudo $here/install.sh"
else
  for entry in "${changed[@]}"; do
    IFS=: read -r src dst mode <<<"$entry"
    install -D -m "$mode" "$here/$src" "$R$dst"
    echo "installed $dst"
  done
  [ "$mask" = 0 ] || { tool systemctl mask "$mount_unit"; echo "masked $mount_unit"; }
fi

echo "=== tmp-on-disk status ==="
echo "$mount_unit: $(tool systemctl is-enabled "$mount_unit" 2>/dev/null || true) (want masked)"
fstype=$(tmp_fstype)
case "$fstype" in
  tmpfs) echo "/tmp: tmpfs — reboot required (the running tmpfs is never unmounted under live sessions)" ;;
  "?") echo "/tmp: unknown (findmnt failed)" ;;
  *) echo "/tmp: on disk ($fstype)" ;;
esac
echo "verify: $here/status.sh"
[ "$pending" = 0 ] || [ "$dry" = 0 ] || exit 3
