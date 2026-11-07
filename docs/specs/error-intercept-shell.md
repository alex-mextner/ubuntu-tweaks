# error-intercept-shell: the display layer of error-intercept

Status: implemented, 2026-11-01. Ticket: ubuntu-tweaks#170. Part of `error-intercept`
(design: `docs/specs/2026-11-01-event-subscriptions.md` of agent-tools, source 2, "Display layer").
Module: `modules/error-intercept-shell` (`kind = "local"`, **opt in**), extension:
`gnome-extensions/error-intercept@ubuntu-tweaks/` (GNOME Shell 50, ES modules).

## What it does

Some windows exist only to say "something went wrong" (apport's "Sorry, Ubuntu 26.04 has experienced an internal
error. Send problem report to the developers?", update-notifier and GNOME Software error dialogs, crash reporters).
The user cannot fix any of them; an agent can. The extension recognises such a window by plain facts (class, app id,
title, window type, command line), closes it **before it is ever drawn**, and drops one JSON file in a spool
directory. The other parts of `error-intercept` turn the file into an event on the `errors` topic (the shell never
forks `agent-sub` itself: a child process inside the compositor is a hazard).

It patches nothing else: no monkeypatching of `Main.notifyError`, no touching the shell's own dialogs.

## Files

| File | Role | Needs a Shell |
|---|---|---|
| `matcher.js` | `matchWindow(facts, rules)`, `compileRules`, `rulesProblems`, `mergeRules`. Pure. | no |
| `spoolPolicy.js` | `SpoolGate` (dedup, rate limit), `buildSpoolRecord`, `spoolFileName`. Pure. | no |
| `window-rules.json` | the shipped rules | no |
| `interceptor.js` | signals, decisions, the Meta calls | yes |
| `rulesStore.js`, `spoolWriter.js`, `windowFacts.js`, `paths.js` | Gio / Meta glue | yes |
| `extension.js` | `enable()` / `disable()` only | yes |

## Mechanism: why the window is never seen

Observed in a nested GNOME Shell 50.1 (headless Wayland), not assumed:

1. `Meta.Display::window-created` fires when the toplevel exists, **but the window has no title and no class yet**
   (`get_title()` and `get_wm_class()` are `null`). They arrive with the client's first commit, a few
   milliseconds later, as `notify::title` and `notify::wm-class`, and the window is mapped after that.
2. The extension therefore connects `notify::title`, `notify::wm-class` and `notify::gtk-application-id` on every
   candidate window. A change does not match at once: the client's title, class and application id are separate
   requests handled one after the other, and an allow entry on the application id must not be judged on half of
   them. The match runs once per dispatch in an idle callback at `PRIORITY_HIGH_IDLE` (after the requests already
   waiting, before the frame clock paints). Before the map, a window is decided only when **both** title and class
   are known (and the application id, when an allow entry or an `ignore` rule looks at it): a rule that matches by
   title must not fire before the class (which an allow entry might exempt) has arrived. Whatever is known at the
   Shell's `map` signal decides the window (backstop for windows whose facts never completed, and for ones that exist
   when the extension is enabled); after the map every later change (a new title) is judged at once with what the
   window has, it never waits for an application id a client does not set.
3. On a match with `action = intercept` the extension calls, synchronously and in this order:
   `actor.opacity = 0; actor.hide()` (if an actor exists), `Meta.Window.minimize()` and
   `Meta.Window.delete(timestamp)`. The timestamp is `global.get_current_time()` or, when that is 0 (no input event
   is being handled, the normal case here), the monotonic clock in milliseconds: mutter uses it as the serial of its
   liveness ping and logs "bad serial" for 0.
   * `minimize()` before the first map makes mutter treat the window as not to be shown: no `map` signal, no
     opening animation, not one frame that contains it. This is the mechanism; `delete()` alone is not: the
     close request is asynchronous and the window would be mapped (and drawn) before the client answered.
   * **X11 windows are never sent `delete()`.** Mutter answers `delete()` on an X11 window whose client did not
     advertise `WM_DELETE_WINDOW` with `XKillClient`, which takes every window of that client with it, and the
     extension cannot see whether the client advertised it. An intercepted X11 window is hidden and minimized and
     stays open (the log says so); the spool record is written as for any intercept.
   * `delete()` sends `xdg_toplevel.close`; GTK clients exit (the proof's client got it 3 ms after it asked to be
     shown). If a client ignores it, one more request follows after 3 s. **Never `kill()`**: a hung dialog that stays
     minimized is invisible and harmless, a SIGKILL on a guess is not.
   * If a window is only matched at `map` (its facts were incomplete earlier) the `map` handler hides the actor in
     the same call chain that maps it. The Shell's own `_mapWindow` has set opacity 0 and, after an awaited promise,
     eases it in; the extension's handler runs before that continuation, and `hide()` plus `minimize()` keep it
     off the screen. Painting happens in the frame clock, a later main-loop dispatch.
4. What can still be seen for a moment: the dock/dash may add a launcher icon for the app between window creation
   and the client's exit (a few ms). The window itself is not drawn.

Proof (`scripts/error-intercept-proof/run.sh`, see *Verification*): the probe counts the stage's painted frames
in which a window's actor is mapped, visible, not minimized and not transparent. Baseline (extension off): the fake
apport dialog is in 1+ frames and in the screenshot. Intercepted: `visible_frames: 0`, the Shell `map` signal never
fired, the client received `close-request`. (`Meta.WindowActor::first-frame` is not emitted in a headless shell, so it
is not used as evidence.)

## Rules: `window-rules.json` (schema version 1)

```json
{
  "version": 1,
  "rules": [
    {"id": "apport-gtk", "action": "intercept", "severity": "warning",
     "wm_class": ["apport-gtk"], "require_wm_class": true}
  ],
  "allow": [
    {"id": "terminals", "wm_class": ["org\\.gnome\\.Terminal", "ghostty"]}
  ],
  "extends_defaults": true
}
```

Rule keys: `id` (required, unique string), `action` (required: `intercept`, `observe` or `ignore`), `severity`
(`info`, `warning`, `critical`; default `warning` for intercept, `info` otherwise), `on`, `window_type`, `wm_class`,
`app_id`, `title`, `cmdline`, `invoked_as`, `require_wm_class`. Allow entries take `id` (optional), `on`, `window_type` and the
five lists. `extends_defaults` only means something in the user's file.

* `wm_class`, `app_id`, `title`, `cmdline`, `invoked_as` are **lists of regular expressions**. Inside a list any entry may match;
  every list present must match (AND). An entry with none of the five lists matches nothing and is rejected.
* Every expression is **anchored** (the whole value must match; write `.*x.*` for "contains") and **case-insensitive**
  (`Apport-gtk` = `apport-gtk`). JavaScript syntax.
* `window_type` lists `Meta.WindowType` names (all sixteen are accepted: `NORMAL`, `DIALOG`, `MODAL_DIALOG`,
  `UTILITY`, `MENU`, ...; an unknown name disables the entry); absent = any type. Only `NORMAL`, `DIALOG`,
  `MODAL_DIALOG` and `UTILITY` windows are ever considered; menus, tooltips, docks and drag icons are never touched.
  (GJS has no number-to-name lookup for this enum, so the extension maps the names itself; the test
  `test_error_intercept_interceptor.py` runs the real adapter for that reason.)
* `on` lists the events the entry applies to: `created` (default) or `not-responding`.
* `require_wm_class: true` makes the rule refuse a window without a class name and requires a non-empty `wm_class`
  list in the rule (otherwise the rule is rejected), so a **title alone can never trigger it**. The shipped
  title-only rule (`generic-error-dialog`) has none and is instead limited to dialog windows plus the allow list.
* **allow wins over every rule**; among rules the **first match wins**, and an `ignore` rule shields the ones
  after it.
* A rule whose regex does not compile, or that breaks any constraint above, is **disabled alone** and listed in the
  log (`rules problem: rules[3].title: invalid regular expression ...`). A broken **allow** entry cannot be skipped
  silently (it may have been what protected a window): the document is then *degraded* and every `intercept` acts
  as `observe` until it is fixed. That includes an `allow` (or `rules`) that is present but not a list, also in the
  user's file when it is merged over the shipped one, and an allow entry with an unknown `window_type`. The matcher
  never throws on bad input.

Facts handed to `matchWindow`: `{wmClass, appId, title, pid, windowType, cmdline?, invokedAs?, event?}`. `cmdline` is
`/proc/<pid>/cmdline` with spaces (to tell apport started by the crash handler from `ubuntu-bug`, which the
shipped allow list leaves alone). Result: `{rule, action, severity}` or `null`.

### Shipped rules

`apport-gtk`, `apport-title`, `update-notifier-error`, `gnome-software-error`, `shell-oh-no`,
`firefox-crashreporter`, `chromium-crash`, `generic-error-dialog` (titles `.*internal error.*`, `.*has crashed.*`,
`.*unexpectedly quit.*`, `.*has stopped unexpectedly.*`; dialogs only) and `not-responding` (`observe`).
Allow entries: apport started by the user (`ubuntu-bug`, any argument except the crash handler's own `-c FILE` /
`--crash-file=FILE`: positional, `-f`, `-u123`, `--update-bug=123`, `--symptom=network`, ...; and a bare `ubuntu-bug`,
whose apport-gtk has the same command line as the crash handler's bare one: `apport-bug` exports `APPORT_INVOKED_AS`, which
the extension reads from `/proc/<pid>/environ` and rules match with `invoked_as`; unreadable counts as not set, so the window
stays an error dialog), Nautilus, main windows of browsers (type `NORMAL`, so a
browser's own crash dialog is still caught), terminals, editors and IDEs, the extensions app, Settings, hyperdock.
The tests (`tests/test_error_intercept_window_rules.py`) pin both lists: a table of normal windows that must never be
matched (Nautilus, Firefox with an "Internal Error" tab title, terminals showing an error text, VS Code with
`internal error` in a file name, the apps grid, hyperdock) and one per intercepted dialog.

### User override

`$XDG_CONFIG_HOME/error-intercept/window-rules.json`, same schema, re-read whenever it changes (Gio file monitor, no
restart; the proof writes one into the running nested shell). The user's rules are put **first**, a shipped rule
with the same `id` is dropped (so an id with `"action": "ignore"` switches a shipped rule off), allow lists are
concatenated. `"extends_defaults": false` makes the user's file stand alone. An unreadable or invalid file is logged
and the shipped rules stay.

## Hung windows: `observe`, never hidden

"“X” Is Not Responding / Force Quit" in GNOME Shell 50 is **not a window**: `closeDialog.js` draws it as a child of
the window's actor, so no `window-created` ever shows it and no rule can close it. Hiding it would also remove the
user's only way to kill the app. What the extension can see is the cause: mutter marks the window not alive
(`notify::is-alive`). With the shipped rule `not-responding` (`on: ["not-responding"]`, `observe`, severity `info`)
the extension writes a spool record of kind `hang` and touches nothing. `info` events are delivered to existing
subscribers and never start an agent (library policy). Allow entries do not apply to this event by default.

## Spool contract (to `error-intercept`)

One file per matched window: `$XDG_STATE_HOME/error-intercept/spool/<epoch_ms>-<rand>.json`, written by
`g_file_set_contents` (a temporary sibling `<name>.json.XXXXXX` is renamed into place: a reader sees a whole file
or none; readers must read `*.json` only). Content:

```json
{"v": 1, "ts": 1793549069, "source": "shell-extension", "kind": "window", "severity": "warning",
 "key": "apport-gtk|apport-gtk", "rule": "apport-gtk", "action": "intercept", "wm_class": "apport-gtk",
 "app_id": "", "sandboxed_app_id": "", "title": "Sorry, Ubuntu 26.04 has experienced an internal error", "pid": 4242}
```

`wm_class`, `app_id` and `title` are asserted by the client and are **untrusted**: any program can set them to look like (or
unlike) anything. `sandboxed_app_id` is computed by mutter from the sandbox the client runs in (empty outside one) and is
the only application identity in the record that the client does not choose. Every text field is cut at 200 characters.

`ts` is epoch seconds; `kind` is `window`, or `hang` for `not-responding`; `key` is `<rule id>|<wm_class>` (no pid,
no title); `title` is cut at 200 **characters** (never through a surrogate pair; a lone surrogate becomes U+FFFD, so the file is always valid for the ingester's JSON reader); `pid` is the client's. Only window metadata: the extension cannot read
the text inside a window and does not try (accessibility scraping is fragile; the apport report and the journal
carry the content). Directory mode `0700`.

Thinning: an identical `(rule, wm_class, title)` inside **60 s** is not spooled again, and at most **10 files per
minute** are written; the window is closed every time, only the notification is thinned, and the log says
`spool suppressed (duplicate|rate-limit)`. Writes happen in an idle callback after the window was dealt with;
`disable()` flushes what is still queued. A record over the per-minute limit is kept the same way and retried on a 30 s timer. X11 windows are only recorded (`observe`), never hidden or closed (`delete()` can kill the whole client). A user rules file that exists but is unusable leaves the shipped rules observing only until fixed. A write that fails (disk full, directory gone) does not count as a
delivery: the dedup slot is released, so the next identical window is spooled again, and the record is kept (at
most 50) and retried with the next record and on disable; a retry is admitted by the same gate as a new record (the
per-minute limit and the duplicate window hold for it) and a failed write gives back only its own reservation (a token), never a newer one of the same window.

The queue holds one record per `(rule, wm_class, title)` signature, so a burst of identical windows cannot fill it and push a distinct error out. While the stop switch exists the retry timer writes nothing and keeps the queue. Records that `disable()` could not deliver wait for the next `enable()`, behind the same per-minute limit (the next interceptor adopts the queue and the gate). A user rules file that holds the JSON literal `null` counts as an unusable file, not as an absent one.

## Stop switch

The file `$XDG_STATE_HOME/error-intercept/DISABLED`, checked with `Gio` on **every** match (no schema, no gsettings,
no restart): while it exists nothing is hidden, closed or spooled (stock behaviour). The module's `error-intercept
disable` command creates it.

## Limits

* Wayland loads extension code **only at login**: after `ubuntu-tweak apply` one log out and in is needed (the
  module's `finish` step `error-intercept-relogin` waits for the extension to be ACTIVE). Nothing here may restart
  the shell.
* The extension sees metadata, never window text. A window with a generic title and an unknown class is matched
  only by the generic dialog rule.
* A dialog that is not a separate window (in-page browser crash UIs, the Shell's own "Oh no", the Force Quit
  dialog, notification banners) is out of reach; the shipped `shell-oh-no` rule only matters if such a window ever
  exists.
* Apport's dialog itself is also removed at its source by the ingester of `modules/error-intercept` (the
  `update-notifier-crash` drop-in); this extension catches what that does not (other error windows, root-crash
  notifications, and anything started by hand).
* An application whose window is deleted may log or restart itself; a crash handler that respawns is thinned by the
  spool gate, not stopped.
* `session-modes` are `user` and `unlock-dialog`: the extension stays loaded while the screen is locked, so a
  lock/unlock does not unload it and nothing is missed.

## Enabling

The module is `enabled = false`. Opt in with `[modules.error-intercept-shell] enabled = true` in the profile or
`machines/<host>/machine.toml`, run `ubuntu-tweak apply`, log out and in once (`ubuntu-tweak finish` lists the
step). To stop it quickly without logging out: `touch $XDG_STATE_HOME/error-intercept/DISABLED`.

## Applying it: only through the CLI

Nothing here is installed by hand. The module is picked up by `ubuntu-tweak apply` (reconciliation). With the module
enabled in a throw-away profile and a temporary home, the read-only plan is:

```
$ UBUNTU_TWEAKS_DIR=<checkout> HOME=<tmp> bin/ubuntu-tweak apply --dry-run --no-sudo --plain --profile <profile> --only error-intercept-shell
Plan: 2 action(s) to run, 1 already satisfied
  1. [link] link ~/.local/share/gnome-shell/extensions/error-intercept@ubuntu-tweaks -> <checkout>/gnome-extensions/error-intercept@ubuntu-tweaks
  2. [enable] enable error-intercept@ubuntu-tweaks
Preview only, nothing was changed. Run with --commit to apply.
```

The `enable` step needs the re-login described under *Limits*; `ubuntu-tweak finish` lists it.

## Verification

* `python3 -m unittest tests.test_error_intercept_window_rules tests.test_error_intercept_shell_module
  tests.test_error_intercept_interceptor`: matcher, shipped file against this schema, spool policy, record
  contract, module manifest, finish step, and the real `Interceptor` under gjs against fake Meta windows (type
  names, a late application id, the stop switch cancelling a scheduled second close request). The pure JavaScript
  runs under gjs, or bun / node when gjs is missing (`tests/error_intercept_runner.mjs`); skipped when none is
  installed. The interceptor test needs gjs and the Meta typelib of mutter, not a Shell.
* `scripts/error-intercept-proof/run.sh [OUT_DIR]` (not part of the default run; needs GNOME Shell): starts the
  nested headless shell only through the shared launcher of hyperdock (`tools/nested-shell-env.sh`, override with
  `NESTED_SHELL_ENV`): a private D-Bus session, no core dumps (nothing reaches apport), private
  `HOME`/`XDG_*`/`XDG_RUNTIME_DIR` (the real `monitors.xml` is never read), no `WAYLAND_DISPLAY`/`DISPLAY`/
  `XAUTHORITY`/`SSH_AUTH_SOCK` inherited, a fake Nautilus on the bus, a virtual keyboard and pointer on the seat; the
  extension is enabled only inside it. `nested_proof.py` drives a fake GTK4 apport window (title and app id of the
  real dialog) and a control window and checks: baseline visible; intercepted with 0 visible frames and the
  client's close request; one spool file with the contract fields; three identical dialogs closed but one file;
  control window untouched; hang observed and not touched; stop switch; live reload of a user rule; clean disable;
  no JS error in the log. The launcher then reports the processes of the run that are still alive (the shell's
  accessibility bus is stopped by name first). Screenshots and logs go to `OUT_DIR`. The launcher lives in the
  hyperdock repository (branch `chore/nested-shell-isolation`); until it is part of the commit the submodule pins,
  run with `NESTED_SHELL_ENV=<path to nested-shell-env.sh>`.
