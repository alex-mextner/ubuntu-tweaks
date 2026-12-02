#!/usr/bin/env bash
# tmp-on-disk module status (module.toml [system] status): the tmpfiles rule installed as
# shipped and tmp.mount masked. Exit 0 = installed, 3 = drift (each problem on its own `~`
# line). `! /tmp is still tmpfs: reboot required` is informational: the install is complete,
# the mount changes at the next boot, and another install run would change nothing.
# Needs no root; same TMPONDISK_ROOT / TMPONDISK_<CMD> seams as install.sh.
set -euo pipefail

# shellcheck source=modules/tmp-on-disk/files.sh  # as scripts/ci.sh runs it: from the repo root
source "$(dirname "${BASH_SOURCE[0]}")/files.sh"

case "${1:-}" in
  "") ;;
  -h|--help) sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "usage: $0" >&2; exit 2 ;;
esac

problems=0
bad() { echo "$1"; problems=$((problems + 1)); }

for entry in "${files[@]}"; do
  IFS=: read -r src dst mode <<<"$entry"
  case "$(entry_state "$here/$src" "$R$dst" "$mode")" in
    same) ;;
    missing) bad "~ $dst missing" ;;
    differs) bad "~ $dst differs from modules/tmp-on-disk/$src" ;;
    mode) bad "~ $dst mode $(stat -c %a "$R$dst") (want $mode)" ;;
  esac
done

state=$(tool systemctl is-enabled "$mount_unit" 2>/dev/null || true)
[ "$state" = masked ] || bad "~ $mount_unit not masked (${state:-not-found}): /tmp comes back as tmpfs at boot"

fstype=$(tmp_fstype)
case "$fstype" in
  tmpfs) echo "! /tmp is still tmpfs: reboot required" ;;
  "?") echo "/tmp: unknown (findmnt failed)" ;;
  *) echo "/tmp: on disk ($fstype)" ;;
esac

if [ "$problems" = 0 ]; then
  echo "tmp-on-disk status: ok"
  exit 0
fi
echo "tmp-on-disk status: $problems problem(s); apply with: sudo $here/install.sh"
exit 3
