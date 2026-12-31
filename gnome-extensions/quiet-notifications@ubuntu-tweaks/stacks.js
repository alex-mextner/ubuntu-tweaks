// The decisions of the extension that need no Shell, so they can be tested under node.

const CRITICAL = 3; // MessageTray.Urgency.CRITICAL

// What kind of message it is: urgent or not (ordinary ones must not push an urgent one out of a
// stack's limit), and the sender's category hint, else its title with the numbers left out
// ("Report 3" and "Report 12" are one kind). A stack holds one kind from one sender.
export const messageKind = (category, title, urgent) =>
    [!!urgent, category ? {category} : {title: (title ?? '').replace(/\d+/g, '#')}];
export const stackKey = (sender, kind) => JSON.stringify([sender, kind]);

// gsd-housekeeping's notices about a unit ending as oom-kill (its gsd-systemd-notify.c): the
// summary and body msgids of each. Both must match: other programs stop things too.
const KILL_NOTICES = [
    ['%s Stopped', 'Device memory is nearly full. %s was using a lot of memory and was forced to stop.'],
    ['Virtual Terminal Stopped', 'Device memory is nearly full. Virtual terminal processes were ' +
        'using a lot of memory and were forced to stop.'],
    ['Application Stopped', 'Device memory is nearly full. An application was using a lot of memory ' +
        'and was forced to stop.'],
];

// `text` is `template` with something in the place of its %s, if it has one.
const fits = (template, text) => {
    const [head, tail] = template.split(/%(?:1\$)?s/);
    return tail === undefined ? text === head
        : text.length > head.length + tail.length && text.startsWith(head) && text.endsWith(tail);
};

// `translate` gives a msgid of gnome-settings-daemon in the session's language.
export const isKillNotice = (summary, body, translate) => KILL_NOTICES.some(
    ([title, text]) => fits(translate(title), summary) && fits(translate(text), body));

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
