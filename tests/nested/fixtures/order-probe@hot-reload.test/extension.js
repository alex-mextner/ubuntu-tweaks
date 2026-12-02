// Test fixture for scripts/nested-hot-reload.sh, never shipped. The scenario rewrites the first comment line to make the
// extension stale, then reloads it; because the Shell enabled it before the hot-reload host, its own disable/enable
// "rebase" turns the host off and on in the middle of that reload. (The Shell sorts extensions with more session modes
// first, so its metadata lists the same two modes as the host: the order then follows enabled-extensions.)
// version: 0
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

export default class OrderProbe extends Extension {
    enable() {
        console.log('ORDER-PROBE enable');
    }

    disable() {
        console.log('ORDER-PROBE disable');
    }
}
