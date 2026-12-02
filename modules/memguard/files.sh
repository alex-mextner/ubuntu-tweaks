# shellcheck shell=bash
# shellcheck disable=SC2034  # the tables below are read by the sourcing scripts
# Shared by install.sh and status.sh (sourced, not installed): the table of shipped files
# (spec docs/specs/memguard.md § Module layout), how the rendered ones are produced, and the
# two seams that let the tests run both scripts as a plain user against a fake root:
#   MEMGUARD_ROOT=<dir>     prefixed to every absolute target path (empty = the real root)
#   MEMGUARD_<CMD>=<stub>   replaces an external command: systemctl, groupadd, usermod,
#                           getent, sysctl, runuser, docker, findmnt, rm (status.sh's GNU check only)
# R5: nothing here signals a process; services are stopped through systemctl units only.

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
R=${MEMGUARD_ROOT:-}
# runuser, groupadd, usermod and sysctl live in /usr/sbin; a root shell under sudo-rs or pkexec
# may not have it in PATH (the same missing-sbin failure as swap-drain's runuser, ticket #24).
PATH="$PATH:/usr/local/sbin:/usr/sbin:/sbin"

# tool <cmd> <args...>: the real command, or its MEMGUARD_<CMD> stub.
tool() {
  local name=$1 var
  shift
  var="MEMGUARD_${name^^}"
  "${!var:-$name}" "$@"
}

# source : target : mode. Sources are relative to the module dir; targets absolute (prefixed
# with $R at use). Rendered entries (memguard.toml, the polkit rule, memguard.service) are
# produced by render_table into a scratch dir, everything else is copied verbatim.
files=(
  "memguard.py:/usr/local/sbin/memguard:755"
  "memguard_actions.py:/usr/local/lib/memguard/memguard_actions.py:644"
  "memguard_config.py:/usr/local/lib/memguard/memguard_config.py:644"
  "memguard_engine.py:/usr/local/lib/memguard/memguard_engine.py:644"
  "memguard_policy.py:/usr/local/lib/memguard/memguard_policy.py:644"
  "memguard_proto.py:/usr/local/lib/memguard/memguard_proto.py:644"
  "memguard_sample.py:/usr/local/lib/memguard/memguard_sample.py:644"
  "memguard_swap.py:/usr/local/lib/memguard/memguard_swap.py:644"
  "memguard:/usr/local/bin/memguard:755"
  "memguard-dialog.py:/usr/local/libexec/memguard/dialog:755"
  "docker-name:/usr/local/libexec/memguard/docker-name:755"
  "swap-drain:/usr/local/sbin/swap-drain:755"
  "tmp-reaper:/usr/local/sbin/tmp-reaper:755"
  "memguard.toml:/etc/memguard/memguard.toml:644"
  "policy.d/00-protected.toml:/etc/memguard/policy.d/00-protected.toml:644"
  "policy.d/10-desktop.toml:/etc/memguard/policy.d/10-desktop.toml:644"
  "policy.d/20-docker.toml:/etc/memguard/policy.d/20-docker.toml:644"
  "memguard.service:/etc/systemd/system/memguard.service:644"
  "memguard-dialog.service:/etc/systemd/user/memguard-dialog.service:644"
  "swap-drain.service:/etc/systemd/system/swap-drain.service:644"
  "swap-drain.timer:/etc/systemd/system/swap-drain.timer:644"
  "tmp-reaper.service:/etc/systemd/system/tmp-reaper.service:644"
  "tmp-reaper.timer:/etc/systemd/system/tmp-reaper.timer:644"
  "docker-limited.slice:/etc/systemd/system/docker-limited.slice:644"
  "oomd/-.slice.conf:/etc/systemd/system/-.slice.d/90-memguard.conf:644"
  "oomd/oomd.conf:/etc/systemd/oomd.conf.d/90-memguard.conf:644"
  "earlyoom.default:/etc/default/earlyoom:644"
  "92-memguard.sysctl.conf:/etc/sysctl.d/92-memguard.conf:644"
  "93-memguard-reclaim.sysctl.conf:/etc/sysctl.d/93-memguard-reclaim.conf:644"
  "50-memguard-swap-drain.rules:/etc/polkit-1/rules.d/50-memguard-swap-drain.rules:644"
  "logrotate:/etc/logrotate.d/memguard:644"
)

# Units the installer enables and status checks (system scope), plus the two kill layers.
units_enabled=(memguard.service swap-drain.timer tmp-reaper.timer)
units_active=(memguard.service swap-drain.timer tmp-reaper.timer earlyoom.service systemd-oomd.service)
dialog_unit=memguard-dialog.service

# The desktop user, `owner` = the `user` of the rendered memguard.toml and the polkit rule: it gets
# group memguard, the ~/.config/memguard/policy.d directory and the dialog unit, and runs the heavy
# scan. In order: $MEMGUARD_USER (staged installs and tests only), SUDO_USER (the person running
# `sudo install.sh`), the account of PKEXEC_UID, the owner the installed memguard.service was
# rendered for (its --policy-dir /home/<owner>/...: a rootless --check renders what the install
# rendered), the shipped toml's `user`, the current account when it is not root.
toml_user() {
  python3 -B "$here/memguard_config.py" --config "$1" --get swap.user
}
resolve_owner() {
  owner=""
  [ -z "$R" ] || owner=${MEMGUARD_USER:-}
  [ -n "$owner" ] || { [ "${SUDO_USER:-}" != root ] && owner=${SUDO_USER:-}; }
  if [ -z "$owner" ] && [ -n "${PKEXEC_UID:-}" ]; then
    owner=$(tool getent passwd "$PKEXEC_UID" | cut -d: -f1 || true)
    [ "$owner" != root ] || owner=""  # a root shell is no desktop user, as for SUDO_USER
  fi
  if [ -z "$owner" ] && [ -f "$R/etc/systemd/system/memguard.service" ]; then
    owner=$(sed -n 's|^ExecStart=.*--policy-dir /home/\([^/]*\)/\.config/memguard/policy\.d.*|\1|p' \
      "$R/etc/systemd/system/memguard.service" | head -1)
  fi
  [ -n "$owner" ] || owner=$(toml_user "$here/memguard.toml")
  if [ -z "$owner" ] && [ "$(id -u)" != 0 ]; then owner=$(id -un); fi
  if [ -z "$owner" ]; then
    echo "memguard.toml: user is not set and no SUDO_USER/PKEXEC_UID" >&2
    return 1
  fi
  if ! [[ $owner =~ ^[A-Za-z_][A-Za-z0-9_.-]*\$?$ ]]; then
    echo "memguard: refusing user name '$owner'" >&2
    return 1
  fi
  owner_home="$R/home/$owner"
}

# Legacy files of root-fixes/mem-guard.sh: the hand-installed swap-drain (header "installed by
# mem-guard.sh") and its hourly timer/service (Description "... (mem-guard)").
legacy_paths=(/usr/local/sbin/swap-drain /etc/systemd/system/swap-drain.timer /etc/systemd/system/swap-drain.service)
is_legacy() {
  [ -f "$1" ] && head -3 "$1" | grep -q 'installed by mem-guard\.sh\|(mem-guard)'
}

# The oomd swap-kill layer (-.slice ManagedOOMSwap) is `kill` only while /tmp is on disk. A
# tmpfs /tmp holding more than 2 GB fills swap with file pages that belong to no process, so
# "kill the biggest swap user" kills an unrelated cgroup with RAM to spare (2026-10-17, an
# agent scope with 14 GB free). `auto` keeps the pressure layer and turns the swap layer off
# for the root slice. Sets swap_mode and swap_mode_reason (findmnt: fstype + bytes used).
swap_tmpfs_limit=$((2 * 1024 * 1024 * 1024))
swap_kill_mode() {
  local fstype used
  read -r fstype used < <(tool findmnt -bno FSTYPE,USED --target /tmp 2>/dev/null || echo "? 0")
  swap_mode="kill"
  swap_mode_reason="/tmp is on disk ($fstype): oomd swap-kill on"
  if [ "$fstype" = tmpfs ] && [ "${used:-0}" -gt "$swap_tmpfs_limit" ]; then
    swap_mode=auto
    swap_mode_reason="/tmp is a tmpfs holding $((used / 1024 / 1024 / 1024)) GB (> 2 GB): oomd swap-kill off (auto) until the tmp-on-disk module has taken effect (reboot)"
  elif [ "$fstype" = tmpfs ]; then
    swap_mode_reason="/tmp is a tmpfs holding $((used / 1024 / 1024)) MB (≤ 2 GB): oomd swap-kill on; it goes off (auto) past 2 GB, so apply the tmp-on-disk module"
  fi
}

# render_table <scratch dir>: every table source as it will be installed, under <dir>/<src>;
# appends the per-slice oomd drop-ins the policy asks for ([oomd] pressure_kill, shipped
# policy.d plus the owner's ~/.config/memguard/policy.d). Sets user/owner/owner_home and
# swap_mode (the -.slice drop-in is rendered with it).
render_table() {
  local render=$1 entry src dst mode out slice slices policy_dirs
  mkdir -p "$render/oomd" "$render/policy.d"
  resolve_owner
  user=$owner
  # the shipped file with `user` set to the desktop user, then the profile's [modules.memguard] options
  # (UBUNTU_TWEAK_MODULE_CONFIG): the same bytes for the install and for --check. A bad option aborts.
  sed "s|^user = \"[^\"]*\"|user = \"$user\"|" "$here/memguard.toml" |
    python3 -B "$here/memguard_options.py" >"$render/memguard.toml" || return 1
  swap_kill_mode
  for entry in "${files[@]}"; do
    IFS=: read -r src dst mode <<<"$entry"
    out="$render/$src"
    case "$src" in
      memguard.toml) ;;
      *.rules) sed "s/@USER@/$user/g" "$here/$src" >"$out" ;;
      memguard.service) sed "s/@USER@/$owner/g" "$here/$src" >"$out" ;;
      oomd/-.slice.conf) sed "s/@SWAP_MODE@/$swap_mode/g" "$here/$src" >"$out" ;;
      *) cp "$here/$src" "$out" ;;
    esac
  done
  policy_dirs=("$here/policy.d")
  [ -d "$owner_home/.config/memguard/policy.d" ] && policy_dirs+=("$owner_home/.config/memguard/policy.d")
  # a policy that does not load is the installer's error, not something to render around
  slices=$(python3 -B - "$here" "${policy_dirs[@]}" <<'EOF'
import sys
sys.path.insert(0, sys.argv[1])
import memguard_policy
try:
    policy = memguard_policy.load_policy(sys.argv[2:])
except memguard_policy.PolicyError as e:
    print(f"memguard policy: {e}", file=sys.stderr)
    sys.exit(1)
print("\n".join(policy.oomd_pressure_kill))
EOF
  ) || return 1
  for slice in $slices; do
    out="oomd/$slice.d.conf:/etc/systemd/system/$slice.d/90-memguard.conf:644"
    if [[ " ${files[*]} " == *":/etc/systemd/system/$slice.d/90-memguard.conf:"* ]]; then
      # -.slice: its drop-in is the shipped ManagedOOMSwap (kill/auto by swap_kill_mode); a
      # pressure kill on the root slice would make oomd kill anywhere, so the entry is refused
      echo "! policy [oomd] pressure_kill lists $slice: not rendered, its drop-in is shipped by the module" >&2
      continue
    fi
    if [ "$(tool systemctl show -p LoadState --value "$slice" 2>/dev/null || true)" != loaded ]; then
      # a slice only a user manager knows (rig's omp.slice lives in ~/.config/systemd/user):
      # a system drop-in would be dead letter at best; the slice owner carries its own setting
      echo "! policy [oomd] pressure_kill lists $slice: not a system-manager slice (a user manager's?), no drop-in rendered" >&2
      continue
    fi
    printf '# installed by ubuntu-tweaks/memguard -> /etc/systemd/system/%s.d/90-memguard.conf\n' "$slice" >"$render/oomd/$slice.d.conf"
    printf '# [oomd] pressure_kill of the policy: systemd-oomd kills in this slice at its pressure limit.\n' >>"$render/oomd/$slice.d.conf"
    printf '[Slice]\nManagedOOMMemoryPressure=kill\n' >>"$render/oomd/$slice.d.conf"
    files+=("$out")
  done
  # drop-ins this module wrote for slices the policy no longer lists: left alone, oomd would
  # keep pressure-killing there (absolute target paths, without $R)
  stale_dropins=()
  for out in "$R"/etc/systemd/system/*.slice.d/90-memguard.conf; do
    [ -f "$out" ] || continue
    head -1 "$out" | grep -q '^# installed by ubuntu-tweaks/memguard' || continue
    dst=${out#"$R"}
    [[ " ${files[*]} " == *":$dst:"* ]] || stale_dropins+=("$dst")
  done
  # the install stamp: one `mode sha256 path` line per file above, so a rootless --check can vouch
  # for the polkit rule it cannot read. It is a table entry itself: a missing or stale stamp is drift.
  : >"$render/installed.sha256"
  for entry in "${files[@]}"; do
    IFS=: read -r src dst mode <<<"$entry"
    printf '%s %s %s\n' "$mode" "$(sha256sum <"$render/$src" | cut -d' ' -f1)" "$R$dst" >>"$render/installed.sha256"
  done
  files+=("installed.sha256:/etc/memguard/installed.sha256:644")
}

# The install stamp (<R>/etc/memguard/installed.sha256: `mode sha256 path` per shipped file, written
# by the last root install) lets a rootless run vouch for the one place it cannot read: the polkit
# rules directory (root:polkitd 0750). Only the rendered content of a file inside it is trusted
# this way; any other unreadable file stays unverified.
stamp_file="$R/etc/memguard/installed.sha256"
rules_dir="$R/etc/polkit-1/rules.d"
stamp_vouches() {
  grep -qxF -- "$3 $(sha256sum <"$1" | cut -d' ' -f1) $2" "$stamp_file" 2>/dev/null
}

# entry_state <rendered> <target> <mode>: same | missing | differs | mode | unreadable.
# A parent we cannot search hides the file from a rootless run: that is "unreadable" (never
# "missing"), unless it is the polkit rules directory and the install stamp holds this exact
# rendering. Only the search bit matters: a 0711 parent still lets the file be opened by name.
entry_state() {
  local out=$1 dst=$2 mode=$3 parent
  parent=$(dirname "$dst")
  if [ -d "$parent" ] && [ ! -x "$parent" ]; then
    if [ "$parent" = "$rules_dir" ] && stamp_vouches "$out" "$dst" "$mode"; then echo same; else echo unreadable; fi
  elif [ ! -e "$dst" ]; then echo missing
  elif [ ! -r "$dst" ]; then echo unreadable
  elif ! cmp -s "$dst" "$out"; then echo differs
  elif [ "$(stat -c %a "$dst")" != "$mode" ]; then echo mode
  else echo same
  fi
}
