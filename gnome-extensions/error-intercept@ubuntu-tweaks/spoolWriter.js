// Drops one JSON file per matched window into $XDG_STATE_HOME/error-intercept/spool/. The shell never runs
// agent-sub itself (a forked process inside the compositor is a hazard); the error-intercept ingester picks
// the files up and publishes them.
//
// g_file_set_contents writes a temporary sibling (`<name>.json.XXXXXX`, never matching `*.json`) and renames
// it into place, so a reader sees a whole file or none.
import GLib from 'gi://GLib';
import {spoolFileName} from './spoolPolicy.js';
import {spoolDir} from './paths.js';

const encoder = new TextEncoder();

export function writeSpoolRecord(record, nowMs) {
    const dir = spoolDir();
    const randomSuffix = GLib.uuid_string_random().slice(0, 8);
    const path = GLib.build_filenamev([dir, spoolFileName(nowMs, randomSuffix)]);
    try {
        if (GLib.mkdir_with_parents(dir, 0o700) !== 0)
            throw new Error(`cannot create ${dir}`);
        GLib.file_set_contents(path, encoder.encode(`${JSON.stringify(record)}\n`));
    } catch (error) {
        console.log(`[error-intercept] cannot write ${path}: ${error.message}`);
        return null;
    }
    return path;
}
