// A stand-in for apport-gtk (or any error dialog) for the nested-shell proof. Opens one GTK4 window and
// reports to LOGFILE what the client saw, so the proof can show the client's side too.
//
//   gjs -m fake_window.js TITLE LOGFILE HOLD_SECONDS MODE(none|freeze) PRGNAME
// (PRGNAME is last on purpose: the shipped rules read the command line, and "apport-gtk <more arguments>" is what
// a user-started bug report looks like; the crash handler's own invocation has nothing after the program name.)
//
// PRGNAME becomes the Wayland app id, which the Shell reports as the window's wm_class. The window stays for
// HOLD_SECONDS (default 20) unless the Shell asks it to close. With `freeze` the client stops answering for
// 25 s once it is mapped, which is what mutter's "not responding" detection reacts to.
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Gtk from 'gi://Gtk?version=4.0';
import {programArgs} from 'system';

const [title, logPath, hold, mode, prgname] = programArgs;
const started = GLib.get_monotonic_time();
const encoder = new TextEncoder();

function append(line) {
    const elapsed = ((GLib.get_monotonic_time() - started) / 1e6).toFixed(3);
    const stream = Gio.File.new_for_path(logPath).append_to(Gio.FileCreateFlags.NONE, null);
    stream.write_all(encoder.encode(`${elapsed}s ${line}\n`), null);
    stream.close(null);
}

GLib.set_prgname(prgname);
Gtk.init();
const loop = GLib.MainLoop.new(null, false);
const window = new Gtk.Window({title, default_width: 520, default_height: 160});
window.set_child(new Gtk.Label({label: title, margin_top: 40, margin_bottom: 40, margin_start: 20, margin_end: 20}));

window.connect('close-request', () => {
    append('close-request received from the compositor');
    loop.quit();
    return false;
});
// The freeze starts a second after the map: a client that blocks inside its own map handler is not shown by the
// compositor until it wakes up, which would make the proof wait for the freeze to end.
window.connect('map', () => {
    append('client: window mapped');
    if (mode === 'freeze') {
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, 1000, () => {
            append('client: freezing for 25 s');
            GLib.usleep(25e6);
            append('client: unfrozen');
            return GLib.SOURCE_REMOVE;
        });
    }
});

append(`client: presenting ${JSON.stringify(title)} app_id=${prgname}`);
window.present();
GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, Number(hold), () => {
    append(`client: hold time over (${hold} s), no close request arrived`);
    loop.quit();
    return GLib.SOURCE_REMOVE;
});
loop.run();
append('client: exit');
