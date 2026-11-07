// Watches windows, matches them against the rules, closes the ones to intercept before they are ever drawn
// and leaves a spool file for each match. See docs/specs/error-intercept-shell.md for why each Meta call.
//
// "Never seen" works like this on Wayland: mutter emits `window-created` for a toplevel that has no title and no
// class yet; they arrive with the client's requests a moment later and the window is mapped after that. The
// match is made when they have (see _schedule), minimize() then marks the window as not to be shown, so mutter
// never maps it (no `map` signal, no painted frame), and delete() asks the client to close. A window that is
// only matched at its `map` is hidden by the `map` backstop in the same synchronous call chain that maps it,
// which is before the compositor's next frame.
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import {matchWindow, usesAppId} from './matcher.js';
import {RulesStore} from './rulesStore.js';
import {SpoolGate, buildSpoolRecord, signatureOf} from './spoolPolicy.js';
import {writeSpoolRecord} from './spoolWriter.js';
import {gatherFacts, isCandidate} from './windowFacts.js';
import {stopSwitchPath} from './paths.js';

const CLOSE_RETRY_MS = 3000;
const MAX_FAILED_WRITES = 50;
const SUPPRESSED_LOG_EVERY = 20;
const QUEUE_RETRY_MS = 30_000;

// What survives a disable: the Interceptor is discarded with each one and the next adopts these, so turning the
// extension off and on neither drops an error that was waiting nor resets the per-minute limit it waits behind.
let retainedWrites = [];
let retainedGate = null;

const log = message => console.log(`[error-intercept] ${message}`);
const describe = facts => `class=${JSON.stringify(facts.wmClass)} title=${JSON.stringify(facts.title)} pid=${facts.pid}`;

// mutter uses the timestamp of a close request as the serial of its liveness ping and refuses 0 ("bad serial").
// global.get_current_time() is 0 when no input event is being handled, which is the case here.
function closeTimestamp() {
    const now = global.get_current_time();
    return now !== 0 ? now : Math.max(1, Math.floor(GLib.get_monotonic_time() / 1000) % 0x7fffffff);
}

export class Interceptor {
    constructor(extensionPath, {closeRetryMs = CLOSE_RETRY_MS, queueRetryMs = QUEUE_RETRY_MS} = {}) {
        this._closeRetryMs = closeRetryMs;
        this._queueRetryMs = queueRetryMs;
        this._queueTimer = 0;
        this._rules = new RulesStore(GLib.build_filenamev([extensionPath, 'window-rules.json']));
        this._gate = retainedGate ?? new SpoolGate();
        retainedGate = null;
        this._watched = new Set();
        this._decided = new Set();
        this._mapped = new Set();
        this._intercepted = new Set();
        this._closeRetries = new Map();
        this._scheduled = new Map();
        this._failedWrites = retainedWrites;
        retainedWrites = [];
        this._pendingWrites = new Set();
        this._suppressed = 0;
        this._stopFile = Gio.File.new_for_path(stopSwitchPath());
    }

    start() {
        this._rules.start();
        this._armQueueTimer();
        global.display.connectObject('window-created', (_display, window) => this._consider(window, 'created'), this);
        global.window_manager.connectObject('map', (_manager, actor) => this._onMap(actor), this);
        for (const actor of global.get_window_actors()) {
            // mapped already: a later change of its title is judged at once, without waiting for an id it may never set
            if (isCandidate(actor.meta_window))
                this._mapped.add(actor.meta_window);
            this._consider(actor.meta_window, 'created', true);
        }
        log('enabled');
    }

    stop() {
        global.display.disconnectObject(this);
        global.window_manager.disconnectObject(this);
        for (const window of this._intercepted)
            this._revealActor(window); // disabling must not leave a window that stays open invisible
        for (const window of this._watched)
            window.disconnectObject(this);
        this._watched.clear();
        this._decided.clear();
        this._mapped.clear();
        this._intercepted.clear();
        for (const sourceId of this._closeRetries.values())
            GLib.source_remove(sourceId);
        this._closeRetries.clear();
        for (const sourceId of this._scheduled.values())
            GLib.source_remove(sourceId);
        this._scheduled.clear();
        this._flushWrites();
        if (this._queueTimer) { // after the flush: it may have kept a record and armed the timer again
            GLib.source_remove(this._queueTimer);
            this._queueTimer = 0;
        }
        retainedWrites = this._failedWrites; // what the flush could not deliver waits for the next enable
        this._failedWrites = [];
        this._rules.stop();
        this._rules = null;
        retainedGate = this._gate;
        this._gate = null;
        this._stopFile = null;
        log('disabled');
    }

    _stopped() {
        return this._stopFile.query_exists(null);
    }

    _onMap(actor) {
        const window = actor.meta_window;
        if (!isCandidate(window))
            return; // menus, tooltips and popovers map all the time: keeping them would hold every one until logout
        this._mapped.add(window);
        if (this._intercepted.has(window)) {
            if (!this._stopped())
                this._hideActor(window);
        } else {
            this._consider(window, 'created', true);
        }
    }

    // The match is retried when a property that rules look at changes, but not at once: the client's title,
    // class and application id are separate requests handled one after the other, and a rule (or an allow entry
    // on the application id) must not be judged on half of them. The retry runs at PRIORITY_HIGH_IDLE, after the
    // requests already waiting have been dispatched and before the frame clock paints. Once per window and
    // dispatch, however many properties changed.
    // Before the map both title and class must be known: a title alone could be matched by a rule that the class
    // (still to arrive) would have exempted. At map the window is decided with whatever it has, and so is every
    // later change of a mapped window: it must not wait for an application id that a client never sets.
    _schedule(window) {
        if (this._scheduled.has(window))
            return;
        const sourceId = GLib.idle_add(GLib.PRIORITY_HIGH_IDLE, () => {
            this._scheduled.delete(window);
            this._consider(window, 'created');
            return GLib.SOURCE_REMOVE;
        });
        this._scheduled.set(window, sourceId);
    }

    // Title and class are required before the map; so is the application id when an allow entry or an `ignore` rule
    // looks at it (it is a separate request of the client and the entry must see it before the window is closed).
    // At the map the window is decided with whatever it has.
    _factsStillPending(facts) {
        return facts.wmClass === '' || facts.title === '' || (facts.appId === '' && usesAppId(this._rules.document));
    }

    _consider(window, event, atMap = false) {
        if (!isCandidate(window))
            return;
        this._watch(window);
        if (this._decided.has(window) || this._stopped())
            return;
        const facts = gatherFacts(window, event);
        if (!atMap && !this._mapped.has(window) && this._factsStillPending(facts))
            return;
        const found = matchWindow(facts, this._rules.document);
        if (!found || found.action === 'ignore')
            return;
        // X11: delete() on a client that did not advertise WM_DELETE_WINDOW kills the whole client, and a hidden
        // dialog that stays open would block its parent with nothing visible to dismiss: such a window is only recorded.
        const match = found.action === 'intercept' && !this._mayClose(window) ? {...found, action: 'observe'} : found;
        log(`matched rule=${match.rule} action=${match.action} ${describe(facts)}`);
        this._decided.add(window);
        if (match.action === 'intercept') {
            this._intercepted.add(window);
            this._intercept(window);
        }
        this._record(match, facts);
    }

    _watch(window) {
        if (this._watched.has(window))
            return;
        this._watched.add(window);
        window.connectObject(
            'unmanaged', () => this._forget(window),
            'notify::is-alive', () => this._onAliveChanged(window),
            'notify::title', () => this._schedule(window),
            'notify::minimized', () => this._onMinimizedChanged(window),
            'notify::wm-class', () => this._schedule(window),
            'notify::gtk-application-id', () => this._schedule(window),
            this);
    }

    _forget(window) {
        if (this._intercepted.has(window))
            log(`window gone ${describe(gatherFactsSafe(window))}`);
        window.disconnectObject(this);
        this._watched.delete(window);
        this._decided.delete(window);
        this._mapped.delete(window);
        this._intercepted.delete(window);
        const retry = this._closeRetries.get(window);
        if (retry !== undefined)
            GLib.source_remove(retry);
        this._closeRetries.delete(window);
        const scheduled = this._scheduled.get(window);
        if (scheduled !== undefined)
            GLib.source_remove(scheduled);
        this._scheduled.delete(window);
    }

    _onAliveChanged(window) {
        if (window.is_alive || this._stopped())
            return;
        const facts = gatherFacts(window, 'not-responding');
        const match = matchWindow(facts, this._rules.document);
        if (match && match.action !== 'ignore') {
            log(`matched rule=${match.rule} action=observe ${describe(facts)}`);
            this._record({...match, action: 'observe'}, facts);
        }
    }

    _hideActor(window) {
        const actor = window.get_compositor_private();
        if (!actor)
            return;
        actor.opacity = 0;
        actor.hide();
    }

    // A window that survives its close requests is only minimized: when the user restores it (the Shell shows the
    // actor itself) it must not come back transparent, with the keyboard focus and nothing to see.
    _revealActor(window) {
        const actor = window.get_compositor_private();
        if (actor)
            actor.opacity = 255;
    }

    _onMinimizedChanged(window) {
        if (!window.minimized && this._intercepted.has(window))
            this._revealActor(window);
    }

    // delete() on an X11 window whose client did not advertise WM_DELETE_WINDOW makes mutter call XKillClient, which
    // takes every window of that client with it (a browser's, an editor's), and the extension cannot see whether
    // the client advertised it. So an X11 window is never asked to close.
    _mayClose(window) {
        return window.get_client_type() !== Meta.WindowClientType.X11;
    }

    _intercept(window) {
        this._hideActor(window);
        window.minimize();
        // (X11 windows never get here: _consider records them as observe)
        window.delete(closeTimestamp());
        // The client may answer the close request late or not at all. One more request, never a kill: a hung
        // dialog stays minimized and invisible, which is harmless; a SIGKILL on a guess is not.
        const sourceId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, this._closeRetryMs, () => {
            this._closeRetries.delete(window);
            if (this._stopped())
                return GLib.SOURCE_REMOVE;
            log(`still open after ${this._closeRetryMs} ms, asking again ${describe(gatherFactsSafe(window))}`);
            window.delete(closeTimestamp());
            return GLib.SOURCE_REMOVE;
        });
        this._closeRetries.set(window, sourceId);
    }

    _record(match, facts) {
        const nowMs = Date.now();
        const signature = signatureOf(match, facts);
        const verdict = this._gate.admit(signature, this._gateNow());
        if (!verdict.ok) {
            this._suppressed++;
            if (this._suppressed % SUPPRESSED_LOG_EVERY === 1)
                log(`spool suppressed (${verdict.reason}), ${this._suppressed} so far`);
            if (verdict.reason === 'rate-limit')
                this._keepForLater({sourceId: 0, record: buildSpoolRecord(match, facts, nowMs), nowMs, signature, token: 0});
            return;
        }
        const record = buildSpoolRecord(match, facts, nowMs);
        const sourceId = GLib.idle_add(GLib.PRIORITY_LOW, () => {
            this._pendingWrites.delete(entry);
            this._deliver(entry);
            return GLib.SOURCE_REMOVE;
        });
        const entry = {sourceId, record, nowMs, signature, token: verdict.token};
        this._pendingWrites.add(entry);
        this._retryFailedWrites();
    }

    // A record whose write failed (disk full, directory gone) or that was over the per-minute limit is not a
    // delivery: the gate gives back ITS reservation (by token: a newer record of the same window may hold the
    // signature by now), so the next identical window is spooled again, and it is kept (bounded) and tried again
    // with the next record, on a timer and on disable. The retry is admitted by the gate like any record: the
    // per-minute limit and the duplicate window hold for it too, so a burst of distinct errors cannot make a real
    // one vanish.
    _deliver(entry) {
        const path = writeSpoolRecord(entry.record, entry.nowMs);
        if (path) {
            log(`spooled ${entry.record.key} -> ${path}`);
            return true;
        }
        this._gate.release(entry.signature, entry.token);
        this._keepForLater(entry);
        return false;
    }

    // The gate runs on the monotonic clock: a wall clock that steps back would keep every reservation in force for
    // as long as it stepped, and refuse records meanwhile.
    _gateNow() {
        return Math.floor(GLib.get_monotonic_time() / 1000);
    }

    // One entry per signature: identical windows would hold every slot and push a distinct error out, and the
    // gate would drop all but one of them as duplicates at the retry anyway.
    _keepForLater(entry) {
        const queued = this._failedWrites.some(kept => kept.signature === entry.signature);
        if (!queued && this._failedWrites.length < MAX_FAILED_WRITES)
            this._failedWrites.push(entry);
        this._armQueueTimer();
    }

    _armQueueTimer() {
        if (this._queueTimer || this._failedWrites.length === 0)
            return;
        this._queueTimer = GLib.timeout_add(GLib.PRIORITY_LOW, this._queueRetryMs, () => {
            this._queueTimer = 0;
            this._retryFailedWrites();
            return GLib.SOURCE_REMOVE;
        });
    }

    _retryFailedWrites() {
        if (this._stopped()) { // the stop switch: nothing is written, what waits stays queued until it is lifted
            this._armQueueTimer();
            return;
        }
        const failed = this._failedWrites;
        this._failedWrites = [];
        for (const entry of failed) {
            const verdict = this._gate.admit(entry.signature, this._gateNow());
            if (verdict.ok) {
                entry.token = verdict.token;
                this._deliver(entry);
            } else if (verdict.reason === 'rate-limit') {
                this._keepForLater(entry); // over the limit for now: kept for the next try
            }
            // a duplicate: a record of the same window was spooled meanwhile, this one adds nothing
        }
    }

    // The write is deferred to an idle callback so the window is dealt with first; on disable what is still
    // queued is written now, a record must not be lost to a rules reload or a session lock.
    _flushWrites() {
        for (const entry of this._pendingWrites) {
            GLib.source_remove(entry.sourceId);
            this._deliver(entry);
        }
        this._pendingWrites.clear();
        this._retryFailedWrites();
    }
}

// The window is already unmanaged when we log it; its properties may be gone, the log line must not throw.
function gatherFactsSafe(window) {
    try {
        return gatherFacts(window, 'created');
    } catch {
        return {wmClass: '', title: '', pid: 0};
    }
}
