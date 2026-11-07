// Reads the plain facts matcher.js works on out of a Meta.Window.
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import {WINDOW_TYPES} from './matcher.js';

const CMDLINE_LIMIT = 2048;
const decoder = new TextDecoder();

// GJS gives Meta.WindowType no number-to-name lookup (Meta.WindowType[3] is undefined), so the names the rules
// use are mapped from their values.
const TYPE_NAMES = new Map(WINDOW_TYPES.filter(name => name in Meta.WindowType).map(name => [Meta.WindowType[name], name]));

export const windowTypeName = type => TYPE_NAMES.get(type) ?? '';

// Popups, tooltips, docks, drag icons and the like are never "error windows"; leaving them alone keeps a
// misplaced rule from ever touching a menu.
const CANDIDATE_TYPES = new Set([
    Meta.WindowType.NORMAL,
    Meta.WindowType.DIALOG,
    Meta.WindowType.MODAL_DIALOG,
    Meta.WindowType.UTILITY,
]);

export function isCandidate(window) {
    return !window.is_override_redirect() && CANDIDATE_TYPES.has(window.get_window_type());
}

// The argv of the client, to tell apport run by the crash handler from apport run by the user with `ubuntu-bug`.
function readCmdline(pid) {
    if (!Number.isInteger(pid) || pid <= 0)
        return '';
    try {
        const [, bytes] = Gio.File.new_for_path(`/proc/${pid}/cmdline`).load_contents(null);
        return decoder.decode(bytes.slice(0, CMDLINE_LIMIT)).replaceAll('\0', ' ').trim();
    } catch {
        return '';
    }
}

// apport-bug (`ubuntu-bug`) exports APPORT_INVOKED_AS and then runs apport-gtk with the user's own arguments: with
// none, the command line is the crash handler's (update-notifier-crash runs it bare too), so the environment is the
// only thing that says who asked. Readable for the user's own processes; unreadable counts as "not set", which
// keeps the window an error dialog.
const ENVIRON_LIMIT = 1 << 20;
const INVOKED_AS = 'APPORT_INVOKED_AS=';

function readInvokedAs(pid) {
    if (!Number.isInteger(pid) || pid <= 0)
        return '';
    try {
        const [, bytes] = Gio.File.new_for_path(`/proc/${pid}/environ`).load_contents(null);
        for (const entry of decoder.decode(bytes.slice(0, ENVIRON_LIMIT)).split('\0')) {
            if (entry.startsWith(INVOKED_AS))
                return entry.slice(INVOKED_AS.length);
        }
    } catch {
        // not ours, gone, or not readable
    }
    return '';
}

// Read at most once, and only when a rule reaches a test on it: both are synchronous reads of /proc on the
// compositor thread, and a client that is stuck holding its memory-map lock would freeze the whole shell on them.
function once(read) {
    let done = false;
    let value = '';
    return () => {
        if (!done) {
            value = read();
            done = true;
        }
        return value;
    };
}

export function gatherFacts(window, event) {
    const pid = window.get_pid();
    const cmdline = once(() => readCmdline(pid));
    const invokedAs = once(() => readInvokedAs(pid));
    return {
        event,
        wmClass: window.get_wm_class() ?? '',
        appId: window.get_gtk_application_id() ?? window.get_sandboxed_app_id() ?? '',
        // computed by mutter from the sandbox the client runs in; appId above prefers what the client says itself
        sandboxedAppId: window.get_sandboxed_app_id() ?? '',
        title: window.get_title() ?? '',
        pid,
        windowType: windowTypeName(window.get_window_type()),
        get cmdline() {
            return cmdline();
        },
        get invokedAs() {
            return invokedAs();
        },
    };
}
