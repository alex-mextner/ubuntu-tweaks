# Spec: `chrome-userns-apparmor` module (an AppArmor profile for the rootless Chrome copy)

Follows ticket #161 (SolidCraft PWA on a rootless Chrome, closed with a documented workaround). Parent spec:
`docs/specs/ubuntu-tweak-cli.md` (*Modules*, *Service modules*, *Coverage*). Kind `system`, root, one Python script
`modules/chrome-userns-apparmor/chrome-userns-apparmor` on the shared scaffolding (`ubuntu_tweaks/module_script.py`).
Off by default (`enabled = false`): a machine that runs a Chrome unpacked outside the package manager enables it.

## What and why

Ubuntu 26.04 ships `kernel.apparmor_restrict_unprivileged_userns = 1` (live on this PC: `sysctl
kernel.apparmor_restrict_unprivileged_userns` prints `1`). A process without an AppArmor profile that grants `userns`
may not create an unprivileged user namespace, and Chrome's sandbox is one: the rootless copy in
`~/.local/opt/google-chrome` (the SolidCraft PWA) fails to start its sandbox. Ubuntu solves this for packaged browsers
with tiny unconfined profiles, e.g. `/etc/apparmor.d/chrome` (`profile chrome /opt/google/chrome/chrome
flags=(unconfined) { userns, ... }`, also `brave`, `opera`); a binary in the user's home has none.

The module writes the same kind of profile **for that one binary**:

| File | Content |
|---|---|
| `/etc/apparmor.d/ubuntu-tweaks-chrome-userns` | `abi <abi/4.0>`, profile `ubuntu-tweaks-chrome-userns` attached to the resolved `binary`, `flags=(unconfined)`, `userns,`, `include if exists <local/ubuntu-tweaks-chrome-userns>` for site overrides (no `@{exec_path} mr,`: unconfined already allows it, and Ubuntu's stock `chrome` profile does not carry it either) |
| `/etc/ubuntu-tweaks/chrome-userns-apparmor.sha256` | the install stamp (below) |

and loads it with `apparmor_parser -r`. AppArmor reloads everything in `/etc/apparmor.d` at boot, so the profile
survives reboots. The attach path is quoted in the profile, so a space in a home directory is fine.

### Why not the sysctl

Setting `kernel.apparmor_restrict_unprivileged_userns=0` removes the restriction for **every** unprofiled program on
the machine; it is the very hardening Ubuntu enabled on purpose (user namespaces are the first step of many kernel
exploits). **The module never touches the sysctl and never
writes `/etc/sysctl.d`**: it stays `1` after `apply`, and `status` shows a fact `kernel.apparmor_restrict_unprivileged_userns
is left as the system has it: currently <value>` (informational, never drift: the module works whatever the value is).

### What the grant really is (an explicit opt-in)

The profile is attached **by path**, and the kernel grants `userns` to **whatever executable sits at that path**, not
to Chrome as such. The default path is in the desktop user's own tree, so any code running as that user can copy
any executable there (or replace the file) and obtain unprivileged user namespaces, which is exactly the surface
`kernel.apparmor_restrict_unprivileged_userns=1` defends. The restriction stays in force for every other path and
every other account, but **not** against code already running as this user. This is the same exposure as any
AppArmor profile attached to a path its user can write.

The module therefore does not accept it silently: **with a binary or a parent directory writable by a non-root user
and `accept_user_writable_binary = false` (the default) it ends in `needs manual`** (exit 10, nothing written;
`check` / `status` show the manual fact, whose text names the risk and both ways out). Ways out: set
`accept_user_writable_binary = true` (a per-user, bounded risk: user namespaces for this one account's own processes,
not for other accounts and not system-wide; `status` and `plan` then print a warning), or point `binary` at a copy
only root can write (for example the package's `/opt/google/chrome/chrome`, which already ships
`/etc/apparmor.d/chrome`: then leave this module disabled).

Never acceptable, with or without the opt-in: a `binary` under `/tmp`, `/var/tmp` or `/dev/shm` (exit 1), a binary
file or a directory above it that anyone can write (mode `o+w`: `needs manual`, because any account, not only this
user, could plant an executable), and a path that resolves elsewhere.

## Options

```toml
[modules.chrome-userns-apparmor]
enabled = true
binary = "~/.local/opt/google-chrome/opt/google/chrome/chrome"   # the default
accept_user_writable_binary = false                              # the default; true accepts the risk below
```

- `accept_user_writable_binary` (bool, default `false`): explicit consent to the risk described above. Needed whenever
  the binary or a directory above it is writable by a non-root user, which is always the case for the default path;
  a non-boolean value is exit 1.
- `binary`: an absolute path, or `~/...`. `~` is the **invoking desktop user's** home (`SUDO_USER` / `PKEXEC_UID`
  through the account database), never `$HOME` of the root process. The path must be normalized (no `.`, `..`,
  doubled or trailing slash). AppArmor attaches to the **resolved** path, so a path whose last component or any
  parent is a symlink is `manual` (`install` writes nothing and exits 10 until `binary` names the real path; the
  message says which).
- A path containing a character special to AppArmor (`* ? [ ] { } ^ "`, plus the escape `\` and any control
  character including a newline) is refused with exit 1 by `check`, `plan` and `install`, before anything is read
  or written: such a character would turn the attachment into a glob or let a path inject rules.
- A path under `/tmp`, `/var/tmp` or `/dev/shm` (also with extra leading slashes, `//tmp/x`: the kernel reads them as
  `/`) is refused with exit 1 the same way; a binary file, or a directory above it, that is writable by everyone (mode
  `o+w`, checked on the machine) is `manual` (exit 10).
- An unknown option or a wrong type is exit 1.
- A binary that does not exist yet is fine (the fact says `not there yet`): the profile attaches as soon as the file
  appears.

## Facts, in `status` order

1. AppArmor is enabled in the running kernel (`/sys/module/apparmor/parameters/enabled` is `Y`); else `manual`.
2. `apparmor_parser` is installed (the `apparmor` package); else `manual`.
3. The attach path: `binary` equals its resolved path (`realpath`, staging root taken into account), else `manual`
   naming the real path; neither the binary nor any directory above it is writable by everyone (`o+w`), else
   `manual`; the binary and every directory above it are root-owned and not writable by group or others, else
   `manual` naming the risk and the opt-in `accept_user_writable_binary` (`check` / `status` show the missing fact,
   `install` writes nothing). With the opt-in the fact is `ok` and carries `WARNING: ...` (never drift, shown by
   `status` and `plan`, not by `check`). A `g+w` entry whose group has members other than the owner adds
   `any member of group <name> (<members>)` to that text.
4. `/etc/apparmor.d/ubuntu-tweaks-chrome-userns` holds exactly the declared text.
5. Profile `ubuntu-tweaks-chrome-userns` is loaded (see the stamp).
6. The sysctl is left alone (always `ok`).

### The stamp: why `check` cannot ask the kernel

`/sys/kernel/security/apparmor/profiles` and `aa-status` are readable by root only, and `check` / `plan` must work
as the desktop user. Like memguard's `/etc/memguard/installed.sha256`, `install` therefore writes a stamp **after**
a successful `apparmor_parser -r`: one line `<sha256 of the profile text>  /etc/apparmor.d/ubuntu-tweaks-chrome-userns`
(`sha256sum -c` format). `check` reports the profile as loaded when the file text matches the declaration **and** the
stamp holds the hash of that text. A failed load leaves no stamp, so `check` keeps reporting drift; changing
`binary` changes the text, so the old stamp stops vouching and the next `install` reloads. When the kernel list is
readable (the checker runs as root) it is also consulted: the profile must be named in it. Limits of the stamp: it
proves the module loaded exactly this text, not that nobody ran `aa-teardown` or `apparmor_parser -R` since; the
root verification below covers that.

## `plan` (`apply --dry-run`)

Read-only. Prints the file write with a unified diff (a foreign file of that name is first listed as a backup to
`/var/backups/ubuntu-tweaks/chrome-userns-apparmor/<UTC timestamp>/`), `apparmor_parser -r <file>`, the stamp write
and the line `the sysctl ... is not touched`; with a matching file and a missing stamp only the load and the stamp;
when converged `nothing to change`; when blocked `needs manual: <reason>`. A `  warning: ...` line (the writable
attach path, below) ends the output whenever it applies, also after `nothing to change`.

## Behaviour of `install`

1. Preconditions (exit 10, nothing written): AppArmor enabled, `apparmor_parser` present, the resolved path of `binary`
   equals `binary`, and no directory above it is writable by everyone.
2. A changed profile is compiled with `apparmor_parser -Q -K <candidate>` (full parse and compile, no load, no cache)
   **before the first write**: any exit other than 0 (a rejection, or a parser that cannot be started: 126/127)
   exits 1 and leaves the machine as it was. A check that cannot run is an error, never silently skipped.
3. The file is replaced atomically (0644); a file of that name not written by the module is first copied to the
   backup directory.
4. `apparmor_parser -r` loads it (replace, so a changed `binary` takes effect without a reboot); a failure exits 1.
5. The stamp is written last.

A second run prints `nothing to change` and starts no process. The module never removes the profile; to undo it, see
*Rollback*. A Chrome that is already running keeps the confinement it started with; restart it after the first load.

## Not verifiable without root (owner commands)

Tests use a staged root (`CHROME_USERNS_ROOT`) and a fake `apparmor_parser`; they prove the text, the order of calls,
the stamp and the failure paths, not the kernel. Run these (the first one as the desktop user, the others as root):

```sh
ubuntu-tweak apply --commit --only chrome-userns-apparmor   # as the desktop user: the engine elevates itself and passes the profile's options
sudo aa-status | grep ubuntu-tweaks-chrome-userns      # the profile is loaded (in the unconfined list)
sudo cat /sys/kernel/security/apparmor/profiles | grep ubuntu-tweaks-chrome-userns
sysctl kernel.apparmor_restrict_unprivileged_userns    # still 1
# restart the rootless Chrome with logging and look for sandbox errors:
~/.local/opt/google-chrome/opt/google/chrome/chrome --enable-logging=stderr --v=0 2>&1 | grep -i -E 'sandbox|namespace|userns'
sudo journalctl -k --since "10 min ago" | grep -i apparmor   # no `apparmor="DENIED" operation="userns_create"` for that binary
```

Without the profile the journal shows `apparmor="DENIED" operation="userns_create" ... comm="chrome"
profile="unprivileged_userns"`; with it the line is gone and Chrome starts without `--no-sandbox`.

### Rollback

```sh
sudo apparmor_parser -R /etc/apparmor.d/ubuntu-tweaks-chrome-userns   # unload now
sudo rm /etc/apparmor.d/ubuntu-tweaks-chrome-userns /etc/ubuntu-tweaks/chrome-userns-apparmor.sha256
```

and set `enabled = false` (or remove the table) in the profile, so the next `apply` does not recreate it.

## Opting in

`profile.toml` or the machine overlay (`machine.toml`):

```toml
[modules.chrome-userns-apparmor]
enabled = true
# binary = "~/.local/opt/google-chrome/opt/google/chrome/chrome"    # default; only for another location
accept_user_writable_binary = true   # needed for the default path (under the user's home): see "What the grant really is"
```

Coverage: `[[coverage]]` in the manifest classes `/etc/apparmor.d/ubuntu-tweaks-chrome-userns` and the stamp as
`tracked`, so a capture does not report them as foreign.
