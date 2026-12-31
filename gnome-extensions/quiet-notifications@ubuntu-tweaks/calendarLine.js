// A line of text next to the date in the top bar: the calendar event about to start or just
// started (upcoming.js). It reads the date menu's own event source: the calendar server holds one
// time range for all its clients, so a second source would change what the menu shows.
import Clutter from 'gi://Clutter';
import Pango from 'gi://Pango';
import St from 'gi://St';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {LEAD_MS, STARTED_MS, upcomingLine} from './upcoming.js';

export class CalendarLine {
    constructor() {
        this._dateMenu = Main.panel.statusArea.dateMenu;
        this._source = null;
        this._label = new St.Label({
            style_class: 'clock',
            style: 'max-width: 24em;',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        this._label.clutter_text.ellipsize = Pango.EllipsizeMode.END;
        const clock = this._dateMenu._clockDisplay;
        clock.get_parent().insert_child_above(this._label, clock);

        this._dateMenu._clock.connectObject('notify::clock', () => this._update(), this);
        // The date menu swaps its source when the screen locks and unlocks.
        Main.sessionMode.connectObject('updated', () => this._follow(), this);
        this._dateMenu.menu.connectObject('open-state-changed', () => this._update(), this);
        this._follow();
    }

    _follow() {
        const source = this._dateMenu._eventSource;
        if (source !== this._source) {
            this._source?.disconnectObject(this);
            this._source = source;
            source.connectObject('changed', () => this._update(), this);
        }
        this._update();
    }

    _update() {
        const now = Date.now();
        // The server loads one range for all its clients, the month the calendar shows: keep it on
        // today while the menu is closed, or the events run out after a browse or a new month.
        if (!this._dateMenu.menu.isOpen)
            this._dateMenu._calendar.setDate(new Date(now));
        const events = this._source
            .getEvents(new Date(now - STARTED_MS), new Date(now + LEAD_MS + 1))
            .map(event => ({summary: event.summary, start: event.date.getTime(), end: event.end.getTime()}));
        const text = upcomingLine(events, now);
        this._label.text = text;
        this._label.visible = text !== '';
    }

    destroy() {
        this._dateMenu._clock.disconnectObject(this);
        this._dateMenu.menu.disconnectObject(this);
        Main.sessionMode.disconnectObject(this);
        this._source?.disconnectObject(this);
        this._source = null;
        this._label.destroy();
    }
}
