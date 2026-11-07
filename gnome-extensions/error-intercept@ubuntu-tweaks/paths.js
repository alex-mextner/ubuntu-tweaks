// Where error-intercept keeps its files. Resolved on every call, not at import, so a test shell started with
// a private XDG_STATE_HOME / XDG_CONFIG_HOME is honoured and the real home is never read by accident.
import GLib from 'gi://GLib';

const NAME = 'error-intercept';

export const stateDir = () => GLib.build_filenamev([GLib.get_user_state_dir(), NAME]);
export const spoolDir = () => GLib.build_filenamev([stateDir(), 'spool']);
export const stopSwitchPath = () => GLib.build_filenamev([stateDir(), 'DISABLED']);
export const userRulesPath = () => GLib.build_filenamev([GLib.get_user_config_dir(), NAME, 'window-rules.json']);
