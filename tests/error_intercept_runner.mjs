// Runs the pure modules of the error-intercept shell extension for tests/test_error_intercept_window_rules.py.
// Reads {"jobs": [...]} as JSON on stdin and prints {"results": [...]} on stdout, under gjs, bun or node alike
// (the modules it loads import nothing from gi:// or resource://, so no shell is needed).
//
//   {"op": "call", "module": "matcher", "fn": "matchWindow", "args": [...]}  -> the function's return value
//   {"op": "gate", "steps": [[signature, nowMs], ...]}                        -> SpoolGate.admit() of each step
import * as matcher from '../gnome-extensions/error-intercept@ubuntu-tweaks/matcher.js';
import * as spoolPolicy from '../gnome-extensions/error-intercept@ubuntu-tweaks/spoolPolicy.js';

const modules = {matcher, spoolPolicy};

async function readStdin() {
    if (typeof process !== 'undefined' && process.versions?.node || typeof Bun !== 'undefined') {
        const {readFileSync} = await import('node:fs');
        return readFileSync(0, 'utf8');
    }
    const {default: Gio} = await import('gi://Gio');
    const [, bytes] = Gio.File.new_for_path('/dev/stdin').load_contents(null);
    return new TextDecoder().decode(bytes);
}

function runJob(job) {
    if (job.op === 'gate') {
        const gate = new spoolPolicy.SpoolGate();
        const lastToken = new Map();
        return job.steps.map(([signature, nowMs, release]) => {
            if (release === 'release') {
                gate.release(signature, lastToken.get(signature));
                return {ok: true, released: true};
            }
            const verdict = gate.admit(signature, nowMs);
            if (verdict.ok)
                lastToken.set(signature, verdict.token);
            return verdict;
        });
    }
    if (job.op === 'gate-tokens') {
        const gate = new spoolPolicy.SpoolGate();
        const tokens = new Map();
        return job.steps.map(step => {
            if (step[0] === 'admit') {
                const verdict = gate.admit(step[1], step[2]);
                if (verdict.ok)
                    tokens.set(step[3], verdict.token);
                return {ok: verdict.ok, reason: verdict.reason};
            }
            gate.release(step[1], tokens.get(step[2]));
            return {ok: true, released: true};
        });
    }
    const result = modules[job.module][job.fn](...job.args);
    return result === undefined ? null : result;
}

const out = text => (typeof print === 'function' ? print(text) : console.log(text));
const {jobs} = JSON.parse(await readStdin());
out(JSON.stringify({results: jobs.map(runJob)}));
