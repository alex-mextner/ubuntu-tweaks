// Error Intercept: windows that only exist to say "something went wrong" (apport's "Sorry, Ubuntu has
// experienced an internal error", update-notifier / GNOME Software error dialogs, crash reporters) are
// closed before they are drawn, and each one is handed to the error-intercept agent through a spool file.
// All decisions live in interceptor.js and the pure matcher.js; this file only ties them to enable/disable.
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import {Interceptor} from './interceptor.js';

export default class ErrorInterceptExtension extends Extension {
    enable() {
        this._interceptor = new Interceptor(this.path);
        this._interceptor.start();
    }

    disable() {
        this._interceptor?.stop();
        this._interceptor = null;
    }
}
