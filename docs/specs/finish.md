# Finish: the human-only steps in one command

Part of the `ubuntu-tweak` CLI ([docs/specs/ubuntu-tweak-cli.md](ubuntu-tweak-cli.md), *Finish*).

Request 24 (23 Oct 2026, Telegram, verbatim): «Если тебе нужны какие-то мои действия — всё подготовь, чтобы я очень
легко смог это сделать». Everything in *Manual steps* is spread over several modules, the closing block of `apply`
and the profile's own notes. `ubuntu-tweak finish` is the one list of what is **still** left on this machine, in
the order it can be done, and it runs the machine parts of each step itself.

`ubuntu-tweak finish [--step ID] [--yes] [--dry-run]` (the profile installs it as `finish-setup`, with a desktop
launcher, see the profile's `files/`). Steps come from two places:

- the built-in **`apply`** step: the root work (`ubuntu-tweak apply --commit`, which asks for the sudo password once
  itself; `finish` never reads a password), always first;
- `[[finish]]` tables of the enabled modules, the engine's and the profile's (a disabled module contributes none),
  ordered by the module's `order`, then its name, then file order. `--only` is refused (a module filter would
  drop the `apply` step that others require): `--step ID` walks one step and the steps it requires.

```toml
[[finish]]                       # in modules/<name>/module.toml or <profile>/modules/<name>/module.toml
id = "icloud-signin"             # required, unique over all modules
title = "Sign in to iCloud"      # required; title_ru / why_ru / action_ru are used with --lang ru
why = "Apple ID, password and the 2FA code are yours to type; nothing here stores them"       # required
action = "Type the Apple ID password, then the code from your other Apple device"             # required: what you do
check = ["./finish", "icloud-signin", "check"]   # required: exit 0 = done; read-only, no prompt, fast
prepare = ["./finish", "icloud-signin", "prepare"]   # optional machine part before the human one; non-zero = failed
run = ["passwords-app", "signin"]    # optional: the interactive command, it owns the terminal
gate = ["./finish", "icloud-signin", "gate"]   # optional: empty stdout = go; any output = wait (shown as the reason)
requires = ["apply"]             # optional: step ids that must have finished first (settled or done, see below)
optional = false                 # an optional step never keeps the exit code at 3
reapply = false                  # true: once this step is done `apply` has more root work and runs once more
```

An argv whose first element starts with `./` runs from the module's directory (`finish` itself runs a script of
the module next to `module.toml`; the profile's own modules work the same), any other first element is looked up
on `PATH`. Every command gets `UBUNTU_TWEAK_MODULE_CONFIG` (the module's `[modules.<name>]` options as JSON, as for
system modules), `UBUNTU_TWEAK_LANG` (`ru` or `en`) and `UBUNTU_TWEAK_FINISH_DRY_RUN=1` under `--dry-run`. The step texts
are written by the module author in `title` / `title_ru` and so on; the missing `_ru` falls back to English. A
command never prints a secret (the session log masks the usual ones anyway). `check` and `gate` run without a terminal
and within 60 seconds. `prepare` and `run` have no time limit and show their output as it comes. `run` owns the terminal
(the interactive part: it is not logged, as a child's own prompt never is). `prepare` is the machine part and needs no
keyboard: it is a child with pipes like any other (*Session log*, child output), so its output reaches the screen and the
session log, and when it fails the step's reason is the **last non-empty line it printed** (`exit code N` only when it
printed nothing): a script says why it failed in its last line. Its stderr is merged into the stdout pipe (one stream, so
"last" is the child's own order; the screen and the log then show its stderr lines without the `! ` prefix), and that line
is masked like the log (a key fragment is hidden by the PEM block it belongs to) and stripped of escape sequences.

A command inherits `finish`'s own environment. A shell that was started before the graphical login (a tmux server started
at boot, SSH, cron) has no `DISPLAY` / `WAYLAND_DISPLAY`, so a step that opens a browser or a login window would fail
there, sometimes silently. When the inherited environment has neither, `finish` fills `DISPLAY`, `WAYLAND_DISPLAY`,
`XAUTHORITY`, `XDG_SESSION_TYPE` and `XDG_RUNTIME_DIR` (where the Wayland socket is) from `systemctl --user show-environment` (the user's systemd manager knows the
session): only the ones that are not set already, nothing at all when the manager has no display or `systemctl` fails
(`ubuntu_tweaks/graphical_env.py`), values that systemd quotes (`$'...'`, a path with a space) decoded. `finish` puts them
into its own environment, so every step command and the child `apply` get them: no module has to import the session itself.

State of a step, decided by the commands alone: **done** (`check` exits 0), **pending** (it does not), **wait** (a
`gate` printed something: it says plainly `WAIT` and why, and the step is not run), **blocked** (a `requires` step
has not finished, see below) and, after a run, **failed** (the `prepare` or `run` command failed, or `check` still
fails). `requires` means *the other step has finished*, not *the other step is done*: a required step is satisfied when
its check passes or when it is **settled**, i.e. it ran to its end and nothing is left that only another run could do.
Only the built-in `apply` step can be settled without being done (below); every other step is settled exactly when it
is done. The built-in `apply` step is **done** when no root action is left that `apply` could still do and the last
finished journal run has no failed or deferred item (*Reconcile and failover*); a root action that run reported as
`manual` waits for a person (another finish step says what to do) and does not count, so a root module that waits for
the AMO key cannot keep the step that has to come first pending for ever. It is **settled** when the last journal run
is finished (not interrupted) and every root action still in the live plan is one that run reported (`failed`,
`blocked` or `manual`): nothing is left that no run attempted. A `deferred` action (root was not obtained, exit 6) is
work a run with root still has to do, so it never settles. A settled `apply` whose own `gate` says wait does not satisfy
`requires` either (the steps behind it stay blocked until the gate lets it run again). It stays unsettled when `apply`
never ran, was
interrupted, or root work remains that the last run did not report. So a failed module (a polkit action refused, an apt
repository that does not update) keeps the `apply` step not done, with the step shown as failed and the problem list
below, but does not keep the steps that require `apply` (the passwords-app sign-in, the Firefox steps, hyperdock) from
starting: they are independent of that module and their own `check` says whether they can proceed. The plan cannot see
that the key has since made that action possible, so a step with `reapply = true` sends `apply` back to *pending* (and
unsettled) once it is done; that debt is kept in `finish-state.json` next to the run journal until `apply` has run
without a problem, so quitting before it or a failing `apply` cannot lose it. The `gate` of `apply`
comes from `[finish.apply]` in `profile.toml` / `machine.toml`:

```toml
[finish.apply]
gate = ["gh", "pr", "list", "--repo", "alex-mextner/hyperdock", "--state", "open", "--json", "number,title", "--jq", ".[] | \"#\\(.number) \\(.title)\""]
gate_why = "the dock code the apply links must be released first"      # and gate_why_ru
```

A gate that cannot run (non-zero exit, command not found) is **wait** with the error line: never a silent go.

`apply --commit` ends with a non-zero exit when it did not converge: 7 (*PARTIAL*: an action failed or was blocked), 6
(*NO_ROOT*: root could not be obtained and root actions were left) or 3 (*DRIFT*: the settings did not converge). The
`apply` step does not treat that as a crashed command: right after the run `finish` prints, in the user's language, a
plain explanation read from the last run journal (`run-journal.json`): for 7 how many items changed, failed and were
blocked, every failed or blocked item with its module (the middle part of the `system-module|<module>|...` key; a
failure that is not a module run is named by its description) and the first line of its cause (the journal already
masks secrets; for a command failure the text after its last `exited with status N:` is the cause, clipped to 200
characters), the exact retry `ubuntu-tweak apply --commit --only <module>` (the global flags the user gave are
repeated; a failure that is not a module run says to run `ubuntu-tweak apply --commit`), and that the remaining steps
go on and are finished with the `finish` command the summary names. For 6 it says root was not obtained, the root
remainder was not applied and the command to run from a normal terminal; for 3 that the settings did not converge, to
run `apply` again and that `ubuntu-tweak status` shows what differs. Any other non-zero code keeps the generic line
(`The step's command exited with N`) and, when the session log path is known (`UBUNTU_TWEAK_SESSION_LOG`), names it. Exit
130 (Ctrl-C) is *interrupted*, unchanged. The step is still not done after such a run: its failed detail says `apply`
reported problems and that they are listed above, instead of an opaque exit number. Only a journal started after this
`apply` was launched is read (a run that died before writing its own is never blamed for an older run's items); a
command that failed without saying anything reads `exited with status N, no output` (the module's argv, which carries
its options, is never shown); control characters of the journal text are dropped before printing; the module name in
the retry command is shell-quoted.

The profile's own steps (what belongs to no module, such as a chore on another host) are `[[finish.steps]]` in
`profile.toml` and `machine.toml`, with the same keys; their `./` commands run from the profile directory and they
come after every module's steps. The profile installs the launcher `finish-setup` and its desktop entry through
`files/`, like any other file.

`--dry-run` prints the checklist (state of every step, why, the exact action, the gate verdict) and runs only the
read-only `check` and `gate` commands: no `prepare`, no `run`, no sudo; it exits 3 while a required step is not
done. Without it `finish` walks the pending steps in order: shows the step (why, what you do) and waits: only Enter
starts it, `s` skips it, `q` (or end of input) stops the walk, anything else is asked again, so a step with a sudo
prompt behind it never starts on a stray `n` (`--yes`: no pause; optional steps are then left alone). It runs
`prepare`, then `run`, then `check` again and prints `✓` or `✗`; after every step all states are recomputed (a later
step may have become possible, a finished one may need running again: the AMO key makes `apply` pending once more).
A step is tried at most twice per run. A `wait` or `blocked` step, and a step with neither `prepare` nor `run` (one
you do on your own, such as logging out), is only listed. Ctrl-C inside a step's command goes to that command (it
decides what it means); an exit of 130 ends the attempt, not the walk. `UBUNTU_TWEAK_FINISH_COMMAND` is the name the
summary tells you to run again (the profile's launcher sets `finish-setup`); what the caller inherited as
`UBUNTU_TWEAK_MODULE_CONFIG` or `UBUNTU_TWEAK_FINISH_DRY_RUN` is not passed on. A step that requires itself, or steps that require each other, are a configuration error (exit 2). The `apply`
step runs through the session log like `update` does. Without a terminal on stdin nothing is run: the checklist is
printed with a note that a terminal is needed (exit 3). The end prints what is done, what waits and the one command to run next. Exit 0: every required step is
done; 3: a required step is pending, waiting, blocked or failed; usage errors are the usual 2. Re-running is always
safe: done steps are only listed.

| Step | Module | Why only you | What `finish` does itself |
|---|---|---|---|
| `apply` | built-in | the sudo password | the gate, then `ubuntu-tweak apply --commit` |
| `icloud-signin` | `passwords-app` | Apple ID password, 2FA code, device passcode | probes what Apple answers to an init-only sign-in request for a fake id: `ec=-20970` means Apple accepts the client; `ec=-80045` means it refuses the client identity or the anisette data. On `-80045` it reinstalls the venv from the checkout, restarts the daemon and probes again, unless every installed copy of `passwords_app` already has exactly the files of the checkout's `src/passwords_app` (bytecode caches left out): then a reinstall would change nothing and it goes straight to the verdict; if that does not help it stops (exit 1) and says the refusal is either an old checkout or the anisette server (Dadoum/anisette-v3-server#61), not the installed venv. Every sign-in step asks GrandSlam for a token, continuing at the device passcode included, so none of them works while the refusal lasts. The probe goes through the anisette server **the sync service uses**: `PASSWORDS_APP_ANISETTE_URL` as the running `passwords-appd.service` sees it (its `/proc/<MainPID>/environ`, so drop-ins, `EnvironmentFile=` and values inherited from the user manager all count; a stopped or unreadable daemon falls back to the unit's `Environment=` from `systemctl --user show`, decoded the way systemd quotes it), else the installed package's own default; `finish`'s own environment is never consulted, so `prepare` agrees with the daemon about which server Apple has to accept (passwords-app#144: Apple refuses Android-ADI anisette, accepts Windows/macOS ADI). The URL may hold credentials: it reaches the probe in its environment, never on a command line, and is printed without user info and query. Every probe asks about a fresh made-up Apple ID, because Apple answers a name it was asked about about ten times with `ec=-20209` (locked), which is no verdict on the client. Then it runs `passwords-app signin --apple-id <apple_id option>` |
| `amo-key` | `firefox` | the AMO API key belongs to the owner's Mozilla account | opens the AMO key page, asks for both halves with hidden input, stores them in the Secret Service, then the next `apply` signs the extension |
| `firefox-backend-prompt` | `firefox-autologin` | the WebExtension-backend prompt only the owner can answer | starts Firefox through the module and waits until the extension is active |

