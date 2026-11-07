// Decides whether a window is one of the "something went wrong" windows the extension should deal with.
//
// Pure on purpose: no gi imports, no clock, no files. The extension feeds it plain facts read from
// Meta.Window and the parsed rules document; the same code is exercised under gjs, node and bun by
// tests/test_error_intercept_window_rules.py, so a rule change can be checked without a shell.
//
// Rules document (window-rules.json, schema version 1):
//   {"version": 1,
//    "rules": [{"id", "action": "intercept"|"observe"|"ignore", "severity"?, "on"?, "window_type"?,
//               "wm_class"?, "app_id"?, "title"?, "cmdline"?, "invoked_as"?, "require_wm_class"?}],
//    "allow": [{"id"?, "on"?, "window_type"?, "wm_class"?, "app_id"?, "title"?, "cmdline"?, "invoked_as"?}],
//    "extends_defaults"?: boolean}              (only meaningful in the user's override file, see mergeRules)
//
// * wm_class, app_id, title, cmdline, invoked_as are lists of regular expressions. Inside one list any entry may match;
//   every list present must match (AND). A rule or allow entry without any such list matches nothing.
// * Each expression is anchored (the whole value must match, `.*x.*` for "contains") and case-insensitive.
// * `window_type` lists Meta.WindowType names (NORMAL, DIALOG, MODAL_DIALOG, ...). Absent = any type.
// * `on` lists the events the entry applies to: "created" (default) or "not-responding".
// * `require_wm_class` makes a rule refuse windows without a class name, and demands a non-empty `wm_class`
//   list, so a title alone can never trigger it.
// * allow wins over rules; among rules the first match wins (an "ignore" rule shields later rules).
// * A rule whose regex does not compile, or that breaks any of the constraints above, is disabled alone and
//   listed in `problems`. A broken *allow* entry cannot be skipped silently (it may have been the thing that
//   protects a window), so `degraded` turns every "intercept" into "observe" until the document is fixed. That
//   includes an `allow` that is not a list and a `window_type` that names no Meta.WindowType.
// Never throws on bad input: a rules file edited by hand must not take the shell extension down.

export const ACTIONS = ['intercept', 'observe', 'ignore'];
export const SEVERITIES = ['info', 'warning', 'critical'];
export const EVENTS = ['created', 'not-responding'];
export const WINDOW_TYPES = [
    'NORMAL', 'DESKTOP', 'DOCK', 'DIALOG', 'MODAL_DIALOG', 'TOOLBAR', 'MENU', 'UTILITY', 'SPLASHSCREEN',
    'DROPDOWN_MENU', 'POPUP_MENU', 'TOOLTIP', 'NOTIFICATION', 'COMBO', 'DND', 'OVERRIDE_OTHER',
];

const CRITERIA = [
    ['wm_class', 'wmClass'],
    ['app_id', 'appId'],
    ['title', 'title'],
    ['cmdline', 'cmdline'],
    ['invoked_as', 'invokedAs'], // APPORT_INVOKED_AS of the client: apport-bug names itself there, the crash handler does not
];

const compiledSets = new WeakSet();
const compiledCache = new WeakMap();

const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);
// A container that is present but not a list becomes one entry that cannot compile, so it is reported (and, for
// `allow`, degrades the document) instead of vanishing without a trace.
const asList = value => (value === undefined ? [] : Array.isArray(value) ? value : [null]);

function compilePatterns(list, where, problems) {
    if (!Array.isArray(list) || list.length === 0) {
        problems.push(`${where}: must be a non-empty list of regular expressions`);
        return null;
    }
    const compiled = [];
    for (const source of list) {
        if (typeof source !== 'string') {
            problems.push(`${where}: ${JSON.stringify(source)} is not a string`);
            return null;
        }
        try {
            compiled.push(new RegExp(`^(?:${source})$`, 'is'));
        } catch (error) {
            problems.push(`${where}: invalid regular expression ${JSON.stringify(source)} (${error.message})`);
            return null;
        }
    }
    return compiled;
}

function compileStringSet(list, allowed, where, problems) {
    if (!Array.isArray(list) || list.length === 0 || !list.every(item => typeof item === 'string')) {
        problems.push(`${where}: must be a non-empty list of strings`);
        return null;
    }
    const set = new Set(allowed ? list.map(item => item.toLowerCase()) : list);
    if (allowed && ![...set].every(item => allowed.includes(item))) {
        problems.push(`${where}: only ${allowed.join(', ')} are known`);
        return null;
    }
    return set;
}

function compileCriteria(entry, where, problems) {
    const tests = [];
    for (const [key, fact] of CRITERIA) {
        if (!(key in entry))
            continue;
        const patterns = compilePatterns(entry[key], `${where}.${key}`, problems);
        if (patterns === null)
            return null;
        tests.push({fact, patterns});
    }
    if (tests.length === 0) {
        problems.push(`${where}: needs at least one of ${CRITERIA.map(([key]) => key).join(', ')}`);
        return null;
    }
    return tests;
}

function compileScope(entry, where, problems) {
    let events = new Set(['created']);
    if ('on' in entry) {
        events = compileStringSet(entry.on, EVENTS, `${where}.on`, problems);
        if (events === null)
            return null;
    }
    let windowTypes = null;
    if ('window_type' in entry) {
        windowTypes = compileStringSet(entry.window_type, null, `${where}.window_type`, problems);
        if (windowTypes === null)
            return null;
        windowTypes = new Set([...windowTypes].map(item => item.toUpperCase()));
        const unknown = [...windowTypes].filter(item => !WINDOW_TYPES.includes(item));
        if (unknown.length > 0) {
            problems.push(`${where}.window_type: unknown ${unknown.join(', ')} (known: ${WINDOW_TYPES.join(', ')})`);
            return null;
        }
    }
    return {events, windowTypes};
}

function compileEntry(entry, where, problems) {
    if (!isObject(entry)) {
        problems.push(`${where}: must be an object`);
        return null;
    }
    const scope = compileScope(entry, where, problems);
    const tests = scope && compileCriteria(entry, where, problems);
    if (!tests)
        return null;
    return {...scope, tests, requireWmClass: false};
}

function compileRule(rule, where, seenIds, problems) {
    const compiled = compileEntry(rule, where, problems);
    if (!compiled)
        return null;
    if (typeof rule.id !== 'string' || rule.id === '') {
        problems.push(`${where}: needs a non-empty string id`);
        return null;
    }
    if (seenIds.has(rule.id)) {
        problems.push(`${where}: duplicate rule id ${JSON.stringify(rule.id)}`);
        return null;
    }
    if (!ACTIONS.includes(rule.action)) {
        problems.push(`${where}.action: must be one of ${ACTIONS.join(', ')}`);
        return null;
    }
    const severity = rule.severity ?? (rule.action === 'intercept' ? 'warning' : 'info');
    if (!SEVERITIES.includes(severity)) {
        problems.push(`${where}.severity: must be one of ${SEVERITIES.join(', ')}`);
        return null;
    }
    if (rule.require_wm_class !== undefined && typeof rule.require_wm_class !== 'boolean') {
        problems.push(`${where}.require_wm_class: must be true or false`);
        return null;
    }
    if (rule.require_wm_class && !compiled.tests.some(test => test.fact === 'wmClass')) {
        problems.push(`${where}: require_wm_class needs a wm_class list`);
        return null;
    }
    seenIds.add(rule.id);
    return {...compiled, id: rule.id, action: rule.action, severity, requireWmClass: rule.require_wm_class === true};
}

function emptyRules(problems) {
    const rules = {rules: [], allow: [], problems, degraded: false};
    compiledSets.add(rules);
    return rules;
}

/**
 * Validates and compiles a rules document. Never throws.
 * @returns {{rules: object[], allow: object[], problems: string[], degraded: boolean}}
 */
export function compileRules(document) {
    const problems = [];
    if (!isObject(document) || document.version !== 1) {
        problems.push('document: must be an object with "version": 1');
        return emptyRules(problems);
    }
    const compiled = emptyRules(problems);
    if (document.user_unusable === true) {
        // a user file that exists but cannot be used may have held the allow entries that protected a window
        problems.push('user rules file: must be a JSON object with "version": 1; the shipped rules only observe until it is fixed');
        compiled.degraded = true;
    }
    const seenIds = new Set();
    for (const [index, rule] of asList(document.rules).entries()) {
        const entry = compileRule(rule, `rules[${index}]`, seenIds, problems);
        if (entry)
            compiled.rules.push(entry);
        else if (!isObject(rule) || rule.action === 'ignore')
            compiled.degraded = true; // what it was meant to shield is unknown, so stay on the safe side
    }
    for (const [index, allow] of asList(document.allow).entries()) {
        const entry = compileEntry(allow, `allow[${index}]`, problems);
        if (entry)
            compiled.allow.push(entry);
        else
            compiled.degraded = true;
    }
    return compiled;
}

function compiledFor(rules) {
    if (compiledSets.has(rules))
        return rules;
    if (!isObject(rules))
        return emptyRules(['document: must be an object']);
    let compiled = compiledCache.get(rules);
    if (!compiled) {
        compiled = compileRules(rules);
        compiledCache.set(rules, compiled);
    }
    return compiled;
}

/** The validation problems of a rules document, for the log (empty = fine). */
export function rulesProblems(rules) {
    return [...compiledFor(rules).problems];
}

/**
 * True when an entry that can EXEMPT a window looks at the application id, which a client may set after its title
 * and class: an allow entry, or an `ignore` rule (it shields the rules after it). Judged without the id, the window
 * could be closed by a later rule that the id would have shielded it from.
 */
export function usesAppId(rules) {
    const compiled = compiledFor(rules);
    const looksAtAppId = entry => entry.tests.some(test => test.fact === 'appId');
    return compiled.allow.some(looksAtAppId) || compiled.rules.some(rule => rule.action === 'ignore' && looksAtAppId(rule));
}

const text = value => (typeof value === 'string' ? value : '');

function normaliseFacts(facts) {
    const source = isObject(facts) ? facts : {};
    return {
        event: text(source.event) || 'created',
        wmClass: text(source.wmClass),
        appId: text(source.appId),
        title: text(source.title),
        // read on demand: the facts of a window compute these from /proc, and most windows never reach such a test
        get cmdline() {
            return text(source.cmdline);
        },
        get invokedAs() {
            return text(source.invokedAs);
        },
        windowType: text(source.windowType).toUpperCase(),
    };
}

function applies(entry, facts) {
    if (!entry.events.has(facts.event))
        return false;
    if (entry.windowTypes && !entry.windowTypes.has(facts.windowType))
        return false;
    if (entry.requireWmClass && facts.wmClass === '')
        return false;
    return entry.tests.every(({fact, patterns}) => patterns.some(pattern => pattern.test(facts[fact])));
}

/**
 * @param {{wmClass?: string, appId?: string, title?: string, pid?: number, windowType?: string,
 *          cmdline?: string, invokedAs?: string, event?: string}} facts  plain values read from the window
 * @param rules the parsed rules document (or the result of compileRules)
 * @returns {{rule: string, action: string, severity: string} | null}  null = leave the window alone
 */
export function matchWindow(facts, rules) {
    const compiled = compiledFor(rules);
    const normalised = normaliseFacts(facts);
    if (compiled.allow.some(entry => applies(entry, normalised)))
        return null;
    const rule = compiled.rules.find(entry => applies(entry, normalised));
    if (!rule)
        return null;
    const action = rule.action === 'intercept' && compiled.degraded ? 'observe' : rule.action;
    return {rule: rule.id, action, severity: rule.severity};
}

/**
 * The user's override file on top of the shipped defaults. The user's rules come first (first match wins), a
 * shipped rule with the same id is dropped (that is how one is replaced or, with action "ignore", switched
 * off), allow lists are concatenated. "extends_defaults": false makes the user's document stand alone.
 * Either side may be garbage: a missing user document yields the defaults untouched; one that exists but cannot be
 * used (not JSON, not an object, no "version": 1) yields the defaults marked `user_unusable`, which compileRules
 * turns into observe-only matching and a logged problem, because the entries it held may have exempted windows.
 */
export function mergeRules(defaults, user) {
    if (user === null || user === undefined)
        return defaults;
    if (!isObject(user) || user.version !== 1)
        return isObject(defaults) ? {...defaults, user_unusable: true} : {version: 1, rules: [], allow: [], user_unusable: true};
    if (user.extends_defaults === false || !isObject(defaults))
        return user;
    const userRules = asList(user.rules);
    const replaced = new Set(userRules.filter(isObject).map(rule => rule.id));
    const shipped = asList(defaults.rules);
    return {
        version: 1,
        rules: [...userRules, ...shipped.filter(rule => !(isObject(rule) && replaced.has(rule.id)))],
        allow: [...asList(user.allow), ...asList(defaults.allow)],
    };
}
