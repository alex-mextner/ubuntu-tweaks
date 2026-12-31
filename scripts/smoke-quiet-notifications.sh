#!/usr/bin/env bash
# Smoke run of the quiet-notifications extension inside a headless GNOME Shell of its own: a
# private session bus, runtime dir, data dir, config dir and HOME, so the live shell is never
# touched. Runs without the extension record what GNOME itself does, to show what the extension
# changes and what it leaves (10-per-source limit, lock screen). With it:
#   1. stock Shell members: bursts of notify-send are stacked per sender and kind, one banner with
#      a counter and "Close all", every banner leaves by itself, an expanded stack closes as a
#      whole, "Clear" empties the menu;
#   2. _notificationQueue removed while it is off, then it is enabled again (what a Shell
#      rename looks like): one error naming that member, nothing patched;
#   3. beside the real gsd-housekeeping and a stand-in for systemd, in English and in Russian: no
#      notice about a killed unit, its low disk space warning still shown.
# A throwaway probe extension drives the Shell, reports what it sees and takes screenshots.
# Screenshots are copied to $SMOKE_SHOTS when set.
# Needs gnome-shell, gsd-housekeeping (with the Russian language pack), python3-gi, notify-send,
# gdbus and dbus-run-session; not part of scripts/ci.sh (CI has no Shell).
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
uuid=quiet-notifications@ubuntu-tweaks
timeout_s=${SMOKE_TIMEOUT:-180}

for tool in gnome-shell dbus-run-session notify-send /usr/libexec/gsd-housekeeping; do
  command -v "$tool" >/dev/null || { echo "smoke: $tool is not installed" >&2; exit 2; }
done

work=$(mktemp -d)
# Services of the nested session may still be writing: a failed removal is not a failed run.
trap 'rm -rf "$work" || true' EXIT

# The stand-in for the user manager: owns org.freedesktop.systemd1 and, on SmokeKill, reports a
# unit's Result=oom-kill the way systemd does.
cat >"$work/systemd1.py" <<'PY'
from gi.repository import Gio, GLib

XML = """<node><interface name="org.freedesktop.systemd1.Manager">
<method name="Subscribe"/><method name="SmokeKill"><arg type="s" direction="in"/></method>
</interface></node>"""


def called(bus, _sender, _path, _interface, method, parameters, invocation):
    if method == "SmokeKill":
        unit = parameters.unpack()[0]
        escaped = "".join(c if c.isascii() and c.isalnum() else f"_{ord(c):02x}" for c in unit)
        kind = "Scope" if unit.endswith(".scope") else "Service"
        changed = (f"org.freedesktop.systemd1.{kind}", {"Result": GLib.Variant("s", "oom-kill")}, [])
        bus.emit_signal(None, f"/org/freedesktop/systemd1/unit/{escaped}", "org.freedesktop.DBus.Properties",
                        "PropertiesChanged", GLib.Variant("(sa{sv}as)", changed))
    invocation.return_value(None)


def acquired(bus, _name):
    node = Gio.DBusNodeInfo.new_for_xml(XML)
    bus.register_object("/org/freedesktop/systemd1", node.interfaces[0], called, None, None)


Gio.bus_own_name(Gio.BusType.SESSION, "org.freedesktop.systemd1", Gio.BusNameOwnerFlags.NONE, acquired, None, None)
GLib.MainLoop().run()
PY

# One headless shell. $1: stock (no extension), normal, break (rename a member first), kills-stock,
# kills-en, kills-ru (with gsd-housekeeping). Leaves its log in $work/$1.log.
run_shell() {
  local mode=$1 root=$work/$1 language=en
  [[ $mode != *-ru ]] || language=ru
  mkdir -p "$root"/{run,data/gnome-shell/extensions/probe@smoke,config/glib-2.0/settings,cache,home,shots}
  chmod 700 "$root/run"
  ln -s "$repo/gnome-extensions/$uuid" "$root/data/gnome-shell/extensions/$uuid"
  cat >"$root/data/gnome-shell/extensions/probe@smoke/metadata.json" <<'JSON'
{"uuid": "probe@smoke", "name": "Smoke probe", "description": "test only", "shell-version": ["50"],
 "session-modes": ["user", "unlock-dialog"]}
JSON
  cat >"$root/data/gnome-shell/extensions/probe@smoke/extension.js" <<'JS'
import Clutter from 'gi://Clutter';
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
    run('notify-send -a ci "Build passed" "main"; notify-send -c im.received -a chat "Alice" "lunch?"; ' +
        'notify-send -c im.received -a chat "Bob" "yes"');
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
    const waiting = [tray._notification, ...tray._notificationQueue];
    say(`muted banner-again=${waiting.some(n => n?.source.title === 'mem-sentinel')}`);
    await shot('2-after-close-all-banners');
    run('for i in $(seq 14 22); do notify-send -a mem-sentinel "Memory report $i" x; done');
    await sleep(1500);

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

    // "Close all" takes the urgent ones of its stack with it, and nothing of another stack.
    await drain();
    run('notify-send -u critical -a power "Power alarm 1" p; sleep 0.3; ' +
        'notify-send -u critical -a power "Power alarm 2" p; notify-send -a talk "Talk" a');
    await sleep(1500);
    const hide = tray._banner && findButton(tray._banner, 'Close all');
    const mapped = !!hide?.mapped;
    hide?.emit('clicked', 1);
    await sleep(1500);
    say(`close-all-critical button=${mapped} stacks=${stacks()}`);
    await drain();
    view.clear();
    await sleep(1500);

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

    // Urgent ones of one kind share a stack, under GNOME's limit of ten per stack.
    run('for i in $(seq 1 12); do notify-send -u critical -a mon "Alarm $i" x; done');
    await sleep(2000);
    say(`critical-pile stacks=${stacks()}`);
    view.clear();
    await sleep(1500);

    await kindsAndGtk();
    await leaving();
    await updateAndToggle();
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

const titles = () => Main.messageTray.getSources()
    .flatMap(source => source.notifications.map(n => n.title)).sort().join(',');

async function drain() {
    const tray = Main.messageTray;
    for (let i = 0; i < 30 && tray._notification; i++) {
        tray._expireNotification();
        await sleep(600);
    }
}

async function kindsAndGtk() {
    const dateMenu = Main.panel.statusArea.dateMenu;
    const view = dateMenu._messageList._messageView;
    const stacks = () => [...view._notificationSourceToGroup]
        .map(([source]) => `${source.title}:${source.notifications.length}`).sort().join(',');

    run('notify-send -a ci "Build 1 passed" x; notify-send -a ci "Build 2 passed" x; ' +
        'notify-send -a ci "Build 3 failed" x; notify-send -a bot "Build 4 passed" x; ' +
        'notify-send -u critical -a ci "Build 5 failed" x');
    await sleep(2000);
    say(`kinds stacks=${stacks()}`);
    await drain();
    dateMenu.menu.open();
    await sleep(1500);
    await shot('8-stacks-by-kind');
    [...view._notificationSourceToGroup]
        .find(([source]) => source.notifications.some(n => n.title === 'Build 3 failed'))[1].close();
    await sleep(1500);
    say(`kinds-closed titles=${titles()}`);
    dateMenu.menu.close();
    view.clear();
    await sleep(1500);

    // GTK apps keep GNOME's one stack per app, and can still withdraw from it.
    const gtk = (method, args) => run('gdbus call --session --dest org.gtk.Notifications ' +
        `--object-path /org/gtk/Notifications --method org.gtk.Notifications.${method} org.smoke.App ${args}`);
    gtk('AddNotification', 'a1 "{\'title\': <\'Alarm 1\'>, \'priority\': <\'urgent\'>}"');
    await sleep(500);
    gtk('AddNotification', 'a2 "{\'title\': <\'Alarm 2\'>, \'priority\': <\'urgent\'>}"');
    await sleep(500);
    gtk('AddNotification', 'b1 "{\'title\': <\'Meeting notes\'>}"');
    await sleep(1000);
    say(`gtk stacks=${stacks()}`);
    gtk('RemoveNotification', 'a2');
    await sleep(1000);
    say(`gtk-removed stacks=${stacks()}`);
    await drain();
    view.clear();
    await sleep(1500);
}

// An update arriving while its banner is leaving strands stock's tray; and what an earlier enable
// of the extension stacked must be stacked on, not beside.
async function updateAndToggle() {
    const tray = Main.messageTray;
    const view = Main.panel.statusArea.dateMenu._messageList._messageView;
    const uuid = 'quiet-notifications@ubuntu-tweaks';
    view.clear();
    await sleep(1500);
    await drain();
    run('notify-send -u critical -e -a upd "Updated while leaving" x');
    await sleep(1500);
    const notification = tray._notification;
    // Its own deadline takes it off (3 is MessageTray.State.HIDING).
    for (let i = 0; i < 300 && tray._notificationState !== 3; i++)
        await sleep(20);
    // What an update by ID does (notify-send -r cannot be timed this closely).
    notification.set({body: 'y', isTransient: true, acknowledged: false});
    await sleep(1000);
    run('notify-send -a next "Next one" y');
    await sleep(1000);
    say(`after-update banner=${tray._notification?.title ?? 'none'} ` +
        `kept=${titles().includes('Updated while leaving')}`);
    await drain();
    view.clear();
    await sleep(1500);

    run('notify-send -a toggle "Build 1 passed" x');
    await sleep(1000);
    Main.extensionManager.disableExtension(uuid);
    await sleep(2000);
    Main.extensionManager.enableExtension(uuid);
    await sleep(2000);
    run('notify-send -a toggle "Build 2 passed" x');
    await sleep(1500);
    say(`toggled stacks=${[...view._notificationSourceToGroup]
        .map(([source]) => `${source.title}:${source.notifications.length}`).join(',')}`);
    await drain();
    // The stack kept from before is closed: the next of its kind must still arrive.
    view.clear();
    await sleep(1500);
    run('notify-send -a toggle "Build 3 passed" x');
    await sleep(1500);
    say(`after-toggle-clear titles=${titles()}`);
    await drain();

    run('for t in One Two Three; do timeout 5 notify-send -w -h string:desktop-entry:mutedapp "Muted $t" x & done');
    await sleep(1500);
    const muted = [...Main.notificationDaemon._fdoNotificationDaemon._notifications.values()]
        .filter(n => n.title.startsWith('Muted '));
    say(`muted-app notices=${muted.length} sources=${new Set(muted.map(n => n.source)).size}`);
}

// Banners leave by themselves. Nobody has touched this Shell yet (the user is idle), and then the
// pointer rests on a banner: stock keeps an urgent one through both.
async function leaving() {
    const tray = Main.messageTray;
    const view = Main.panel.statusArea.dateMenu._messageList._messageView;
    view.clear();
    await sleep(1500);
    await drain();
    const banner = () => tray._notification?.title ?? 'none';

    run('notify-send -u critical -a leave "Urgent leaves" x; notify-send -e -a leave2 "Transient unseen" y');
    await sleep(1000);
    say(`leaving shown=${banner()}`);
    await shot('10-urgent-banner');
    // Past its four seconds: the next one has the screen.
    await sleep(4500);
    say(`deadline banner=${banner()}`);
    await sleep(7500);
    say(`left banner=${banner()} listed=${titles()}`);
    await shot('11-urgent-banner-gone');
    await drain();
    view.clear();
    await sleep(1500);

    const pointer = Clutter.get_default_backend().get_default_seat()
        .create_virtual_device(Clutter.InputDeviceType.POINTER_DEVICE);
    const move = (x, y) => pointer.notify_absolute_motion(GLib.get_monotonic_time(), x, y);
    move(20, 700);
    await sleep(500);
    // An ordinary one: stock keeps it only because of the pointer.
    run('notify-send -a rest "Pointer rests here" x');
    await sleep(1500);
    const [x, y] = tray._banner.get_transformed_position();
    const [width, height] = tray._banner.get_transformed_size();
    move(x + width / 2, y + height / 2);
    await sleep(1000);
    say(`resting hover=${tray._bannerBin.hover}`);
    await shot('12-pointer-on-banner');
    await sleep(6000);
    say(`rested banner=${banner()} listed=${titles()}`);
    move(20, 700);
    await drain();
    view.clear();
    await sleep(1500);
    // Urgent and transient, sent while the pointer moves: the user is there.
    move(30, 700);
    run('notify-send -u critical -e -a crit "Urgent transient" x');
    await sleep(6000);
    say(`urgent-transient banner=${banner()} listed=${titles()}`);
    await drain();
}

// The "kills" runs: the real gsd-housekeeping (started once this says "ready") beside a stand-in
// for systemd that reports units ending as oom-kill. Its kill notices, its low disk space warning
// and somebody else's "Stopped".
async function kills() {
    const tray = Main.messageTray;
    const dateMenu = Main.panel.statusArea.dateMenu;
    const daemon = Main.notificationDaemon._fdoNotificationDaemon;
    // Everything that ever enters the list, however short it stays there.
    const listed = [];
    const watch = source => source.connect('notification-added', (_source, n) => listed.push(n.title));
    tray.connect('source-added', (_tray, source) => watch(source));
    tray.getSources().forEach(watch);
    const reportKill = unit => new Promise((resolve, reject) => Gio.DBus.session.call(
        'org.freedesktop.systemd1', '/org/freedesktop/systemd1', 'org.freedesktop.systemd1.Manager',
        'SmokeKill', new GLib.Variant('(s)', [unit]), null, Gio.DBusCallFlags.NONE, -1, null, (bus, result) => {
            try {
                bus.call_finish(result);
                resolve();
            } catch (e) {
                reject(e);
            }
        }));

    Main.overview.hide();
    say('ready');
    // gsd-housekeeping starts now and subscribes to the units.
    await sleep(6000);
    const before = daemon._nextNotificationId;
    for (const unit of ['app-gnome-org.gnome.Nautilus-4242.scope', 'vte-spawn-4242.scope', 'worker.service']) {
        await reportKill(unit);
        await sleep(1500);
    }
    // The IDs handed out show that the three notices did reach the Shell.
    say(`kill-calls=${daemon._nextNotificationId - before} banner=${tray._notification?.title ?? 'none'}`);
    await shot('1-after-kills');
    run('notify-send -a docker "Docker Stopped" "The service exited."');
    await sleep(700);
    // Another program using the very words of gsd-housekeeping is not gsd-housekeeping.
    run('notify-send -a monitor "Application Stopped" "Device memory is nearly full. An application was ' +
        'using a lot of memory and was forced to stop."');
    // Its first look at the disks comes a minute after its start.
    for (let i = 0; i < 90 && !listed.some(title => /^(Low Disk Space|Заканчивается свободное)/.test(title)); i++)
        await sleep(1000);
    dateMenu.menu.open();
    await sleep(1500);
    await shot('2-list');
    dateMenu.menu.close();
    say(`listed=${JSON.stringify(listed)}`);
}

// What GNOME does by itself, run with and without the extension: an installed app's waiting
// critical notice against the per-source limit, and banners the lock screen takes down.
async function stockFacts() {
    const tray = Main.messageTray;
    const view = Main.panel.statusArea.dateMenu._messageList._messageView;
    const titles = () => tray.getSources().flatMap(source => source.notifications.map(n => n.title));
    // The reports are of one kind (their category), the urgent notice of another.
    const app = 'notify-send -h string:desktop-entry:smokeapp';

    view.clear();
    await sleep(1500);
    while (tray._notification) {
        tray._expireNotification();
        await sleep(600);
    }
    run('notify-send -a holder "Holding the screen" x');
    await sleep(700);
    // -w keeps the senders alive: stock empties an app's source when its first sender exits.
    run(`${app} -w -c im.received -u critical "Installed critical" x & sleep 0.5; ` +
        `for i in $(seq 1 10); do ${app} -w -c im.received "Report $i" x & done; wait`);
    await sleep(2500);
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
                    ._getSourceForPidAndName.toString().includes('stack(');
                say(`done patched=${own} state=${state}`);
            };
            rename().catch(e => console.error(`SMOKE failed: ${e}`));
            return;
        }
        const mode = GLib.getenv('QN_SMOKE_MODE');
        const stock = async () => {
            Main.overview.hide();
            await sleep(2000);
            await leaving();
            await stockFacts();
        };
        const work = mode.startsWith('kills') ? kills : mode === 'stock' ? stock : scenario;
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, 2000, () => {
            work().catch(e => console.error(`SMOKE failed: ${e}\n${e.stack}`)).finally(() => say('done'));
            return GLib.SOURCE_REMOVE;
        });
    }

    disable() {}
}
JS
  local enabled="'probe@smoke', '$uuid'"
  [[ $mode != *stock ]] || enabled="'probe@smoke'"
  mkdir -p "$root/data/applications"
  printf '[Desktop Entry]\nType=Application\nName=Smoke App\nExec=true\n' >"$root/data/applications/smokeapp.desktop"
  printf '[Desktop Entry]\nType=Application\nName=Muted App\nExec=true\n' >"$root/data/applications/mutedapp.desktop"
  printf '[Desktop Entry]\nType=Application\nName=Smoke GTK\nExec=true\n' >"$root/data/applications/org.smoke.App.desktop"
  cat >"$root/config/glib-2.0/settings/keyfile" <<EOF
[org/gnome/shell]
enabled-extensions=[$enabled]
disable-user-extensions=false
welcome-dialog-last-shown-version='999'

[org/gnome/desktop/interface]
enable-hot-corners=false

[org/gnome/desktop/notifications/application/mutedapp]
enable=false

# A warning for every disk, whatever its free space: gsd-housekeeping's other notice.
[org/gnome/settings-daemon/plugins/housekeeping]
free-percent-notify=1.0
free-size-gb-no-notify=1000000
EOF
  # shellcheck disable=SC2016  # expanded by the inner shell
  QN_SMOKE_MODE=$mode QN_SHOTS=$root/shots HOME=$root/home XDG_RUNTIME_DIR=$root/run XDG_DATA_HOME=$root/data \
    XDG_CONFIG_HOME=$root/config XDG_CACHE_HOME=$root/cache GSETTINGS_BACKEND=keyfile \
    XDG_CURRENT_DESKTOP=GNOME XDG_SESSION_TYPE=wayland LC_ALL=en_US.UTF-8 LANGUAGE=$language \
    timeout "$timeout_s" dbus-run-session -- bash -c '
      systemd1= housekeeping=
      [[ $2 != kills* ]] || { /usr/bin/python3 -B "$3" & systemd1=$!; }
      gnome-shell --headless --wayland --no-x11 --virtual-monitor 1280x800 >"$0" 2>&1 &
      shell=$!
      for _ in $(seq 1 "$1"); do
        if [ -n "$systemd1" ] && [ -z "$housekeeping" ] && grep -q "SMOKE ready" "$0" 2>/dev/null; then
          WAYLAND_DISPLAY=wayland-0 /usr/libexec/gsd-housekeeping >"$0.housekeeping" 2>&1 &
          housekeeping=$!
        fi
        grep -q "SMOKE done" "$0" 2>/dev/null && break
        kill -0 "$shell" 2>/dev/null || break
        sleep 1
      done
      kill $housekeeping $systemd1 "$shell" 2>/dev/null || true
      wait 2>/dev/null || true
    ' "$root.log" "$timeout_s" "$mode" "$work/systemd1.py" || true
  if [ -n "${SMOKE_SHOTS:-}" ]; then
    mkdir -p "$SMOKE_SHOTS"
    for shot in "$root"/shots/*.png; do
      [ ! -f "$shot" ] || cp "$shot" "$SMOKE_SHOTS/$mode-${shot##*/}"
    done
    cp "$root.log" "$SMOKE_SHOTS/$mode.log"
  fi
}

fail() { echo "smoke: FAIL: $*" >&2; exit 1; }
# expect <mode> <regex> <what failed>
expect() { grep -qE "$2" "$work/$1.log" || { grep -E 'SMOKE|JS ERROR|quiet-notif' "$work/$1.log" >&2 || cat "$work/$1.log" >&2; fail "$3"; }; }

facts=(
  'SMOKE fact transient-without-banner listed=true'
  'SMOKE fact lock-transient shown=true again=false listed=false'
  'SMOKE fact lock-lasting shown=true again=false listed=true'
)
run_shell stock
grep SMOKE "$work/stock.log" || true
for fact in "${facts[@]}"; do expect stock "$fact" "stock GNOME does not behave as recorded: $fact"; done
expect stock 'SMOKE fact stack-limit critical-kept=false' "stock GNOME's stack limit does not behave as recorded"
expect stock 'SMOKE left banner=Urgent leaves ' "stock GNOME took an urgent banner off: the run proves nothing"
expect stock 'SMOKE rested banner=Pointer rests here ' "stock GNOME took a banner from under the pointer"
echo "smoke: stock GNOME without the extension: facts as recorded"

run_shell normal
grep SMOKE "$work/normal.log" || true
for fact in "${facts[@]}"; do expect normal "$fact" "the extension changed stock behaviour: $fact"; done
expect normal 'SMOKE burst banner=mem-sentinel queued=[0-2] stacks=chat:2,ci:1,mem-sentinel:10' \
  "a burst did not become one banner and one stack per sender and kind"
expect normal 'SMOKE close-all-critical button=true stacks=talk:1$' \
  "Close all did not remove exactly its stack, urgent notices included"
expect normal 'SMOKE after-critical banner=Mix ordinary' "a critical banner silenced the app's ordinary one"
expect normal 'SMOKE critical banner=Battery low queued=1' "a second critical notice did not wait"
expect normal 'SMOKE critical next=Battery empty' "a second critical notice got no banner"
expect normal 'SMOKE closeall-button=true counter=\+9 more' "no counter and Close all on the banner"
expect normal 'SMOKE after-close-all banner=.* stacks=chat:2,ci:1$' "Close all did not remove its stack alone"
expect normal 'SMOKE muted banner-again=false' "a muted stack bannered again"
expect normal 'SMOKE closestack-button=true' "no close button on the expanded stack"
expect normal 'SMOKE after-close-stack stacks=chat:2,ci:1 expanded=false overlay=false' \
  "closing the expanded stack failed"
expect normal 'SMOKE after-clear messages=0 sources=0' "Clear left notifications"
expect normal 'SMOKE critical-pile stacks=mon:10,mon:2$' "urgent notices of one kind did not stack, or one was dropped"
expect normal 'SMOKE kinds stacks=bot:1,ci:1,ci:1,ci:2$' "kinds, urgencies or senders were mixed in one stack"
expect normal 'SMOKE kinds-closed titles=Build 1 passed,Build 2 passed,Build 4 passed,Build 5 failed$' \
  "closing a stack did not remove exactly its notifications"
expect normal 'SMOKE gtk stacks=Smoke GTK:3$' "GTK notifications left their app's stack"
expect normal 'SMOKE gtk-removed stacks=Smoke GTK:2$' "a GTK app could not withdraw from its stack"
expect normal 'SMOKE deadline banner=Transient unseen$' "a banner outstayed its time"
expect normal 'SMOKE after-update banner=Next one kept=true$' \
  "an update of a leaving banner stopped all banners, or lost the urgent notice"
expect normal 'SMOKE muted-app notices=3 sources=1$' "a muted app's notices piled up in sources of their own"
expect normal 'SMOKE toggled stacks=toggle:2$' "turning the extension off and on split a stack"
expect normal 'SMOKE after-toggle-clear titles=Build 3 passed$' "a closed stack swallowed the next notification"
expect normal 'SMOKE urgent-transient banner=none listed=Urgent transient$' \
  "an urgent transient notice stayed on screen or was lost"
expect normal 'SMOKE fact stack-limit critical-kept=true' "another kind pushed an urgent notice out"
expect normal 'SMOKE leaving shown=Urgent leaves' "no urgent banner appeared"
expect normal 'SMOKE left banner=none listed=Transient unseen,Urgent leaves$' \
  "a banner stayed with the user idle, or left the list"
expect normal 'SMOKE resting hover=true' "the pointer never reached the banner: the run proves nothing"
expect normal 'SMOKE rested banner=none listed=Pointer rests here$' "a banner stayed under the pointer"
expect normal 'SMOKE flood total=50 ' "a flood of different apps was not capped"
expect normal 'SMOKE done' "the scenario did not finish"
if grep -nE 'JS ERROR|SMOKE failed' "$work/normal.log" >&2; then fail "a JavaScript error"; fi
echo "smoke: stacks, banners, close and clear: OK"

run_shell kills-stock
grep SMOKE "$work/kills-stock.log" || true
expect kills-stock 'SMOKE kill-calls=3 banner=Files Stopped$' \
  "gsd-housekeeping posted no kill banner: the run proves nothing"
for notice in 'Files Stopped' 'Virtual Terminal Stopped' 'Application Stopped' 'Docker Stopped' 'Low Disk Space'; do
  expect kills-stock "SMOKE listed=.*$notice" "stock: '$notice' never appeared, the run proves nothing"
done
# The list holds the two other programs' notices and the low disk warning, nothing else of gsd's;
# the warning's words show that the run really was in its language.
for run in 'kills-en Low Disk Space' 'kills-ru Заканчивается свободное'; do
  read -r mode warning <<<"$run"
  run_shell "$mode"
  grep SMOKE "$work/$mode.log" || true
  expect "$mode" 'SMOKE kill-calls=3 banner=none$' "$mode: a kill notice got a banner, or gsd sent none"
  expect "$mode" "SMOKE listed=\\[\"Docker Stopped\",\"Application Stopped\",\"${warning}[^\"]*\"\\]\$" \
    "$mode: a kill notice entered the list, or another notice was dropped"
done
echo "smoke: no notice about killed units, the low disk warning stays: OK"

run_shell break
expect break 'SMOKE done patched=false' "renamed run: something was patched or the probe never reported"
[ "$(grep -c "$uuid: not enabled" "$work/break.log")" = 1 ] ||
  { grep -E 'SMOKE|JS ERROR|quiet-notif' "$work/break.log" >&2 || true; fail "renamed run: expected exactly one error"; }
grep "$uuid: not enabled" "$work/break.log" | grep -q 'MessageTray._notificationQueue' ||
  fail "renamed run: the error does not name MessageTray._notificationQueue"
echo "smoke: renamed _notificationQueue: one error naming it, stock left untouched"
