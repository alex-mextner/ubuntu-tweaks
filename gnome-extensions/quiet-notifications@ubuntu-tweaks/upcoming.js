// Which calendar event the top bar names, and in what words; needs no Shell, so it is tested under node.
// Times are milliseconds since the epoch.

export const LEAD_MS = 15 * 60_000;
export const STARTED_MS = 5 * 60_000;

const isMidnight = time => {
    const date = new Date(time);
    return date.getHours() === 0 && date.getMinutes() === 0 && date.getSeconds() === 0;
};

// All-day entries run from midnight to midnight (23 h when the clocks move): they name no moment.
const isAllDay = ({start, end}) => isMidnight(start) && isMidnight(end) && end - start >= 23 * 3600_000;

// An event that started in the last STARTED_MS (the latest one) wins over the next one, which is
// named from LEAD_MS ahead. '' when there is neither.
export function upcomingLine(events, now) {
    const timed = events.filter(event => !isAllDay(event)).sort((a, b) => a.start - b.start);
    // A reminder has no length: it is over only when STARTED_MS is.
    const started = timed.findLast(({start, end}) =>
        start <= now && now - start < STARTED_MS && (now < end || end === start));
    if (started)
        return `now: ${started.summary}`;
    const next = timed.find(({start}) => start > now && start - now <= LEAD_MS);
    return next ? `in ${Math.ceil((next.start - now) / 60_000)} min: ${next.summary}` : '';
}
