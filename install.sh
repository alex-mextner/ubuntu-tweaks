#!/usr/bin/env bash
# Installs every tweak from this repo. Idempotent: safe to re-run.
# Repo extensions (incl. the dock submodule) are symlinked, so edits in the
# repo apply after re-login. Third-party ones come from extensions.gnome.org.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ext_dir="$HOME/.local/share/gnome-shell/extensions"
mkdir -p "$ext_dir"

# Lists are edited with dconf, not gsettings: on Ubuntu gsettings shows a
# different view and writing it back would drop ding/tiling-assistant.
# usage: dconf_list_add <key> <item> | dconf_list_remove <key> <item>
dconf_list_add() {
    local list
    list="$(dconf read "$1")"
    [[ "$list" == *"'$2'"* ]] && return
    if [[ -z "$list" || "$list" == "@as []" || "$list" == "[]" ]]; then
        list="['$2']"
    else
        list="${list%]}, '$2']"
    fi
    dconf write "$1" "$list"
}
dconf_list_remove() {
    local list
    list="$(dconf read "$1")"
    [[ "$list" == *"'$2'"* ]] || return 0
    list="${list//"'$2', "/}"
    list="${list//", '$2'"/}"
    list="${list//"'$2'"/}"
    dconf write "$1" "$list"
}

# gnome-extensions can't see new extensions until re-login on Wayland,
# so enable by uuid directly.
enable_extension() {
    dconf_list_add /org/gnome/shell/enabled-extensions "$1"
    dconf_list_remove /org/gnome/shell/disabled-extensions "$1"
}

# Extensions with settings need compiled schemas next to them.
compile_schemas() {
    local dir=$1/schemas
    compgen -G "$dir/*.gschema.xml" >/dev/null || return 0
    if [[ ! -f "$dir/gschemas.compiled" ]] || [[ -n "$(find "$dir" -name '*.gschema.xml' -newer "$dir/gschemas.compiled")" ]]; then
        glib-compile-schemas "$dir"
    fi
}

if [[ -f "$repo/.gitmodules" ]]; then
    git -C "$repo" submodule update --init --recursive
fi

shopt -s nullglob
for src in "$repo"/gnome-extensions/*/; do
    [[ -f "$src/metadata.json" ]] || continue
    uuid="$(basename "$src")"
    compile_schemas "${src%/}"
    # -T: fail loudly instead of nesting if a real directory is already there.
    ln -sfnT "${src%/}" "$ext_dir/$uuid"
    enable_extension "$uuid"
    echo "installed: $uuid"
done

# Third-party extensions: one uuid per line; '#' starts a comment.
shell_major="$(gnome-shell --version | grep -oE '[0-9]+' | head -n1)"
while read -r uuid; do
    uuid="${uuid%%#*}"; uuid="${uuid//[[:space:]]/}"
    [[ -n "$uuid" ]] || continue
    if [[ ! -f "$ext_dir/$uuid/metadata.json" ]]; then
        zip="$(mktemp --suffix=.zip)"
        if url="$(curl -fsS "https://extensions.gnome.org/extension-info/?uuid=$uuid&shell_version=$shell_major" |
                python3 -c 'import json,sys; print(json.load(sys.stdin)["download_url"])')" &&
            curl -fsSL "https://extensions.gnome.org$url" -o "$zip"; then
            gnome-extensions install --force "$zip"
        else
            echo "warning: could not download $uuid (offline?); skipped" >&2
            rm -f "$zip"
            continue
        fi
        rm -f "$zip"
    fi
    compile_schemas "$ext_dir/$uuid"
    enable_extension "$uuid"
    echo "installed: $uuid"
done < "$repo/gnome-extensions/third-party.txt"

# Dock: Dash2Dock replaces Ubuntu Dock; two docks would overlap.
dconf_list_add /org/gnome/shell/disabled-extensions ubuntu-dock@ubuntu.com
dconf_list_remove /org/gnome/shell/enabled-extensions ubuntu-dock@ubuntu.com
dconf load /org/gnome/shell/extensions/dash2dock-lite/ < "$repo/dconf/dock.ini"
# Screenshots stack, unless folder stacks were already chosen (kept on re-run).
# GNOME saves screenshots to <Pictures>/<localized "Screenshots">.
stacks_key=/org/gnome/shell/extensions/dash2dock-lite/folder-stacks
if [[ -z "$(dconf read "$stacks_key")" ]]; then
    pictures="$(xdg-user-dir PICTURES 2>/dev/null || echo "$HOME/Pictures")"
    screenshots="$pictures/$(gettext -d gnome-shell Screenshots 2>/dev/null || echo Screenshots)"
    mkdir -p "$screenshots"
    dconf write "$stacks_key" "'[{\"path\": \"$screenshots\", \"icon\": \"folder-pictures\"}]'"
fi
echo "configured: macOS-style dock (dconf/dock.ini)"

echo "Log out and back in to load new GNOME extensions."
