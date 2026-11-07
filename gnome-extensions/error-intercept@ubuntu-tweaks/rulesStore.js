// The rules the extension matches against: the shipped window-rules.json, with the user's override file
// ($XDG_CONFIG_HOME/error-intercept/window-rules.json) merged on top and re-read whenever it changes.
// A broken file never takes the extension down: it is logged and the shipped rules stay in force.
import Gio from 'gi://Gio';
import {mergeRules, rulesProblems} from './matcher.js';
import {userRulesPath} from './paths.js';

const decoder = new TextDecoder();

// A file that is absent is `null`; one that exists but cannot be read or parsed is UNREADABLE: the merge treats it
// as a user file that cannot be used (observe-only), not as no file at all.
const UNREADABLE = Object.freeze({unreadable: true});

function readJson(path) {
    const file = Gio.File.new_for_path(path);
    let bytes;
    try {
        [, bytes] = file.load_contents(null);
    } catch (error) {
        if (error.matches?.(Gio.IOErrorEnum, Gio.IOErrorEnum.NOT_FOUND))
            return null;
        console.log(`[error-intercept] cannot read ${path}: ${error.message}`);
        return UNREADABLE;
    }
    try {
        const parsed = JSON.parse(decoder.decode(bytes));
        if (parsed !== null)
            return parsed;
        console.log(`[error-intercept] ${path} holds a JSON null: not a rules document`); // null means "no file" to the merge
        return UNREADABLE;
    } catch (error) {
        console.log(`[error-intercept] ${path} is not valid JSON: ${error.message}`);
        return UNREADABLE;
    }
}

export class RulesStore {
    constructor(shippedPath) {
        this._shippedPath = shippedPath;
        this._monitor = null;
        this._monitorId = 0;
        this.document = {version: 1, rules: [], allow: []};
    }

    start() {
        this.reload();
        const file = Gio.File.new_for_path(userRulesPath());
        try {
            this._monitor = file.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, null);
        } catch (error) {
            console.log(`[error-intercept] not watching ${userRulesPath()}: ${error.message}`);
            return;
        }
        this._monitorId = this._monitor.connect('changed', (_monitor, _file, _other, event) => {
            const relevant = [
                Gio.FileMonitorEvent.CHANGES_DONE_HINT,
                Gio.FileMonitorEvent.CREATED,
                Gio.FileMonitorEvent.DELETED,
                Gio.FileMonitorEvent.MOVED_IN,
                Gio.FileMonitorEvent.MOVED_OUT,
                Gio.FileMonitorEvent.RENAMED,
            ];
            if (relevant.includes(event))
                this.reload();
        });
    }

    stop() {
        if (this._monitor) {
            if (this._monitorId)
                this._monitor.disconnect(this._monitorId);
            this._monitor.cancel();
        }
        this._monitor = null;
        this._monitorId = 0;
    }

    reload() {
        const readShipped = readJson(this._shippedPath);
        const shipped = readShipped === UNREADABLE ? null : readShipped;
        if (shipped === null)
            console.log(`[error-intercept] shipped rules ${this._shippedPath} unreadable: nothing will be matched`);
        const user = readJson(userRulesPath());
        this.document = mergeRules(shipped ?? {version: 1, rules: [], allow: []}, user);
        const problems = rulesProblems(this.document);
        for (const problem of problems)
            console.log(`[error-intercept] rules problem: ${problem}`);
        console.log(`[error-intercept] rules loaded: ${this.document.rules?.length ?? 0} rules, ` +
            `${this.document.allow?.length ?? 0} allow entries, ${problems.length} problems, user file ${user ? 'present' : 'absent'}`);
    }
}
