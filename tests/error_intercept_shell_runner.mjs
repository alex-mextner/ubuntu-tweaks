// Runs the real Interceptor of the error-intercept extension under gjs against fake Meta windows, for
// tests/test_error_intercept_interceptor.py. Needs the Meta typelib (the test sets GI_TYPELIB_PATH), not a Shell.
// The fakes implement only what the extension calls; XDG_CONFIG_HOME and XDG_STATE_HOME point at a temp dir
// (user rules, the stop switch, the spool). Prints one JSON document on stdout.
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import System from 'system';
import {Interceptor} from '../gnome-extensions/error-intercept@ubuntu-tweaks/interceptor.js';
import {windowTypeName} from '../gnome-extensions/error-intercept@ubuntu-tweaks/windowFacts.js';

const EXTENSION = GLib.build_filenamev([GLib.path_get_dirname(import.meta.url.replace('file://', '')), '..',
    'gnome-extensions', 'error-intercept@ubuntu-tweaks']);

class Emitter {
    constructor() {
        this.handlers = new Map();
    }

    connectObject(...args) {
        args.pop();
        for (let index = 0; index < args.length; index += 2) {
            const list = this.handlers.get(args[index]) ?? [];
            list.push(args[index + 1]);
            this.handlers.set(args[index], list);
        }
    }

    disconnectObject() {
        this.handlers.clear();
    }

    emit(name, ...rest) {
        for (const handler of this.handlers.get(name) ?? [])
            handler(this, ...rest);
    }
}

class FakeWindow extends Emitter {
    constructor(type = Meta.WindowType.NORMAL, {client = Meta.WindowClientType.WAYLAND, pid = 0} = {}) {
        super();
        Object.assign(this, {type, client, pid, wmClass: null, title: null, appId: null, is_alive: true, calls: []});
    }

    is_override_redirect() { return false; }
    get_window_type() { return this.type; }
    get_pid() { return this.pid; }
    get_client_type() { return this.client; }
    get_wm_class() { return this.wmClass; }
    get_title() { return this.title; }
    get_gtk_application_id() { return this.appId; }
    get_sandboxed_app_id() { return null; }
    get_compositor_private() { return null; }
    minimize() { this.calls.push('minimize'); }
    delete() { this.calls.push('delete'); }

    set(property, value) {
        this[property] = value;
    }
}

globalThis.global = {
    display: new Emitter(),
    window_manager: new Emitter(),
    get_window_actors: () => [],
    get_current_time: () => 0,
};

function pump(milliseconds) {
    const loop = GLib.MainLoop.new(null, false);
    GLib.timeout_add(GLib.PRIORITY_DEFAULT, milliseconds, () => {
        loop.quit();
        return GLib.SOURCE_REMOVE;
    });
    loop.run();
}

// What the Shell does on Wayland: the window exists empty, then the client's requests set its properties.
function appear(window, {title, wmClass, appId = null, together = false}) {
    global.display.emit('window-created', window);
    window.set('title', title);
    window.emit('notify::title');
    window.set('wmClass', wmClass);
    window.emit('notify::wm-class');
    if (appId !== null) {
        if (!together)
            pump(30);
        window.set('appId', appId);
        window.emit('notify::gtk-application-id');
    }
    pump(60);
    global.window_manager.emit('map', {meta_window: window});
}

const decoder = new TextDecoder();
const selfPid = Number.parseInt(decoder.decode(Gio.File.new_for_path('/proc/self/stat').load_contents(null)[1]).split(' ')[0], 10);
const stateDir = GLib.build_filenamev([GLib.get_user_state_dir(), 'error-intercept']);
const countSpoolFiles = () => {
    const dir = GLib.build_filenamev([stateDir, 'spool']);
    try {
        const names = [];
        const enumerator = Gio.File.new_for_path(dir).enumerate_children('standard::name', Gio.FileQueryInfoFlags.NONE, null);
        let info;
        while ((info = enumerator.next_file(null)) !== null)
            names.push(info.get_name());
        return names.filter(name => name.endsWith('.json')).length;
    } catch {
        return 0;
    }
};

const spoolRecords = () => {
    const dir = GLib.build_filenamev([stateDir, 'spool']);
    const records = [];
    try {
        const enumerator = Gio.File.new_for_path(dir).enumerate_children('standard::name', Gio.FileQueryInfoFlags.NONE, null);
        let info;
        while ((info = enumerator.next_file(null)) !== null) {
            const [, bytes] = Gio.File.new_for_path(GLib.build_filenamev([dir, info.get_name()])).load_contents(null);
            records.push(JSON.parse(decoder.decode(bytes)));
        }
    } catch {
        return records;
    }
    return records;
};

const scenario = GLib.getenv('EI_SCENARIO') ?? 'main';
const results = {};

if (scenario === 'ignore-app-id') {
    // The user's file has an `ignore` rule on the application id and no allow entry that looks at it.
    const interceptor = new Interceptor(EXTENSION, {closeRetryMs: 150});
    interceptor.start();
    const ignored = new FakeWindow();
    appear(ignored, {title: 'Broken', wmClass: 'org.test.Ignored', appId: 'org.test.Ignored'});
    results.ignoredByLateAppId = [...ignored.calls];
    const other = new FakeWindow();
    appear(other, {title: 'Broken', wmClass: 'org.test.Other', appId: 'org.test.Other'});
    results.otherWindowStillIntercepted = [...other.calls];
    interceptor.stop();
    print(JSON.stringify(results));
    System.exit(0);
}

if (scenario === 'null-rules') {
    // The user's file holds a JSON null: it exists, so it cannot be "no file" and the shipped rules stay observe-only.
    const interceptor = new Interceptor(EXTENSION, {closeRetryMs: 150});
    interceptor.start();
    const dialog = new FakeWindow(Meta.WindowType.DIALOG);
    appear(dialog, {title: 'Foo has crashed', wmClass: 'org.unknown.App'});
    results.dialogWithNullUserFile = [...dialog.calls];
    pump(100);
    results.recordsWithNullUserFile = spoolRecords();
    interceptor.stop();
    print(JSON.stringify(results));
    System.exit(0);
}

if (scenario.startsWith('queue-')) {
    // One gjs process per step: the gate and the retained queue outlive an Interceptor, so steps must not share them.
    const spoolDir = GLib.build_filenamev([stateDir, 'spool']);
    const switchFile = Gio.File.new_for_path(GLib.build_filenamev([stateDir, 'DISABLED']));
    GLib.mkdir_with_parents(spoolDir, 0o700);
    const clearSpool = () => {
        const enumerator = Gio.File.new_for_path(spoolDir).enumerate_children('standard::name', Gio.FileQueryInfoFlags.NONE, null);
        let info;
        while ((info = enumerator.next_file(null)) !== null)
            Gio.File.new_for_path(GLib.build_filenamev([spoolDir, info.get_name()])).delete(null);
    };
    const breakSpool = () => GLib.chmod(spoolDir, 0o500);
    const fixSpool = () => GLib.chmod(spoolDir, 0o700);
    const burst = (count, title) => {
        for (let n = 0; n < count; n++) {
            const window = new FakeWindow();
            appear(window, {title: title(n), wmClass: 'org.test.Queue'});
        }
    };
    const titles = () => {
        const found = [];
        const enumerator = Gio.File.new_for_path(spoolDir).enumerate_children('standard::name', Gio.FileQueryInfoFlags.NONE, null);
        let info;
        while ((info = enumerator.next_file(null)) !== null) {
            const [, bytes] = Gio.File.new_for_path(GLib.build_filenamev([spoolDir, info.get_name()])).load_contents(null);
            found.push(JSON.parse(decoder.decode(bytes)).title);
        }
        return found.sort();
    };

    let interceptor = new Interceptor(EXTENSION, {closeRetryMs: 150, queueRetryMs: 100});
    interceptor.start();
    if (scenario === 'queue-switch') {
    // The retry timer honours the stop switch and keeps the queue until it is lifted.
    breakSpool();
    burst(1, () => 'Switched');
    pump(30);
    fixSpool();
    switchFile.create(Gio.FileCreateFlags.NONE, null).close(null);
    pump(400);
    results.filesWhileSwitched = countSpoolFiles();
    switchFile.delete(null);
    pump(400);
    results.filesAfterSwitchLifted = countSpoolFiles();
    } else if (scenario === 'queue-duplicates') {
    // Over the per-minute limit, identical windows share one queue slot: a distinct error after them is not pushed out.
    burst(10, n => `Admitted ${n}`);
    pump(100);
    clearSpool();
    burst(60, () => 'Same again');
    burst(1, () => 'Distinct');
    pump(100);
    results.queuedAfterDuplicateBurst = interceptor._failedWrites.map(entry => entry.record.title).sort();
    } else if (scenario === 'queue-reenable') {
    // A record waiting in the queue survives disable and enable.
    breakSpool();
    burst(1, () => 'Waiting');
    pump(30);
    interceptor.stop();
    fixSpool();
    interceptor = new Interceptor(EXTENSION, {closeRetryMs: 150, queueRetryMs: 100});
    interceptor.start();
    pump(400);
    results.titlesAfterReenable = titles();
    } else if (scenario === 'queue-limit') {
    // The per-minute limit outlives a disable: a record queued behind it is not written by the next enable.
    burst(11, n => `Limited ${n}`);
    pump(100);
    interceptor.stop();
    interceptor = new Interceptor(EXTENSION, {closeRetryMs: 150, queueRetryMs: 100});
    interceptor.start();
    pump(400);
    results.filesAfterReenableBehindLimit = countSpoolFiles();
    // once the minute is over the record that waited is delivered, once
    const clock = interceptor._gateNow.bind(interceptor);
    interceptor._gateNow = () => clock() + 61_000;
    pump(400);
    results.titlesAfterLimitExpired = titles();
    }
    interceptor.stop();
    print(JSON.stringify(results));
    System.exit(0);
}

results.typeNames = Object.fromEntries(['NORMAL', 'DIALOG', 'MODAL_DIALOG', 'UTILITY', 'MENU']
    .map(name => [name, windowTypeName(Meta.WindowType[name])]));
results.unknownType = windowTypeName(9999);

const interceptor = new Interceptor(EXTENSION, {closeRetryMs: 150});
interceptor.start();

const dialog = new FakeWindow(Meta.WindowType.DIALOG);
appear(dialog, {title: 'Foo has crashed', wmClass: 'org.unknown.App'});
results.dialogByTitle = [...dialog.calls];

const normalSameTitle = new FakeWindow(Meta.WindowType.NORMAL);
appear(normalSameTitle, {title: 'Foo has crashed', wmClass: 'org.unknown.App'});
results.normalWindowSameTitle = [...normalSameTitle.calls];

const allowedLate = new FakeWindow();
appear(allowedLate, {title: 'Fine', wmClass: 'org.test.Allowed', appId: 'org.test.Allowed'});
results.allowedByLateAppId = [...allowedLate.calls];

const intercepted = new FakeWindow();
appear(intercepted, {title: 'Broken', wmClass: 'org.test.Other'});
results.ordinaryIntercept = [...intercepted.calls];
pump(400);
results.retryWithoutSwitch = [...intercepted.calls];

const stubborn = new FakeWindow();
appear(stubborn, {title: 'Stubborn', wmClass: 'org.test.Stubborn'});
const switchFile = Gio.File.new_for_path(GLib.build_filenamev([GLib.get_user_state_dir(), 'error-intercept', 'DISABLED']));
GLib.mkdir_with_parents(switchFile.get_parent().get_path(), 0o700);
switchFile.create(Gio.FileCreateFlags.NONE, null).close(null);
pump(400);
results.retryAfterSwitch = [...stubborn.calls];

const afterSwitch = new FakeWindow();
appear(afterSwitch, {title: 'Late', wmClass: 'org.test.Other'});
results.newWindowWhileSwitched = [...afterSwitch.calls];

switchFile.delete(null); // the stop switch test is over

const x11 = new FakeWindow(Meta.WindowType.DIALOG, {client: Meta.WindowClientType.X11});
appear(x11, {title: 'Broken', wmClass: 'org.test.X11App'});
pump(400);
results.x11Dialog = [...x11.calls];

const wayland = new FakeWindow(Meta.WindowType.DIALOG);
appear(wayland, {title: 'Broken', wmClass: 'org.test.WaylandApp'});
results.waylandDialog = [...wayland.calls];

// A window that is mapped without an application id is decided at the map; a title change after that is judged
// again (it must not wait for an application id that will never come).
const titled = new FakeWindow();
appear(titled, {title: 'Fine', wmClass: 'com.example.Titled'});
results.titledAtMap = [...titled.calls];
titled.set('title', 'Broken');
titled.emit('notify::title');
pump(60);
results.titledAfterChange = [...titled.calls];

// A bare `ubuntu-bug` (APPORT_INVOKED_AS in the client's environment) stays; the crash handler's bare apport-gtk does not.
const userBug = new FakeWindow(Meta.WindowType.NORMAL, {pid: selfPid});
appear(userBug, {title: 'Report a problem', wmClass: 'Apport-gtk'});
results.bareUbuntuBug = [...userBug.calls];
const crashHandler = new FakeWindow(Meta.WindowType.NORMAL, {pid: 0});
appear(crashHandler, {title: 'Sorry, Ubuntu 26.04 has experienced an internal error', wmClass: 'Apport-gtk'});
results.bareCrashHandler = [...crashHandler.calls];

// Failed spool writes are retried through the same per-minute limit.
const spoolDir = GLib.build_filenamev([stateDir, 'spool']);
GLib.mkdir_with_parents(stateDir, 0o700);
GLib.mkdir_with_parents(spoolDir, 0o700);
GLib.chmod(spoolDir, 0o500); // not writable: every spool write fails
for (let n = 0; n < 12; n++) {
    const failing = new FakeWindow();
    appear(failing, {title: `Burst ${n}`, wmClass: 'org.test.Burst'});
}
pump(200);
GLib.chmod(spoolDir, 0o700);
for (let n = 0; n < 3; n++) {
    const after = new FakeWindow();
    appear(after, {title: `After ${n}`, wmClass: 'org.test.Burst'});
}
pump(300);
results.filesAfterRetry = countSpoolFiles();

interceptor.stop();
print(JSON.stringify(results));
