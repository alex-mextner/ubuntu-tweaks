# Spec: `tmp-scratch` and `tmpdir` modules (the /tmp cap, the age-out, TMPDIR)

Ticket #131. Parent spec: `docs/specs/ubuntu-tweak-cli.md` (*Service modules*). Two small modules on
`ubuntu_tweaks/managed_files.py`, plus a lint rule. The age-out of the home-disk scratch directory belongs to `tmpdir`; no memguard reaper is involved.

## Why

`/tmp` is a tmpfs of half of RAM. It filled to 25 GB with about 8,700 entries (review-cli runs of 365 MB each, bunx and uv
caches, venvs, AppImage extracts, browser profiles, git clones); the pages spilled into a full swap and the machine
stalled for hours. Nothing capped it, aged it, or kept tools from writing there.

## `tmp-scratch` (root, on by default)

| File | Content |
|---|---|
| `/etc/systemd/system/tmp.mount.d/10-ubuntu-tweaks-size.conf` | `[Mount] Options=` the stock tmp.mount options with `size=8G,nr_inodes=200k` (and `usrquota` kept); `size` is never above half of RAM (a small machine keeps its stock half), and is rounded up to whole pages (no leading zeros: the kernel would read octal) |
| `/etc/tmpfiles.d/tmp-scratch.conf` | one `e /tmp/<pattern> - - - 1d` per pattern: `review-cli-omp-*`, `bunx-*`, `uv-*`, `tmp*`, `hyp*`, `omp-sshots*` |

Options: `size`, `max_inodes`, `age`, `patterns` (names, not paths; a pattern of only `*`, `?` and dots, or one with `..`, is refused; age is not zero). The age-out runs from the
stock `systemd-tmpfiles-clean.timer` (`systemctl list-timers systemd-tmpfiles-clean`); `systemd-tmpfiles --clean
--dry-run /etc/tmpfiles.d/tmp-scratch.conf` shows what it would remove. **Limit of `e`** (verified with
systemd 259): it ages the *contents* of every matching directory; the emptied directory and a plain file directly under
`/tmp` stay until the next reboot (a tmpfs). **Limit of the age-out:** it removes files one by one, so a clone idle for more than a day under a `tmp*` directory loses its working-tree files ; keep clones in `$TMPDIR`. The unit test runs the real `systemd-tmpfiles
--dry-run` on the rendered file.

*Live mount.* The drop-in is written only when `tmp.mount` is the vendor unit (`/usr/lib/systemd/system/tmp.mount`, no other drop-ins): on an fstab `/tmp` (possibly a disk), a masked or hand-edited unit the module writes only the age-out file and `plan` says why. A `tmp.mount` drop-in only applies at the next boot. The module therefore also reads the running `/tmp`
(`findmnt`, `statvfs`): when it is a tmpfs larger than the cap (never smaller: a stricter `/tmp` stays), and what it holds fits under the cap, `install` runs
`systemctl daemon-reload` and `mount -o remount,size=8G,nr_inodes=200k /tmp` and checks the result. When it holds more
than the cap (a tmpfs cannot shrink below its content) the files are written and the install ends in `needs manual:
free /tmp, then run apply again`; `check` shows that fact as `manual`. A `/tmp` on disk (`tmp.mount` masked) has no live fact; the files are harmless there.

*Unsaved clones.* Before anything is written, `install` looks for git clones directly under `/tmp` and one level
deeper (`/tmp/x/.git`, `/tmp/x/y/.git`) and refuses (exit 10, nothing written) while one holds work nowhere else has:
uncommitted files, commits no remote has (any branch, tag or a detached HEAD; a clone without remote counts), a stash
entry, or a repository `git` cannot read. Git runs as the clone's owner (root drops to it with `setpriv --init-groups --reset-env`, so the account's global
ignore file applies; a repository of another account is never entered), with `core.fsmonitor` off, every
`filter.<name>.clean|smudge|process` of the repository's own config emptied and no `safe.directory` override, because a
planted repository config can name programs. A `.git` that is no repository is skipped; a linked worktree (`.git` is a
file) is judged by its files only, since its branches and stash belong to the repository it came from; fetched tags
do not count as unsaved commits. The message names each clone and the reason. Push or discard, then run again. The scan
runs only when there is something to write or remount, so a converged machine is never blocked by a new clone.

## `tmpdir` (user, `root = false`, on by default)

Writes `~/.config/environment.d/61-tmpdir.conf` (`TMPDIR=${HOME}/.cache/tmp`, option `path`) and creates the directory
mode 0700. systemd's user manager reads `environment.d` when it starts, so every app, terminal and agent session
started after the **next login** has `TMPDIR`; `mktemp`, `bunx`, `uv`, Python's `tempfile`, review-cli and Chromium
profiles then write there. A shell started before the login keeps its old environment (`plan` says so). The directory
is on disk and is aged out after 14 days: the module also writes `~/.config/user-tmpfiles.d/ubuntu-tweaks-tmpdir.conf`
(`d %h/<path> 0700 - - 14d`, which also recreates the directory at login) and enables the user manager's stock `systemd-tmpfiles-clean.timer`. A hand-written file the
module replaces is saved under `~/.local/state/ubuntu-tweaks/backups/tmpdir/`.

## The rule

`AGENTS.md` forbids clones, venvs, browser profiles and fixed `mktemp` paths under `/tmp`; `scripts/check-tmp-scratch.sh`
(run by `scripts/ci.sh`; `tests/test_check_tmp_scratch.py` proves it flags each case and passes `$TMPDIR`) fails on
them in tracked files unless the line ends with `tmp-scratch: ok`.

## Staging and tests

`TMP_SCRATCH_ROOT=DIR` stages both files and the clone scan (real `git`, no mount, no systemd);
`TMPDIR_MODULE_HOME=DIR` stages the home. The live-mount logic is tested with a fake mount that implements `remount`.
