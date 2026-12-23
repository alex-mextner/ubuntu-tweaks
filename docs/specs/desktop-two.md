# Desktop two (`desktop-two`)

A user-level `system` module (`root = false`, order 89, ticket #280) that installs one command, `~/.local/bin/on-desktop-two`:
agents run visible probes without covering the workspace the owner is working on.

```sh
on-desktop-two -- ~/.local/opt/google-chrome/opt/google/chrome/chrome --user-data-dir="$(mktemp -d)" about:blank
on-desktop-two --once -- ./Tempo.AppImage      # return once the first window is placed, leave it running
```

The application is started as an X11 (Xwayland) client, and mutter is told where its windows go without a Shell
extension and without a new login:

1. an X startup notification naming workspace 2 (`DESKTOP=1`). mutter applies it before the window is first shown, to a
   window that carries its id in `_NET_STARTUP_ID` (from `DESKTOP_STARTUP_ID`) or whose WM_CLASS is the announced one
   (`--class`, which the tool adds for Chrome). A window on a workspace that is not in view is never focused;
2. for a window that matched neither, the EWMH `_NET_WM_DESKTOP` request. That window was briefly on the workspace in
   view and may have taken the focus for that moment (seen live), and the tool says so.

Without `--once` the tool stays for as long as the application and places its later windows too. Chrome, Chromium and
VS Code must get their own `--user-data-dir`: otherwise the instance already running opens the window itself, on the
workspace in view. A single-instance application that is already running does the same; the tool then reports that no
window appeared. Of the application's own later windows (the instance the tool started), those whose client leader
names the launch of the tool's first window are placed too — a launcher gives its own id, which every window of that
process keeps — while a window whose leader names any other launch was asked for by the owner and is left where it
is. Name the real Chrome binary: `~/.local/bin/google-chrome` is headless. The target is always the second
workspace; when it is the one in view the window appears there. A window on a secondary monitor with
`workspaces-only-on-primary` is on every workspace and is reported as not placed.

Known limits:

- The announcement is stamped ahead of time so that it outlives a slow start. A window that ends up in view anyway (the
  owner switched to workspace 2 meanwhile, or it lands on a second monitor) can then take the focus.
- With `--once` the announcement ends with the first window: a splash screen's main window may open on the workspace in
  view. Leave out `--once` for such an application.
- On a signal or a timeout every process that inherited the application's environment is ended, a browser it opened
  included.

Exit status: the application's; 2 usage, 3 no usable X display or no second workspace, 4 no window within `--timeout`
(60 s), 5 a window could not be placed, 127 no such program. Tests: `modules/desktop-two/tests` (a fake X server with
mutter 50.1's rules).
