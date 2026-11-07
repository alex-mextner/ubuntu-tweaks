#!/bin/sh
# Nested-shell proof of the error-intercept extension (not part of the default test run: it needs GNOME Shell).
#
#   scripts/error-intercept-proof/run.sh [OUT_DIR]      (default /tmp/error-intercept-proof-out)
#
# The nested headless shell is started only through the shared launcher of hyperdock, tools/nested-shell-env.sh
# (no core dumps so nothing reaches apport, private HOME and XDG dirs so the real monitors.xml is never read, display
# variables unset, fake Nautilus on the private bus, virtual keyboard and pointer on the seat, one retry after a crash
# of the shell). Point NESTED_SHELL_ENV at it; the default is the copy in the hyperdock submodule.
# Exit status 0 only if every check of nested_proof.py passed and nothing of this run is left behind.
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
OUT=$(realpath -m "${1:-/tmp/error-intercept-proof-out}")
NESTED_SHELL_ENV=${NESTED_SHELL_ENV:-$REPO/gnome-extensions/hyperdock/tools/nested-shell-env.sh}
if [ ! -r "$NESTED_SHELL_ENV" ]; then
	echo "run.sh: the shared nested-shell launcher is missing: $NESTED_SHELL_ENV (set NESTED_SHELL_ENV)" >&2
	exit 2
fi
# shellcheck disable=SC1090
. "$NESTED_SHELL_ENV"
mkdir -p "$OUT"
# gvfs started on the nested bus would run daemons (wsdd talks to the real LAN) that outlive the session
export GIO_USE_VFS=local GVFS_DISABLE_FUSE=1
if [ -z "$NESTED_SHELL_INNER" ]; then
	nested_shell_session "$OUT/bus.log" "$0" "$@" # never returns
	exit 2
fi

UUID=error-intercept@ubuntu-tweaks
PROBE_UUID=probe@error-intercept-harness
WORK=$(mktemp -d /tmp/ei-proof.XXXXXX)
LOG=$WORK/shell.log

# Whatever else the bus started (gvfsd*, wsdd, nautilus, a11y bus) carries this session's bus address in its
# environment; those, and only those, are ended by exact PID. Never matched by name, never the user's own.
end_session_processes() {
	[ -n "$DBUS_SESSION_BUS_ADDRESS" ] || return 0
	# never sweep on the user's own bus: that would end the whole desktop session
	case $DBUS_SESSION_BUS_ADDRESS in *"/run/user/$(id -u)/bus"*) return 0 ;; esac
	for _env in /proc/[0-9]*/environ; do
		_pid=${_env#/proc/}
		_pid=${_pid%/environ}
		case $(cat "/proc/$_pid/comm" 2>/dev/null) in tr | grep | cat | sleep | sh | run.sh | "") continue ;; esac
		[ "$_pid" = "$$" ] && continue
		if tr '\0' '\n' <"$_env" 2>/dev/null | grep -qxF "DBUS_SESSION_BUS_ADDRESS=$DBUS_SESSION_BUS_ADDRESS"; then
			echo "ending a process left by this session: pid $_pid $(tr '\0' ' ' <"/proc/$_pid/cmdline" 2>/dev/null)"
			kill -TERM "$_pid" 2>/dev/null
		fi
	done
}

cleanup() {
	if [ -n "$SHELL_PID" ] && nested_shell_alive "$SHELL_PID"; then
		kill -TERM "$SHELL_PID" 2>/dev/null
		_i=0
		while nested_shell_alive "$SHELL_PID" && [ $_i -lt 30 ]; do
			sleep 0.5
			_i=$((_i + 1))
		done
		nested_shell_alive "$SHELL_PID" && kill -KILL "$SHELL_PID" 2>/dev/null
	fi
	wait "$SHELL_PID" 2>/dev/null
	cp "$LOG" "$OUT/shell.log" 2>/dev/null
	# the accessibility bus the shell's a11y service starts lives in this run's runtime dir and outlives the session
	pkill -TERM -f "dbus-daemon .*$WORK/run/at-spi" 2>/dev/null
	sleep 1
	end_session_processes
	sleep 1
	# anything still running that was started from this run's temporary tree
	_strays=$(pgrep -af "$WORK" | grep -v pgrep)
	echo "stray processes of this run after teardown: $(printf '%s' "$_strays" | grep -c .)"
	[ -n "$_strays" ] && printf '%s\n' "$_strays"
	rm -rf "$WORK"
}
nested_shell_isolate "$WORK" || exit 2
# only now is the bus address the private one: a cleanup that ran earlier would sweep the user's session
trap cleanup EXIT INT TERM
nested_shell_install_fixture "$WORK/data"
mkdir -p "$WORK/data/gnome-shell/extensions" "$WORK/probe"
cp -R "$REPO/gnome-extensions/$UUID" "$WORK/data/gnome-shell/extensions/$UUID"
cp -R "$HERE/probe@error-intercept-harness" "$WORK/data/gnome-shell/extensions/$PROBE_UUID"
: >"$LOG"
nested_shell_start "$LOG" XDG_CURRENT_DESKTOP=GNOME NO_AT_BRIDGE=1 EI_PROBE_DIR="$WORK/probe"
nested_shell_wait_ready || exit 2
export NESTED_SHELL_DISPLAY

python3 "$HERE/nested_proof.py" --root "$WORK" --out "$OUT"
STATUS=$?
[ $STATUS -ne 0 ] && nested_shell_check_crash
echo "evidence in $OUT"
exit $STATUS
