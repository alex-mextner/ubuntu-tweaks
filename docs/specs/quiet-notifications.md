# quiet-notifications

Extension `quiet-notifications@ubuntu-tweaks`, a thin layer over GNOME Shell 50. Owner's request: popups never
stay on screen but go to the list by themselves, as on macOS; notifications stack in popups and in the list,
different senders and kinds apart; a stack can be closed as a whole; nothing at all about killed processes; the
meeting about to start is a line of text by the date.

GNOME already keeps the list, draws a collapsed stack per source that expands on click, keeps at most 10
notifications per source, shows one banner at a time and has a **Clear** button. The extension adds only:

| Behaviour | Rule |
|---|---|
| Kill notices | gsd-housekeeping's "<App> Stopped", "Application Stopped" and "Virtual Terminal Stopped" (a unit ended as `oom-kill`) are dropped: no banner, no list entry. They are recognised by their sender being gsd-housekeeping and by summary **and** body in the translations of `gnome-settings-daemon`; its low disk space warning and other programs' notices stay. A release that rewords them brings them back, which the smoke run shows |
| Banners leave | Every banner is gone 4 s after it appears: critical ones too, and also while the user is idle or the pointer rests on it. It stays in the list; a transient one that expired while the user was idle is kept there too. An update gives a banner no more time |
| Stacks | One per sender and kind. The sender is the installed app, else the declared name; the kind is the urgency (critical ones apart, so that ordinary ones cannot push them out of the 10) and the `category` hint, else the title with its numbers left out ("Report 3" and "Report 12" are one kind). A replacement stays in its stack. Unnamed senders, the Shell's own notifications and GTK apps (below) stay stock |
| Update while leaving | An update that arrives while its banner is leaving changes the list only (stock never shows another banner after it) |
| Sender exits | Its notifications stay (stock empties an app's source when the process that sent its first notification exits) |
| Close an expanded stack | A close button in the stack's header |
| One banner per stack | One non-critical banner of a stack waits or shows; then none for 30 s (a critical banner starts and ends no quiet time, and what waits behind it keeps its place). The quiet time is lifted when the lock screen takes the banner, and once when something else than the user takes it off screen before its 4 s (GNOME's stack limit, an update, a withdrawal). A transient notification the extension takes off the queue is not kept |
| "+N more", "Close all" | A banner of a stack of several has the edge of a card behind it and counts the others. "Close all" removes the whole stack, critical ones included |
| Fast menu | At most 50 non-critical app notifications in total, oldest dropped; an expanded stack is left alone |
| Calendar line | By the clock: `in N min: <event>` from 15 minutes ahead, `now: <event>` for 5 minutes after the start. All-day events are not named. The events are those of GNOME's date menu (local calendar and Online Accounts); while the menu is closed the calendar is kept on today, so that they stay loaded |

**Invariant:** a critical notice is never silenced or removed by the extension on its own; only the user closes it.
It does leave the screen.

## Decision: the declared app name is the sender

Two senders that declare the same name share stacks, their 10 entries and the quiet time. `notify-send` has no
other stable identity (its process and bus name are new on every call), so keeping senders apart would bring back
one group per call. The same holds for a sender that claims an installed app's desktop id: GNOME files it under
that app.

An update that changes a notification's title or urgency keeps its ID, as the notification protocol requires,
and so stays in the stack it was in, where GNOME's 10-per-stack limit applies to it.

## Limit: GTK apps keep one stack per app

Notifications of apps using GTK's own notification protocol (GNOME's apps) keep GNOME's stack per app, whatever
their kind: GNOME saves and withdraws them by app ID, and splitting them broke both. An app that uses that
protocol and also `notify-send`'s has a stack for each, as in stock GNOME.

## Stock GNOME behaviour

`scripts/smoke-quiet-notifications.sh` runs the same steps in a nested Shell without the extension and with it.
The same in both:

| Step | Result |
|---|---|
| A transient notification gets no banner (low urgency; likewise do-not-disturb) | It is listed in the menu |
| The screen locks while a transient banner is up | After unlock it is not shown again and not listed |
| The screen locks while a lasting banner is up | After unlock it is not shown again; it is listed in the menu |

Different on purpose:

| Step | Without | With |
|---|---|---|
| A unit ends as `oom-kill` | gsd-housekeeping posts a critical notice | Nothing |
| A critical banner, the user idle | Stays until clicked | Goes to the list |
| A banner under the resting pointer | Stays | Goes to the list |
| An installed app's process sends a notification and exits | Gone, banner and list | Listed |
| An app's critical notice, then 10 ordinary ones of the same category | GNOME's 10-per-source limit drops the critical one | Kept, another stack |
| An update while its banner is leaving | No banner is shown again until the next login | Banners go on |

The extension does not change the per-source limit or the lock screen handling.
