# shellcheck shell=bash
# shellcheck disable=SC2034  # the table below is read by the sourcing scripts
# Shared by install.sh and status.sh (sourced, not installed): the shipped file, the unit this
# module masks, and the seams that let the tests run both scripts as a plain user:
#   TMPONDISK_ROOT=<dir>     prefixed to every absolute target path (empty = the real root)
#   TMPONDISK_<CMD>=<stub>   replaces an external command: systemctl, findmnt

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
R=${TMPONDISK_ROOT:-}

# tool <cmd> <args...>: the real command, or its TMPONDISK_<CMD> stub.
tool() {
  local name=$1 var
  shift
  var="TMPONDISK_${name^^}"
  "${!var:-$name}" "$@"
}

# source : target : mode (sources relative to the module dir, targets absolute, $R-prefixed at use)
files=(
  "tmp-on-disk.conf:/etc/tmpfiles.d/tmp-on-disk.conf:644"
)

# Ubuntu 26.04 mounts /tmp as tmpfs through this static unit; masked, /tmp is a plain 1777
# directory on the root fs from the next boot (systemd-tmpfiles keeps the mode).
mount_unit=tmp.mount

# entry_state <source> <target> <mode>: same | missing | differs | mode
entry_state() {
  local src=$1 dst=$2 mode=$3
  if [ ! -e "$dst" ]; then echo missing
  elif ! cmp -s "$dst" "$src"; then echo differs
  elif [ "$(stat -c %a "$dst")" != "$mode" ]; then echo mode
  else echo same
  fi
}

# tmp_fstype: the filesystem /tmp lives on now (tmpfs = still in RAM/swap until the reboot).
tmp_fstype() {
  tool findmnt -no FSTYPE --target /tmp 2>/dev/null || echo "?"
}
