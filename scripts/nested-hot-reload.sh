#!/bin/sh
# Nested-shell proof of hot reload (ticket #207): a headless GNOME Shell with the real extensions loads a NEW
# extension directory at runtime, runs the NEW version of a changed extension after a reload, and survives 20 reloads
# of each of five real extensions with a clean log and no growth of signal handlers or actors.
#
# Usage: scripts/nested-hot-reload.sh
# Env:
#   HOT_RELOAD_OUT      where shell.log, bus.log and results.json go (default ./hot-reload-out)
#   HOT_RELOAD_CYCLES   reloads per real extension (default 20)
#   HOT_RELOAD_REAL     comma list of the extensions to cycle (default: the five the owner runs)
#   HYPERDOCK_SRC       the dock's source tree (default gnome-extensions/hyperdock of this checkout)
#   NESTED_SHELL_ENV    the guarded launcher library (default gnome-extensions/hyperdock/tools/nested-shell-env.sh)
#
# Isolation: the launcher library gives a private D-Bus session and temporary HOME/XDG dirs (no real dconf, no
# real bus, no systemd call). On top of that this script runs inside `bwrap --unshare-net` (no real network:
# GSConnect would otherwise bind its LAN port and announce a fake device to the phones), keeps the GSettings of the
# nested Shell in a keyfile of its own, and checks afterwards that the real session's environment is unchanged and
# that `dconf watch /` saw no write that names anything this scenario creates.
#
# Exit codes: 0 all checks ok, 1 a check failed, 2 the shell could not start or the launcher refused.

REPO=$(cd "$(dirname "$0")/.." && pwd)
OUT=${HOT_RELOAD_OUT:-$PWD/hot-reload-out}
OUT=$(mkdir -p "$OUT" && cd "$OUT" && pwd)
NESTED_SHELL_ENV=${NESTED_SHELL_ENV:-$REPO/gnome-extensions/hyperdock/tools/nested-shell-env.sh}
HYPERDOCK_SRC=${HYPERDOCK_SRC:-$REPO/gnome-extensions/hyperdock}
DOCK=hyperdock@alex-mextner.github.com
HOST=shell-hot-reload@ubuntu-tweaks
REAL_DEFAULT="$DOCK,quiet-notifications@ubuntu-tweaks,english-in-overview@ultra,allowlockedremotedesktop@kamens.us,gsconnect@andyholmes.github.io"

if [ -z "$HOT_RELOAD_GUARDED" ]; then
	# Outer stage: what must be true of the real session before and after. Needs the real bus, so it runs before the
	# launcher drops it; the real bus is only read (dconf watch, show-environment).
	HOT_RELOAD_GUARDED=1
	export HOT_RELOAD_GUARDED
	systemctl --user show-environment | sort >"$OUT/env.before"
	dconf watch / >"$OUT/dconf-watch.txt" 2>&1 &
	WATCH_PID=$!
	if command -v bwrap >/dev/null 2>&1 && [ -z "$HOT_RELOAD_NO_NETNS" ]; then
		bwrap --dev-bind / / --unshare-net --die-with-parent sh "$0" "$@"
	else
		echo "nested-hot-reload: bwrap missing: running WITHOUT a network namespace, GSConnect is left out"
		HOT_RELOAD_REAL_DEFAULT=${REAL_DEFAULT%,*} sh "$0" "$@"
	fi
	STATUS=$?
	kill "$WATCH_PID" 2>/dev/null
	wait "$WATCH_PID" 2>/dev/null
	systemctl --user show-environment | sort >"$OUT/env.after"
	if ! cmp -s "$OUT/env.before" "$OUT/env.after"; then
		echo "GUARD FAIL: the user's systemd environment changed:"
		diff "$OUT/env.before" "$OUT/env.after"
		STATUS=1
	fi
	if grep -E -q 'hot-reload|hotreloadprobe|reload-probe|nested' "$OUT/dconf-watch.txt"; then
		echo "GUARD FAIL: the real dconf saw a write that names this scenario:"
		grep -E 'hot-reload|hotreloadprobe|reload-probe|nested' "$OUT/dconf-watch.txt"
		STATUS=1
	else
		echo "guard: systemd environment unchanged; $(grep -c '^/' "$OUT/dconf-watch.txt") real dconf changes during the run, none naming this scenario"
	fi
	exit "$STATUS"
fi

# shellcheck disable=SC1090  # the launcher library is a file of another repository, chosen at run time
. "$NESTED_SHELL_ENV"
[ -z "$NESTED_SHELL_INNER" ] && nested_shell_session "$OUT/bus.log" "$0" "$@"

WORK=$(mktemp -d)
DATA=$WORK/data
LOG=$OUT/shell.log
nested_shell_isolate "$WORK"
nested_shell_install_fixture "$DATA"
EXT=$DATA/gnome-shell/extensions
mkdir -p "$EXT"
: >"$LOG"
rm -f "$OUT/results.json"

SHELL_PID=
cleanup() {
	[ -n "$SHELL_PID" ] && kill "$SHELL_PID" 2>/dev/null
	[ -n "$SHELL_PID" ] && wait "$SHELL_PID" 2>/dev/null
	rm -rf "$WORK"
}
trap cleanup EXIT INT TERM

copy_extension() { # SOURCE_DIR UUID: a copy without VCS and dev directories
	mkdir -p "$EXT/$2"
	(cd "$1" && tar --exclude=.git --exclude=.worktrees --exclude=tests --exclude=tools --exclude=docs --exclude=ci \
		--exclude=agents --exclude=node_modules --exclude='*.md' -cf - .) | tar -xf - -C "$EXT/$2"
}

copy_extension "$REPO/gnome-extensions/$HOST" "$HOST"
copy_extension "$REPO/tests/nested/fixtures/counters@hot-reload.test" counters@hot-reload.test
copy_extension "$REPO/tests/nested/fixtures/order-probe@hot-reload.test" order-probe@hot-reload.test
copy_extension "$REPO/gnome-extensions/quiet-notifications@ubuntu-tweaks" quiet-notifications@ubuntu-tweaks
copy_extension "$REPO/gnome-extensions/english-in-overview@ultra" english-in-overview@ultra
copy_extension "$REPO/gnome-extensions/allowlockedremotedesktop@kamens.us" allowlockedremotedesktop@kamens.us
[ -f "$HYPERDOCK_SRC/metadata.json" ] || {
	echo "FAIL: $HYPERDOCK_SRC has no metadata.json (initialize the submodule or set HYPERDOCK_SRC)"
	exit 2
}
copy_extension "$HYPERDOCK_SRC" "$DOCK"

REAL=${HOT_RELOAD_REAL:-${HOT_RELOAD_REAL_DEFAULT:-$REAL_DEFAULT}}

# the nested Shell's GSettings: a keyfile under the private XDG_CONFIG_HOME, never dconf
GSETTINGS_BACKEND=keyfile
export GSETTINGS_BACKEND
# only the extensions under test are on, so one extension's cycles are not disturbed by another's teardown (the Shell
# disables and enables every extension loaded after the reloaded one)
LIST="'counters@hot-reload.test', 'order-probe@hot-reload.test', '$HOST'"
for uuid in $(echo "$REAL" | tr ',' ' '); do
	LIST="$LIST, '$uuid'"
done
gsettings set org.gnome.shell enabled-extensions "[$LIST]"
gsettings set org.gnome.shell disabled-extensions "[]"

nested_shell_start "$LOG" GSETTINGS_BACKEND=keyfile
nested_shell_wait_ready || exit 2

SCENARIO_REPO=$REPO SCENARIO_DATA=$DATA SCENARIO_LOG=$LOG SCENARIO_SHELL_PID=$SHELL_PID \
	SCENARIO_OUT=$OUT/results.json SCENARIO_CYCLES=${HOT_RELOAD_CYCLES:-20} SCENARIO_REAL=$REAL \
	/usr/bin/python3 "$REPO/tests/nested/hot_reload_scenario.py"
STATUS=$?
if [ "$STATUS" -ne 0 ]; then
	nested_shell_check_crash
	echo "HOT RELOAD: FAIL (log: $LOG)"
	exit 1
fi
echo "HOT RELOAD: PASS (results: $OUT/results.json, log: $LOG)"
