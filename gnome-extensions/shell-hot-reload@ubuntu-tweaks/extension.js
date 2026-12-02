// Load a newly copied extension and reload a changed one without logging out.
//
// Why: GNOME Shell on Wayland cannot restart. It scans the extension directories once at login,
// and it imports every extension module once per process: an ES module is cached by its URI, and
// ExtensionManager refuses to load a second version of an extension it already unloaded ("A
// different version was loaded previously. You need to log out for changes to take effect").
// `ubuntu-tweak apply` and `update` change extension code under a running session, so this extension
// is the one piece that has to be in the session already: it exports a private interface on the
// session bus and drives the Shell's own ExtensionManager.
//
// Interface org.ubuntu_tweaks.ShellHotReload1 at /org/ubuntu_tweaks/ShellHotReload, bus name
// org.ubuntu_tweaks.ShellHotReload. Every method returns one JSON string.
//   Scan()         load the extension directories (~/.local/share/gnome-shell/extensions and the system ones)
//                  that the Shell has not seen (it only looked at login)
//   Reload(uuid)   disable, unload and load again the extension the Shell already knows by that uuid,
//                  from its own directory, so the new code, schemas and stylesheet are read
//   State(uuid)    the Shell's view of one extension, and `stale`: a file in its directory changed
//                  after the code in the session was loaded
// Nothing takes a path and nothing evaluates code: a method can only name an extension by its uuid
// (a plain file name), and the directory is the one the Shell already uses for it, or, for Scan, a
// child of a directory the Shell itself reads at login (the user's, and the system ones a package fills).
//
// How a reload gets new code: the old module stays in the process (nothing can drop it), so the new
// version is imported through a fresh path, <runtime dir>/ubuntu-tweaks-shell-hot-reload/<pid>/
// <generation>/gnome-shell/extensions/<uuid>, a symlink to the real directory. Every module the extension imports is
// resolved relative to that path, so all of them are new instances. Each reload therefore keeps one
// more copy of the extension's code in memory until the Shell ends: that is the price, and the
// reason `State` reports the generation.
//
// Limits (they are reported, not hidden): this extension itself and the Shell's own modules stay as
// they were loaded; a GObject type an extension registered stays registered, and a
// disable() that leaves something behind leaves it behind in the new version too.
// enable() checks the private ExtensionManager members it uses; when a Shell release renamed one,
// every mutating method answers with the exact name instead of guessing.
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Config from 'resource:///org/gnome/shell/misc/config.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {ExtensionState, ExtensionType} from 'resource:///org/gnome/shell/misc/extensionUtils.js';

const BUS_NAME = 'org.ubuntu_tweaks.ShellHotReload';
const OBJECT_PATH = '/org/ubuntu_tweaks/ShellHotReload';
const ERROR_NAME = 'org.ubuntu_tweaks.ShellHotReload.Error';
const LOCKED_NAME = 'org.ubuntu_tweaks.ShellHotReload.Locked';
const PROTOCOL = 1;
const HOST_UUID = 'shell-hot-reload@ubuntu-tweaks';
const FARM_NAME = 'ubuntu-tweaks-shell-hot-reload';
const UUID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._@+-]*$/; // ubuntu_tweaks/hot_reload.py keeps the same rule
const MAX_DEPTH = 8;
const IGNORED_DIRS = new Set(['docs', 'tests', 'tools', 'ci', 'agents', 'node_modules']);
const CLOCK_TICKS_PER_SECOND = 100; // USER_HZ, fixed by the Linux ABI

const INTERFACE_XML = `
<node>
  <interface name="org.ubuntu_tweaks.ShellHotReload1">
    <method name="Scan"><arg type="s" direction="out" name="report"/></method>
    <method name="Reload">
      <arg type="s" direction="in" name="uuid"/>
      <arg type="s" direction="out" name="report"/>
    </method>
    <method name="State">
      <arg type="s" direction="in" name="uuid"/>
      <arg type="s" direction="out" name="report"/>
    </method>
    <property name="Protocol" type="u" access="read"/>
  </interface>
</node>`;

// Process-wide on purpose: the ES module cache outlives disable()/enable() of this extension, so a
// generation number (hence a path) must never be handed out twice, and the record of what was
// loaded when must survive a toggle.
let generationCounter = 0;
const records = new Map();
// uuids whose REAL path (the one the Shell loaded at login) has been imported in this process. Its modules are cached
// under that URI for good, so every later load of the uuid, a Scan after a failed reload included, goes through a
// fresh path.
const realImported = new Set();
let farmRoot = null;
// One call at a time, for the whole process: the Shell's own disable/enable "rebase" of the extensions loaded after the
// one being reloaded can toggle THIS extension while a reload is waiting, and a queue kept on the instance would be
// replaced in the middle of it.
let callQueue = Promise.resolve();

class HotReloadError extends Error {}

// A refusal that is not a failure: nothing is wrong, the caller asks again later (the screen is locked).
class LockedError extends HotReloadError {}

// GJS names the GType of a class `Gjs_<parent dir>_<file>_<Class>` (the Shell turns that on), so the same class
// in the new copy of a module is "already registered" and GObject.registerClass() throws. The wrapper retries
// exactly that failure once under a name made unique; any other error, and every first registration, pass
// through untouched.
let typeRenames = 0;

// GJS names a class's GType from the file that registers it. With this wrapper in between, GJS would see the host's file
// as the caller, so the name it builds is the host's for every class and unrelated classes of one name collide. The
// wrapper therefore builds the name GJS would have built, from the frame after its own (same rules as GJS's
// _getCallerBasename in overrides/GObject.js), and sets it before the first try.
function callerBasename() {
    const lines = new Error().stack.trim().split('\n');
    const lineRegex = /@(.+:\/\/)?(.*\/)?(.+)\.js:\d+(:[\d]+)?$/;
    let thisFile = null;
    let thisDir = null;
    for (const line of lines) {
        const match = line.match(lineRegex);
        if (!match)
            continue;
        let [, , scriptDir, scriptBasename] = match;
        if (!thisFile) {
            thisDir = scriptDir;
            thisFile = scriptBasename;
            continue;
        }
        if (scriptDir === thisDir && scriptBasename === thisFile)
            continue;
        if (scriptDir && scriptDir.startsWith('/org/gnome/gjs/'))
            continue;
        if (scriptDir) {
            scriptDir = scriptDir.replace(/^\/|\/$/g, '');
            return `${scriptDir.split('/').reverse()[0]}_${scriptBasename}`;
        }
        return scriptBasename;
    }
    return null;
}

function defaultTypeName(klass) {
    let name = klass.name;
    if (GObject.gtypeNameBasedOnJSPath) {
        const caller = callerBasename();
        if (caller)
            name = `${caller}_${name}`;
    }
    if (name === '')
        return null;
    return `Gjs_${name}`.replace(/[^a-z0-9+_-]/gi, '_');
}

function installTypeNameRetry() {
    const original = GObject.registerClass;
    GObject.registerClass = function (...args) {
        const klass = args[args.length - 1];
        const meta = args.length > 1 && typeof args[0] === 'object' && args[0] !== null ? args[0] : null;
        if (typeof klass === 'function' && meta?.GTypeName === undefined && !Object.hasOwn(klass, GObject.GTypeName)) {
            const name = defaultTypeName(klass);
            if (name !== null)
                Object.defineProperty(klass, GObject.GTypeName, {value: name, configurable: true, writable: true});
        }
        try {
            return original.apply(this, args);
        } catch (error) {
            if (!/is already registered/.test(String(error?.message)) || typeof klass !== 'function')
                throw error;
            typeRenames += 1;
            // the name is either in the metadata object, registerClass({GTypeName: 'X', ...}, class), or the static
            // [GObject.GTypeName] of the class (set above when the code gave none), or the default
            const base = meta?.GTypeName ??
                (Object.hasOwn(klass, GObject.GTypeName) ? klass[GObject.GTypeName] : `Gjs_${klass.name}`);
            const unique = `${base}_hr${typeRenames}`.replace(/[^a-z0-9+_-]/gi, '_');
            if (meta?.GTypeName !== undefined)
                args[0] = {...meta, GTypeName: unique};
            else
                Object.defineProperty(klass, GObject.GTypeName, {value: unique, configurable: true, writable: true});
            return original.apply(this, args);
        }
    };
    return () => {
        GObject.registerClass = original;
    };
}

function stateName(code) {
    return Object.keys(ExtensionState).find(key => ExtensionState[key] === code) ?? String(code);
}

function nowMicros() {
    return GLib.get_real_time();
}

// Microseconds since the epoch at which this Shell process started: what an extension that was
// loaded before this one (and so before any record) counts as loaded at.
function processStartMicros() {
    try {
        const [, stat] = GLib.file_get_contents('/proc/self/stat');
        const text = new TextDecoder().decode(stat);
        // pid (comm) state ... ; comm may hold spaces and parentheses, so split after the last ')'
        const fields = text.slice(text.lastIndexOf(')') + 2).split(' ');
        const startTicks = Number(fields[19]); // field 22 of stat, 3 fields consumed before the split
        const [, uptimeRaw] = GLib.file_get_contents('/proc/uptime');
        const uptime = Number(new TextDecoder().decode(uptimeRaw).split(' ')[0]);
        const startedSecondsAgo = uptime - startTicks / CLOCK_TICKS_PER_SECOND;
        return nowMicros() - Math.round(startedSecondsAgo * 1e6);
    } catch {
        return 0; // unknown: nothing counts as stale until a reload recorded a time
    }
}

const SHELL_STARTED = processStartMicros();

function changedMicros(info) {
    const ctime = info.get_attribute_uint64('time::changed') * 1e6 + info.get_attribute_uint32('time::changed-usec');
    const mtime = info.get_attribute_uint64('time::modified') * 1e6 + info.get_attribute_uint32('time::modified-usec');
    return Math.max(ctime, mtime);
}

// Latest change time (ctime or mtime, so a preserved-mtime copy and a package install count) of
// every file and directory the Shell can load from `dir`, and how many there are.
function newestChange(dir) {
    const attributes = 'standard::name,standard::type,time::changed,time::changed-usec,time::modified,time::modified-usec';
    let newest = 0;
    let count = 0;
    try {
        // the link itself: relinking an extension to another checkout is a change even when that checkout is older
        newest = changedMicros(dir.query_info(attributes, Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, null));
    } catch {
        return {newest, count};
    }
    const walk = (directory, depth) => {
        let enumerator;
        try {
            enumerator = directory.enumerate_children(attributes, Gio.FileQueryInfoFlags.NONE, null);
        } catch {
            return;
        }
        try {
            const own = directory.query_info(attributes, Gio.FileQueryInfoFlags.NONE, null);
            newest = Math.max(newest, changedMicros(own));
        } catch {
            // a directory that vanished while walking: the next walk sees the result
        }
        let info;
        while ((info = enumerator.next_file(null)) !== null) {
            const name = info.get_name();
            if (name.startsWith('.') || name.endsWith('.md'))
                continue;
            const isDirectory = info.get_file_type() === Gio.FileType.DIRECTORY;
            if (isDirectory) {
                if (!IGNORED_DIRS.has(name) && depth < MAX_DEPTH)
                    walk(directory.get_child(name), depth + 1);
                continue;
            }
            count += 1;
            newest = Math.max(newest, changedMicros(info));
        }
        enumerator.close(null);
    };
    walk(dir, 0);
    return {newest, count};
}

function validUuid(uuid) {
    return typeof uuid === 'string' && uuid !== '.' && uuid !== '..' && UUID_PATTERN.test(uuid);
}

function requireUuid(uuid) {
    if (!validUuid(uuid))
        throw new HotReloadError(`not an extension uuid: ${JSON.stringify(uuid)}`);
}

function userExtensionsDir() {
    return Gio.File.new_for_path(GLib.build_filenamev([GLib.get_user_data_dir(), 'gnome-shell', 'extensions']));
}

function prepareFarm() {
    if (farmRoot !== null)
        return farmRoot;
    const base = GLib.build_filenamev([GLib.get_user_runtime_dir(), FARM_NAME]);
    GLib.mkdir_with_parents(base, 0o700);
    // directories of Shell processes that are gone (a nested or replaced Shell): nothing imports them anymore
    const baseDir = Gio.File.new_for_path(base);
    const listing = baseDir.enumerate_children('standard::name', Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, null);
    let info;
    while ((info = listing.next_file(null)) !== null) {
        const name = info.get_name();
        if (/^[0-9]+$/.test(name) && !GLib.file_test(`/proc/${name}`, GLib.FileTest.EXISTS))
            removeTree(baseDir.get_child(name));
    }
    listing.close(null);
    farmRoot = GLib.build_filenamev([base, String(new Gio.Credentials().get_unix_pid())]);
    // a recycled process id may find the directory of the Shell that had it (linger keeps /run/user): nothing in this
    // process has imported from it, so it starts empty
    removeTree(Gio.File.new_for_path(farmRoot));
    GLib.mkdir_with_parents(farmRoot, 0o700);
    return farmRoot;
}

function removeTree(file) {
    let listing = null;
    try {
        listing = file.enumerate_children('standard::name,standard::type', Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, null);
        let info;
        while ((info = listing.next_file(null)) !== null) {
            const child = file.get_child(info.get_name());
            if (info.get_file_type() === Gio.FileType.DIRECTORY)
                removeTree(child);
            else
                child.delete(null);
        }
        listing.close(null);
    } catch {
        // not a directory, or already gone
    }
    try {
        file.delete(null);
    } catch {
        // left behind in the runtime dir, which the login session removes
    }
}

// A fresh path to `target` whose last component is the uuid (the Shell insists on that), so that
// importing from it yields modules that are not the cached ones. The path keeps a `/gnome-shell/extensions/`
// segment before the uuid: the Shell's gettext() helper finds the calling extension by looking for that
// segment in the stack, and an extension's translated strings would throw without it.
function freshPath(uuid, target) {
    generationCounter += 1;
    const parent = GLib.build_filenamev([prepareFarm(), String(generationCounter), 'gnome-shell', 'extensions']);
    GLib.mkdir_with_parents(parent, 0o700);
    const link = Gio.File.new_for_path(GLib.build_filenamev([parent, uuid]));
    link.make_symbolic_link(target, null);
    return {file: link, generation: generationCounter};
}

function missingManagerMembers(manager) {
    const missing = [];
    for (const method of ['lookup', 'getUuids', 'createExtensionObject', 'loadExtension', 'unloadExtension', 'isModeExtension', '_callExtensionEnable']) {
        if (typeof manager?.[method] !== 'function')
            missing.push(`ExtensionManager.${method}()`);
    }
    if (!(manager?._unloadedExtensions instanceof Map))
        missing.push('ExtensionManager._unloadedExtensions');
    return missing;
}

function describe(uuid) {
    const manager = Main.extensionManager;
    const extension = manager.lookup(uuid);
    if (!extension)
        return {uuid, known: false};
    const record = records.get(uuid);
    const loadedAt = record?.loadedAt ?? SHELL_STARTED;
    const source = record?.source ?? extension.dir;
    const {newest} = newestChange(source);
    return {
        uuid,
        known: true,
        state: stateName(extension.state),
        enabled: extension.enabled === true,
        version: extension.metadata?.version ?? null,
        type: extension.type === ExtensionType.SYSTEM ? 'system' : 'user',
        path: record?.source?.get_path() ?? extension.path,
        error: extension.error ?? '',
        errors: extension.errors ?? [],
        generation: record?.generation ?? 0,
        stale: loadedAt > 0 && newest > loadedAt,
        // worth another try with nothing changed on disk: enabled, in ERROR, and this host's last load of it did not end
        // in ERROR (or it never loaded it: the extension failed at login, or after a Shell-made disable/enable)
        retry: extension.state === ExtensionState.ERROR && extension.enabled === true && record?.lastFailed !== true,
    };
}

// The user's wish for an extension as `apply` wrote it: in enabled-extensions, not in disabled-extensions.
function wantedEnabled(uuid) {
    if (global.settings.get_boolean('disable-user-extensions'))
        return false;
    return global.settings.get_strv('enabled-extensions').includes(uuid) &&
        !global.settings.get_strv('disabled-extensions').includes(uuid);
}

// A load from the real path got as far as import() when the extension is in any state but "never read" (OUT_OF_DATE: the
// Shell refused before importing; INITIALIZED: not enabled, so not imported). Even an import that threw leaves its modules
// cached under that path, so the uuid must not use the real path again.
function noteRealImport(uuid, extension, generation) {
    if (generation === 0 && extension.state !== ExtensionState.INITIALIZED && extension.state !== ExtensionState.OUT_OF_DATE)
        realImported.add(uuid);
}

async function loadFromDirectory(uuid, directory, type) {
    const manager = Main.extensionManager;
    let load = directory;
    let generation = 0;
    if (realImported.has(uuid)) {
        const fresh = freshPath(uuid, directory.get_path());
        load = fresh.file;
        generation = fresh.generation;
    }
    const extension = manager.createExtensionObject(uuid, load, type);
    records.set(uuid, {source: directory, generation, loadedAt: nowMicros(), lastFailed: false});
    await manager.loadExtension(extension);
    records.get(uuid).lastFailed = extension.state === ExtensionState.ERROR;
    noteRealImport(uuid, extension, generation);
    // The Shell decides "enabled" from its copy of the list, which a settings change updates asynchronously: when
    // `apply` wrote the list a moment before this call, the copy may not have it yet, and the extension would stay
    // INITIALIZED until the (late) change signal.
    if (extension.state === ExtensionState.INITIALIZED && wantedEnabled(uuid))
        await manager._callExtensionEnable(uuid);
}

// The directories the Shell itself reads at login: the user's, then the system ones ($XDG_DATA_DIRS), which a package
// install (gsconnect) fills while the Shell runs. The system ones are root-owned: the user cannot make this
// extension load anything from them that the Shell would not load at the next login anyway.
function extensionRoots() {
    const roots = [{dir: userExtensionsDir(), type: ExtensionType.PER_USER}];
    for (const data of GLib.get_system_data_dirs()) {
        roots.push({
            dir: Gio.File.new_for_path(GLib.build_filenamev([data, 'gnome-shell', 'extensions'])),
            type: ExtensionType.SYSTEM,
        });
    }
    return roots;
}

async function scanRoot({dir, type}, added, skipped) {
    const manager = Main.extensionManager;
    let listing;
    try {
        listing = dir.enumerate_children('standard::name,standard::type', Gio.FileQueryInfoFlags.NONE, null);
    } catch (error) {
        if (error.matches(Gio.IOErrorEnum, Gio.IOErrorEnum.NOT_FOUND))
            return;
        throw error;
    }
    let info;
    while ((info = listing.next_file(null)) !== null) {
        const uuid = info.get_name();
        if (info.get_file_type() !== Gio.FileType.DIRECTORY || !validUuid(uuid) || manager.lookup(uuid))
            continue;
        if (type === ExtensionType.PER_USER && manager.isModeExtension(uuid)) {
            skipped.push({uuid, reason: 'a session-mode extension: the Shell does not load it from the user directory'});
            continue;
        }
        try {
            // eslint-disable-next-line no-await-in-loop
            await loadFromDirectory(uuid, dir.get_child(uuid), type);
            added.push(describe(uuid));
        } catch (error) {
            skipped.push({uuid, reason: String(error.message ?? error)});
        }
    }
    listing.close(null);
}

async function scan() {
    const added = [];
    const skipped = [];
    for (const root of extensionRoots()) {
        if (root.type === ExtensionType.PER_USER && !global.settings.get_boolean('allow-extension-installation')) {
            skipped.push({uuid: '*', reason: 'org.gnome.shell allow-extension-installation is off: the Shell ignores user extensions'});
            continue;
        }
        // eslint-disable-next-line no-await-in-loop
        await scanRoot(root, added, skipped);
    }
    return {added, skipped};
}

async function reload(uuid) {
    requireUuid(uuid);
    if (uuid === HOST_UUID)
        throw new HotReloadError('this extension cannot reload itself: a changed host loads at the next login');
    const manager = Main.extensionManager;
    const old = manager.lookup(uuid);
    if (!old) {
        // a directory that appeared since the last Scan is loaded, not reloaded
        const report = await scan();
        const found = report.added.find(item => item.uuid === uuid);
        if (found)
            return {uuid, action: 'loaded', before: null, after: describe(uuid)};
        const why = report.skipped.find(item => item.uuid === uuid || item.uuid === '*');
        throw new HotReloadError(`the Shell does not know ${uuid}` + (why ? `: ${why.reason}` : ' and found no such directory to load'));
    }
    const before = describe(uuid);
    const record = records.get(uuid) ?? {source: old.dir, generation: 0};
    const startedAt = nowMicros();
    // Whether a module of this extension is already cached under the real path depends on its history, not on its
    // state now: it was imported at login or by an earlier load (isImported), or by one this process made and lost (a
    // reload that threw after the unload, an out-of-date extension that was fixed). Only an extension never imported
    // from the real path can load from it.
    if (old.isImported === true && record.generation === 0)
        realImported.add(uuid);
    const needsFreshPath = old.isImported === true || realImported.has(uuid);
    let directory = record.source;
    let generation = record.generation;
    if (needsFreshPath) {
        const fresh = freshPath(uuid, record.source.get_path());
        directory = fresh.file;
        generation = fresh.generation;
    }
    const type = old.type;
    // The Shell's own disable path (_callExtensionDisable) does nothing for an extension in ERROR, but an instance
    // that threw in disable() or enable() may still be drawn and still hold timers. Tear it down here, best effort: a
    // second disable() on an instance that already threw can throw again, which is logged and ignored.
    if (old.state === ExtensionState.ERROR && old.stateObj) {
        try {
            old.stateObj.disable();
        } catch (error) {
            console.warn(`${HOST_UUID}: disable() of the old ${uuid} threw while reloading it: ${error.message ?? error}`);
        }
    }
    // unloadExtension() would otherwise pin the old version for the rest of the session
    old.isImported = false;
    await manager.unloadExtension(old);
    manager._unloadedExtensions.delete(uuid);
    records.set(uuid, {source: record.source, generation, loadedAt: startedAt, lastFailed: false});
    try {
        const extension = manager.createExtensionObject(uuid, directory, type);
        await manager.loadExtension(extension);
        noteRealImport(uuid, extension, generation);
        records.get(uuid).lastFailed = extension.state === ExtensionState.ERROR;
    } catch (error) {
        throw new HotReloadError(`${uuid} was unloaded and could not be created again: ${error.message ?? error}`);
    }
    return {uuid, action: 'reloaded', before, after: describe(uuid)};
}

export default class ShellHotReload extends Extension {
    enable() {
        console.log('HOTRELOAD-HOST enable');
        this._degraded = missingManagerMembers(Main.extensionManager);
        this._restoreRegisterClass = installTypeNameRetry();
        this._exported = Gio.DBusExportedObject.wrapJSObject(INTERFACE_XML, this);
        this._exported.export(Gio.DBus.session, OBJECT_PATH);
        this._nameId = Gio.bus_own_name_on_connection(
            Gio.DBus.session, BUS_NAME, Gio.BusNameOwnerFlags.NONE, null, null);
    }

    disable() {
        console.log('HOTRELOAD-HOST disable');
        if (this._nameId) {
            Gio.bus_unown_name(this._nameId);
            this._nameId = 0;
        }
        this._exported?.unexport();
        this._exported = null;
        this._restoreRegisterClass?.();
        this._restoreRegisterClass = null;
    }

    get Protocol() {
        return PROTOCOL;
    }

    ScanAsync(_params, invocation) {
        this._run(invocation, () => this._mutating(async () => ({...await scan(), ...this._header()})));
    }

    ReloadAsync([uuid], invocation) {
        this._run(invocation, () => this._mutating(() => reload(uuid)));
    }

    StateAsync([uuid], invocation) {
        this._run(invocation, async () => {
            requireUuid(uuid);
            return {...describe(uuid), ...this._header()};
        });
    }

    _header() {
        return {
            protocol: PROTOCOL,
            host: this.metadata.version ?? null,
            shell: Config.PACKAGE_VERSION,
            typeRenames,
            locked: Main.sessionMode.isLocked === true,
            degraded: this._degraded.length ? `this Shell renamed ${this._degraded.join(', ')}` : null,
        };
    }

    async _mutating(work) {
        if (Main.sessionMode.isLocked === true)
            throw new LockedError('the screen is locked: run it again after unlocking');
        if (this._degraded.length)
            throw new HotReloadError(`hot reload is unavailable: this Shell renamed ${this._degraded.join(', ')}`);
        return work();
    }

    // One call at a time: two reloads must not interleave their unload and load.
    _run(invocation, work) {
        callQueue = callQueue.then(work).then(
            result => invocation.return_value(new GLib.Variant('(s)', [JSON.stringify(result)])),
            error => {
                const message = String(error?.message ?? error);
                if (!(error instanceof HotReloadError))
                    logError(error, `${HOST_UUID}`);
                invocation.return_dbus_error(error instanceof LockedError ? LOCKED_NAME : ERROR_NAME, message);
            });
    }
}
