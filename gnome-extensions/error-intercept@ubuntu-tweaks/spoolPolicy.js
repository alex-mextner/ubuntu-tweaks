// What the extension tells the rest of error-intercept about a window it matched, and how often.
//
// Pure (no gi, no files, the clock is passed in) so the dedup and rate limit are unit-tested without a shell.
// A dialog that respawns every few seconds (a crash handler restarted by systemd) would otherwise write a
// file per appearance and wake an agent each time; the window is still dealt with every time, only the
// notification is thinned out.

export const DEDUP_WINDOW_MS = 60_000;
export const RATE_LIMIT_COUNT = 10;
export const RATE_LIMIT_WINDOW_MS = 60_000;
export const TITLE_LIMIT = 200;

const SPOOL_VERSION = 1;

export class SpoolGate {
    constructor() {
        this._seen = new Map(); // signature -> {at, token}: the reservation that holds the signature
        this._admitted = []; // the reservations that count against the per-minute limit
        this._nextToken = 1;
    }

    /**
     * @param {string} signature  identical (rule, wm_class, title) windows share one
     * @param {number} nowMs
     * @returns {{ok: true, token: number} | {ok: false, reason: 'duplicate' | 'rate-limit'}}  the token names this
     *   reservation: only it may release it (see `release`)
     */
    admit(signature, nowMs) {
        this._forget(nowMs);
        if (this._seen.has(signature))
            return {ok: false, reason: 'duplicate'};
        if (this._admitted.length >= RATE_LIMIT_COUNT)
            return {ok: false, reason: 'rate-limit'};
        const reservation = {at: nowMs, token: this._nextToken++};
        this._seen.set(signature, reservation);
        this._admitted.push(reservation);
        return {ok: true, token: reservation.token};
    }

    /**
     * The record admitted under `token` could not be written: it counts as neither a duplicate source nor a file.
     * A token that is not the current reservation of `signature` (it expired, or a newer record of the same window
     * holds the signature now) releases nothing: the newer reservation is not this record's to give back.
     */
    release(signature, token) {
        const reservation = this._seen.get(signature);
        if (reservation === undefined || reservation.token !== token)
            return;
        this._seen.delete(signature);
        const index = this._admitted.indexOf(reservation);
        if (index !== -1)
            this._admitted.splice(index, 1);
    }

    _forget(nowMs) {
        for (const [signature, reservation] of this._seen) {
            if (nowMs - reservation.at >= DEDUP_WINDOW_MS)
                this._seen.delete(signature);
        }
        this._admitted = this._admitted.filter(reservation => nowMs - reservation.at < RATE_LIMIT_WINDOW_MS);
    }
}

// Cut by characters: slice() counts UTF-16 units and can leave half of an emoji, which JSON.stringify writes as a
// lone \udXXX escape that the ingester's JSON reader turns into a string it cannot encode. A title that already
// holds a lone surrogate (a client may send one) gets U+FFFD in its place for the same reason.
const LONE_SURROGATE = /[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/g;
const wellFormed = text => text.replace(LONE_SURROGATE, '\ufffd');
// Every field below the rule comes from the client (class, application ids, title): bounded, and well formed.
const cutText = text => {
    const whole = wellFormed(text);
    return whole.length <= TITLE_LIMIT ? whole : Array.from(whole).slice(0, TITLE_LIMIT).join('');
};

export function signatureOf(match, facts) {
    return `${match.rule}\u0000${facts.wmClass ?? ''}\u0000${facts.title ?? ''}`;
}

/**
 * The JSON file the ingester of error-intercept reads (contract: docs/specs/error-intercept-shell.md).
 * Only window metadata: the extension cannot see the text inside a window and does not try to.
 */
export function buildSpoolRecord(match, facts, nowMs) {
    const wmClass = cutText(facts.wmClass ?? '');
    return {
        v: SPOOL_VERSION,
        ts: Math.floor(nowMs / 1000),
        source: 'shell-extension',
        kind: facts.event === 'not-responding' ? 'hang' : 'window',
        severity: match.severity,
        key: `${match.rule}|${wmClass}`,
        rule: match.rule,
        action: match.action,
        // wm_class, app_id and title are asserted by the client and are untrusted; sandboxed_app_id is computed by
        // mutter from the sandbox the client runs in (empty outside one), so the ingester can tell them apart
        wm_class: wmClass,
        app_id: cutText(facts.appId ?? ''),
        sandboxed_app_id: cutText(facts.sandboxedAppId ?? ''),
        title: cutText(facts.title ?? ''),
        pid: Number.isInteger(facts.pid) ? facts.pid : 0,
    };
}

export function spoolFileName(nowMs, randomSuffix) {
    return `${nowMs}-${randomSuffix}.json`;
}
