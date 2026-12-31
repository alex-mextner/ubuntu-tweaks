# quiet-notifications

Extension `quiet-notifications@ubuntu-tweaks`, a thin layer over GNOME Shell 50. Owner's request: notifications
stay in the list as macOS-like stacks per app, everything can be closed at once, and banners do not cover the
screen one after another without end.

GNOME already keeps the list, draws a collapsed stack per source that expands on click, keeps at most 10
notifications per source, shows one banner at a time and has a **Clear** button. The extension adds only:

| Behaviour | Rule |
|---|---|
| Stacks per app | A sender that is not an installed app is keyed by its declared name instead of name and process |
| Close an expanded stack | A close button in the stack's header |
| Banners | Per source one non-critical banner waits or shows; then none for 30 s (a critical banner starts and ends no quiet time, and what waits behind it keeps its place). The quiet time is lifted when the lock screen takes the banner, and once when something else than the user takes it off screen before its 4 s (GNOME's stack limit, an update, a withdrawal). A transient notification the extension takes off the queue is not kept |
| "+N more", "Close all" | The counter is the source's unseen notifications. "Close all" hides the banner and the waiting app banners |
| Fast menu | At most 50 non-critical app notifications in total, oldest dropped; an expanded stack is left alone |

**Invariant:** a critical notice sent as critical is never merged by name, silenced, hidden by "Close all" or
removed by the extension. The Shell's own notifications and stacks are left stock.

## Decision: the declared app name is the app

Two senders that declare the same name share a stack, its 10 entries and the quiet time. This is intended: it is
what "a stack per app" means for senders that are not installed apps. `notify-send` has no other stable identity
(its process and bus name are new on every call), so keeping senders apart would bring back one group per call.
Critical notices are outside this: they are not merged. The same holds for a sender that claims an installed
app's desktop id: GNOME files it under that app, quiet time included.

An update that raises an existing notification to critical keeps its ID, as the notification protocol requires,
and so stays in the stack it was in, where GNOME's 10-per-source limit applies to it.

## Stock GNOME behaviour that stays

`scripts/smoke-quiet-notifications.sh` runs the same steps in a nested Shell without the extension and with it,
and requires the same result:

| Step | Result, with and without the extension |
|---|---|
| An installed app's critical notice waits behind a banner, then the same app sends 10 more | GNOME's 10-per-source limit drops the critical notice |
| A transient notification gets no banner (low urgency; likewise do-not-disturb) | It is listed in the menu |
| The screen locks while a transient banner is up | After unlock it is not shown again and not listed |
| The screen locks while a lasting banner is up | After unlock it is not shown again; it is listed in the menu |

The extension does not change the per-source limit or the lock screen handling.
