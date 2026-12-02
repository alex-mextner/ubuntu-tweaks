# Automatic updates (`autoupdate`)

Part of the `ubuntu-tweak` CLI ([docs/specs/ubuntu-tweak-cli.md](ubuntu-tweak-cli.md), *Init pipeline*, the `autoupdate` row).

User request 6, ticket #19: «обновления должны происходить автоматически бесшовно по релизу (должно настраиваться)».
`kind = "system"`, `root = false`, order 96, on by default. A user systemd timer follows the umbrella's releases without a
restart of the session where that is possible, and a release that fails to apply is rolled back (*What a rollback restores*
says exactly what that is).

## The timer

`apply` / `init` plan one `system-module` action (no sudo) whose install writes `~/.config/systemd/user/autoupdate.service` (a
oneshot running `<stable checkout>/modules/autoupdate/autoupdate run --channel C --mode M --interval I`) and `autoupdate.timer`
(`OnStartupSec=10min`, `OnUnitActiveSec=<interval>`, `RandomizedDelaySec=` a tenth of the interval, at most 15 min), then
`daemon-reload`, `enable` and `restart` of the timer. `systemctl --user list-timers autoupdate` shows it. The channel, the mode
and the interval are baked into the unit (the service sees no profile; `TimeoutStartSec=1h`: a oneshot has no start timeout by
default and a stalled fetch would otherwise keep the unit activating and the timer from firing again), so changing them in the
profile is drift the next `apply` repairs. `check` compares both
files byte for byte and needs the timer enabled and running. Without a user systemd manager (ssh without a desktop login) the
install ends `needs manual: run apply again from a desktop login session`. `[deps] apt` is `git` and `libnotify-bin`
(`notify-send`): `ubuntu-tweak doctor` reports them.

## Options

```toml
[modules.autoupdate]            # profile.toml, or machines/<host>/machine.toml for one machine
channel = "release"             # release (default) | main | off
mode = "auto-apply"             # auto-apply (default) | notify
interval = "daily"              # hourly | daily (default) | weekly | 6h | 45min | 2d ..., at least 30min
```

| Option | Effect |
|---|---|
| `channel = "release"` | the newest tag `vX.Y.Z` (or `X.Y.Z`) on `origin`, by version number (`v1.10.0` is newer than `v1.9.0`); pre-releases (`v2.0.0-rc1`) and tags that are not versions are ignored |
| `channel = "main"` | the tip of `origin`'s `main` |
| `channel = "off"` | the timer is stopped, disabled and its units removed (`run --channel off` does nothing) |
| `mode = "notify"` | a desktop notification once per release; nothing is changed |
| `mode = "auto-apply"` | the update and the apply below |
| `interval` | how often the timer looks (monotonic: awake time since the last run); a login does not shorten it, see *The interval across logins* |

Unknown option names and wrong values fail the module's check with the option named. `[modules.autoupdate] enabled = false`
only stops *managing* the module; to stop updating set `channel = "off"`.

## What `run` does

0. **Before anything else**: an update that an earlier run began and did not end is finished (*Interrupted updates*); then, for
   a run with `--interval` (the timer's), a look that is too recent ends the run (*The interval across logins*).
1. `git ls-remote` asks `origin` for the newest release (nothing is downloaded yet). Offline, or no release tag yet, is logged and
   is not an error: the next tick tries again.
2. A checkout that already has that commit in its history (it can be ahead of the tag) is up to date.
3. `notify`: one `notify-send` per release (remembered in `~/.local/state/ubuntu-tweaks/autoupdate.json`), naming the command that
   applies it: `modules/autoupdate/autoupdate run --channel <channel> --mode auto-apply`.
4. `auto-apply`: the release is fetched (`git fetch --tags`) when its commit is not in the repository yet; a release that already
   failed here is skipped until a newer one exists; then the **apply lock** (*The lock*: busy, the run is logged and skipped);
   under it, a checkout with **local changes** (tracked files) or with **commits the release lacks** is never touched (logged,
   nothing else); then the `pending` marker is written,
   `git merge --ff-only <release>`, `git submodule update --init --recursive` (hyperdock moves to the commit the release pins), and
   `bin/ubuntu-tweak apply --commit --no-sudo --plain` in a **fresh interpreter**: the new code applies, not the code that started
   the tick. It never asks for root: root actions wait for the next interactive `ubuntu-tweak apply --commit`. The lock is held
   until the update ends; the child apply runs under it.
5. **Failure**, by what failed:
   - the merge failed and `HEAD` is where it was (the network, a stray untracked file in the way): logged, nothing else; no reset,
     no apply, no notification, exit 0. Not blamed: the next tick tries again;
   - the submodule update failed after the merge: the checkout is put back (`git reset --keep <the commit it started from>`, then
     `git submodule update`) and **nothing is applied**, because nothing new was. One notification per release, exit 1,
     not blamed: the next tick tries again;
   - the apply failed with something the machine did not already fail: the checkout is put back the same way, the previous
     version is applied again (its outcome is logged; a second failure does not hide the first), a notification says it was rolled
     back and `run` exits 1, so `systemctl --user status autoupdate` shows a failed unit. The release is recorded as `failed` (not
     tried again; a newer one is) once the previous version is good again: its apply exits 0, or exits 7 with only failures the
     machine had before the update (the same comparison as below). When the previous version fails differently the release is not
     blamed, and the next tick tries again;
   - the apply exited 7 and every action it failed or blocked is one the last finished run (`run-journal.json`, read before
     the update, under the lock) failed or blocked as well, in the journal of this very apply (a journal that started before the
     apply is not read as its result): the release stays applied, with a log line. A module that fails here on every version
     must not hold back every release. Without such a journal to compare with, any failing apply is rolled back.
   The reset is `--keep`: a reset that would overwrite a local edit refuses, and then `ROLLBACK FAILED` is logged, `run` exits 1 and
   the checkout stays where it is for a look by hand. When the release's own apply was what failed it is recorded as `failed` and
   the marker is dropped; after a merge or submodule failure nobody is blamed, the marker stays, and the next run tries to finish
   the update.
6. **Success**: a notification says `Applied; no re-login needed.`, or, when the release changed anything under
   `gnome-extensions/` (hyperdock included): `Extension code changed (hyperdock): it takes effect after you log out and back in
   (GNOME Shell on Wayland loads extension code only at login). Расширение вступит в силу после перелогина.`

`modules/autoupdate/autoupdate run --dry-run` prints `would update to <release> (<mode>)` and changes nothing (no fetch, no state,
no lock).
The log is the unit's journal (`journalctl --user -u autoupdate.service`) and, for the apply child, the usual session log under
`~/.local/state/ubuntu-tweaks/logs/` (*Session log*).

## What a rollback restores

The checkout (`HEAD`, the working tree of tracked files) and the submodule pins go back to the commit the update started from,
and the previous version's apply runs again. That is all: what the release's own apply already did stays. A unit, a link or a
file that the release added is **not retired**: the previous version's apply does not know it and removes nothing, so it stays
until a version that declares its removal (or a person) deals with it; a setting the release changed is set back only when the
previous version declares it. A rollback is the old code and the old declaration applied again, not the reversal of the new apply.

## Interrupted updates

The update saves a marker in the state file before the checkout moves and drops it when the update ends, whichever way:

```json
"pending": {"from": "<HEAD it started from>", "target": "v1.1.0", "commit": "<its commit>",
            "before": {"run": "<journal run id>", "failed": ["<action key>", "..."]}}
```

`before` is what the last finished apply failed (the known failures): the interrupted apply overwrites the journal, so it is kept
here. A run killed by a logout, by `TimeoutStartSec` or by a power cut leaves the marker. The next run, before it looks at
anything (and before any "up to date" check: `HEAD` may already contain the release), takes the lock and:

- `HEAD` is the release: finishes the update, the same steps and the same judgement as above (merge is a no-op, the submodules
  are brought to the pins, the apply runs, and a failing one is rolled back);
- `HEAD` is where the update started: the merge never happened (or an undo got as far as the reset); the submodules are brought
  back to their pins, the marker is dropped, and the run decides afresh;
- `HEAD` is anywhere else (the checkout was moved by hand): the marker is dropped and nothing is reset.

A run that cannot take the lock leaves the marker alone: the update may be in progress in another process.

## The lock

`<state>/ubuntu-tweaks/apply.lock` (`flock`, next to the run journal) is taken by every `apply --commit` (`apply`, `init`, and the
child `apply` that `update`, `finish`, autoheal and autoupdate start) and by the updater. It is exclusive and does not wait: a
second `apply --commit` fails with `another ubuntu-tweak apply is running` (exit 1) before any action runs. The kernel drops the
lock when its process ends, so a killed run never leaves it behind. `ubuntu-tweak update --commit` pulls before its child apply
takes the lock: the lock covers the apply, not that pull.

The updater takes it after the release is fetched and holds it to the end of the update, including the child apply: two applies
never write dconf and the journal at once, `git merge` never replaces the code under a running apply, and the journal the
updater compares is the one its own apply wrote. The child cannot take a lock its parent holds, so the lock exports its path
in `UBUNTU_TWEAK_APPLY_LOCK` while it is held: a child that finds the lock busy and the variable naming that file goes on under the
parent's lock. A run that cannot get the lock logs `another ubuntu-tweak apply or update is running` and ends with exit 0 (the
next tick tries again). The state file is rewritten only under the lock; a notify-mode run that finds it busy still notifies and
does not record that it did.

## The interval across logins

`OnStartupSec=10min` fires at every login, however long ago the last look was. The run keeps the interval itself: every look at
`origin` that reached a conclusion is recorded (`checked_at` in the state file; a run that ends with "trying again at the next
run", offline, a failed download or a busy lock, has not looked), and a run with
`--interval` (the timer's own, baked into the unit) that comes less than the interval after it does nothing and says so. The
limit is the timer's own slack: a tenth of the interval, at most 15 minutes, so the tick that follows one interval after the
last start is never taken for "too soon". A run by hand has no `--interval` and always looks; an interrupted update is finished
whatever the last look was.

## Seamless, and its limit

An update never restarts the session, the shell or an app: settings, links, units, packages that need no root and the user-level
modules apply live. What cannot be live is **GNOME Shell extension code**: on Wayland the Shell cannot be restarted in place and
reads extension code once, at login (the `Alt+F2 r` of X11 does not exist). A release that changes extension code is applied
(settings and links change at once; the old code keeps running) and the notification says it takes effect after the next login.
This engine never restarts or kills `gnome-shell`.

## Releases and modules

A release is an umbrella tag. The umbrella pins every submodule (hyperdock) to a commit, so the umbrella's release is the tested
set and a module's own release reaches the machine with the umbrella release that pins it; the updater does not move a submodule on
its own, which would leave the checkout dirty and the set untested. The repository has no release tag yet: until the first
`vX.Y.Z` is pushed the `release` channel logs `no release tag vX.Y.Z on origin yet` and does nothing. Tagging is the owner's act.

`ubuntu-tweak update` stays the manual command (`git pull --ff-only` from `origin`'s main, submodules, `apply`); the two do not share
state and can both be used.

## Tests

`modules/autoupdate/tests/test_autoupdate.py` runs the updater against real git repositories (an origin with a hyperdock-like
submodule, a clone, tags) in a scratch directory; only the apply child and `notify-send` are faked. Covered: highest version wins
(annotated tags, `v1.10.0` over `v1.9.0`, pre-releases and non-version tags ignored), `main`, up to date, ahead of the tag, no tag,
offline, `off`, not a git checkout, dry run; `notify` once and again for a newer release; `auto-apply` fast-forward with the apply
seeing the new commit, the branch kept, `main` channel, the extension re-login message, a dirty checkout and a diverged checkout
left alone; a release whose apply only fails what already failed stays applied, one that adds a failure is rolled back and
blamed, a journal older than the apply is not its result, a previous version that only fails what failed before counts as good
(the release is blamed and not retried forever); **rollback on purpose**: a failing apply returns the checkout and the submodule pin
to the previous commit, applies the previous version again and marks the release failed, which is not retried but a newer one is;
a reset that would overwrite a local edit is refused and the edit kept, and blames only a release whose own apply failed; a merge
that left `HEAD` alone is only logged (no apply, no notification, exit 0); a failing submodule update puts the checkout back
without applying and notifies once; a rollback whose re-apply fails too; **interrupted updates**: a run killed before the merge,
between the merge and the submodule update (the checkout is not dirty for good) and during the apply is finished by the next run
(or rolled back when the release really fails, with the known failures kept in the marker), a checkout moved by hand is left
alone, a dry run, a busy lock; **the lock**: held while the checkout moves and while the child apply runs (with the variable that
tells the child), released when the run is killed, a busy lock skips the run and the state file is not rewritten without it;
**the interval**: a run that is too soon does nothing, one after the interval or by hand looks, the timer's own tick is not taken
for too soon, a garbled or future stamp is ignored, offline is not a look; the option errors (an interval that is not one is a
`ModuleError`); the timer's units (with `--interval`), drift on a changed mode/interval/channel, removal on `off`, no root, no user
manager; and the real `autoupdate run` command line against the scratch origin. `tests/test_runlock.py` covers the lock itself
(held, released, refused, a child under its parent's lock, a stale variable) and its wiring into `apply --commit`.

## What is not covered here

Nothing runs on the live machine from this repository's tests. The first real release needs the owner to push a `vX.Y.Z` tag;
the first real unattended run is then visible in `journalctl --user -u autoupdate.service`.
