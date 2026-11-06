# shellcheck shell=bash
# shellcheck disable=SC2034  # the tables below are read by the sourcing scripts
# Shared by install.sh and status.sh (sourced, not installed): the zswap parameters this
# module sets, how the two persisted files are rendered for this kernel, and the seams that
# let the tests run both scripts as a plain user against a fake root:
#   ZSWAP_ROOT=<dir>     prefixed to every absolute path, /sys and /proc included (empty = real)
#   ZSWAP_<CMD>=<stub>   replaces an external command: modprobe, modinfo

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
R=${ZSWAP_ROOT:-}

# tool <cmd> <args...>: the real command, or its ZSWAP_<CMD> stub.
tool() {
  local name=$1 var
  shift
  var="ZSWAP_${name^^}"
  "${!var:-$name}" "$@"
}

params_dir=/sys/module/zswap/parameters

# Parameters in the order they must be written: compressor and zpool before enabled, or zswap
# starts with the defaults (lzo, zbud) and keeps them for the pages already stored. zpool is
# skipped where the kernel has no such parameter (zsmalloc is its only backend; kernel 7.0).
# 25 % of RAM is the pool cap (~11 GB on a 44 GB box); zstd compresses text scratch ~3:1.
params=(
  "compressor:zstd"
  "zpool:zsmalloc"
  "max_pool_percent:25"
  "shrinker_enabled:Y"
  "enabled:Y"
)
# the backends zswap needs loaded before tmpfiles.d enables it at boot (modules-load.d)
deps=(zstd zsmalloc)

# param_wanted <name>: the value, or nothing when the kernel lacks the parameter.
param_wanted() {
  local entry name value
  for entry in "${params[@]}"; do
    IFS=: read -r name value <<<"$entry"
    [ "$name" = "$1" ] || continue
    [ -e "$R$params_dir/$name" ] && echo "$value"
    return 0
  done
}

# param_now <name>: the live value; kernels print the chosen compressor among the available
# ones as `[zstd]`, so that form is unwrapped.
param_now() {
  local cur
  cur=$(cat "$R$params_dir/$1" 2>/dev/null) || { echo "?"; return; }
  if [[ $cur == *"["*"]"* ]]; then cur=${cur#*[}; cur=${cur%%]*}; fi
  echo "$cur"
}

# is_module <name>: a loadable .ko (modules-load.d needs it), not built in or absent.
is_module() {
  local f
  f=$(tool modinfo -F filename "$1" 2>/dev/null) || return 1
  [ -n "$f" ] && [ "$f" != "(builtin)" ]
}

# source : target : mode; both sources are rendered by render_table into a scratch dir.
# zswap-deps.conf is only in the table when at least one backend is a loadable module.
files=(
  "zswap.conf:/etc/tmpfiles.d/zswap.conf:644"
)

# render_table <scratch dir>: zswap.conf with one `w` line per parameter the kernel has
# (systemd-tmpfiles-setup applies them at boot, after modules-load), zswap-deps.conf with the
# backends that are modules.
render_table() {
  local render=$1 entry name value out modules=()
  out="$render/zswap.conf"
  {
    echo "# installed by ubuntu-tweaks/zswap -> /etc/tmpfiles.d/zswap.conf"
    echo "# zswap = compressed swap cache in RAM; applied by systemd-tmpfiles-setup at boot, enabled last."
    for entry in "${params[@]}"; do
      IFS=: read -r name value <<<"$entry"
      [ -n "$(param_wanted "$name")" ] || continue
      printf 'w %-45s - - - - %s\n' "$params_dir/$name" "$value"
    done
  } >"$out"
  for name in "${deps[@]}"; do
    is_module "$name" && modules+=("$name")
  done
  if [ "${#modules[@]}" -gt 0 ]; then
    out="$render/zswap-deps.conf"
    {
      echo "# installed by ubuntu-tweaks/zswap -> /etc/modules-load.d/zswap-deps.conf"
      echo "# zswap backends that are loadable modules on this kernel; loaded before tmpfiles.d/zswap.conf enables zswap."
      printf '%s\n' "${modules[@]}"
    } >"$out"
    [[ " ${files[*]} " == *" zswap-deps.conf:"* ]] || files+=("zswap-deps.conf:/etc/modules-load.d/zswap-deps.conf:644")
  fi
}

# entry_state <rendered> <target> <mode>: same | missing | differs | mode
entry_state() {
  local out=$1 dst=$2 mode=$3
  if [ ! -e "$dst" ]; then echo missing
  elif ! cmp -s "$dst" "$out"; then echo differs
  elif [ "$(stat -c %a "$dst")" != "$mode" ]; then echo mode
  else echo same
  fi
}

# show_state: the live parameters and the swap-in/out counters (zswpout > 0 = pages are
# being compressed; zswpin = served from the cache instead of the swapfile).
show_state() {
  local entry name
  for entry in "${params[@]}"; do
    IFS=: read -r name _ <<<"$entry"
    [ -e "$R$params_dir/$name" ] && echo "$name: $(param_now "$name")"
  done
  grep -E '^zswp(out|in) ' "$R/proc/vmstat" 2>/dev/null || echo "zswpout/zswpin: not in /proc/vmstat"
}
