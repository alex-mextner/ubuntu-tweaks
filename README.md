# ubuntu-tweaks

My personal Ubuntu (GNOME, Wayland) tweaks.

## Install

```sh
git clone https://github.com/alex-mextner/ubuntu-tweaks ~/xp/ubuntu-tweaks
~/xp/ubuntu-tweaks/install.sh
```

Then log out and back in. Repo extensions (including the dock submodule) are
symlinked into `~/.local/share/gnome-shell/extensions`, so the repo stays the
source of truth; the ones in `gnome-extensions/third-party.txt` are downloaded
from extensions.gnome.org. Re-running `install.sh` is safe; it re-applies
`dconf/dock.ini` (change dock defaults there) but keeps your folder stacks.

## Tweaks

| Tweak | Path | What it does |
|---|---|---|
| English in Overview | `gnome-extensions/english-in-overview@ultra` | Switches the keyboard layout to `us` whenever the launcher (Super / Activities) opens. GNOME Shell 50. |
| macOS dock | `gnome-extensions/dash2dock-lite@icedman.github.com` (submodule), `dconf/dock.ini` | macOS 26-style dock replacing Ubuntu Dock: Liquid Glass platter, magnification, bounce, genie minimize, Downloads + Screenshots stacks, Trash. Spec: [`docs/specs/mac-dock.md`](docs/specs/mac-dock.md). |

## macOS dock

![Dock with Liquid Glass: Apps, favorites | running apps | Downloads, Screenshots, Trash](docs/dock/dock.png)

| macOS 26 (top) vs this dock (bottom) | Screenshots stack |
|---|---|
| ![](docs/dock/compare-tahoe.png) | ![](docs/dock/stack.png) |

![Magnification and the Screenshots stack](docs/dock/demo.gif)

Built on [Dash2Dock Animated](https://github.com/icedman/dash2dock-lite); the changes
(folder stacks, picture previews, Liquid Glass) are on the
[`mac-tahoe` branch of the fork](https://github.com/alex-mextner/dash2dock-lite/tree/mac-tahoe).
Everything is a setting: open *Extensions → Dash2Dock Animated → Settings*.

- **Folder stacks:** *Others → Folder Stacks* adds any folder next to Downloads, or set
  it directly:
  `dconf write /org/gnome/shell/extensions/dash2dock-lite/folder-stacks "'[\"~/Projects\", {\"path\": \"~/Pictures/Screenshots\", \"icon\": \"folder-pictures\"}]'"`
- **Back to Ubuntu Dock:** `gnome-extensions disable dash2dock-lite@icedman.github.com`
  and remove `ubuntu-dock@ubuntu.com` from `/org/gnome/shell/disabled-extensions`.

## Uninstall a GNOME extension

```sh
gnome-extensions disable <uuid>
rm -r ~/.local/share/gnome-shell/extensions/<uuid>
```
