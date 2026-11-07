// Test-only witness for the nested-shell proof of error-intercept. It never changes a window; it only logs.
//
// For every window it writes `[probe] {json}` lines to the Shell log:
//   created      the toplevel exists (title, wm_class, type, minimized, whether a compositor actor exists yet)
//   map          the Shell's `map` effect fired (the window is about to be shown)
//   first-frame  mutter drew the window's first frame, i.e. somebody could have seen it
//   unmanaged    the window is gone; `visible_frames` counts the painted frames in which the window's actor was
//                mapped, visible, not minimized and not fully transparent (what a user could have seen)
// A window with visible_frames=0 was never on screen. (Meta.WindowActor::first-frame is not emitted in a headless
// shell, so the stage's after-paint is used instead.) The probe also leaves the Overview that a headless shell
// opens at startup, otherwise every window would be shown only as a thumbnail in it.
//
// Requests (so a bash/python harness can drive it without D-Bus): a file `request` in $EI_PROBE_DIR holds
//   screenshot <path>   write a PNG of the stage to <path>, then a file <path>.done
//   checkalive <title>  call Meta.Window.check_alive() on the window with that title (mutter then pings it)
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Shell from 'gi://Shell';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

Gio._promisify(Shell.Screenshot.prototype, 'screenshot');

const line = fields => console.log(`[probe] ${JSON.stringify(fields)}`);

export default class ProbeExtension extends Extension {
    enable() {
        this._painted = new Set();
        this._mapped = new Set();
        this._visibleFrames = new Map();
        global.stage.connectObject('after-paint', () => this._countVisible(), this);
        if (Main.layoutManager._startingUp)
            Main.layoutManager.connectObject('startup-complete', () => Main.overview.hide(), this);
        else
            Main.overview.hide();
        global.display.connectObject('window-created', (_display, window) => this._created(window), this);
        global.window_manager.connectObject('map', (_manager, actor) => this._mapEvent(actor.meta_window), this);
        this._watchRequests();
        line({ev: 'probe-enabled'});
    }

    disable() {
        global.display.disconnectObject(this);
        global.window_manager.disconnectObject(this);
        global.stage.disconnectObject(this);
        Main.layoutManager.disconnectObject(this);
        if (this._poll)
            GLib.source_remove(this._poll);
        this._poll = 0;
        this._painted = null;
        this._mapped = null;
    }

    _describe(window) {
        return {
            id: window.get_id(),
            title: window.get_title(),
            wm_class: window.get_wm_class(),
            type: window.get_window_type(),
            minimized: window.minimized,
        };
    }

    _created(window) {
        const actor = window.get_compositor_private();
        line({ev: 'created', ...this._describe(window), actor: Boolean(actor)});
        window.connectObject('unmanaged', () => this._unmanaged(window), this);
        if (actor)
            this._hookActor(window, actor);
        window.connectObject('notify::is-alive', () => line({ev: 'is-alive', id: window.get_id(), alive: window.is_alive}), this);
    }

    _mapEvent(window) {
        this._mapped.add(window.get_id());
        line({ev: 'map', ...this._describe(window)});
        const actor = window.get_compositor_private();
        if (actor)
            this._hookActor(window, actor);
    }

    _hookActor(window, actor) {
        if (actor._probeHooked)
            return;
        actor._probeHooked = true;
        actor.connectObject('first-frame', () => {
            this._painted.add(window.get_id());
            line({ev: 'first-frame', id: window.get_id(), title: window.get_title()});
        }, this);
    }

    _unmanaged(window) {
        const id = window.get_id();
        const visibleFrames = this._visibleFrames.get(id) ?? 0;
        line({ev: 'unmanaged', id, title: window.get_title(), visible_frames: visibleFrames, painted: this._painted.has(id), mapped: this._mapped.has(id)});
        this._visibleFrames.delete(id);
    }

    _countVisible() {
        for (const actor of global.get_window_actors()) {
            const window = actor.meta_window;
            if (actor.mapped && actor.visible && actor.opacity > 0 && !window.minimized)
                this._visibleFrames.set(window.get_id(), (this._visibleFrames.get(window.get_id()) ?? 0) + 1);
        }
    }

    // Polled, not monitored: the harness rewrites the same file for every request.
    _watchRequests() {
        const dir = GLib.getenv('EI_PROBE_DIR');
        if (!dir)
            return;
        const request = Gio.File.new_for_path(GLib.build_filenamev([dir, 'request']));
        let last = '';
        this._poll = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 200, () => {
            let text = '';
            try {
                text = new TextDecoder().decode(request.load_contents(null)[1]);
            } catch {
                return GLib.SOURCE_CONTINUE;
            }
            if (text !== last) {
                last = text;
                line({ev: 'request', text: text.trim()});
                this._handle(text).catch(error => line({ev: 'request-failed', error: String(error)}));
            }
            return GLib.SOURCE_CONTINUE;
        });
    }

    async _handle(text) {
        const [command, ...rest] = text.trim().split(' ');
        const argument = rest.join(' ');
        if (command === 'screenshot') {
            const file = Gio.File.new_for_path(argument);
            const stream = file.replace(null, false, Gio.FileCreateFlags.NONE, null);
            await new Shell.Screenshot().screenshot(false, stream);
            stream.close(null);
            Gio.File.new_for_path(`${argument}.done`).create(Gio.FileCreateFlags.NONE, null).close(null);
            line({ev: 'screenshot', path: argument});
        } else if (command === 'checkalive') {
            const window = global.get_window_actors().map(actor => actor.meta_window).find(w => w.get_title() === argument);
            line({ev: 'checkalive', title: argument, found: Boolean(window)});
            window?.check_alive(Math.max(1, Math.floor(GLib.get_monotonic_time() / 1000) % 0x7fffffff));
        }
    }
}
