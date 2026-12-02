#!/usr/bin/env python3
# installed by ubuntu-tweaks/memguard -> /usr/local/libexec/memguard/dialog
"""memguard-dialog: the out-of-memory window of the memguard module, a user systemd service
(memguard-dialog.service, graphical-session.target), GTK4 + libadwaita via python3-gi.

It only renders what the daemon owns (docs/specs/memguard.md § Dialog): a thread holds a
`subscribe` on /run/memguard/sock and hands every event to the GTK main loop through
`GLib.idle_add`; `DialogModel` (pure Python, tested without a display) turns `state`,
`frozen`, `thawed` and `countdown` events into the rows (frozen units largest first), the
free-memory footer and the "auto-resume in N s" label. After subscribing it asks `status`
for the snapshot, so a dialog restart shows what is already frozen. The window is an
`Adw.Window`, modal-less; `present()` on every `frozen` event brings it up again (the
shell's urgency path), it hides itself when the frozen set is empty and on close, and is
shown again by the next freeze. Quit / Resume / Cancel countdown / Resume all are requests
to the daemon (`kill`, `resume`, `cancel-countdown`, `resume-all`) sent off the main loop
by `Requester`; nothing here signals a process (R5). A lost socket is retried after
RECONNECT_S seconds, doubling to RECONNECT_MAX_S while the same error repeats (logged
once, then every RELOG_S); the rows stay until the daemon's next snapshot replaces them.

GTK is imported only in `build_app()` (from `main()`), so tests import the model headless.
"""

import argparse
import queue
import sys
import threading
import time
from dataclasses import dataclass
from os import path

HERE = path.dirname(path.realpath(__file__))
sys.path.insert(0, HERE)
sys.path.append("/usr/local/lib/memguard")  # the installed copy; PYTHONPATH and the repo dir win over it
import memguard_config  # noqa: E402
import memguard_proto as proto  # noqa: E402

GB = proto.GB
RECONNECT_S = 2.0  # the first wait after a lost subscription; doubles while the same error repeats
RECONNECT_MAX_S = 60.0
RELOG_S = 300.0  # a repeating error is logged again this often
REQUEST_TIMEOUT_S = 25  # below the daemon's REQUEST_TIMEOUT_S (30): its "daemon busy" arrives first
APP_ID = "org.ubuntutweaks.MemguardDialog"
TITLE = "Your system has run out of memory"
SUBTITLE = (
    "Memory was recovered by pausing the largest apps. Quit what you don't need, or resume them once memory is free."
)
FALLBACK_ICON = "application-x-executable-symbolic"


@dataclass(frozen=True)
class Row:
    key: str
    name: str
    detail: str
    icon: str
    bytes: int
    frozen_since: float  # epoch seconds


class DialogModel:
    """What the window shows, fed by `apply(event)`; `rows` are the frozen units largest
    first, `countdown` the seconds left before the daemon thaws them (None: no countdown)."""

    def __init__(self, resume_countdown_s=30):
        self.resume_countdown_s = resume_countdown_s
        self.total = 0
        self.avail = 0
        self.countdown = None
        self._rows = {}

    def apply(self, event):
        kind = event.get("event")
        if kind == "state":
            machine = event.get("machine") or {}
            self.total = machine.get("total") or 0
            self.avail = machine.get("avail") or 0
            self.countdown = event.get("countdown_remaining")
            now = time.time()
            self._rows = {}
            for u in event.get("units") or ():
                if u.get("frozen"):
                    self._add(u["key"], u, now - (u.get("frozen_age") or 0.0))
        elif kind == "frozen":
            self._add(event["unit"], event, time.time())
        elif kind == "thawed":
            self._rows.pop(event.get("unit"), None)
            if not self._rows:  # the last one thawed: nothing left to count down for
                self.countdown = None
        elif kind == "countdown":
            self.countdown = event.get("remaining")

    def _add(self, key, u, since):
        display = u.get("display") or {}
        self._rows[key] = Row(
            key=key,
            name=display.get("name") or key,
            detail=display.get("detail") or "",
            icon=display.get("icon") or "",
            bytes=int(u.get("bytes") or 0),
            frozen_since=since,
        )

    @property
    def rows(self):
        return sorted(self._rows.values(), key=lambda r: (-r.bytes, r.key))

    @property
    def visible(self):
        return bool(self._rows)

    @property
    def free_fraction(self):
        return min(max(self.avail / self.total, 0.0), 1.0) if self.total else 0.0

    @property
    def free_text(self):
        return f"{self.avail / GB:.1f} GB of {self.total / GB:.0f} GB"

    @property
    def countdown_text(self):
        return None if self.countdown is None else f"auto-resume in {self.countdown:.0f} s"


def snapshot(sock):
    """The daemon's `status` reply, which is its `state` event plus `ok`."""
    reply = proto.request({"req": "status"}, sock, REQUEST_TIMEOUT_S)
    if not reply.get("ok") or reply.get("event") != "state":
        raise ConnectionError(f"memguard daemon at {sock}: status refused: {reply.get('error', reply)}")
    return reply


def reply_notice(req, reply, err, name=None):
    """The toast for a request's outcome, None when the daemon's events say it all: the
    error, a refused request, or a Quit (`kill`) that found nothing of the unit left to
    kill (the daemon replies `ok` with `pids: []`: its processes are gone or replaced since
    the row was built; the row stays until the next snapshot, so the user must know)."""
    if err is not None:
        return str(err)
    if not reply.get("ok"):
        return f"{req.get('req')}: {reply.get('error', 'refused')}"
    if req.get("req") == "kill" and not reply.get("pids"):
        return f"{name or req.get('unit')}: nothing to quit — its processes are already gone"
    return None


class Requester:
    """Sends the button requests one at a time on its own thread; `on_reply(req, reply,
    err)` is called there with the daemon's reply or the error (`ConnectionError`, incl.
    `ReplyTimeout`; `ValueError` for a reply that is not JSON). A request equal to one
    still in flight is dropped (`send` returns False): a button clicked twice behind a slow
    daemon must not queue a second kill or resume; `busy(req)` tells the button to go
    insensitive meanwhile."""

    def __init__(self, sock, on_reply, timeout=REQUEST_TIMEOUT_S):
        self.sock, self.on_reply, self.timeout = sock, on_reply, timeout
        self.queue = queue.Queue()
        self.in_flight = set()  # request keys queued or being answered, under `idle`
        self.pending = 0  # requests whose callback has not returned yet, under `idle`
        self.idle = threading.Condition()
        threading.Thread(target=self._run, name="memguard-dialog-requests", daemon=True).start()

    @staticmethod
    def key(req):
        return tuple(sorted(req.items()))

    def send(self, req):
        """Queue `req`; False, and nothing queued, when the same request is still in flight."""
        with self.idle:
            if self.key(req) in self.in_flight:
                return False
            self.in_flight.add(self.key(req))
            self.pending += 1
        self.queue.put(req)
        return True

    def busy(self, req):
        with self.idle:
            return self.key(req) in self.in_flight

    def join(self, timeout=None):
        """Wait until every sent request got its callback; False on timeout."""
        with self.idle:
            return self.idle.wait_for(lambda: self.pending == 0, timeout)

    def _run(self):
        while True:
            req = self.queue.get()
            reply = err = None
            try:
                reply = proto.request(req, self.sock, self.timeout)
            except (ConnectionError, ValueError) as e:  # unreachable, no reply in time, or a garbled reply line
                err = e
            with self.idle:  # no longer in flight before the callback: what it schedules sees the request done
                self.in_flight.discard(self.key(req))
            try:
                self.on_reply(req, reply, err)
            finally:
                with self.idle:
                    self.pending -= 1
                    self.idle.notify_all()


class Reconnect:
    """What a lost subscription costs in log lines and waiting. The first failure is logged;
    the same text again only every RELOG_S (a daemon that stays down must not fill the
    journal), a different text at once. The wait doubles from RECONNECT_S up to
    RECONNECT_MAX_S while the error repeats and starts over on a new error or `reset`
    (a subscription opened)."""

    def __init__(self, log, clock=time.monotonic):
        self.log = log
        self.clock = clock
        self.reset()

    def reset(self):
        self.text = None
        self.repeats = 0
        self.logged_at = 0.0

    def failed(self, text):
        """Record one failure; returns how long to wait before the next attempt."""
        now = self.clock()
        if text != self.text:
            self.text, self.repeats = text, 0
        self.repeats += 1
        if self.repeats == 1 or now - self.logged_at >= RELOG_S:
            self.log(text)
            self.logged_at = now
        return min(
            RECONNECT_S * 2 ** min(self.repeats - 1, 16), RECONNECT_MAX_S
        )  # exponent capped: no overflow after hours offline


def feed(sock, deliver, log, stop):
    """Subscription loop for a background thread: subscribe, then deliver every event; on
    any loss wait (`Reconnect`: RECONNECT_S, doubling while the same error repeats) and
    start over until `stop` is set. The `status` snapshot
    (what is frozen right now, for a dialog that starts or reconnects while units are
    frozen) is fetched beside the stream, never in front of it: a busy daemon may take
    seconds to answer `status` while a `frozen` event is already waiting on the
    subscription. The snapshot is dropped once anything came through the stream first —
    the stream is newer, and every event the daemon emits is followed by a `state` on the
    same tick (a tick with events or a frozen set always ends in one) — and a snapshot the
    daemon never answers is only logged."""
    reconnect = Reconnect(log)
    while not stop.is_set():
        try:
            _subscribe_once(sock, deliver, log, reconnect.reset)
            lost = "daemon closed the subscription"
        except StopIteration:
            lost = "daemon closed the subscription before acknowledging it"
        except (OSError, ValueError) as e:  # any socket error (ConnectionError included), or a line that is not JSON
            lost = str(e)
        stop.wait(reconnect.failed(lost))


def _subscribe_once(sock, deliver, log, opened):
    """One subscription until the daemon closes it (or raises); `opened()` once the daemon
    acknowledged it. The snapshot thread delivers only while this subscription is live
    and nothing came through it yet."""
    lines = proto.events(sock)
    next(lines)  # the subscribe acknowledgement
    opened()
    order = threading.Lock()
    snapshot_wanted = [True]  # under `order`

    def take_snapshot():
        try:
            snap = snapshot(sock)
        except (ConnectionError, ValueError) as e:  # unreachable, unanswered, refused, or not JSON
            log(f"no snapshot: {e}; waiting for the daemon's next state")
            return
        with order:
            if snapshot_wanted[0]:
                deliver(snap)

    threading.Thread(target=take_snapshot, name="memguard-dialog-snapshot", daemon=True).start()
    try:
        for event in lines:
            with order:
                snapshot_wanted[0] = False
                deliver(event)
    finally:
        with order:
            snapshot_wanted[0] = False


def log(msg):
    print(f"memguard-dialog: {msg}", file=sys.stderr, flush=True)


def build_app(model, sock):
    """The Adw.Application and its window; GTK is imported here and nowhere else."""
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk

    class DialogWindow(Adw.Window):
        def __init__(self, app):
            # not resizable: the window follows its rows (shrinks when units thaw), no maximize
            super().__init__(application=app, title=TITLE, default_width=760, resizable=False, hide_on_close=True)
            self.requester = Requester(sock, self._reply_off_main)
            self.shape = None  # what the list currently shows, see refresh()
            self.row_buttons = []  # the Quit/Resume buttons of the rows shown, for _sync_buttons()
            self.toasts = Adw.ToastOverlay()
            view = Adw.ToolbarView()
            view.add_top_bar(Adw.HeaderBar(show_title=False))
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            for side in ("top", "bottom", "start", "end"):
                getattr(body, f"set_margin_{side}")(24)
            body.append(Gtk.Label(label=TITLE, xalign=0, wrap=True, css_classes=["title-2"]))
            body.append(Gtk.Label(label=SUBTITLE, xalign=0, wrap=True, css_classes=["dim-label"]))
            self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
            body.append(self.list)

            footer = Gtk.Box(spacing=12, margin_top=6)
            footer.append(Gtk.Label(label="Free memory"))
            self.bar = Gtk.LevelBar.new_for_interval(0.0, 1.0)
            self.bar.set_hexpand(True)
            self.bar.set_valign(Gtk.Align.CENTER)
            footer.append(self.bar)
            self.free = Gtk.Label(css_classes=["numeric"])
            footer.append(self.free)
            self.countdown = Gtk.Label(margin_start=24, css_classes=["numeric", "dim-label"])
            self.countdown.set_tooltip_text(
                f"Paused apps resume by themselves {model.resume_countdown_s} s after memory has recovered; "
                "Cancel countdown keeps them paused until you resume them by hand."
            )
            footer.append(self.countdown)
            body.append(footer)

            actions = Gtk.Box(spacing=12, halign=Gtk.Align.END)
            self.cancel = self._action_button("Cancel countdown", {"req": "cancel-countdown"})
            self.resume_all = self._action_button("Resume all", {"req": "resume-all"}, css_classes=["suggested-action"])
            actions.append(self.cancel)
            actions.append(self.resume_all)
            body.append(actions)

            view.set_content(body)
            self.toasts.set_child(view)
            self.set_content(self.toasts)
            self.refresh()

        # -- events (main loop) ------------------------------------------------------------
        def deliver(self, event):
            """Any thread: queue the event for the main loop."""
            GLib.idle_add(self._apply, event)

        def _apply(self, event):
            was_visible = model.visible
            model.apply(event)
            self.refresh()
            if not model.visible:
                self.set_visible(False)
            elif event.get("event") == "frozen" or not was_visible:
                self.present()
            return GLib.SOURCE_REMOVE

        def refresh(self):
            # the list is rebuilt only when the set of rows changed: a countdown tick every
            # daemon interval must not recreate every row widget (and lose a hover/press)
            rows = model.rows
            shape = [(r.key, r.bytes, r.name, r.detail, r.icon) for r in rows]
            if shape != self.shape:
                self.shape = shape
                self.row_buttons = []
                while (child := self.list.get_first_child()) is not None:
                    self.list.remove(child)
                for row in rows:
                    self.list.append(self._row(row))
            self.bar.set_value(model.free_fraction)
            self.free.set_label(model.free_text)
            text = model.countdown_text
            self.countdown.set_label(text or "")
            self.countdown.set_visible(text is not None)
            self._sync_buttons()

        def _sync_buttons(self):
            """A button is insensitive while its request is in flight (a second click would
            only queue a duplicate behind the first), and when it has nothing to act on."""
            allowed = {"cancel-countdown": model.countdown is not None, "resume-all": model.visible}
            for button in (self.cancel, self.resume_all, *self.row_buttons):
                button.set_sensitive(allowed.get(button.req["req"], True) and not self.requester.busy(button.req))

        def _action_button(self, label, req, **kw):
            button = Gtk.Button(label=label, **kw)
            button.req = req
            button.connect("clicked", lambda _b: self.request(req))
            return button

        def _row(self, row):
            r = Adw.ActionRow(title=f"{row.name} — {row.detail}" if row.detail else row.name, use_markup=False)
            r.set_title_lines(1)
            r.set_has_tooltip(True)
            r.connect("query-tooltip", self._row_tooltip, row)
            r.add_prefix(Gtk.Image.new_from_icon_name(row.icon or FALLBACK_ICON))
            r.add_suffix(Gtk.Label(label=f"{row.bytes / GB:.1f} GB", css_classes=["numeric"], margin_end=12))
            quit_ = self._action_button(
                "Quit", {"req": "kill", "unit": row.key}, valign=Gtk.Align.CENTER, css_classes=["destructive-action"]
            )
            resume = self._action_button("Resume", {"req": "resume", "unit": row.key}, valign=Gtk.Align.CENTER)
            self.row_buttons += [quit_, resume]
            r.add_suffix(quit_)
            r.add_suffix(resume)
            return r

        @staticmethod
        def _row_tooltip(_widget, _x, _y, _keyboard, tooltip, row):
            paused = max(time.time() - row.frozen_since, 0.0)
            age = f"{paused / 60:.0f} min" if paused >= 90 else f"{paused:.0f} s"
            tooltip.set_text(f"{row.key}\npaused {age} ago")
            return True

        # -- requests ------------------------------------------------------------------------
        def request(self, req):
            self.requester.send(req)
            self._sync_buttons()

        def _reply_off_main(self, req, reply, err):
            GLib.idle_add(self._reply, req, reply, err)

        def _reply(self, req, reply, err):
            self._sync_buttons()
            names = {r.key: r.name for r in model.rows}
            notice = reply_notice(req, reply, err, names.get(req.get("unit"), req.get("unit")))
            if notice:
                self.toasts.add_toast(Adw.Toast(title=notice))
            return GLib.SOURCE_REMOVE

    class DialogApp(Adw.Application):
        def __init__(self):
            super().__init__(application_id=APP_ID)
            self.window = None
            self.stop = threading.Event()

        def do_activate(self):
            if self.window is not None:
                return
            self.hold()  # alive with the window hidden: it comes back on the next freeze
            self.window = DialogWindow(self)
            threading.Thread(
                target=feed, args=(sock, self.window.deliver, log, self.stop), name="memguard-dialog-feed", daemon=True
            ).start()

    return DialogApp()


def main(argv=None):
    ap = argparse.ArgumentParser(description="memguard out-of-memory dialog (user service)")
    ap.add_argument("--sock", default=proto.SOCK, help=f"daemon socket (default {proto.SOCK})")
    ap.add_argument("--config", default=memguard_config.CONFIG_PATH, help="memguard.toml, for the countdown length")
    args = ap.parse_args(argv)
    cfg = memguard_config.load_config(args.config)
    model = DialogModel(resume_countdown_s=cfg["critical"]["resume_countdown_s"])
    return build_app(model, args.sock).run([])  # GTK gets no argv: --sock/--config are ours


if __name__ == "__main__":
    sys.exit(main())
