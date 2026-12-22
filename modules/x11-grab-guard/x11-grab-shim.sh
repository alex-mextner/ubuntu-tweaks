#!/bin/sh
# x11-grab-guard (ubuntu-tweaks): installed as ~/.local/bin/import, xprop, xwininfo, xkill and the other grabbers.
#
# An agent process must not start a program that takes the owner's pointer until clicked (2026-12-22: a Python script
# read by a shell ran ImageMagick's `import`, agent-tools#1540). The owner's own terminals, every form that names its
# window, and runs on a private display reach the program that PATH offers after this one, with the same arguments.
# SYNC: the grabbing forms mirror agent-tools agent-hooks/x11-grab-gate.
# Spec: docs/specs/ubuntu-tweak-cli.md, *X11 grab guard*.
name=${0##*/}

# The next `$name` on PATH after this file; without this file on PATH, the first one.
real_program() {
    passed='' first=''
    set -f
    old_ifs=$IFS
    IFS=:
    for folder in $PATH; do
        candidate=${folder:-.}/$name
        # shellcheck disable=SC3013  # dash, bash and busybox, the shells behind /bin/sh, all have -ef
        if [ "$candidate" -ef "$0" ]; then
            passed=yes
        elif [ -f "$candidate" ] && [ -x "$candidate" ]; then
            if [ -n "$passed" ]; then
                IFS=$old_ifs
                set +f
                printf '%s\n' "$candidate"
                return
            fi
            first=${first:-$candidate}
        fi
    done
    IFS=$old_ifs
    set +f
    [ -z "$passed" ] && [ -n "$first" ] && printf '%s\n' "$first"
}

run_real() {
    real=$(real_program) || {
        echo "$name: not found" >&2
        exit 127
    }
    exec "$real" "$@"
}

# The agent harnesses mark every process they start.
[ -n "${AGENT:-}${CLAUDECODE:-}${OMPCODE:-}${CODEX_THREAD_ID:-}${CODEX_SANDBOX:-}${CODEX_SANDBOX_NETWORK_DISABLED:-}${OPENCODE:-}${RIG_AGENT_ID:-}" ] ||
    run_real "$@"

# What is left of an option group after its leading letters from $2, the ones that take no value.
past_flags() {
    rest=${1#-}
    while :; do
        case $rest in
            [$2]*) rest=${rest#?} ;;
            *) break ;;
        esac
    done
}

# Whether the program would run on a private display: its own display option wins over DISPLAY.
# xvfb-run starts at :99; a login session's X server is :0, :1, ...
private_display() {
    target=${DISPLAY:-}
    wanted=''
    for argument; do
        if [ -n "$wanted" ]; then
            target=$argument
            wanted=''
            continue
        fi
        case $name:$argument in
            *:--) break ;;
            scrot:--di*=* | maim:--xd*=* | slop:--xd*=*) target=${argument#*=} ;;
            scrot:--di* | maim:--xd* | slop:--xd* | *:-display) wanted=yes ;;
            xprop:-d | xwininfo:-d | xwd:-d | xkill:-d*) wanted=yes ;;
            scrot:--* | maim:--* | slop:--*) ;;
            scrot:-* | maim:-* | slop:-*)
                # `-D:0`, `-uD :0`, `-sx:0`: the letter counts only where no option before it takes the rest
                case $name in
                    scrot) past_flags "$argument" bcfhimopuvz && letter=D ;;
                    *) past_flags "$argument" hvsuknloq && letter=x ;;
                esac
                case $rest in
                    "$letter") wanted=yes ;;
                    "$letter"?*) target=${rest#?} ;;
                esac
                ;;
        esac
    done
    [ -n "$target" ] || target=${DISPLAY:-} # Xlib opens $DISPLAY for an empty name
    case $target in
        '' | :[2-9][0-9] | :[2-9][0-9].* | :[1-9][0-9][0-9]*) return 0 ;;
    esac
    return 1
}

# Whether these arguments leave the program waiting for a click.
grabs() {
    case $name in
        import)
            for argument; do
                case $argument in -window | -version | --version | -help | --help | -list) return 1 ;; esac
            done
            ;;
        xprop)
            for argument; do
                case $argument in -root | -id | -name | -version | -help | -grammar) return 1 ;; esac
            done
            ;;
        xwininfo | xwd)
            for argument; do
                case $argument in -root | -id | -name | -version | -help) return 1 ;; esac
            done
            ;;
        xdotool)
            for argument; do
                [ "$argument" != selectwindow ] || return 0
            done
            return 1
            ;;
        xkill)
            for argument; do
                case $argument in -id | -version | -help | --version | --help) return 1 ;; esac
            done
            ;;
        slop)
            for argument; do
                case $argument in -h | --help | -v | --version) return 1 ;; esac
            done
            ;;
        scrot | maim)
            # getopt takes a shortened `--sel` for `--select`, and `s` anywhere in a group: `-fsmode=edge`, `-us5`
            for argument; do
                case $argument in
                    --se*) return 0 ;;
                    --*) ;;
                    -*)
                        letters=${argument#-}
                        letters=${letters%%[!A-Za-z]*}
                        case ${letters%%F*} in *s*) return 0 ;; esac # after -F comes a file name
                        ;;
                esac
            done
            return 1
            ;;
        gnome-screenshot)
            for argument; do
                case $argument in
                    --area | --interactive) return 0 ;;
                    --* | -*[!A-Za-z]*) ;;
                    -*[ai]*) return 0 ;;
                esac
            done
            return 1
            ;;
        *) return 1 ;;
    esac
    return 0
}

# gnome-screenshot asks the session's GNOME Shell, whatever DISPLAY says.
if grabs "$@" && { [ "$name" = gnome-screenshot ] || ! private_display "$@"; }; then
    echo "x11-grab-guard: refused: '$name' this way takes the owner's pointer until clicked." >&2
    echo "Name the window (xprop -root | -id ID, xwininfo -root -tree, import -window root FILE) or use xvfb-run;" \
        "if these lines were Python, run them with python3." >&2
    exit 126
fi
run_real "$@"
