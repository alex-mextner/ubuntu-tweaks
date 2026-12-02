# Spec: `user-local-apps` module (apps hand-installed under `$HOME`, pinned and checksummed)

Evidence: `inventory-omp.md` rows 15 (rootless Chrome in `~/.local/opt/google-chrome`, icons in hicolor,
`google-chrome.desktop`, session 5d015949) and 19 (Blender 5.2.3 in `~/.local/opt`, Snapmaker Orca AppImage in
`~/Applications`, `blender.desktop`, `snapmaker-orca.desktop`, sessions b2b86659 and 6fc992d6, release `v2.4.0-linux.5`),
`inventory-claude-codex.md` F2 (Node must be pinned: v26.0.0 and v24 produce different gzip bytes), `inventory-live.md`
(the `~/.local/opt` and `~/.local/bin` entries). None of it was reproducible: no module, no recorded URL, no checksum.
Parent spec: `docs/specs/ubuntu-tweak-cli.md` (*Modules*, *Service modules*). Kind `system` with **`root = false`**, one Python
script `modules/user-local-apps/user-local-apps` on the shared scaffolding (`ubuntu_tweaks/module_script.py`). Off by
default (`enabled = false`), `phase = "base"`, `order = 45`. `order` only breaks ties inside a phase and the install phases
run `base` (5), `packages` (40), `system` (50); the rootless Node has to exist before the npm entries of `packages.toml`
(phase `packages`) run, so the module sits in `base`, after `brew` (order 40). **This is not a guarantee that the npm
entries succeed on the first `apply` of a fresh machine.** Nothing in `ubuntu_tweaks/` puts `~/.local/bin` on the `PATH`
of the processes it starts (only `steps.py` writes a shell rc that does, for later shells), and the npm planner decides
with `npm --version` (`tool_packages.is_missing`, exit 126/127 = missing) and runs `npm install -g --prefix ~/.local`;
`~/.local/bin/npm` is a link to a `#!/usr/bin/env node` script. So the entries are installed in the same run only when
`~/.local/bin` is already on the engine's `PATH`; otherwise the `npm` action is *blocked* (`npm is not installed`) or goes
to its `bun` fallback in that run, and the second `apply` (a shell started after the rc was written, or with
`~/.local/bin` on `PATH`) installs them. Order-table row of the main spec:
`user-local-apps | 45 | base (user level, no root; the rootless Node exists before the npm entries of packages.toml;
docs/specs/user-local-apps.md) | off`.

## What it does

For every app declared as `[modules.user-local-apps.apps.<name>]` it makes these facts true, in `status` order:

1. **the app is installed at the pinned version**: `kind = "deb"` is `dpkg-deb -x` of a pinned `.deb` (Chrome),
   `"tarball"` an extracted `.tar.xz/.gz/.bz2` with `strip` leading components dropped (Blender, Node), `"appimage"` one
   executable file (Orca);
2. each `bin` entry is a symlink in `~/.local/bin` to the installed file;
3. each `icons` entry is a file below `~/.local/share/icons/hicolor` (copied from the install; for an AppImage extracted
   with `--appimage-extract <path>`);
4. the `desktop` entry is `~/.local/share/applications/<file>`, either rendered from the options or copied from a file of
   the install (`source`, e.g. Chrome's own `.desktop` or Blender's) with `Exec`/`Icon` and other keys rewritten.

It never installs a package, never uses root and never deletes user data: a replaced tree or file is kept next to the new
one (`<name>.bak-<UTC timestamp>`), a replaced `.desktop` is copied to the backup directory first, a regular file in
`~/.local/bin` is never overwritten.

## Options

```toml
[modules.user-local-apps]
enabled = true

[modules.user-local-apps.apps.<name>]
kind = "deb"            # "deb" | "tarball" | "appimage"                                            (required)
url = "https://..."     # the exact artifact; https:// or file:// only; never a "latest"/"current" address (required)
sha256 = "<64 hex>"     # of the downloaded file; REQUIRED, an app without it is refused (exit 1)  (required)
version = "156.0.8078.47"   # label recorded in the lock; "latest", "current", "stable"... are refused   (required)
dir = "~/.local/opt/google-chrome"   # deb/tarball: install dir (default ~/.local/opt/<name>); appimage: directory
                                     # of the file (default ~/Applications). Must be below $HOME. A deb/tarball `dir` is the
                                     # app's own NEW directory: ~/.local/opt and ~/Applications themselves are refused.
marker = "opt/google/chrome/chrome"  # deb/tarball (required): a file of the install that proves the layout
marker_sha256 = "<64 hex>"           # deb/tarball, optional: lets an existing hand-made install be adopted
strip = 1               # tarball only, default 1
file = "Orca.AppImage"  # appimage only: file name in `dir`, default "<name>.AppImage"
size = 144849192        # optional, bytes; only shown by `plan`
[modules.user-local-apps.apps.<name>.bin]      # link name = path inside the install ("." = the AppImage itself)
[modules.user-local-apps.apps.<name>.icons]    # path below ~/.local/share/icons/hicolor = path inside the install
[modules.user-local-apps.apps.<name>.desktop]  # file, name, comment, exec, icon, categories, mime, wm_class,
                                               # extra (table of Key = "value"), source, replace (table text = new text)
```

- `{path}` in `exec`, `icon` and `replace` values is the install dir (the AppImage file itself for `appimage`), `{home}` is
  `$HOME`, `{bin}` is `~/.local/bin`.
- Without `source` the `.desktop` needs `name` and `exec` and is rendered in this key order: `Name, Comment, Exec, Icon,
  Terminal=false, Type=Application, Categories, MimeType, StartupWMClass`, then `extra`. With `source` (deb/tarball only)
  the source text is the base, every `replace` pair must occur in it (otherwise exit 1), and `name`, `exec`, `icon`, ...
  replace the keys in the `[Desktop Entry]` group only; `[Desktop Action ...]` groups and translated keys are untouched,
  which is why Chrome uses `replace` for its `/usr/bin/google-chrome-stable` (it occurs in the actions too).
- An unknown option, a wrong type, a missing `sha256`/`marker`, a floating `version`, a `dir` outside `$HOME`, a
  collision (below) or an option that belongs to another `kind` is exit 1 naming `[modules.user-local-apps.apps.<name>]`,
  from `check`, `plan` and `install` alike.
- **Collisions are refused before anything is read or written.** A deb/tarball `dir` is renamed to `<dir>.bak-<stamp>`
  when it has to be replaced, so the install path (the `dir`, or `dir/file` of an AppImage) must not be `$HOME`, `~/.local`,
  `~/.local/share` or `~/.local/state`, nor equal to, an ancestor of, or inside `~/.local/bin`,
  `~/.local/share/applications`, `~/.local/share/icons/hicolor` or `~/.local/state/ubuntu-tweaks` (the module's own lock
  and backups). A deb/tarball `dir` must also not be `~/.local/opt` or `~/Applications` themselves (the shared parents of
  other installs would be renamed away on the first install); a new child of them is the intended form. An AppImage's `dir`
  may be `~/Applications` (a directory of files, only `dir/file` is the install path). Between apps, no two of these paths may be equal or nested, in either direction: install paths, `bin` links,
  icon targets, `.desktop` file names (an app's own `dir` against its own links counts too). `bin` link names
  `google-chrome` and `chatgpt-guardian-chrome` are reserved: a generic `~/.local/bin/google-chrome` is picked up by
  `xdg-open` and every launcher, and the second is the wrapper of the `chatgpt-guardian` module.
- The module does not register MIME defaults (`mimeapps.list` is another module's business); `mime` only fills the
  `MimeType=` key.

## Behaviour

**Lock.** `~/.local/state/ubuntu-tweaks/user-local-apps/<name>.json` records kind, version, pinned sha256, url, dir, the
marker file's sha256, size and mtime, and whether the install was adopted. `check` and `plan` are **offline and read-only**:
they compare the pin with the lock, then the marker file's size and mtime with the lock (the file is hashed only when
those moved). Drift is: no lock and no matching marker, the pin (version, sha256, dir, kind) differs from the lock, the
marker file is gone, or changed since the install.

**Adoption.** An existing install is *satisfied*, not replaced, when its marker file hashes to `marker_sha256` (an AppImage
is its own marker: its sha256 must equal the pin). It shows as drift `matches the pinned build, lock not recorded yet`;
`install` then only writes the lock (no download, nothing moved). This is how the live Chrome, Blender, Node and Orca stay
untouched. An existing tree that cannot be recognised (no lock, no `marker_sha256`, or a different hash) is replaced and
the old one kept as `<dir>.bak-<UTC timestamp>`.

**Install of one app** (`install` is idempotent: a second run downloads nothing and prints nothing):
1. the artifact is downloaded into a temp directory **on the target filesystem** (`<parent of dir>/.user-local-apps-<name>-XXXX`);
2. its sha256 is compared with the pin **before** anything is extracted or made executable; a mismatch is exit 1, the
   temp dir is removed and nothing is installed (the message says to re-pin only after checking the vendor's checksum);
3. `deb`: `dpkg-deb -x`; `tarball`: Python `tarfile` with the `data` filter (no absolute links, no `..`, no device nodes),
   components stripped; the marker file must exist in the result, else exit 1 and nothing is installed;
4. the previous `dir` is renamed to `<dir>.bak-<stamp>` and the new tree renamed into place (an AppImage is replaced with
   `rename(2)` after the old file is hard-linked as `<file>.bak-<stamp>`); a failed second rename puts the old tree back;
5. the lock is written; then links, icons and the `.desktop` (a differing one is copied to
   `~/.local/state/ubuntu-tweaks/user-local-apps/backup/<stamp>/` first) and `update-desktop-database` (best effort).

Apps are independent: one failing app does not stop the others. If anything failed the exit is 1 when at least one failure
is a hard one (checksum, 4xx, unusable archive), 75 (`TempFail`, the engine retries) when all failures are network or
server-side (connection error, timeout, HTTP 5xx/408/429, short read). `needs manual` (exit 10) is only a regular file or
directory sitting where a `bin` link belongs: everything else is still done first. `install` as root is refused.

**Exit codes of the script**: `check` 0 / 3 drift, `status` the same with every fact, `plan` 0, `install` 0 / 1 / 10 / 75, a
usage error 2.

## Chrome and the sandbox

The `.desktop` entry runs `~/.local/opt/google-chrome/opt/google/chrome/chrome` directly, **without `--no-sandbox`** (the
module never adds it). On this machine `kernel.apparmor_restrict_unprivileged_userns = 1` blocks that sandbox for an
unprofiled binary; the `chrome-userns-apparmor` module (its default `binary` is exactly the path this module installs)
writes the per-binary AppArmor profile that fixes it. Enable both together. Until the profile is loaded, a window opened
from the module's `.desktop` fails to start its sandbox; the hand-made `~/.local/bin/google-chrome` wrapper (with
`--no-sandbox`, outside the module, kept as it is) is a stop-gap: point `desktop.replace` at `{bin}/google-chrome` instead
for that period.

`chatgpt-guardian` with `chrome = "user"` needs `$HOME/.local/opt/google-chrome/opt/google/chrome/chrome` to be executable
and creates its own wrapper `~/.local/bin/chatgpt-guardian-chrome`. This module keeps both contracts: the Chrome entry of
this spec sets `dir = "~/.local/opt/google-chrome"` and `marker = "opt/google/chrome/chrome"` (that file; `marker` has no
default, every deb/tarball app names its own), and no `bin` entry may be named `chatgpt-guardian-chrome` or `google-chrome`:
both are refused as options (exit 1), so the hand-made wrappers are never touched.

## Pinning

Never pin a floating URL (`..._current_amd64.deb`, `releases/latest`): the checksum would break at the vendor's next
release. Pin the versioned URL and its checksum:

1. Pick the exact version and its versioned URL.
2. Take the checksum from the **vendor's own channel** when it has one (below); otherwise download once and
   `sha256sum` it, and say so in the profile comment (trust on first use).
3. For `deb`/`tarball`, put the sha256 of the marker file into `marker_sha256` so a machine that already has the build is
   adopted instead of replaced: from the artifact `dpkg-deb --fsys-tarfile X.deb | tar -xO ./<marker> | sha256sum`, or
   `tar -xJOf X.tar.xz <top-dir>/<marker> | sha256sum`; from an existing install `sha256sum <dir>/<marker>`.
4. `ubuntu-tweak apply --dry-run --only user-local-apps` (or `modules/user-local-apps/user-local-apps plan`) shows the url,
   size and sha256 that will be used; no network call is made.

Where each vendor publishes its checksum:

| App | Versioned URL | Vendor checksum source |
|---|---|---|
| Chrome | `https://dl.google.com/linux/chrome/deb/pool/main/g/google-chrome-stable/google-chrome-stable_<version>-1_amd64.deb` | the signed apt repository's `https://dl.google.com/linux/chrome/deb/dists/stable/main/binary-amd64/Packages` lists `SHA256` and `Size` of the **current** stable only; an older `.deb` stays downloadable from `pool/` but is pinned by download-and-hash |
| Blender | `https://download.blender.org/release/Blender<major.minor>/blender-<version>-linux-x64.tar.xz` | `blender-<version>.sha256` in the same directory |
| Node | `https://nodejs.org/dist/v<version>/node-v<version>-linux-x64.tar.xz` | `SHASUMS256.txt` in the same directory (and its `.sig`/`.asc`, which the owner may verify with `gpg`) |
| Snapmaker Orca (a fork on GitHub) | `https://github.com/<owner>/SnapOrca-ubuntu/releases/download/<tag>/<asset>` | the asset's `digest` in the GitHub API (`gh api repos/<owner>/SnapOrca-ubuntu/releases/tags/<tag> --jq '.assets[]\|[.name,.digest]'`) |

### Pins for this PC (verified 2026-11-03)

| App (`kind`) | Version | sha256 of the download | `marker` / `marker_sha256` (hash of the live file) | How verified |
|---|---|---|---|---|
| `google-chrome` (`deb`) | 156.0.8078.47 | `6c92cd22e90c6e3e255d782991543fa2091db8614e8536a971a7433a5c4d7ac8` (144 849 192 bytes) | `opt/google/chrome/chrome` / `95dc9473b4f904cb3ab0800fc7206081fcae12abc094a088bd741a13f1747b72` | the versioned `.deb` was downloaded and hashed (trust on first use: the repo index no longer lists `.47`); its `chrome` binary has the **same sha256 as the live file**, `chrome --version` of the live copy prints 156.0.8078.47 |
| `blender` (`tarball`) | 5.2.3 | `78486c018b4443efe5e75ab54c290ed8c15abafd249b862c2c9ce2530a918eec` (385 331 224 bytes) | `blender` / `b8b07a190fb25db76aae6de08dbc6c2b3d64e22e82bed6ba90de9545859f3431` | equals `blender-5.2.3.sha256` on download.blender.org **and** the sha256 of the downloaded tarball; the tarball's `blender` binary equals the live file |
| `node` (`tarball`) | 26.0.0 | `345d558514c62622b5c7d1f7b5f2a19c31ab1405d217df49f010c5ea8decc0f4` (32 743 500 bytes) | `bin/node` / `a3269c1d31b923e5b63d2dd3664ef5332ac848771460c63af441db6a3f053ead` | equals `SHASUMS256.txt` of v26.0.0 and the downloaded file; the tarball's `bin/node` equals the live file (`node --version` = v26.0.0). The `.sig` was not checked |
| `snapmaker-orca` (`appimage`) | 2.4.0-linux.5 | `5369d16b8ae6c41a04567c4c29d707f6f44f2744203e8426a7fb47be191758e7` (134 220 280 bytes) | the file itself | equals the release asset's GitHub `digest` **and** the sha256 of `~/Applications/Snapmaker_Orca.AppImage` |

Upgrade candidate seen in the Google index, **not downloaded**: 156.0.8078.79, `SHA256 be1a1e161419f5c8272432f6860912550d8e29985e925913fa800493a0d0c955`,
`Size 145633696` (from the HTTPS `Packages` file; re-read it before pinning). Every value above was produced by the
commands in *Pinning*; no value is guessed.

### Profile entries

The pins above become `[modules.user-local-apps.apps.<name>]` tables in the machine's `machine.toml` (the options are
listed in *Options*; the owner's profile carries the four for the PC this module was written on, each with its sha256).
An app's `desktop`, `icons` and `bin` tables follow what the live install had: Chrome copies the vendor `.desktop`
(`source`) and rewrites `/usr/bin/google-chrome-stable` to `{path}/opt/google/chrome/chrome` (`replace`; no `--no-sandbox`,
see `chrome-userns-apparmor`) and ships seven `hicolor` icons from `opt/google/chrome/product_logo_<size>.png`; Blender
copies its own `blender.desktop` with `exec = "{path}/blender %f"`; Node links `node`, `npm` and `npx` from `bin/`; an
AppImage gets a rendered `.desktop` (`name`, `comment`, `exec = "{path} %F"`, `categories`, `mime`, `wm_class`) and one icon
extracted from the image.

What `plan` says about this PC today (read-only, offline, run against the live `$HOME`): the four installs are
recognised by their marker hashes ("matches the pinned build, lock not recorded yet": only the locks are written); the
`~/.local/bin` links of Blender, Node and Orca, the Blender and Orca `.desktop` files (byte-identical to what the module
renders) and the Orca icon already hold. What would change: seven Chrome icons into hicolor and the Chrome `.desktop`
(the old file is backed up; it now launches the binary directly instead of the `--no-sandbox` wrapper). Not covered:
OpenSCAD/SolidCraft AppImages, `blender-4.5.3-linux-x64`, `gh`, `ghostty`, `uv`, `google-cloud-sdk` and the `orca-slicer`
link (other modules or still unmanaged).

## Staging and tests

`USER_LOCAL_APPS_HOME=DIR` stages everything below `DIR` (state, `~/.local`, `~/Applications`); the downloader is the
`fetch` argument of `UserLocalApps` (`build(env, fetch=...)`), so tests inject a fake and never use the network; the
real downloader is tested with `file://` urls and a closed local port (exit 75). Tests: `modules/user-local-apps/tests`:
install converges and is idempotent, `check`/`plan` never download, plan shows url/size/sha256, checksum mismatch installs
nothing and leaves no temp dir, network failure is 75, a version bump replaces and keeps the old tree, a changed marker or
removed install is drift, adoption of a matching tree/AppImage (no download, inode kept, user files kept), replacement of a
different tree with a backup, deb install (needs `dpkg-deb`), AppImage icon extraction, desktop backup, a regular file in
`bin` is never overwritten (exit 10, the rest still done), unsafe archive members refused, a failing app does not stop the
others, and every option validation (missing `sha256`, floating version, `dir` outside `$HOME`, unknown option, wrong type).

## Coverage

No `[[coverage]]` claim in `module.toml`. What the scanner (`ubuntu_tweaks/adapters/files.py`) actually does with the paths
this module writes:

- It lists the **top-level entries** of `~/.config`, `~/.local/share` and `~/.local/bin` (`file:~/.local/bin/<name>`,
  `file:~/.local/share/<name>`) plus `$HOME` dotfiles. `~/.local/opt`, `~/Applications` and `~/.local/state` are not scanned,
  so the installs and the lock directory raise no coverage item.
- A `bin` link into `~/.local/opt` or `~/Applications` is classified `excluded` automatically (`link created by a manual
  install under ~/.local/opt` / `an AppImage installer`); the links this module makes are exactly of that kind.
- `~/.local/share/applications` and `~/.local/share/icons` are **one item each** (the directory), shared with every other
  app of the machine, so the module's `.desktop` files and icons are not separately listed and a claim on the directory
  would wrongly bless everything else in it. Nothing claims them today; that is accepted, not hidden.
- A rule such as `file:~/.local/bin/<name>` would be possible, but the link names are options of the profile, so (as for
  `docker-daemon`'s slice) a machine that wants them blessed adds the claim to its own `coverage.toml`.

## Real-machine verification (what the tests cannot prove)

The tests use fake archives; only the owner's machine proves the real vendors: that the four pinned URLs still resolve,
that the real `dpkg-deb -x` of the Chrome `.deb` produces the layout `marker` expects, that Chrome starts after
`chrome-userns-apparmor` is loaded, and that GNOME shows the entries after `update-desktop-database`.

Owner commands (no password is asked: `root = false`):

```sh
ubuntu-tweak apply --dry-run --only user-local-apps          # or: modules/user-local-apps/user-local-apps plan
ubuntu-tweak apply --commit --only user-local-apps           # first run on this PC: writes the four locks, seven Chrome icons, the Chrome .desktop
modules/user-local-apps/user-local-apps status               # every fact, one line each; exit 0 when converged
# after a pin change (new version): the old tree stays as <dir>.bak-<UTC timestamp>; remove it when satisfied
rm -rf ~/.local/opt/google-chrome.bak-<UTC timestamp>
```
