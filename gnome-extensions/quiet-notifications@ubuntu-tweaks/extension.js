// Notification banners leave on their own, notifications stay in the calendar menu as one stack
// per sender and kind of message, and banners do not queue up into an endless sequence.
//
// GNOME Shell 50 already keeps the list, draws a collapsed stack per source that expands on
// click, keeps at most 10 notifications per source and has a "Clear" button. What this adds:
//  * Every banner, urgent ones included, goes to the menu after BANNER_MS: stock keeps an urgent
//    one until clicked, and any one while the user is idle or the pointer rests on it.
//  * Stacks per sender and kind (stacks.js): stock has one source per installed app whatever it
//    says, and one per process for notify-send and scripts. GTK apps keep their one stack.
//  * A close button on an expanded stack (stock only has one on a collapsed stack).
//  * One banner per stack: what arrives for it while its banner is up, and for QUIET_MS after it
//    appeared, goes to the menu only. The banner counts the stack's other entries and has
//    "Close all", which removes the whole stack, urgent ones included.
//  * At most HISTORY_CAP non-critical app notifications are kept, oldest dropped, so the menu
//    opens fast even with hundreds of different apps (#163).
//  * No notice about a killed process: gsd-housekeeping's are dropped before they exist.
// Critical notices are never silenced or removed by the extension, and the Shell's own
// notifications stay in stock stacks. Spec: docs/specs/quiet-notifications.md.
// enable() first checks that every private Shell member it patches exists; when a Shell release
// renamed one it logs a single error naming it and patches nothing.
import Gettext from 'gettext';

import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';
import {Extension, InjectionManager} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as MessageList from 'resource:///org/gnome/shell/ui/messageList.js';
import * as MessageTray from 'resource:///org/gnome/shell/ui/messageTray.js';
import {FdoNotificationDaemonSource, GtkNotificationDaemonAppSource} from 'resource:///org/gnome/shell/ui/notificationDaemon.js';
import {collapseBanners, isKillNotice, messageKind, overflow, stackKey} from './stacks.js';

const HISTORY_CAP = 50;
// MAX_NOTIFICATIONS_PER_SOURCE of messageTray.js.
const STACK_LIMIT = 10;
const QUIET_MS = 30_000;
// NOTIFICATION_TIMEOUT of messageTray.js, here for every banner; one gone sooner had not had its time.
const BANNER_MS = 4_000;

const {NotificationDestroyedReason, Urgency} = MessageTray;

const isAppSource = source =>
    source instanceof FdoNotificationDaemonSource || source instanceof GtkNotificationDaemonAppSource;

const now = () => GLib.get_monotonic_time() / 1000;

// Is this gsd-housekeeping? (The kernel cuts a process name to 15 characters.) A sender that
// cannot be asked any more is not taken for it: its notice is shown.
const isHousekeeping = pid => {
    try {
        const [, comm] = GLib.file_get_contents(`/proc/${pid}/comm`);
        return new TextDecoder().decode(comm).startsWith('gsd-housekeepin');
    } catch {
        return false;
    }
};

// Who is kept quiet: the stack. A source of GNOME's own making (a GTK app, one older than the
// extension): an installed app by its id (GTK sources keep theirs in _appId), a sender merely
// using its name apart, an unnamed one by itself.
const quietKey = source => source._quietStack ?? source.app?.get_id() ?? source._appId ??
    (source.title ? `name:${source.title}` : source);

function messageView() {
    return Main.panel.statusArea.dateMenu._messageList._messageView;
}

// The private Shell members this extension reads or patches, by the name a Shell release
// would have to rename. Checked on enable(): a missing one would leave the patch half
// working with nothing saying why.
function missingShellMembers() {
    const missing = [];
    const expect = (name, present) => {
        if (!present)
            missing.push(name);
    };

    const tray = Main.messageTray;
    expect('MessageTray._notificationQueue', Array.isArray(tray?._notificationQueue));
    expect('MessageTray.State.HIDING', MessageTray.State?.HIDING !== undefined);
    expect('NotificationPolicy.newForApp()', typeof MessageTray.NotificationPolicy?.newForApp === 'function');
    for (const field of ['_notification', '_banner', '_notificationState', '_userActiveWhileNotificationShown'])
        expect(`MessageTray.${field}`, tray !== undefined && field in tray);
    for (const method of ['_showNotification', '_expireNotification', '_updateShowingNotification',
        '_hideNotificationCompleted'])
        expect(`MessageTray.${method}()`, typeof MessageTray.MessageTray?.prototype?.[method] === 'function');

    const daemon = Main.notificationDaemon?._fdoNotificationDaemon;
    for (const method of ['NotifyAsync', '_getSourceForApp', '_getSourceForPidAndName'])
        expect(`NotificationDaemon._fdoNotificationDaemon.${method}()`, typeof daemon?.[method] === 'function');
    expect('NotificationDaemon._fdoNotificationDaemon._nextNotificationId',
        typeof daemon?._nextNotificationId === 'number');
    expect('FdoNotificationDaemonSource.open()',
        typeof FdoNotificationDaemonSource.prototype.open === 'function');

    for (const method of ['_addNotificationSource', 'collapse'])
        expect(`MessageView.${method}()`, typeof MessageList.MessageView?.prototype?.[method] === 'function');
    const groups = Main.panel?.statusArea?.dateMenu?._messageList?._messageView?._notificationSourceToGroup;
    expect('dateMenu._messageList._messageView._notificationSourceToGroup', groups instanceof Map);
    if (groups instanceof Map)
        expect('NotificationMessageGroup._headerBox', [...groups.values()].every(group => '_headerBox' in group));
    return missing;
}

export default class QuietNotifications extends Extension {
    enable() {
        this._injections = null;

        const missing = missingShellMembers();
        if (missing.length > 0) {
            console.error(`${this.uuid}: not enabled, stock notification behaviour is untouched. ` +
                `This Shell lacks what the extension patches: ${missing.join(', ')}. ` +
                'The Shell was probably upgraded and renamed them; the extension needs an update.');
            return;
        }

        this._quietUntil = new Map();
        // Apps whose quiet time was lifted, with its end: a banner of theirs within it cannot
        // lift again.
        this._lifted = new Map();
        // Transient notifications that will get no banner, destroyed in the idle.
        this._expired = new Set();
        this._trimId = 0;
        this._controls = null;
        this._groupButtons = new Set();
        this._bannerId = 0;
        // Whether the banner on screen is past its time.
        this._timedOut = false;
        this._injections = new InjectionManager();
        try {
            this._install();
        } catch (e) {
            try {
                this.disable();
            } catch (cleanupError) {
                console.error(cleanupError);
            }
            throw e;
        }
    }

    // The daemon of notify-send, scripts and most apps: no kill notices, and sources by sender and
    // kind instead of one per app (or per process).
    _patchDaemon() {
        const stacks = new Map();
        const remember = source => {
            stacks.set(source._quietStack, source);
            // Not connectObject: the tray's 'source-removed', which makes us disconnect those of a
            // source, can come before this runs.
            source.connect('destroy', () => {
                if (stacks.get(source._quietStack) === source)
                    stacks.delete(source._quietStack);
            });
        };
        // Those an earlier enable made are still in the tray.
        Main.messageTray.getSources().filter(source => source._quietStack).forEach(remember);
        // The kind of the call being handled, for the source lookup inside it: NotifyAsync does not
        // yield, so one call's kind cannot reach another.
        let kind = '';
        const stack = (sender, create) => {
            const key = stackKey(sender, kind);
            let source = stacks.get(key);
            // GNOME keeps 10 per source and drops the oldest. An urgent one is never dropped: the
            // stack goes on in a further one instead.
            if (!source || (source.notifications.length >= STACK_LIMIT &&
                source.notifications[0].urgency >= Urgency.CRITICAL)) {
                source = create();
                source._quietStack = key;
                remember(source);
                Main.messageTray.add(source);
            }
            return source;
        };

        const daemon = Main.notificationDaemon._fdoNotificationDaemon;
        const inHousekeepingWords = msgid => Gettext.dgettext('gnome-settings-daemon', msgid);
        this._injections.overrideMethod(daemon, 'NotifyAsync', original => {
            return function (params, invocation) {
                const [, , , summary, body, , hints] = params;
                // No banner and no list entry: the sender gets an ID as for any other. Only for
                // gsd-housekeeping itself: another program may use the same words.
                if (isKillNotice(summary, body, inHousekeepingWords) &&
                    isHousekeeping(hints['x-shell-sender-pid']?.unpack())) {
                    invocation.return_value(GLib.Variant.new('(u)', [this._nextNotificationId++]));
                    return;
                }
                kind = messageKind(hints.category?.unpack(), summary, hints.urgency?.unpack() === 2);
                original.call(this, params, invocation);
            };
        });
        this._injections.overrideMethod(daemon, '_getSourceForApp', original => {
            return function (sender, app) {
                // A muted app never enters the tray, where stacks are capped and cleared: stock's
                // one source for it keeps what it sends bounded.
                const policy = MessageTray.NotificationPolicy.newForApp(app);
                const {enable} = policy;
                policy.destroy();
                return enable
                    ? stack(app.get_id(), () => new FdoNotificationDaemonSource(sender, app))
                    : original.call(this, sender, app);
            };
        });
        // Senders the Shell could not tie to an installed app; unnamed ones stay stock.
        this._injections.overrideMethod(daemon, '_getSourceForPidAndName', original => {
            return function (sender, pid, appName) {
                return appName
                    ? stack(`name:${appName}`, () => new FdoNotificationDaemonSource(sender, null))
                    : original.call(this, sender, pid, appName);
            };
        });
    }

    _install() {
        const extension = this;
        this._patchDaemon();
        // Stock strands the tray, with no banner ever again, when a notification is updated while
        // its banner is leaving: let it leave, the list has the new words.
        this._injections.overrideMethod(MessageTray.MessageTray.prototype, '_updateShowingNotification',
            original => {
                return function () {
                    if (this._notificationState === MessageTray.State.HIDING)
                        this._notification.acknowledged = true;
                    else
                        original.call(this);
                };
            });
        this._injections.overrideMethod(MessageTray.MessageTray.prototype, '_hideNotificationCompleted',
            original => {
                return function () {
                    // Past its time: a transient one goes to the menu instead of vanishing when
                    // nobody was there to see it, and an urgent one always: only the user closes it.
                    // Decided here: an update while it was leaving sets the flag again.
                    if (extension._timedOut && (this._notification.urgency >= Urgency.CRITICAL ||
                        !this._userActiveWhileNotificationShown))
                        this._notification.isTransient = false;
                    extension._disarmBanner();
                    original.call(this);
                };
            });
        // Stock open() of a sender without an app launches nothing and destroys all of its
        // notifications: a click on one entry of a stack must not empty the stack.
        this._injections.overrideMethod(FdoNotificationDaemonSource.prototype, 'open', original => {
            return function () {
                if (this.app)
                    original.call(this);
            };
        });
        this._injections.overrideMethod(MessageTray.MessageTray.prototype, '_showNotification', original => {
            return function () {
                original.call(this);
                extension._armBanner();
                // Inside the tray's state update: an error escaping here would freeze banners.
                try {
                    extension._bannerShown();
                } catch (e) {
                    console.error(e);
                }
            };
        });
        this._injections.overrideMethod(MessageList.MessageView.prototype, '_addNotificationSource', original => {
            return function (source) {
                original.call(this, source);
                extension._addCloseStackButton(this, source);
            };
        });
        const view = messageView();
        for (const source of view._notificationSourceToGroup.keys())
            this._addCloseStackButton(view, source);

        const tray = Main.messageTray;
        tray.connectObject(
            'source-added', (_tray, source) => this._watch(source),
            'source-removed', (_tray, source) => source.disconnectObject(this),
            'queue-changed', () => this._collapseQueue(),
            this);
        for (const source of tray.getSources())
            this._watch(source);
        // A banner already up gets its time too.
        if (tray._notification)
            this._armBanner();
    }

    // Armed when a banner appears, not when it is updated: an update does not give it more time.
    _armBanner() {
        this._bannerId = GLib.timeout_add_once(GLib.PRIORITY_DEFAULT, BANNER_MS, () => {
            this._bannerId = 0;
            this._timedOut = true;
            Main.messageTray._expireNotification();
        });
    }

    _disarmBanner() {
        if (this._bannerId)
            GLib.source_remove(this._bannerId);
        this._bannerId = 0;
        this._timedOut = false;
    }

    _watch(source) {
        if (!isAppSource(source))
            return;
        source.connectObject('notification-added', () => this._scheduleTrim(), this);
        this._scheduleTrim();
    }

    // In an idle: a daemon source must not lose notifications while it is adding one.
    _scheduleTrim() {
        if (this._trimId)
            return;
        this._trimId = GLib.idle_add(GLib.PRIORITY_DEFAULT, () => {
            this._trimId = 0;
            this._trim();
            return GLib.SOURCE_REMOVE;
        });
    }

    _trim() {
        const tray = Main.messageTray;
        for (const notification of this._expired) {
            // An update may have made it lasting or critical meanwhile.
            if (notification.isTransient && notification.urgency < Urgency.CRITICAL &&
                notification.source?.notifications.includes(notification) &&
                notification !== tray._notification && !tray._notificationQueue.includes(notification))
                notification.destroy(NotificationDestroyedReason.EXPIRED);
        }
        this._expired.clear();

        // Destroying the last notification of an expanded stack would leave the menu's overlay
        // up. (The idle may run while the Shell is shutting down and the menu is gone.)
        const expanded = Main.panel.statusArea.dateMenu?._messageList._messageView.expandedGroup?.source;
        const history = tray.getSources().filter(isAppSource)
            .flatMap(source => source.notifications)
            .filter(n => n.urgency < Urgency.CRITICAL)
            .map(notification => ({
                notification,
                time: notification.datetime.to_unix_usec(),
                keep: notification === tray._notification || notification.source === expanded ||
                    tray._notificationQueue.includes(notification),
            }));
        for (const {notification} of overflow(history, HISTORY_CAP))
            notification.destroy(NotificationDestroyedReason.EXPIRED);
    }

    // The tray emits queue-changed right after it queued a banner and before it shows it, so
    // what is removed here never reaches the screen. The queue is edited in place.
    _collapseQueue() {
        const tray = Main.messageTray;
        const queue = tray._notificationQueue;
        const entry = notification => ({
            notification,
            source: notification.source,
            urgency: notification.urgency,
            stock: !isAppSource(notification.source),
        });
        const time = now();
        const kept = collapseBanners(
            tray._notification ? entry(tray._notification) : null,
            queue.map(entry),
            ({source}) => this._quietUntil.get(quietKey(source)) > time);
        if (kept.length < queue.length)
            this._setQueue(kept.map(item => item.notification));
        this._updateControls();
    }

    // Takes waiting banners off the queue. What was transient would have gone with its banner.
    _setQueue(notifications) {
        const tray = Main.messageTray;
        const queue = tray._notificationQueue;
        for (const dropped of queue.filter(n => n.isTransient && !notifications.includes(n)))
            this._expired.add(dropped);
        queue.splice(0, queue.length, ...notifications);
        this._scheduleTrim();
        // The unread dot counts the queue; the call this makes finds nothing to drop.
        tray.emit('queue-changed');
    }

    _bannerShown() {
        const tray = Main.messageTray;
        const notification = tray._notification;
        const {source} = notification;
        if (!isAppSource(source))
            return;

        const key = quietKey(source);
        const shownAt = now();
        // A critical banner starts no quiet time: it is no ordinary banner of its app, and it
        // ends none either.
        const quietens = notification.urgency < Urgency.CRITICAL;
        const until = shownAt + QUIET_MS;
        if (quietens) {
            // Forget what has run out, so sender names do not pile up.
            for (const map of [this._quietUntil, this._lifted]) {
                for (const [other, end] of map) {
                    if (end <= shownAt)
                        map.delete(other);
                }
            }
            this._quietUntil.set(key, until);
        }
        // Ends the quiet time this banner started, not a later banner's.
        const lift = () => this._quietUntil?.get(key) === until && this._quietUntil.delete(key);
        // Taken off screen before its time and not by the user (the stack's limit, an update or
        // a withdrawal): the next one may have a banner, once, or a burst would flash one for
        // every ten. Not tied to the banner actor: the tray destroys that before this runs.
        const mayLift = quietens && !this._lifted.delete(key);
        notification.connect('destroy', (_notification, reason) => {
            if (mayLift && reason !== NotificationDestroyedReason.DISMISSED && now() - shownAt < BANNER_MS &&
                lift())
                this._lifted.set(key, until);
        });

        const box = new St.BoxLayout({style_class: 'message-group-header', x_expand: true});
        const label = new St.Label({
            style_class: 'message-group-title',
            x_expand: true,
            y_align: Clutter.ActorAlign.CENTER,
        });
        const button = new St.Button({style_class: 'notification-button', label: 'Close all', can_focus: true});
        button.connect('clicked', () => this._closeStack(source));
        box.add_child(label);
        box.add_child(button);
        tray._banner.child.add_child(box);
        this._controls = {box, label, source, banner: tray._banner};
        box.connect('destroy', () => {
            if (this._controls?.box === box)
                this._controls = null;
            // The lock screen took the banner: it was not seen, so no quiet time for it.
            if (!Main.sessionMode.hasNotifications)
                lift();
        });
        source.connectObject('notify::count', () => this._updateControls(), box);
        // What queued up before this banner was shown collapses into it now.
        this._collapseQueue();
    }

    _updateControls() {
        if (!this._controls)
            return;
        const {box, label, source, banner} = this._controls;
        const others = source.notifications.length - 1;
        label.text = others > 0 ? `+${others} more` : '';
        box.visible = others > 0;
        if (others > 0)
            banner.add_style_class_name('quiet-stacked');
        else
            banner.remove_style_class_name('quiet-stacked');
    }

    // Removes every notification of the stack, urgent ones included; the banner goes with them.
    _closeStack(source) {
        for (const notification of [...source.notifications])
            notification.destroy(NotificationDestroyedReason.DISMISSED);
    }

    _addCloseStackButton(view, source) {
        // The Shell's own stacks stay stock: some entries stand for a pending request.
        if (!isAppSource(source))
            return;
        const group = view._notificationSourceToGroup.get(source);
        if (!group._headerBox) {
            console.error(`${this.uuid}: a stack has no NotificationMessageGroup._headerBox; ` +
                'it gets no close button. The extension needs an update.');
            return;
        }
        const button = new St.Button({
            style_class: 'message-collapse-button',
            icon_name: 'window-close-symbolic',
            y_align: Clutter.ActorAlign.CENTER,
            can_focus: true,
        });
        // A sender without an app gets its title only after the group exists.
        source.bind_property_full('title', button, 'accessible-name', GObject.BindingFlags.SYNC_CREATE,
            (_binding, title) => [true, `Clear all from ${title}`], null);
        button.connect('clicked', () => {
            // Collapse first: a destroyed expanded group leaves the menu's overlay up.
            view.collapse();
            group.close();
        });
        button.connect('destroy', () => this._groupButtons.delete(button));
        this._groupButtons.add(button);
        group._headerBox.add_child(button);
    }

    disable() {
        // enable() found a renamed Shell member and patched nothing.
        if (!this._injections)
            return;
        this._injections.clear();
        this._injections = null;

        this._disarmBanner();
        if (this._trimId)
            GLib.source_remove(this._trimId);
        this._trimId = 0;
        Main.messageTray.disconnectObject(this);
        for (const source of Main.messageTray.getSources())
            source.disconnectObject(this);
        for (const button of [...this._groupButtons])
            button.destroy();
        this._controls?.box.destroy();
        this._expired.clear();
        this._lifted.clear();
        this._quietUntil = null;
    }
}
