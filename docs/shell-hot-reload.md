# Shell hot reload: spike result, design and limits

Ticket [#207](https://github.com/alex-mextner/ubuntu-tweaks/issues/207), Request 28 of
[`docs/specs/ubuntu-tweak-cli.md`](specs/ubuntu-tweak-cli.md) (the contract is the spec section *Shell hot reload*).
Owner, 3 Nov 2026: «мне не нравится перелогиниваться для обновления оболочки. надо чтобы это не требовалось».

Platform of the spike: Ubuntu 26.04.1, GNOME Shell 50.1, mutter 50.1, GJS 1.86, Wayland.

## What the Shell does (read from its own code)

`/usr/bin/gnome-shell` is a 31 KB launcher; the JavaScript is the `.gresource.shell_js_resources` section of
`/usr/lib/gnome-shell/libshell-18.so`. `gresource` on this system is "built without elf support", so it is dumped first
(`objcopy -O binary --only-section=.gresource.shell_js_resources libshell-18.so shell.gresource`, then
`gresource extract shell.gresource /org/gnome/shell/ui/extensionSystem.js`). What matters, with the file it is in:

| Fact | Where | Consequence |
|---|---|---|
| The user extension directories are enumerated once, in `_loadExtensions()`, at login. There is no monitor. | `ui/extensionSystem.js` | a directory copied later is unknown to the Shell until something calls `createExtensionObject()` + `loadExtension()` |
| `org.gnome.Shell.Extensions.ReloadExtension` answers `NOT_SUPPORTED: ReloadExtension is deprecated and does not work`. | `ui/shellDBus.js` | no stock reload call |
| An extension module is `import()`ed by its `file://` URI; `unloadExtension()` of an imported user extension records its `metadata.version` in `_unloadedExtensions`, and `loadExtension()` then refuses any other version with *"A different version was loaded previously. You need to log out for changes to take effect."* | `ui/extensionSystem.js` | this is the logout the owner meets |
| `loadExtensionMetadata(uuid, dir)` requires `dir.get_basename() === uuid`. | `misc/extensionUtils.js` | a fresh path must still end in the uuid |
| The class `ExtensionManager` is `Main.extensionManager`; `createExtensionObject`, `loadExtension`, `unloadExtension`, `lookup`, `isModeExtension` are public methods, `_unloadedExtensions` and `_callExtensionEnable` are private. | `ui/main.js`, `ui/extensionSystem.js` | an extension can drive the loader; the private members are checked on enable |
| `Extension.gettext()` finds the calling extension by looking for a `/gnome-shell/extensions/` segment in the stack. | `extensions/sharedInternals.js` (`#detectUrl`) | a fresh module path has to keep that segment |
| GJS names a class's GType `Gjs_<parent dir>_<file>_<Class>` (the Shell turns `GObject.gtypeNameBasedOnJSPath` on). | GJS `overrides/GObject.js` | the same class in the new copy of a module throws *"Type name ... is already registered"* |

## What does not exist

* **A session-preserving restart of the Shell on Wayland: none.** `gnome-shell --help` of 50.1 lists `--wayland`,
  `--no-x11`, `--headless`, `--devkit`, `--mode`... and no `--replace`; `ui/runDialog.js` has no restart command any more
  (Alt+F2 `r` is gone). The Shell is the Wayland compositor: ending it ends every client's connection, i.e. the session.
  `systemctl --user restart org.gnome.Shell@wayland.service` is that session end. Not run: the live Shell is never
  restarted by this work. So a Shell, mutter, GJS or mozjs *package* upgrade takes effect only after a logout.
  `apply` detects it (a replaced library mapped by the running `gnome-shell`, from `/proc/<pid>/maps`), says so once
  with the reason, and never restarts anything.
* **A path for the new module code that is not a new path.** The ES module registry is keyed by URI and cannot be
  emptied; the old copy of every module stays in memory until the Shell ends.

## What was tried in a nested Shell and what happened

Every run is in a headless nested Shell with a private bus and temporary HOME/XDG (`scripts/nested-hot-reload.sh`,
guarded launcher of hyperdock#102/#103, inside `bwrap --unshare-net`).

| Attempt | Result |
|---|---|
| `Scan`: copy a new extension directory at runtime, call `createExtensionObject()` + `loadExtension()` | works: state INITIALIZED, ACTIVE when the user's `enabled-extensions` lists it. When `apply` wrote the list a moment before the call, the Shell's own copy of the list can still lack it; `Scan` enables it explicitly (`_callExtensionEnable`) |
| Reload through the real path, `import()` again | the cached module answers: the old code runs (the very problem) |
| Reload through a symlink `<runtime>/ubuntu-tweaks-shell-hot-reload/<pid>/<n>/<uuid> -> <real dir>` | the new code runs, and every module it imports is new (relative imports resolve under the new path) |
| ...without the `gnome-shell/extensions` segment in that path | the dock's `gettext()` threw `url is null` in a timer, millions of log lines: fixed by `<n>/gnome-shell/extensions/<uuid>` |
| ...a class registered by the new code | `Type name Gjs_..._HotReloadProbeLabel is already registered`: `GObject.registerClass` is wrapped by the host to retry exactly that failure once under `<name>_hr<n>` |
| Schema key added and `gschemas.compiled` rebuilt, stylesheet colour changed | both are read by the reload: the probe sees the new key and its label's computed colour changes (red to green) |
| A syntax error written to `extension.js` | `Reload` leaves the extension in `ERROR` with the Shell's message; the next good edit and `Reload` recovers it; the Shell lives |
| Same Shell pid before and after | yes |

## Design

A permanent **host extension** `shell-hot-reload@ubuntu-tweaks` exports a private session-bus interface and drives the
Shell's own `ExtensionManager` (spec: *Shell hot reload*). `ubuntu_tweaks/hot_reload.py` is the client; `apply --commit`
(and so `init`, `update`, autoheal) calls `sync` after the plan.

* **Staleness without a record.** The host compares the newest ctime/mtime of the files the Shell can load from an
  extension with the time the code in the session was loaded (the Shell's start time for what was loaded at login).
  ctime is used because a package install or `cp -p` keeps the mtime. Nothing is hashed, nothing is stored.
* **No code evaluation, no paths.** A call carries a uuid; the directory is the one the Shell already uses, or a child
  of the user's extensions directory (`Scan`). The bus is the user's own session bus.
* **Failure is reported, not hidden.** An extension the Shell holds in `ERROR` or `OUT_OF_DATE` is a failure of the run:
  the Failed block names it with the Shell's message, the run journal holds it (`finish` explains it) and the run exits
  7; the next `apply` tries it again. A host that is absent, old, degraded, stuck (no answer in 90 s) or asked to reload
  itself becomes a login request with the exact reason.

## What stays non-hot-updatable, and why

| What | Why | What `apply` does |
|---|---|---|
| The host extension itself | it is the cached module that does the reloading; an extension cannot unload the code it is running | `State(host).stale` -> prints the login request with that reason |
| The first install of the host | the Shell reads new code only at login: the one login this feature costs | prints the login request once (`finish` lists `hot-reload-login` until the host is on the bus) |
| `gnome-shell`, `mutter`, `libgjs`, `mozjs` package upgrades | the compositor is the session; no restart exists (above) | prints once what is replaced and that a session restart is needed; never restarts |
| Session-mode extensions (Ubuntu's own `ubuntu-dock`, `ubuntu-appindicators`, `tiling-assistant`, `ding`) | the Shell does not load them from the user directory; they come from packages | not managed here |
| Old module copies in memory | the ES registry cannot drop a module: each reload adds one copy of the extension's code (see the RSS column in *Results*) | reported by `State.generation`; the next login clears them |
| A process an extension started (the GSConnect daemon, a prefs window) | it keeps the code it was started with until it exits | see *Results* for GSConnect |
| A pull that only replaces a top-level README or a hidden file | a directory's own change time counts (it is the only trace of a deleted file), and git replaces files by deleting and creating them | one needless reload (about 1 MiB) or a needless login line; never a missed one |
| A leak or a non-idempotent `disable()` inside an extension, or in the Shell | the Shell calls `disable()` on the old copy; whatever it leaves behind stays | found by the 20-cycle scenario (hyperdock#107, ticket #217); see *Results* |

## Results (nested Shell 50.1, 20 reloads of each extension)

`scripts/nested-hot-reload.sh`, Shell and extensions as above; "handlers" is the number of live signal handlers on
objects that survive a full GC, "actors" the actors under the stage, each taken when two readings 2 s apart agree. The
Shell's own off/on (`gnome-extensions disable` / `enable`, no hot reload) of the same extension is measured the same way.

| Extension | Handlers after reload 5 / 12 / 20 | Actors | Shell's own off/on, 5 / 12 / 20 | Log lines the reloads added that a login-time load does not log | RSS over the 20 reloads |
|---|---|---|---|---|---|
| quiet-notifications@ubuntu-tweaks | 111 / 111 / 111 | 1842 flat | 56 / 171 / 111 (one-time build of the app grid) | 0 | +1.4 MiB |
| english-in-overview@ultra | 125 / 125 / 125 | 1842 flat | 125 / 125 / 125 | 0 | +1.1 MiB |
| allowlockedremotedesktop@kamens.us | 56 / 56 / 56 | 1842 flat | 56 / 56 / 56 | 0 | +0.7 MiB |
| gsconnect@andyholmes.github.io (system copy, apt) | 406 / 504 / 616 | 1842 flat | 126 / 224 / 336 | 0 | +7.0 MiB |
| hyperdock@alex-mextner.github.com, with the #107 fix | 1608 / 1608 / 1608 | 2079 flat | 1553 / 1608 / 1608 | 0 (255 St-CRITICAL lines, the same as the login-time load and the off/on) | +19.6 MiB |
| hyperdock as pinned by this checkout (without the #107 fix: a known leak of the dock, the same with the Shell's own off/on) | 1224 / 1271 / 1318 | 2120 flat | 1143 / 1130 / 1177 | 0 | +19.5 MiB |
| hyperdock, before the fix (origin/main) | 1796 / 1843 / 1890 | 2079 flat | 1655 / 1702 / 1749 | same | |

* **Reload leaks nothing the Shell's own off/on does not.** In every row the reloads' growth equals the off/on growth
  of the same extension (the scenario fails when a reload leaks more handlers than the off/on).
* **The growth that exists is the Shell's.** Dumping the Shell's heap (`System.dumpHeap`) after 20 off/on cycles of the
  dock found one retention path for every old dock: `global` shutdown handler, `SignalManager` singleton,
  `_signalTrackers` Map, key `PopupSubMenu`, its parent menu, the menu's source actor, the dock. `PopupMenuBase.addMenuItem`
  (`ui/popupMenu.js`) connects the submenu's `active-changed` with the parent menu object as the tracked object and nothing
  ever disconnects it, so every destroyed menu that holds a submenu stays in that Map with everything it references.
  hyperdock#107 works around it (the dock disconnects its submenus before destroying a menu): the dock row above. GSConnect's
  quick-settings toggle has the same shape (ticket #217, a package this repository does not own: the scenario lists
  it as a known leak and requires only that a reload leaks no more than the off/on).
* **Logs.** The only problem lines are those a login-time load logs as well (the dock re-parents the Shell's dash:
  `st_widget_get_theme_node ... not in the stage`).
* **Memory.** Each reload keeps one copy of the extension's code and of the classes it registered; the numbers above are
  that price (0.04 to 1 MiB per reload). The next login clears them.

## How to run the proof

```sh
scripts/nested-hot-reload.sh                       # discovery, reload, broken edit, 20 cycles of each real extension
HOT_RELOAD_REAL=quiet-notifications@ubuntu-tweaks HOT_RELOAD_CYCLES=5 scripts/nested-hot-reload.sh
```

Needs `bwrap`, `gdbus`, `gsettings`, `glib-compile-schemas` and the guarded launcher library of hyperdock
(`gnome-extensions/hyperdock/tools/nested-shell-env.sh`, or `NESTED_SHELL_ENV=...`). The script checks afterwards that
`systemctl --user show-environment` is unchanged and that the real `dconf watch /` saw no write that names the scenario.
