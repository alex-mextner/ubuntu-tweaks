#!/usr/bin/env bash
# Smoke run of the quiet-notifications extension inside a headless GNOME Shell of its own: a
# private session bus, runtime dir, data dir, config dir and HOME, so the live shell is never
# touched. Three runs, the first without the extension: it records what GNOME itself does at its
# 10-per-source limit and under the lock screen, which the extension leaves unchanged.
#   1. stock Shell members: bursts of notify-send are stacked per app, one banner with a counter
#      and "Close all", an expanded stack closes as a whole, "Clear" empties the menu, critical
#      notices are neither merged nor dropped;
#   2. _notificationQueue removed while it is off, then it is enabled again (what a Shell
#      rename looks like): one error naming that member, nothing patched.
# A throwaway probe extension drives the Shell, reports what it sees and takes screenshots.
# Screenshots are copied to $SMOKE_SHOTS when set.
# Needs gnome-shell, notify-send and dbus-run-session; not part of scripts/ci.sh (CI has no Shell).
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
uuid=quiet-notifications@ubuntu-tweaks
timeout_s=${SMOKE_TIMEOUT:-90}

for tool in gnome-shell dbus-run-session notify-send; do
  command -v "$tool" >/dev/null || { echo "smoke: $tool is not installed" >&2; exit 2; }
done

work=$(mktemp -d)
# Services of the nested session may still be writing: a failed removal is not a failed run.
trap 'rm -rf "$work" || true' EXIT

# One headless shell: $1 = "break" to rename the member first. Leaves its log in $work/$1.log.
run_shell() {
  local mode=$1 root=$work/$1
  mkdir -p "$root"/{run,data/gnome-shell/extensions/probe@smoke,config/glib-2.0/settings,cache,home,shots}
  chmod 700 "$root/run"
  ln -s "$repo/gnome-extensions/$uuid" "$root/data/gnome-shell/extensions/$uuid"
  cat >"$root/data/gnome-shell/extensions/probe@smoke/metadata.json" <<'JSON'
{"uuid": "probe@smoke", "name": "Smoke probe", "description": "test only", "shell-version": ["50"],
 "session-modes": ["user", "unlock-dialog"]}
JSON
  cat >"$root/data/gnome-shell/extensions/probe@smoke/extension.js" <<'JS'
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Shell from 'gi://Shell';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const sleep = ms => new Promise(resolve => GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
    resolve();
    return GLib.SOURCE_REMOVE;
}));
const run = script => GLib.spawn_async(null, ['bash', '-c', script], null, GLib.SpawnFlags.SEARCH_PATH, null);
const say = text => console.log(`SMOKE ${text}`);

async function shot(name) {
    const file = Gio.File.new_for_path(`${GLib.getenv('QN_SHOTS')}/${name}.png`);
    const stream = file.replace(null, false, Gio.FileCreateFlags.NONE, null);
    await new Promise((resolve, reject) => {
        const screenshot = new Shell.Screenshot();
        screenshot.screenshot(false, stream, (obj, result) => {
            try {
                obj.screenshot_finish(result);
                resolve();
            } catch (e) {
                reject(e);
            }
        });
    });
    stream.close(null);
}

function findButton(actor, name) {
    if (actor.label === name || actor.accessible_name === name)
        return actor;
    for (const child of actor.get_children()) {
        const found = findButton(child, name);
        if (found)
            return found;
    }
    return null;
}

async function scenario() {
    const tray = Main.messageTray;
    const dateMenu = Main.panel.statusArea.dateMenu;
    const view = dateMenu._messageList._messageView;
    const stacks = () => [...view._notificationSourceToGroup]
        .map(([source]) => `${source.title}:${source.notifications.length}`).sort().join(',');
    const banner = () => tray._notification === null
        ? 'none'
        : `${tray._notification.source.title} queued=${tray._notificationQueue.length}`;

    Main.overview.hide();
    await sleep(2000);
    run('for i in $(seq 1 12); do notify-send -a mem-sentinel "Memory report $i" "20 GB of RAM free"; done');
    await sleep(1500);
    run('notify-send -a ci "Build passed" "main"; notify-send -a chat "Alice" "lunch?"; notify-send -a chat "Bob" "yes"');
    await sleep(1500);
    say(`burst banner=${banner()} stacks=${stacks()}`);
    await shot('1-burst-banner');

    const closeAll = tray._banner && findButton(tray._banner, 'Close all');
    const counter = closeAll?.get_parent().get_first_child().text;
    say(`closeall-button=${!!closeAll?.visible && closeAll.get_parent().visible} counter=${counter}`);
    closeAll?.emit('clicked', 1);
    await sleep(1500);
    say(`after-close-all banner=${banner()} stacks=${stacks()}`);
    run('notify-send -a mem-sentinel "Memory report 13" "20 GB of RAM free"');
    await sleep(1000);
    say(`muted banner=${banner()}`);
    await shot('2-after-close-all-banners');

    dateMenu.menu.open();
    await sleep(1500);
    await shot('3-collapsed-stacks');

    const group = [...view._notificationSourceToGroup].find(([source]) => source.title === 'mem-sentinel')[1];
    group.emit('expand-toggle-requested');
    await sleep(1500);
    await shot('4-expanded-stack');
    const closeStack = findButton(group, 'Clear all from mem-sentinel');
    say(`closestack-button=${!!closeStack && closeStack.mapped}`);
    closeStack?.emit('clicked', 1);
    await sleep(1500);
    say(`after-close-stack stacks=${stacks()} expanded=${!!view.expandedGroup} overlay=${view._overlay.visible}`);
    await shot('5-after-close-stack');

    view.clear();
    await sleep(1500);
    say(`after-clear messages=${view.messages.length} sources=${view._notificationSourceToGroup.size}`);
    await shot('6-after-clear');
    dateMenu.menu.close();

    run('notify-send -a talk "Talk" a');
    await sleep(1000);
    run('notify-send -u critical -a power "Power critical" p; notify-send -e -a osd "Volume" 40');
    await sleep(1000);
    const hide = tray._banner && findButton(tray._banner, 'Close all');
    const mapped = !!hide?.mapped;
    hide?.emit('clicked', 1);
    await sleep(1500);
    say(`close-all-keeps button=${mapped} critical=${tray._notification?.title} transient=${stacks().includes('osd')}`);
    tray._expireNotification();
    await sleep(1000);

    // A critical banner starts no quiet time for the app's ordinary notifications.
    run('notify-send -u critical -a mix "Mix critical" x');
    await sleep(1000);
    tray._expireNotification();
    await sleep(1000);
    run('notify-send -a mix "Mix ordinary" x');
    await sleep(1000);
    say(`after-critical banner=${tray._notification?.title}`);
    tray._expireNotification();
    await sleep(1000);

    run('notify-send -u critical -a bat "Battery low" a; notify-send -u critical -a bat "Battery empty" b');
    await sleep(1500);
    say(`critical banner=${tray._notification?.title} queued=${tray._notificationQueue.length}`);
    tray._expireNotification();
    await sleep(1500);
    say(`critical next=${tray._notification?.title}`);
    tray._expireNotification();
    await sleep(1000);
    view.clear();
    await sleep(1500);

    // Critical notices are never merged: none can be pushed out by a stack's limit.
    run('for i in $(seq 1 12); do notify-send -u critical -a mon "Alarm $i" x; done');
    await sleep(2000);
    say(`critical-pile sources=${view._notificationSourceToGroup.size} queued=${tray._notificationQueue.length}`);
    for (let i = 0; i < 12; i++) {
        tray._expireNotification();
        await sleep(600);
    }
    view.clear();
    await sleep(1500);

    run('for i in $(seq 1 300); do notify-send -a "app$i" "Job $i" done; done');
    await sleep(15000);
    const total = tray.getSources().reduce((sum, source) => sum + source.notifications.length, 0);
    const start = GLib.get_monotonic_time();
    dateMenu.menu.open();
    dateMenu.menu.actor.get_preferred_height(-1);
    say(`flood total=${total} open-ms=${Math.round((GLib.get_monotonic_time() - start) / 1000)}`);
    await sleep(1500);
    await shot('7-after-flood-of-300');
    dateMenu.menu.close();
    await stockFacts();
}

// What GNOME does by itself, run with and without the extension: an installed app's waiting
// critical notice against the per-source limit, and banners the lock screen takes down.
async function stockFacts() {
    const tray = Main.messageTray;
    const view = Main.panel.statusArea.dateMenu._messageList._messageView;
    const titles = () => tray.getSources().flatMap(source => source.notifications.map(n => n.title));
    const app = 'notify-send -h string:desktop-entry:smokeapp';

    view.clear();
    await sleep(1500);
    while (tray._notification) {
        tray._expireNotification();
        await sleep(600);
    }
    run('notify-send -a holder "Holding the screen" x');
    await sleep(700);
    run(`${app} -u critical "Installed critical" x; for i in $(seq 1 10); do ${app} "Report $i" x; done`);
    await sleep(2000);
    say(`fact stack-limit critical-kept=${titles().includes('Installed critical')}`);
    view.clear();
    await sleep(1500);

    // A transient notification GNOME gives no banner (low urgency).
    run('notify-send -e -u low -a faint "Faint transient" x');
    await sleep(1000);
    say(`fact transient-without-banner listed=${titles().includes('Faint transient')}`);

    for (const [kind, flag] of [['transient', '-e'], ['lasting', '']]) {
        while (tray._notification) {
            tray._expireNotification();
            await sleep(600);
        }
        run(`notify-send ${flag} -a lock-${kind} "At lock ${kind}" x`);
        await sleep(1000);
        const before = tray._notification?.title;
        Main.sessionMode.pushMode('unlock-dialog');
        await sleep(1500);
        Main.sessionMode.popMode('unlock-dialog');
        await sleep(1500);
        say(`fact lock-${kind} shown=${before === `At lock ${kind}`} ` +
            `again=${tray._notification?.title === `At lock ${kind}`} listed=${titles().includes(`At lock ${kind}`)}`);
    }
}

export default class Probe extends Extension {
    enable() {
        const tray = Main.messageTray;
        if (GLib.getenv('QN_SMOKE_MODE') === 'break') {
            const uuid = 'quiet-notifications@ubuntu-tweaks';
            const queue = tray._notificationQueue;
            // Switching an extension off and on takes effect asynchronously.
            const rename = async () => {
                await sleep(2000);
                Main.extensionManager.disableExtension(uuid);
                await sleep(2000);
                delete tray._notificationQueue;
                Main.extensionManager.enableExtension(uuid);
                await sleep(2000);
                tray._notificationQueue = queue;
                const state = Main.extensionManager.lookup(uuid)?.state;
                const own = Main.notificationDaemon._fdoNotificationDaemon
                    ._getSourceForPidAndName.toString().includes('stackPid');
                say(`done patched=${own} state=${state}`);
            };
            rename().catch(e => console.error(`SMOKE failed: ${e}`));
            return;
        }
        const work = GLib.getenv('QN_SMOKE_MODE') === 'stock'
            ? async () => {
                Main.overview.hide();
                await sleep(2000);
                await stockFacts();
            }
            : scenario;
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, 2000, () => {
            work().catch(e => console.error(`SMOKE failed: ${e}\n${e.stack}`)).finally(() => say('done'));
            return GLib.SOURCE_REMOVE;
        });
    }

    disable() {}
}
JS
  local enabled="'probe@smoke', '$uuid'"
  [ "$mode" != stock ] || enabled="'probe@smoke'"
  mkdir -p "$root/data/applications"
  printf '[Desktop Entry]\nType=Application\nName=Smoke App\nExec=true\n' >"$root/data/applications/smokeapp.desktop"
  cat >"$root/config/glib-2.0/settings/keyfile" <<EOF
[org/gnome/shell]
enabled-extensions=[$enabled]
disable-user-extensions=false
welcome-dialog-last-shown-version='999'
EOF
  # shellcheck disable=SC2016  # expanded by the inner shell
  QN_SMOKE_MODE=$mode QN_SHOTS=$root/shots HOME=$root/home XDG_RUNTIME_DIR=$root/run XDG_DATA_HOME=$root/data \
    XDG_CONFIG_HOME=$root/config XDG_CACHE_HOME=$root/cache GSETTINGS_BACKEND=keyfile \
    XDG_CURRENT_DESKTOP=GNOME XDG_SESSION_TYPE=wayland \
    timeout "$timeout_s" dbus-run-session -- bash -c '
      gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x800 >"$0" 2>&1 &
      shell=$!
      for _ in $(seq 1 "$1"); do
        grep -q "SMOKE done" "$0" 2>/dev/null && break
        kill -0 "$shell" 2>/dev/null || break
        sleep 1
      done
      kill "$shell" 2>/dev/null || true
      wait "$shell" 2>/dev/null || true
    ' "$root.log" "$timeout_s" || true
  if [ -n "${SMOKE_SHOTS:-}" ] && [ "$mode" = normal ]; then
    mkdir -p "$SMOKE_SHOTS"
    cp "$root"/shots/*.png "$SMOKE_SHOTS"/ 2>/dev/null || true
    cp "$root.log" "$SMOKE_SHOTS/shell.log"
  fi
}

fail() { echo "smoke: FAIL: $*" >&2; exit 1; }
# expect <mode> <regex> <what failed>
expect() { grep -qE "$2" "$work/$1.log" || { grep -E 'SMOKE|JS ERROR|quiet-notif' "$work/$1.log" >&2 || cat "$work/$1.log" >&2; fail "$3"; }; }

facts=(
  'SMOKE fact stack-limit critical-kept=false'
  'SMOKE fact transient-without-banner listed=true'
  'SMOKE fact lock-transient shown=true again=false listed=false'
  'SMOKE fact lock-lasting shown=true again=false listed=true'
)
run_shell stock
grep SMOKE "$work/stock.log" || true
for fact in "${facts[@]}"; do expect stock "$fact" "stock GNOME does not behave as recorded: $fact"; done
echo "smoke: stock GNOME without the extension: facts as recorded"

run_shell normal
grep SMOKE "$work/normal.log" || true
for fact in "${facts[@]}"; do expect normal "$fact" "the extension changed stock behaviour: $fact"; done
expect normal 'SMOKE burst banner=mem-sentinel queued=[0-2] stacks=chat:2,ci:1,mem-sentinel:10' \
  "a burst did not become one banner and one stack per app"
expect normal 'SMOKE close-all-keeps button=true critical=Power critical transient=false' \
  "Close all was not offered, swallowed a critical notice or kept a transient one"
expect normal 'SMOKE after-critical banner=Mix ordinary' "a critical banner silenced the app's ordinary one"
expect normal 'SMOKE critical banner=Battery low queued=1' "a second critical notice did not wait"
expect normal 'SMOKE critical next=Battery empty' "a second critical notice got no banner"
expect normal 'SMOKE closeall-button=true counter=\+[1-9][0-9]* more' "no counter and Close all on the banner"
expect normal 'SMOKE after-close-all banner=none stacks=chat:2,ci:1,mem-sentinel:10' \
  "Close all did not hide every banner while keeping the list"
expect normal 'SMOKE muted banner=none' "a muted app bannered again"
expect normal 'SMOKE closestack-button=true' "no close button on the expanded stack"
expect normal 'SMOKE after-close-stack stacks=chat:2,ci:1 expanded=false overlay=false' \
  "closing the expanded stack failed"
expect normal 'SMOKE after-clear messages=0 sources=0' "Clear left notifications"
expect normal 'SMOKE critical-pile sources=12 queued=11' "critical notices were merged or dropped"
expect normal 'SMOKE flood total=50 ' "a flood of different apps was not capped"
expect normal 'SMOKE done' "the scenario did not finish"
if grep -nE 'JS ERROR|SMOKE failed' "$work/normal.log" >&2; then fail "a JavaScript error"; fi
echo "smoke: stacks, banners, close and clear: OK"

run_shell break
expect break 'SMOKE done patched=false' "renamed run: something was patched or the probe never reported"
[ "$(grep -c "$uuid: not enabled" "$work/break.log")" = 1 ] ||
  { grep -E 'SMOKE|JS ERROR|quiet-notif' "$work/break.log" >&2 || true; fail "renamed run: expected exactly one error"; }
grep "$uuid: not enabled" "$work/break.log" | grep -q 'MessageTray._notificationQueue' ||
  fail "renamed run: the error does not name MessageTray._notificationQueue"
echo "smoke: renamed _notificationQueue: one error naming it, stock left untouched"
