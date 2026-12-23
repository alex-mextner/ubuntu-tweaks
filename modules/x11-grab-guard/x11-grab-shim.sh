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

# Whether a display name is private; an empty name is $DISPLAY, the rule Xlib follows.
private() {
    case ${1:-${DISPLAY:-}} in
        '' | :[2-9][0-9] | :[2-9][0-9].* | :[1-9][0-9][0-9]*) return 0 ;;
    esac
    return 1
}

# Whether the program would run on a private display: its own display option wins over DISPLAY.
# xvfb-run starts at :99; a login session's X server is :0, :1, ...
# Each parser is modelled as it consumes: the next argument is an option's value whatever it starts with (getopt and
# cxxopts both take it whole), so a display option hidden that way never reaches the program and the command can
# only count against it. An empty name is $DISPLAY, the rule Xlib follows.
private_display() {
    target=${DISPLAY:-}
    wanted=''
    for argument; do
        if [ -n "$wanted" ]; then
            if [ "$wanted" = display ]; then
                target=$argument
            fi
            wanted=''
            continue
        fi
        case $name:$argument in
            xdotool:*) ;; # has no display option
            scrot:--) break ;; # getopt reads no option after this one
            maim:-- | slop:--) break ;; # cxxopts reads no option after this one either
            # import captures at every file name where it stands, and opens its display from the last -display of
            # the whole line: each file name is judged with what was read up to there, and the final line judges
            # the display the whole command settles on, so both models of it are only ever allowed when safe.
            import:-- | import:[!-]*) private "$target" || return 1 ;;
            import:-display) wanted=display ;;
            import:-*) wanted=value ;; # any other option takes a value, or the run fails on it
            scrot:--di*=*) target=${argument#*=} ;; # --display= and whatever getopt abbreviates it to
            scrot:--di*) wanted=display ;;
            scrot:--*) wanted=value ;;
            maim:--xdisplay=* | slop:--xdisplay=*) target=${argument#*=} ;;
            maim:--xdisplay | slop:--xdisplay) wanted=display ;;
            maim:--x* | slop:--x*) return 1 ;; # cxxopts matches no abbreviation: an unknown option cannot help
            maim:--* | slop:--*) wanted=value ;;
            *:-display | xprop:-d | xwininfo:-d | xwd:-d | xkill:-d) wanted=display ;;
            # Xt and XparseCommand also take the display glued after a colon: `-display:0`, `-d:0`
            *:-display:* | xprop:-d:* | xwd:-d:* | xkill:-d:*) private "${argument#*:}" || return 1 ;;
            scrot:-*)
                # getopt: letters pass while they take no value; D takes one, glued or in the next argument
                past_flags "$argument" Kbcfhimopuvz
                case $rest in
                    D) wanted=display ;;
                    D?*) target=${rest#D} ;;
                    [aCeFlMqtwZ]) wanted=value ;; # the next argument is its value, a `-D:99` included
                    [aCeFlMqtwZ]*) ;; # the glued rest is that value: no display option stands in it
                esac
                ;;
            maim:-x | slop:-x) wanted=display ;;
            maim:-x?* | slop:-x?*) private "${argument#-x}" || return 1 ;; # glued: cxxopts may never split it
            maim:-*x* | slop:-*x*)
                case ${argument%%x*} in
                    -*[!A-Za-z]*) ;; # `-g10x30`: that x is part of a value
                    *)
                        value=${argument#*x}
                        if [ -z "$value" ]; then
                            wanted=display # the group's own x, last: the next argument is the display
                        else
                            private "$value" || return 1
                        fi
                        ;;
                esac
                ;;
            # a lone value letter takes the next argument, glued or not; the glued spelling holds the value itself
            maim:-[figwmbptcr] | slop:-[figwmbptcr]) wanted=value ;;
            maim:-[figwmbptcr]* | slop:-[figwmbptcr]*) ;;
        esac
    done
    private "$target" # an empty name, or none given, is $DISPLAY
}

# Whether these arguments leave the program waiting for a click.
grabs() {
    case $name in
        import)
            # Each file name captures right there with what was read before it, so the first one decides:
            # `-window` after it comes too late for that capture.
            window=''
            for argument; do
                case $argument in
                    -version | --version | -help | --help | -list) return 1 ;;
                    -window) window=yes ;;
                    -*) ;;
                    *) [ -n "$window" ] && return 1 || return 0 ;;
                esac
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
