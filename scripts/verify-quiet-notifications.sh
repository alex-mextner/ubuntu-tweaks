#!/usr/bin/env bash
# Load check of the quiet-notifications extension in a headless GNOME Shell of its own, next to the other extensions the machine
# runs (hyperdock, gsconnect, allowlockedremotedesktop, english-in-overview, ubuntu-appindicators): a private session bus, runtime
# dir, data dir, config dir and HOME, GSETTINGS_BACKEND=keyfile, so the live shell, the real dconf and the real systemd
# environment are never touched (the script compares `dconf dump /` and `systemctl --user show-environment` before and after).
#   1. every extension is ACTIVE and the log has no error naming one;
#   2. 500 notify-send calls: banners show one after another, then none is left (no source keeps a notification, no group in the
#      calendar menu), and the shell's main loop never stalls longer than STALL_MS;
#   3. opening the calendar menu and pressing Clear is instant;
#   4. do-not-disturb (show-banners=false): 20 more notifications show no banner and none is kept;
#   5. a critical notification keeps its banner and stays (a request that waits for the user is never swept).
# Needs gnome-shell and dbus-run-session; not part of scripts/ci.sh (CI has no Shell). HYPERDOCK_DIR overrides the submodule path
# (a worktree has it empty until `git submodule update --init`).
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
hyperdock=${HYPERDOCK_DIR:-$repo/gnome-extensions/hyperdock}
timeout_s=${VERIFY_TIMEOUT:-240}
stall_ms=${STALL_MS:-1500}
count=${NOTIFICATIONS:-500}

for tool in gnome-shell dbus-run-session notify-send dconf; do
  command -v "$tool" >/dev/null || { echo "verify: $tool is not installed" >&2; exit 2; }
done
[ -f "$hyperdock/metadata.json" ] || { echo "verify: no hyperdock at $hyperdock (set HYPERDOCK_DIR)" >&2; exit 2; }

uuids=(quiet-notifications@ubuntu-tweaks hyperdock@alex-mextner.github.com allowlockedremotedesktop@kamens.us
  english-in-overview@ultra gsconnect@andyholmes.github.io ubuntu-appindicators@ubuntu.com)

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
root=$work/shell
mkdir -p "$root"/{run,data/gnome-shell/extensions/probe@verify,config/glib-2.0/settings,cache,home}
chmod 700 "$root/run"
extensions=$root/data/gnome-shell/extensions
ln -s "$repo/gnome-extensions/quiet-notifications@ubuntu-tweaks" "$extensions/quiet-notifications@ubuntu-tweaks"
ln -s "$hyperdock" "$extensions/hyperdock@alex-mextner.github.com"
ln -s "$repo/gnome-extensions/allowlockedremotedesktop@kamens.us" "$extensions/allowlockedremotedesktop@kamens.us"
ln -s "$repo/gnome-extensions/english-in-overview@ultra" "$extensions/english-in-overview@ultra"
# gsconnect and ubuntu-appindicators are system extensions: the Shell finds them in /usr/share, where their schemas are; linked into
# the user directory they would be taken for a user install and look for schemas of their own

cat >"$extensions/probe@verify/metadata.json" <<'JSON'
{"uuid": "probe@verify", "name": "Verify probe", "description": "test only", "shell-version": ["50"]}
JSON
cat >"$extensions/probe@verify/extension.js" <<'JS'
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const UUIDS = JSON.parse(GLib.getenv('QN_VERIFY_UUIDS'));
const COUNT = Number(GLib.getenv('QN_VERIFY_COUNT'));
const say = text => console.log(`VERIFY ${text}`);
const sleep = ms => new Promise(resolve => GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
    resolve();
    return GLib.SOURCE_REMOVE;
}));
const run = async command => {
    const process = Gio.Subprocess.new(['bash', '-c', command], Gio.SubprocessFlags.NONE);
    await new Promise(resolve => process.wait_async(null, () => resolve()));
};

export default class Probe extends Extension {
    enable() {
        this._run().catch(error => say(`error ${error} ${error.stack}`));
    }

    disable() {}

    async _run() {
        const tray = Main.messageTray;
        const view = Main.panel.statusArea.dateMenu._messageList._messageView;
        const banners = new Set();
        let stall = 0;
        let last = GLib.get_monotonic_time();
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, 20, () => {
            const now = GLib.get_monotonic_time();
            stall = Math.max(stall, (now - last) / 1000 - 20);
            last = now;
            const shown = tray._notification;
            if (shown)
                banners.add(`${shown.title}`);
            return GLib.SOURCE_CONTINUE;
        });
        // A banner waits for the user while the session is idle: nudge the pointer so the banner expires as it does on a desk.
        const pointer = Clutter.get_default_backend().get_default_seat().create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
        let nudge = 1;
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, 400, () => {
            pointer.notify_relative_motion(GLib.get_monotonic_time(), nudge, 0);
            nudge = -nudge;
            return GLib.SOURCE_CONTINUE;
        });
        const alive = () => tray.getSources().reduce((sum, source) => sum + (source.notifications?.length ?? 0), 0);
        const groups = () => tray.getSources().filter(source => view._notificationSourceToGroup?.has(source)).length;

        await sleep(5000);
        for (const uuid of UUIDS)
            say(`extension ${uuid} state=${Main.extensionManager.lookup(uuid)?.state}`);

        const started = GLib.get_monotonic_time();
        await run(`for i in $(seq 1 ${COUNT}); do notify-send -u normal "n$i" "body $i"; done`);
        say(`sent ${COUNT} in ${Math.round((GLib.get_monotonic_time() - started) / 1000)} ms`);
        await sleep(2000);
        say(`banner-while-flood shown=${tray._notification !== null && tray._notification !== undefined}`);
        await sleep(30000);
        say(`after-flood banners=${banners.size} alive=${alive()} groups=${groups()} banner=${tray._notification?.title ?? 'none'}`);
        say(`stall max=${Math.round(stall)}`);

        const list = Main.panel.statusArea.dateMenu._messageList;
        const opened = GLib.get_monotonic_time();
        Main.panel.statusArea.dateMenu.menu.open(false);
        await sleep(50);
        const cleared = GLib.get_monotonic_time();
        list._clearButton.emit('clicked', 0);
        await sleep(50);
        say(`menu open=${Math.round((cleared - opened) / 1000)} ms clear-then-groups=${groups()} clear=${Math.round((GLib.get_monotonic_time() - cleared) / 1000)} ms`);
        Main.panel.statusArea.dateMenu.menu.close(false);

        const settings = new Gio.Settings({schema_id: 'org.gnome.desktop.notifications'});
        const before = banners.size;
        settings.set_boolean('show-banners', false);
        await run('for i in $(seq 1 20); do notify-send -u normal "dnd$i" body; done');
        await sleep(6000);
        say(`dnd new-banners=${banners.size - before} alive=${alive()}`);
        settings.set_boolean('show-banners', true);

        await run('notify-send -u critical crit "needs you"');
        await sleep(6000);
        say(`critical banner=${tray._notification?.title ?? 'none'} alive=${alive()}`);
        tray._notification?.destroy();
        say('done');
    }
}
JS
printf "[org/gnome/shell]\nenabled-extensions=['probe@verify'%s]\ndisable-user-extensions=false\n" \
  "$(printf ", '%s'" "${uuids[@]}")" >"$root/config/glib-2.0/settings/keyfile"

dconf_before=$(dconf dump / | sha256sum)
env_before=$(systemctl --user show-environment | sha256sum)

# shellcheck disable=SC2016  # expanded by the inner shell
QN_VERIFY_UUIDS=$(printf '%s\n' "${uuids[@]}" | python3 -c 'import json,sys; print(json.dumps(sys.stdin.read().split()))') \
  QN_VERIFY_COUNT=$count HOME=$root/home XDG_RUNTIME_DIR=$root/run XDG_DATA_HOME=$root/data \
  XDG_CONFIG_HOME=$root/config XDG_CACHE_HOME=$root/cache GSETTINGS_BACKEND=keyfile \
  XDG_CURRENT_DESKTOP=GNOME XDG_SESSION_TYPE=wayland \
  timeout "$timeout_s" dbus-run-session -- bash -c '
    gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x720 >"$0" 2>&1 &
    shell=$!
    for _ in $(seq 1 "$1"); do
      grep -q "VERIFY done" "$0" 2>/dev/null && break
      kill -0 "$shell" 2>/dev/null || break
      sleep 1
    done
    kill "$shell" 2>/dev/null || true
    wait "$shell" 2>/dev/null || true
  ' "$root.log" "$timeout_s" || true

fail() {
  echo "verify: FAIL: $*" >&2
  grep -E 'VERIFY|JS ERROR|TypeError|Extension|extension' "$root.log" | cut -c1-300 >&2 || true
  exit 1
}
field() { grep -m1 "VERIFY $1" "$root.log" | grep -oE "$2=[^ ]+" | head -1 | cut -d= -f2; }

grep -q 'VERIFY done' "$root.log" || { tail -30 "$root.log" >&2; fail "the probe never finished"; }
for uuid in "${uuids[@]}"; do
  grep -q "VERIFY extension $uuid state=1\$" "$root.log" || fail "$uuid is not ACTIVE"
done
echo "verify: ${#uuids[@]} extensions ACTIVE together"
! grep -E "JS ERROR|TypeError" "$root.log" | grep -E "$(IFS='|'; echo "${uuids[*]}")" ||
  fail "an error names one of the extensions"
grep -q "$count" <(grep 'VERIFY sent' "$root.log") || fail "the flood was not sent"

[ "$(field after-flood banners)" -ge 1 ] || fail "no banner was shown during the flood"
[ "$(field after-flood alive)" = 0 ] || fail "notifications are still kept after the banners went"
[ "$(field after-flood groups)" = 0 ] || fail "the calendar menu still has groups"
[ "$(field after-flood banner)" = none ] || fail "a banner is still on screen"
[ "$(field stall max)" -lt "$stall_ms" ] || fail "the shell's main loop stalled for $(field stall max) ms"
echo "verify: $count notifications: $(field after-flood banners) banners, then nothing kept, no group, longest stall $(field stall max) ms"

[ "$(field menu open)" -lt 500 ] || fail "opening the calendar menu took $(field menu open) ms"
[ "$(field menu clear-then-groups)" = 0 ] || fail "Clear left groups"
echo "verify: calendar menu opens in $(field menu open) ms, Clear leaves no group"

[ "$(field dnd new-banners)" = 0 ] || fail "do-not-disturb still showed a banner"
[ "$(field dnd alive)" = 0 ] || fail "do-not-disturb kept notifications"
echo "verify: do-not-disturb: no banner, nothing kept"

[ "$(grep -m1 'VERIFY critical' "$root.log" | grep -oE 'banner=crit')" = banner=crit ] || fail "the critical banner is gone"
[ "$(field critical alive)" = 1 ] || fail "the critical notification was swept or duplicated"
echo "verify: critical notification keeps its banner and stays"

[ "$dconf_before" = "$(dconf dump / | sha256sum)" ] || fail "the real dconf changed during the run"
[ "$env_before" = "$(systemctl --user show-environment | sha256sum)" ] || fail "the real systemd user environment changed"
echo "verify: real dconf and systemd user environment unchanged"
