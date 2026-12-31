// The decisions of the extension that need no Shell, so they can be tested under node.

const CRITICAL = 3; // MessageTray.Urgency.CRITICAL

// The stock daemon keeps one source per `pid + appName` for senders it cannot tie to an installed
// app, so every notify-send call is its own "app". A constant stand-in for the pid keys them by
// the declared name (notify-send has no other stable identity). Unnamed senders stay stock, and
// so do critical notices: in a shared stack the Shell's per-source limit could push one out.
export const stackPid = (pid, appName, critical) => appName && !critical ? 'stack:' : pid;

// The oldest notifications beyond `cap`; those marked `keep` count but are never picked.
export function overflow(notifications, cap) {
    const excess = notifications.length - cap;
    if (excess <= 0)
        return [];
    return notifications.filter(n => !n.keep).sort((a, b) => a.time - b.time).slice(0, excess);
}

// Of the notifications waiting for a banner, the ones that still get one. Critical and `stock`
// ones (the Shell's own) always. Of the others one per source, the most urgent (newest among
// equals), and none from a quiet source or behind an ordinary banner of its source that is at
// least as urgent (a critical banner stays until dismissed: what waits behind it keeps its
// place). `waiting` is in the tray's queue order.
export function collapseBanners(shown, waiting, isQuiet) {
    const untouchable = item => item.stock || item.urgency >= CRITICAL;
    const winners = new Map();
    for (const item of waiting) {
        const best = winners.get(item.source);
        if (!untouchable(item) && !isQuiet(item) && (!best || item.urgency >= best.urgency))
            winners.set(item.source, item);
    }
    return waiting.filter(item => untouchable(item) || (winners.get(item.source) === item &&
        !(shown && shown.source === item.source && shown.urgency < CRITICAL && shown.urgency >= item.urgency)));
}
