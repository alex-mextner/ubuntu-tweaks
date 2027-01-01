#!/bin/sh
# x11-grab-guard (ubuntu-tweaks): installed as ~/.local/bin/import, xprop, xwininfo, xkill and the other grabbers.
#
# An agent process must not start a program that takes the owner's pointer until clicked (2026-12-22: a Python script
# read by a shell ran ImageMagick's `import`, agent-tools#1540). The owner's own terminals, every form that names its
# window, and runs on a private display reach the program that PATH offers after this one, with the same arguments.
# SYNC: the grabbing forms mirror agent-tools agent-hooks/x11-grab-gate.
# Spec: docs/specs/ubuntu-tweak-cli.md, *X11 grab guard*.
#
# Each walk below models one program's real parser, read from its source and checked against the installed binary on
# a live Xvfb (2026-12-23): an option takes the next argument as its value whatever that word starts with, and where
# the real program gives up (an unknown or ambiguous option, the first non-option word of getopt) the walk stops
# there too — nothing after it can reach the display, and a program that gave up never grabs.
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
[ -n "${AGENT:-}${CLAUDECODE:-}${OMPCODE:-}${CODEX_THREAD_ID:-}${CODEX_SANDBOX:-}${CODEX_SANDBOX_NETWORK_DISABLED:-}${OPENCODE:-}${RIG_AGENT_ID:-}" ] ||\
    run_real "$@"

# Whether a display name is private; an empty name is $DISPLAY, the rule Xlib follows. Only screen numbers 20 to 999
# count as private: below 20 is a login server, and a longer number is not the server it spells — libxcb reads the
# number into an int, so `:4294967296` is display 0.
private() {
    shown=${1:-${DISPLAY:-}}
    case $shown in
        '') return 0 ;;
        *:*) ;;
        *) return 1 ;; # a host with no number: Xlib reads it as display 0
    esac
    number=${shown##*:}
    number=${number%%.*}
    case $number in
        '' | *[!0-9]*) return 1 ;;
        [0-9] | 1[0-9]) return 1 ;;
        [2-9][0-9] | [1-9][0-9][0-9]) return 0 ;;
        *) return 1 ;;
    esac
}

# What each walk leaves behind: `grab` — the program waits for a click on `target`, the display it opens.
grab='' target=''

lower() {
    printf '%s' "$1" | tr 'A-Z' 'a-z'
}

# cxxopts as bundled by maim and slop (their src/cxxopts.hpp, checked against the two programs' option tables): a `-`
# group is alphanumerics only (any other word is a positional and parsing continues), a long option is its whole name
# with no abbreviations, its value may be glued after `=`, and a letter that takes a value is served by the next
# argument only when it is the group's last letter — glued to another letter the program throws and exits. `n` and
# `d` carry an implicit value: they take the next word only when it is not an option.
cxx_letter() {
    case "$1:$2" in
        maim:h | maim:v | maim:s | maim:u | maim:l | maim:q | maim:k | maim:o | maim:D | maim:B |\
            slop:h | slop:v | slop:l | slop:q | slop:k | slop:o | slop:D) echo f ;;
        maim:d | maim:n | slop:n) echo i ;;
        maim:x | maim:f | maim:g | maim:i | maim:w | maim:m | maim:b | maim:p | maim:t | maim:c | maim:r |\
            slop:x | slop:f | slop:b | slop:p | slop:t | slop:c | slop:r) echo r ;;
    esac
}

cxx_walk() {
    exit_early='' grabbing=''
    for argument; do
        case $cxx_state in
            display)
                target=$argument cxx_state=''
                continue
                ;;
            value)
                cxx_state=''
                continue
                ;;
            implicit) # `n` and `d` take the next word only when it is not an option
                case $argument in
                    -*) cxx_state='' ;;
                    *) cxx_state='' continue ;;
                esac
                ;;
        esac
        case $argument in
            --) break ;; # cxxopts reads no option after this one
            --*=*)
                case $argument in
                    --xdisplay=*) target=${argument#*=} ;;
                    --format=* | --window=* | --geometry=* | --parent=* | --delay=* | --quality=* | --bordersize=* |\
                        --padding=* | --tolerance=* | --color=* | --shader=* | --nodecorations=*) ;;
                    *) return 1 ;; # a flag cannot take `=` and no other name exists: the program throws
                esac
                ;;
            --*)
                case $name:$argument in
                    *:--xdisplay) cxx_state=display ;;
                    maim:--select) grabbing=yes ;;
                    *:--help | *:--version) exit_early=yes ;;
                    maim:--hidecursor | maim:--quiet | maim:--nokeyboard | maim:--noopengl | maim:--nodrag |\
                        maim:--highlight | slop:--quiet | slop:--nokeyboard | slop:--noopengl | slop:--nodrag |\
                        slop:--highlight) ;;
                    maim:--format | maim:--window | maim:--geometry | maim:--parent | maim:--delay | maim:--quality |\
                        maim:--bordersize | maim:--padding | maim:--tolerance | maim:--color | maim:--shader |\
                        maim:--nodecorations | slop:--format | slop:--bordersize | slop:--padding | slop:--tolerance |\
                        slop:--color | slop:--shader | slop:--nodecorations) cxx_state=value ;;
                    *) return 1 ;;
                esac
                ;;
            -*)
                group=${argument#-}
                case $group in
                    '' | *[![:alnum:]]*) continue ;; # cxxopts' matcher wants alphanumerics: this word is a positional
                esac
                while :; do
                    letter=${group%"${group#?}"}
                    group=${group#?}
                    case $name:$letter in
                        *:h | *:v) exit_early=yes ;;
                        maim:s) grabbing=yes ;; # maim's select; slop has no such letter
                        *)
                            case $(cxx_letter "$name" "$letter") in
                                f) ;;
                                i) [ -n "$group" ] || cxx_state=implicit ;;
                                r)
                                    [ -n "$group" ] && return 1 # a value letter cannot take the glued rest
                                    case $letter in
                                        x) cxx_state=display ;;
                                        *) cxx_state=value ;;
                                    esac
                                    ;;
                                *) return 1 ;; # unknown letter: the program exits before it opens a display
                            esac
                            ;;
                    esac
                    [ -n "$cxx_state" ] || [ -z "$group" ] || continue
                    break
                done
                ;;
            *) ;; # not alphanumerics after the dash: a positional, and cxxopts parses on
        esac
    done
    [ -n "$exit_early" ] && return 1
    if [ "$name" = slop ]; then
        grab=yes # slop always selects; only -h and -v stop it
    else
        grab=$grabbing
    fi
    return 0
}

# scrot's getopt_long: stropts "a:bC:cD:d:e:F:fhiKk::l:M:mopq:s::t:uvw:Z:z" and its long table (src/options.c). A
# long name may be shortened to any prefix that names exactly one option; an ambiguous prefix is an error. The first
# word that is not an option ends the scan and is the file name.
scrot_canonical() {
    hits=0 found=''
    for long in autoselect class display delay exec file line monitor quality thumb window compression format \
        stack select list-options border count freeze help ignorekeyboard keyboard multidisp overwrite pointer \
        focused focussed version silent; do
        case $long in
            "$1"*)
                hits=$((hits + 1))
                found=$long
                ;;
        esac
    done
    [ "$hits" = 1 ] && printf '%s' "$found"
}

scrot_kind() {
    case $1 in
        autoselect | class | display | delay | exec | file | line | monitor | quality | thumb | window | compression |\
            format) echo r ;;
        stack | select | list-options) echo o ;;
        border | count | freeze | help | ignorekeyboard | keyboard | multidisp | overwrite | pointer | focused |\
            focussed | version | silent) echo n ;;
    esac
}

scrot_walk() {
    for argument; do
        case $scrot_state in
            display)
                target=$argument scrot_state=''
                continue
                ;;
            value)
                scrot_state=''
                continue
                ;;
        esac
        case $argument in
            '' | --) break ;;
            [!-]*) break ;; # getopt stops: the rest are file names
            --*=*)
                glued=${argument%%=*} glued=${glued#--}
                case $(scrot_kind "$(scrot_canonical "$glued")") in
                    r) target=${argument#*=} ;; # `--display=NAME`, and whatever abbreviates it
                    o | n) ;; # an optional value glued, or a flag whose `=value` getopt ignores
                    *) return 1 ;; # no option stands there
                esac
                ;;
            --*)
                canonical=$(scrot_canonical "${argument#--}")
                case $(scrot_kind "$canonical") in
                    r)
                        case $canonical in
                            display) scrot_state=display ;;
                            *) scrot_state=value ;;
                        esac
                        ;;
                    o | n)
                        case $canonical in select) grabbing=yes ;; esac
                        ;;
                    *) return 1 ;; # unknown or ambiguous: scrot exits with a usage error
                esac
                ;;
            -*)
                rest=${argument#-}
                while :; do
                    case $rest in
                        '') break ;; # the group is read whole
                        s?*) grabbing=yes rest='' ;; # getopt gives s the whole glued rest of the group
                        s) grabbing=yes rest='' ;;
                        k?*) rest='' ;; # an optional value, glued only, also eats the rest of the group
                        k) rest=${rest#k} ;;
                        [Kbcfhimopuvz]*) rest=${rest#?} ;;
                        [aCeFlMqtwZD]?*)
                            # the glued rest is the value: D keeps it as the display, the rest is never one
                            case $rest in
                                D*) target=${rest#D} ;;
                            esac
                            rest=''
                            ;;
                        [aCeFlMqtwZ])
                            rest=$rest
                            break
                            ;;
                        D) break ;;
                        *) return 1 ;; # getopt reads no further
                    esac
                done
                case $rest in
                    a | C | e | F | l | M | q | t | w | Z) scrot_state=value ;;
                    D) scrot_state=display ;;
                esac
                ;;
        esac
    done
    grab=$grabbing
    return 0
}

# xkill.c: the SECOND character of each argument decides, so any `-d…` takes the NEXT argument as its display; `-i…`
# names the window to kill, and a word xkill does not know ends the run before it ever opens a display.
xkill_walk() {
    for argument; do
        case $xkill_state in
            display)
                target=$argument xkill_state=''
                continue
                ;;
            value)
                xkill_state=''
                continue
                ;;
        esac
        case $argument in
            -d*) xkill_state=display ;; # the NEXT argument is the display, whatever this word is
            -i*) return 1 ;; # -id names the window: nothing waits for a click
            -b*) xkill_state=value ;; # -button takes the next argument
            -[fa]*) ;;
            -h | --help | -v | --version) return 1 ;;
            *) return 1 ;; # an unknown word: xkill prints usage and exits
        esac
    done
    grab=yes
    return 0
}

# xwininfo.c and the XUtils.c shared by xprop and xwd: strcmp on exactly `-display` or `-d` — the next argument names
# the display, the last one wins — and a word that is not one of their options ends the run before any window pick.
xutils_walk() {
    for argument; do
        if [ -n "$xutils_state" ]; then
            target=$argument xutils_state=''
            continue
        fi
        case $argument in
            -display | -d) xutils_state=display ;;
            -root | -id | -name | -version | -help | --help | -grammar) return 1 ;;
            -screen | -int | -children | -tree | -stats | -all | -numeric | -len | -font | -id | -notype |\
                -name | -bool | -info | -N | -version) ;;
            -nobdrs | -debug | -xy | -icmap | -frame | -silent | -add | -out | -screen) ;;
            -*) return 1 ;; # an unknown option: the program exits before it picks a window
            *) break ;; # xprop atoms and the like: the window pick still waits for a click
        esac
    done
    grab=yes
    return 0
}

# import (MagickWand/import.c of 7.1.2.18): the first pass walks the whole line for `-display NAME` and opens that
# server once, only for the X resource database. The captures happen at every word that is not an option, each with
# the `-display` named BEFORE it, or $DISPLAY when none stands before it — the display is decided per capture, not
# once for the line (strace of import 7.1.2.18+dfsg1: `import -window root a.png -display :202` opens both servers
# and writes the capture of $DISPLAY). Such a capture with no `-window` read yet selects a window under the pointer,
# so the first file name is the whole decision. Option names are matched case-insensitively (LocaleCompare); an
# option word is `-`/`+` followed by a letter, so `-` and a path are file names.
import_walk() {
    window='' want=0 want_display=''
    for argument; do
        if [ "$want" -gt 0 ]; then
            case $want_display in
                display) target=$argument ;;
                window) window=yes ;;
            esac
            want=$((want - 1))
            continue
        fi
        case $argument in
            '' | - | + | [!-+]*)
                # a file name: IsCommandOption says a word without a letter after the dash is one
                [ -n "$window" ] && return 1
                grab=yes
                return 0
                ;;
            -[![:alpha:]]* | +[![:alpha:]]*)
                [ -n "$window" ] && return 1
                grab=yes
                return 0
                ;;
        esac
        option=$(lower "${argument#+}")
        case $option in
            -help | --help) return 1 ;;
            -version | --version) [ "$#" = 1 ] && return 1 ;; # -version prints and goes on with the rest
            -list) return 1 ;;
            -display)
                want=1 want_display=display
                ;;
            -window)
                want=1 want_display=window
                ;;
            -annotate | -limit | -set) want=2 want_display='' ;;
            -adjoin | -border | -concurrent | -descend | -frame | -identify | -monitor | -monochrome | -negate |\
                -ping | -quiet | -screen | -silent | -strip | -support | -synchronize | -taint | -trim | -verbose |\
                -version | -help) ;;
            *) want=1 want_display='' ;; # every other option of import takes one value
        esac
    done
    return 1 # no file name on the line: import captures nothing
}

# gnome-screenshot asks the session's GNOME Shell, whatever DISPLAY says; these forms wait for a click.
gnome_walk() {
    for argument; do
        case $argument in
            --area | --interactive) grab=yes ;;
            --* | -*[!A-Za-z]*) ;;
            -*[ai]*) grab=yes ;;
        esac
    done
    return 0
}

# The program's own display option wins over DISPLAY. xvfb-run starts at :99; a login session's server is :0, :1, …
resolve_walk() {
    target=${DISPLAY:-}
    case $name in
        import) import_walk "$@" ;;
        scrot) scrot_walk "$@" ;;
        maim | slop) cxx_walk "$@" ;;
        xkill) xkill_walk "$@" ;;
        xprop | xwininfo | xwd) xutils_walk "$@" ;;
        xdotool)
            for argument; do
                [ "$argument" != selectwindow ] || grab=yes
            done
            ;;
        gnome-screenshot) gnome_walk "$@" ;;
        *) grab='' ;;
    esac
}

refuse() {
    echo "x11-grab-guard: refused: '$name' this way takes the owner's pointer until clicked." >&2
    echo "Name the window (xprop -root | -id ID, xwininfo -root -tree, import -window root FILE) or use xvfb-run;" \
        "if these lines were Python, run them with python3." >&2
    exit 126
}

resolve_walk "$@" || run_real "$@" # the program gives up before it could wait for a click
[ -n "$grab" ] || run_real "$@" # these arguments do not wait for a click
[ "$name" = gnome-screenshot ] && refuse # the session's Shell takes the pointer on any display
private "$target" || refuse
run_real "$@"
