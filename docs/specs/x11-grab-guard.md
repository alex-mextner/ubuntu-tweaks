# X11 grab guard (`x11-grab-guard`)

A user-level `system` module (`root = false`, order 93, ticket #281). On 2026-12-22 a Python script read by a shell ran
ImageMagick's `import`, which took the owner's pointer until killed. The module installs one shim as
`~/.local/bin/<name>` for each of `import`, `xprop`, `xwininfo`, `xwd`, `xkill`, `xdotool`, `slop`, `scrot`, `maim` and
`gnome-screenshot` that exists in `/usr/local/bin`, `/usr/bin` or Homebrew; `~/.local/bin` comes before them on PATH.
For a process an agent harness started (`AGENT`, `CLAUDECODE`, `OMPCODE`, `CODEX_THREAD_ID`, `CODEX_SANDBOX`,
`CODEX_SANDBOX_NETWORK_DISABLED`, `OPENCODE`, `RIG_AGENT_ID`) the shim refuses (exit 126) the forms that wait for a
click: `import` without `-window`, `xprop`/`xwininfo`/`xwd` without `-root`/`-id`/`-name`, `xkill` without `-id`,
`xdotool selectwindow`, `slop`, `scrot -s`, `maim -s`, and `gnome-screenshot -a/-i`. Everything else, every process
without an agent marker, and a private display (`DISPLAY=:20` or higher, or none; the program's own display option,
`-display`, `scrot -D` or `maim -x`, abbreviated or in a group, wins over `DISPLAY`, and an empty name there means
`$DISPLAY`; not for `gnome-screenshot`) get the
next program of that name on PATH with the same arguments. A program started by absolute path, or found on a PATH that
puts another directory before `~/.local/bin`, is not seen; the text gate `x11-grab-gate` in agent-tools covers command
lines. A shim whose program was removed is removed by the next apply, and switching the module off
(`[modules.x11-grab-guard] enabled = false`) removes them all. A file of one of these names that the module did not
write is left alone and reported as manual.
Tests: `modules/x11-grab-guard/tests`.
