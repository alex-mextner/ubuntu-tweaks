// Notifications stay in the calendar menu as one stack per app, and banners do not queue up
// into an endless sequence.
//
// GNOME Shell 50 already keeps the list, draws a collapsed stack per source that expands on
// click, keeps at most 10 notifications per source and has a "Clear" button. What this adds:
//  * Stacks per app: stock keys a sender that is not an installed app (notify-send, scripts,
//    daemons) by process, so each call is a group of its own; they are keyed by name here.
//  * A close button on an expanded stack (stock only has one on a collapsed stack).
//  * One banner per app: what arrives from an app while its banner is up, and for QUIET_MS
//    after it appeared, goes to the menu only. The banner counts the app's unseen ones and has
//    "Close all", which hides it and everything waiting behind it.
//  * At most HISTORY_CAP non-critical app notifications are kept, oldest dropped, so the menu
//    opens fast even with hundreds of different apps (#163).
// Critical notices are never merged, silenced, hidden by "Close all" or removed here, and the
// Shell's own notifications are left stock. Spec: docs/specs/quiet-notifications.md.
// enable() first checks that every private Shell member it patches exists; when a Shell release
// renamed one it logs a single error naming it and patches nothing.
import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import St from 'gi://St';
import {Extension, InjectionManager} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as MessageList from 'resource:///org/gnome/shell/ui/messageList.js';
import * as MessageTray from 'resource:///org/gnome/shell/ui/messageTray.js';
import {FdoNotificationDaemonSource, GtkNotificationDaemonAppSource} from 'resource:///org/gnome/shell/ui/notificationDaemon.js';
import {collapseBanners, overflow, stackPid} from './stacks.js';

const HISTORY_CAP = 50;
const QUIET_MS = 30_000;
// NOTIFICATION_TIMEOUT of messageTray.js: a banner gone sooner had not had its time.
const BANNER_MS = 4_000;

const {NotificationDestroyedReason, Urgency} = MessageTray;

const isAppSource = source =>
    source instanceof FdoNotificationDaemonSource || source instanceof GtkNotificationDaemonAppSource;

const now = () => GLib.get_monotonic_time() / 1000;

// Who is kept quiet: an installed app by its id (GTK sources keep theirs in _appId), a sender
// merely using its name apart, an unnamed one by itself.
const quietKey = source => source.app?.get_id() ?? source._appId ??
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
    for (const field of ['_notification', '_banner'])
        expect(`MessageTray.${field}`, tray !== undefined && field in tray);
    for (const method of ['_showNotification', '_expireNotification'])
        expect(`MessageTray.${method}()`, typeof MessageTray.MessageTray?.prototype?.[method] === 'function');

    const daemon = Main.notificationDaemon?._fdoNotificationDaemon;
    for (const method of ['NotifyAsync', '_getSourceForPidAndName'])
        expect(`NotificationDaemon._fdoNotificationDaemon.${method}()`, typeof daemon?.[method] === 'function');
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

    _install() {
        const extension = this;
        const daemon = Main.notificationDaemon._fdoNotificationDaemon;
        // The urgency of the call being handled, for the source lookup inside it.
        let critical = false;

        this._injections.overrideMethod(daemon, 'NotifyAsync', original => {
            return function (params, invocation) {
                critical = params[6].urgency?.unpack() === 2;
                original.call(this, params, invocation);
            };
        });
        // Only reached for senders the Shell could not tie to an installed app.
        this._injections.overrideMethod(daemon, '_getSourceForPidAndName', original => {
            return function (sender, pid, appName) {
                return original.call(this, sender, stackPid(pid, appName, critical), appName);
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
        let shownAt = now();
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
        button.connect('clicked', () => this._closeAllBanners());
        box.add_child(label);
        box.add_child(button);
        tray._banner.child.add_child(box);
        // "Close all" ends the banner for good: nothing lifts the quiet time after it.
        this._controls = {box, label, button, source, closed: () => (shownAt = -Infinity)};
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
        const {box, label, button, source} = this._controls;
        const tray = Main.messageTray;
        const unseen = source.notifications.filter(n => n !== tray._notification && !n.acknowledged).length;
        label.text = unseen > 0 ? `+${unseen} more` : '';
        const waiting = tray._notificationQueue.some(n => isAppSource(n.source) && n.urgency < Urgency.CRITICAL);
        button.visible = waiting || tray._notification?.urgency < Urgency.CRITICAL;
        box.visible = unseen > 0 || waiting;
    }

    // Hides the banner and what waits behind it; all but transient ones on screen stay in the
    // calendar menu.
    _closeAllBanners() {
        const tray = Main.messageTray;
        this._controls?.closed();
        this._setQueue(tray._notificationQueue.filter(n =>
            !isAppSource(n.source) || n.urgency >= Urgency.CRITICAL));
        if (tray._notification.urgency < Urgency.CRITICAL)
            tray._expireNotification();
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
