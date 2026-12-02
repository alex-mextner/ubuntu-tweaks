// Test fixture for scripts/nested-hot-reload.sh, never shipped. It answers one question: after an extension was
// reloaded, did it leave signal handlers or actors behind?
//
// It wraps connect/connect_after/disconnect of every GObject and of the Shell's JS EventEmitter, so each handler is
// recorded against a weak reference to the object it was connected on; Counters() collects garbage and then counts
// the handlers whose object is still alive. Handlers connected before this extension was enabled are not seen, so the
// scenario enables it first and compares numbers taken before and after a series of reloads, never absolute ones.
//
// D-Bus: name org.ubuntu_tweaks.test.Counters, Counters() -> one JSON string {listeners, actors, byType}.
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import System from 'system';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Signals from 'resource:///org/gnome/shell/misc/signals.js';

const XML = `<node><interface name="org.ubuntu_tweaks.test.Counters">
  <method name="Counters"><arg type="s" direction="out" name="report"/></method>
</interface></node>`;

const handlers = new Set();

function record(target, id, signal) {
    if (typeof id === 'number' && id > 0)
        handlers.add({ref: new WeakRef(target), id, signal});
}

function forget(target, id) {
    for (const handler of handlers) {
        if (handler.id === id && handler.ref.deref() === target) {
            handlers.delete(handler);
            return;
        }
    }
}

function wrap(prototype, name, after) {
    const original = prototype[name];
    prototype[name] = after === 'record'
        ? function (signal, ...rest) {
            const id = original.call(this, signal, ...rest);
            record(this, id, signal);
            return id;
        }
        : function (id, ...rest) {
            forget(this, id);
            return original.call(this, id, ...rest);
        };
    return () => {
        prototype[name] = original;
    };
}

function countActors(actor) {
    let count = 1;
    for (const child of actor.get_children())
        count += countActors(child);
    return count;
}

function collect() {
    System.gc();
    const byType = {};
    let listeners = 0;
    for (const handler of [...handlers]) {
        const target = handler.ref.deref();
        if (target === undefined) {
            handlers.delete(handler);
            continue;
        }
        listeners += 1;
        const key = `${target.constructor?.name ?? 'object'}::${handler.signal}`;
        byType[key] = (byType[key] ?? 0) + 1;
    }
    return {listeners, actors: countActors(global.stage), byType};
}

export default class Counters extends Extension {
    enable() {
        this._restore = [
            wrap(GObject.Object.prototype, 'connect', 'record'),
            wrap(GObject.Object.prototype, 'connect_after', 'record'),
            wrap(GObject.Object.prototype, 'disconnect', 'forget'),
            wrap(Signals.EventEmitter.prototype, 'connect', 'record'),
            wrap(Signals.EventEmitter.prototype, 'disconnect', 'forget'),
        ];
        const service = {
            CountersAsync: (_params, invocation) => {
                // let a destroy that was queued in an idle run first
                GLib.timeout_add(GLib.PRIORITY_DEFAULT, 300, () => {
                    System.gc();
                    invocation.return_value(new GLib.Variant('(s)', [JSON.stringify(collect())]));
                    return GLib.SOURCE_REMOVE;
                });
            },
        };
        this._exported = Gio.DBusExportedObject.wrapJSObject(XML, service);
        this._exported.export(Gio.DBus.session, '/org/ubuntu_tweaks/test/Counters');
        this._owner = Gio.bus_own_name_on_connection(
            Gio.DBus.session, 'org.ubuntu_tweaks.test.Counters', Gio.BusNameOwnerFlags.NONE, null, null);
    }

    disable() {
        Gio.bus_unown_name(this._owner);
        this._exported.unexport();
        for (const restore of this._restore)
            restore();
        this._restore = null;
        handlers.clear();
    }
}
