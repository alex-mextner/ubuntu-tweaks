"""The checks of ``scripts/nested-hot-reload.sh``, run inside its private session against the nested Shell.

Never run this by hand: the launcher script gives it a private session bus, private HOME/XDG dirs and a Shell that
reads and writes nothing of the real desktop; run on the real bus it would reload the real extensions.

Stages (each prints ``PASS`` or exits 1 with the reason):

1. discovery: a new extension directory is unknown to the Shell until ``Scan``; then it is loaded and enabled, and
   its ``enable()`` ran the first version of the code;
2. reload: the code (the module and one it imports), the schema (a new key) and the stylesheet are changed on disk; the
   engine's own ``sync`` sees the extension stale and reloads it, and the NEW version runs, in the order
   disable(old) then enable(new), without a Shell restart (same Shell pid), and a second ``sync`` has nothing to do;
3. a broken edit is reported as ``FAILED`` with the Shell's message and the next good edit recovers;
4. cycles: ``CYCLES`` reloads of each of the five real extensions; the Shell lives, no new error in the log, and
   the count of live signal handlers and of actors after the last reload equals the one after the first.

Environment: ``SCENARIO_REPO``, ``SCENARIO_DATA`` (the Shell's XDG_DATA_HOME), ``SCENARIO_LOG`` (the Shell's log),
``SCENARIO_SHELL_PID``, ``SCENARIO_OUT`` (results JSON), ``SCENARIO_CYCLES`` (default 20), ``SCENARIO_REAL``
(comma list of the extensions to cycle).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

if not os.environ.get("NESTED_SHELL_INNER") or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
    sys.exit(
        "refused: run this through scripts/nested-hot-reload.sh (private session bus), never against the real session"
    )
BUS = os.environ["DBUS_SESSION_BUS_ADDRESS"]  # the private bus the launcher verified
REPO = Path(os.environ["SCENARIO_REPO"])
sys.path.insert(0, str(REPO))

from ubuntu_tweaks import hot_reload  # noqa: E402
from ubuntu_tweaks.hot_reload import HostUnavailable, Status  # noqa: E402

DATA = Path(os.environ["SCENARIO_DATA"])
EXTENSIONS = DATA / "gnome-shell/extensions"
LOG = Path(os.environ["SCENARIO_LOG"])
SHELL_PID = int(os.environ["SCENARIO_SHELL_PID"])
OUT = Path(os.environ["SCENARIO_OUT"])
CYCLES = int(os.environ.get("SCENARIO_CYCLES", "20"))
WARM_UP = 5 if CYCLES > 5 else 1  # lazily built Shell parts (the app grid) are one-time costs, not growth
REAL = [item for item in os.environ.get("SCENARIO_REAL", "").split(",") if item]
PROBE = "reload-probe@ubuntu-tweaks.test"
# a line in the Shell's log that is a problem; every cycle must add none of these
PROBLEM = re.compile(
    r"JS ERROR|JS WARNING|CRITICAL|\bWARNING\b|Extension [^ ]+ (?:error|failed)|Failed to|Gjs-WARNING|"
    r"TypeError|ReferenceError|SyntaxError|is not a function|is not defined|already registered|"
    r"unhandled|Unhandled|Error:",
)

results: dict[str, object] = {}


def fail(message: str) -> None:
    print(f"FAIL: {message}", flush=True)
    results["failure"] = message
    OUT.write_text(json.dumps(results, indent=2), encoding="utf-8")
    sys.exit(1)


def expect(condition: bool, message: str) -> None:
    if not condition:
        fail(message)


MAX_LOG_BYTES = 64 * 1024 * 1024  # a log this big is a runaway loop in the Shell, not a log to scan


def log_lines() -> list[str]:
    if LOG.stat().st_size > MAX_LOG_BYTES:
        fail(f"the Shell log grew past {MAX_LOG_BYTES // 2**20} MiB: a runaway error loop (see the head of {LOG})")
    return LOG.read_text(encoding="utf-8", errors="replace").splitlines()


def wait_log(pattern: str, after: int, seconds: float = 20.0) -> list[str]:
    regex = re.compile(pattern)
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = [line for line in log_lines()[after:] if regex.search(line)]
        if found:
            return found
        time.sleep(0.2)
    fail(f"the Shell log never showed /{pattern}/ within {seconds:.0f}s (after line {after})")
    return []


def normalized(line: str) -> str:
    """A log line without what differs between two identical events: pid, time stamp, object address."""
    line = re.sub(r"^\(gnome-shell:\d+\): ", "", line)
    line = re.sub(r"\d\d:\d\d:\d\d\.\d+", "T", line)
    return re.sub(r"0x[0-9a-f]+", "0x", line)


def problems_since(start: int) -> dict[str, int]:
    found: dict[str, int] = {}
    for line in log_lines()[start:]:
        if PROBLEM.search(line):
            found[normalized(line)] = found.get(normalized(line), 0) + 1
    return found


def stock_toggle(uuid: str) -> None:
    """What a user does in the Extensions app: off, then on; the Shell's own path, no hot reload."""
    for action in ("disable", "enable"):
        done = subprocess.run(["gnome-extensions", action, uuid], capture_output=True, text=True, check=False)
        expect(done.returncode == 0, f"gnome-extensions {action} {uuid}: {done.stderr.strip()}")
        deadline = time.monotonic() + 30
        wanted = "ACTIVE" if action == "enable" else "INACTIVE"
        while time.monotonic() < deadline:
            info = subprocess.run(
                ["gnome-extensions", "info", uuid],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, "LC_ALL": "C"},
            ).stdout
            if re.search(rf"State:\s*{wanted}", info):
                break
            time.sleep(0.2)
        else:
            fail(f"{uuid} did not reach {wanted} after gnome-extensions {action}")


def rss_mib() -> float:
    """The Shell's resident memory: every reload keeps one more copy of the extension's code, and this is the price."""
    for line in Path(f"/proc/{SHELL_PID}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return round(int(line.split()[1]) / 1024, 1)
    return 0.0


def shell_alive() -> bool:
    return Path(f"/proc/{SHELL_PID}").exists() and "State:\tZ" not in Path(f"/proc/{SHELL_PID}/status").read_text()


def gsettings(*arguments: str) -> str:
    done = subprocess.run(["gsettings", *arguments], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        fail(f"gsettings {' '.join(arguments)}: {done.stderr.strip()}")
    return done.stdout.strip()


def enabled_list() -> list[str]:
    text = gsettings("get", "org.gnome.shell", "enabled-extensions")
    return re.findall(r"'([^']+)'", text)


def enable_in_settings(uuid: str) -> None:
    names = enabled_list()
    if uuid not in names:
        gsettings("set", "org.gnome.shell", "enabled-extensions", str(names + [uuid]))


def wait_host() -> hot_reload.BusHost:
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        try:
            host = hot_reload.BusHost(BUS)
            host.scan()
            return host
        except HostUnavailable:
            time.sleep(0.5)
    fail("the hot-reload host never appeared on the private bus")
    raise AssertionError


# Handlers the Shell puts on objects that stand for the outside world, which the nested Shell reaches through the
# machine's real system bus (nearby Bluetooth devices come and go on their own): not an extension's doing.
OUTSIDE_WORLD = ("GnomeBluetooth_",)
# An extension whose own disable() leaves handlers behind, shown by the Shell's plain off/on as well as by a reload:
# the scenario then requires only that a reload leaks no more than the off/on does. Each has a ticket.
KNOWN_LEAKS: dict[str, str] = {
    "gsconnect@andyholmes.github.io": "https://github.com/alex-mextner/ubuntu-tweaks/issues/217",
    # fixed by the dock's own release (the Shell's popup-menu retention worked around in the dock); the pinned dock of
    # an older checkout still has it. Remove the entry once the pin carries the fix.
    "hyperdock@alex-mextner.github.com": "https://github.com/alex-mextner/hyperdock/issues/107",
}


def counters() -> dict[str, object]:
    raw = raw_counters()
    by_type = {key: count for key, count in raw["byType"].items() if not key.startswith(OUTSIDE_WORLD)}
    return {"listeners": sum(by_type.values()), "actors": raw["actors"], "byType": by_type}


def raw_counters() -> dict[str, object]:
    done = subprocess.run(
        [
            "gdbus",
            "call",
            "--address",
            BUS,
            "--timeout",
            "60",
            "--dest",
            "org.ubuntu_tweaks.test.Counters",
            "--object-path",
            "/org/ubuntu_tweaks/test/Counters",
            "--method",
            "org.ubuntu_tweaks.test.Counters.Counters",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        fail(f"Counters(): {done.stderr.strip()}")
    match = re.search(r"'(\{.*\})'", done.stdout)
    expect(match is not None, f"unreadable Counters() answer: {done.stdout!r}")
    assert match is not None
    return json.loads(match.group(1).replace("\\'", "'"))


def settled_counters(seconds: float = 90.0) -> dict[str, object]:
    """Counters once two readings two seconds apart agree: an extension that was just (re)enabled animates and
    builds actors for a while, and a reading in the middle of that is not a leak."""
    deadline = time.monotonic() + seconds
    previous = counters()
    equal = 0
    while time.monotonic() < deadline:
        time.sleep(2.0)
        current = counters()
        if (current["listeners"], current["actors"]) == (previous["listeners"], previous["actors"]):
            equal += 1
            if equal >= 3:
                return current
            continue
        equal = 0
        growth = sorted(
            ((current["byType"].get(key, 0) - previous["byType"].get(key, 0), key) for key in current["byType"]),
            reverse=True,
        )[:6]
        print(
            f"  not settled: {previous['listeners']}/{previous['actors']} -> {current['listeners']}/{current['actors']} {growth}",
            flush=True,
        )
        previous = current
    fail(
        f"the listener and actor counts never settled within {seconds:.0f}s: {previous['listeners']}/{previous['actors']}"
    )
    raise AssertionError


def write_probe(
    version: int,
    *,
    syntax_error: bool = False,
    throw_in_enable: bool = False,
    shell_version: str = "50",
    drop_description: bool = False,
) -> None:
    # the code lives outside the extensions directory and is linked in, as `apply` links a module's checkout
    directory = DATA / "probe-source" / PROBE
    (directory / "schemas").mkdir(parents=True, exist_ok=True)
    if not (EXTENSIONS / PROBE).is_symlink():
        (EXTENSIONS / PROBE).symlink_to(directory)
    (directory / "metadata.json").write_text(
        json.dumps(
            {
                "uuid": PROBE,
                "name": "Reload probe",
                **({} if drop_description else {"description": "Test fixture for the hot-reload scenario"}),
                "shell-version": [shell_version],
                "settings-schema": "org.gnome.shell.extensions.hotreloadprobe",
                "version": version,
            }
        ),
        encoding="utf-8",
    )
    extra = '<key name="added" type="i"><default>7</default></key>' if version >= 2 else ""
    (directory / "schemas/org.gnome.shell.extensions.hotreloadprobe.gschema.xml").write_text(
        '<schemalist><schema id="org.gnome.shell.extensions.hotreloadprobe" '
        'path="/org/gnome/shell/extensions/hotreloadprobe/">'
        f'<key name="answer" type="i"><default>{version}</default></key>{extra}</schema></schemalist>',
        encoding="utf-8",
    )
    subprocess.run(["glib-compile-schemas", str(directory / "schemas")], check=True)
    red, green = (255, 0) if version < 2 else (0, 255)
    (directory / "stylesheet.css").write_text(
        f".hot-reload-probe {{ color: rgb({red}, {green}, 0); }}\n", encoding="utf-8"
    )
    (directory / "lib.js").write_text(
        "import GObject from 'gi://GObject';\n"
        "import St from 'gi://St';\n"
        f"export const MARK = 'v{version}';\n"
        "export const ProbeLabel = GObject.registerClass(\n"
        "class HotReloadProbeLabel extends St.Label {});\n",
        encoding="utf-8",
    )
    body = "export default class {{{" if syntax_error else EXTENSION_JS
    if throw_in_enable:
        body = body.replace(
            "        const settings = this.getSettings();",
            "        throw new Error('probe enable() failed on purpose');\n        const settings = this.getSettings();",
        )
    (directory / "extension.js").write_text(body, encoding="utf-8")


EXTENSION_JS = """import GLib from 'gi://GLib';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {MARK, ProbeLabel} from './lib.js';

export default class Probe extends Extension {
    enable() {
        const settings = this.getSettings();
        const keys = settings.settings_schema.list_keys().join(',');
        this._label = new ProbeLabel({text: 'probe', style_class: 'hot-reload-probe'});
        Main.uiGroup.add_child(this._label);
        console.log(`HOTRELOAD-PROBE ${MARK} enable answer=${settings.get_int('answer')} keys=${keys}`);
        this._timeout = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 400, () => {
            const color = this._label.get_theme_node().get_foreground_color();
            console.log(`HOTRELOAD-PROBE ${MARK} color=${color.red},${color.green},${color.blue}`);
            this._timeout = 0;
            return GLib.SOURCE_REMOVE;
        });
    }

    disable() {
        console.log(`HOTRELOAD-PROBE ${MARK} disable`);
        if (this._timeout)
            GLib.source_remove(this._timeout);
        this._timeout = 0;
        this._label?.destroy();
        this._label = null;
    }
}
"""


def stage_discovery(host: hot_reload.BusHost) -> None:
    write_probe(1)
    expect(not host.state(PROBE).known, "the Shell knew the new directory before any Scan (it should not)")
    before = len(log_lines())
    enable_in_settings(PROBE)  # the dconf list is edited by `apply` before the Scan, as in the real flow
    time.sleep(1.0)
    expect(not host.state(PROBE).known, "the Shell loaded an extension directory it was never told about")
    # the engine's own path: the Shell does not know the directory, so sync asks the host to Scan it
    result = hot_reload.sync([PROBE], code_changed=True, opener=lambda: host)
    expect(
        [(o.uuid, o.status) for o in result.outcomes] == [(PROBE, Status.LOADED)],
        f"sync did not load the new directory: {result}",
    )
    report = result
    wait_log(r"HOTRELOAD-PROBE v1 enable answer=1 keys=answer\b", before)
    info = host.state(PROBE)
    expect(info.state == "ACTIVE" and not info.stale, f"after Scan the probe is {info}")
    results["discovery"] = {"loaded": [o.uuid for o in report.outcomes], "state": info.state}
    print("PASS discovery: sync found the new directory by Scan and enable() ran v1", flush=True)


def stage_reload(host: hot_reload.BusHost) -> None:
    pid = SHELL_PID
    # CSS is applied to the theme node; the first version must have been red
    wait_log(r"HOTRELOAD-PROBE v1 color=255,0,0", 0)
    time.sleep(1.1)  # ctime granularity: the edit must be newer than the load
    before = len(log_lines())
    write_probe(2)
    info = host.state(PROBE)
    expect(info.stale, f"a changed extension was not reported stale: {info}")
    result = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect(
        [(outcome.uuid, outcome.status) for outcome in result.outcomes] == [(PROBE, Status.RELOADED)],
        f"sync did not reload the stale probe: {result}",
    )
    lines = wait_log(r"HOTRELOAD-PROBE v2 enable", before)
    window = [line for line in log_lines()[before:] if "HOTRELOAD-PROBE" in line]
    disable_at = (
        next(index for index, line in enumerate(window) if "v1 disable" in line)
        if any("v1 disable" in line for line in window)
        else -1
    )
    enable_at = next(index for index, line in enumerate(window) if "v2 enable" in line)
    expect(0 <= disable_at < enable_at, f"v1 was not disabled before v2 was enabled: {window}")
    keys = re.search(r"keys=(\S+)", lines[0])
    expect(
        "answer=2" in lines[0] and keys is not None and set(keys.group(1).split(",")) == {"answer", "added"},
        f"the schema change was not read: {lines[0]}",
    )
    wait_log(r"HOTRELOAD-PROBE v2 color=0,255,0", before)
    expect(shell_alive() and Path(f"/proc/{pid}").exists(), "the Shell is gone")
    again = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect(
        [outcome.status for outcome in again.outcomes] == [Status.CURRENT],
        f"a second sync still found work: {again}",
    )
    results["reload"] = {"window": window, "render": hot_reload.render(result)}
    print("PASS reload: new code, schema key and stylesheet are live; same Shell pid; second sync idle", flush=True)
    print("\n".join(hot_reload.render(result)), flush=True)


def stage_broken_edit(host: hot_reload.BusHost) -> None:
    time.sleep(1.1)
    before = len(log_lines())
    write_probe(3, syntax_error=True)
    result = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect(result.failed, f"a syntax error was not reported as a failure: {result}")
    print("PASS broken edit reported:", result.outcomes[0].detail.splitlines()[0][:120], flush=True)
    time.sleep(1.1)
    write_probe(4)
    result = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect([o.status for o in result.outcomes] == [Status.RELOADED], f"the fix did not recover: {result}")
    wait_log(r"HOTRELOAD-PROBE v4 enable", before)
    results["broken_edit"] = "reported and recovered"
    print("PASS recovery: the fixed code runs after the broken one", flush=True)


def stage_stuck_in_error(host: hot_reload.BusHost) -> None:
    """An enabled extension the Shell holds in ERROR (its enable() threw) is reloaded by the next sync, though nothing
    changed on disk: the Shell's own disable/enable would skip it for good (the live dock was in this state)."""
    time.sleep(1.1)
    write_probe(5, throw_in_enable=True)
    result = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect(result.failed, f"an enable() that throws was not reported as a failure: {result}")
    expect(host.state(PROBE).state == "ERROR", "the probe is not in the ERROR state the stage needs")
    # nothing changed on disk: only the ERROR state asks for another try, which fails the same way
    retry = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect(retry.failed, f"an extension left in ERROR was not tried again: {retry}")
    time.sleep(1.1)
    write_probe(6)
    before = len(log_lines())
    result = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect([o.status for o in result.outcomes] == [Status.RELOADED], f"the ERROR extension was not recovered: {result}")
    wait_log(r"HOTRELOAD-PROBE v6 enable", before)
    again = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect(
        [o.status for o in again.outcomes] == [Status.CURRENT],
        f"a recovered extension is still being reloaded: {again}",
    )
    results["stuck_in_error"] = "reported, then recovered by the next sync"
    print("PASS ERROR state: reported as a failure, recovered by the next sync", flush=True)


def stage_history(host: hot_reload.BusHost) -> None:
    """The module cache is keyed by the real path, so what an extension went through decides which path may load it:
    after an out-of-date state, or a reload that failed to create the new object, the fixed code must still be the NEW
    code, never the one cached from the first load."""
    time.sleep(1.1)
    write_probe(7, shell_version="51")  # out of date for this Shell
    result = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect(
        result.failed and host.state(PROBE).state == "OUT_OF_DATE",
        f"an out-of-date extension was not a failure: {result}",
    )
    again = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect(again.failed, f"an out-of-date extension stopped being reported on the next run: {again}")
    time.sleep(1.1)
    write_probe(8)  # fixed, with new code
    before = len(log_lines())
    result = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect([o.status for o in result.outcomes] == [Status.RELOADED], f"the fixed extension was not reloaded: {result}")
    wait_log(r"HOTRELOAD-PROBE v8 enable", before)  # v8, not the v1..v6 the first loads cached
    time.sleep(1.1)
    write_probe(9, drop_description=True)  # the Shell refuses to create the object: the extension is lost to it
    result = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect(result.failed, f"a metadata.json the Shell refuses was not a failure: {result}")
    expect(not host.state(PROBE).known, "the extension should be unknown to the Shell after the failed re-create")
    time.sleep(1.1)
    write_probe(10)
    before = len(log_lines())
    result = hot_reload.sync([PROBE], code_changed=False, opener=lambda: host)
    expect([o.status for o in result.outcomes] == [Status.LOADED], f"the lost extension was not loaded again: {result}")
    wait_log(r"HOTRELOAD-PROBE v10 enable", before)  # the new code, not the cached one
    results["history"] = "out-of-date then fixed, and failed re-create then fixed, both run the new code"
    print("PASS history: out-of-date and failed re-create, then fixed, run the NEW code", flush=True)


def stage_queue_survives_a_host_toggle(host: hot_reload.BusHost) -> None:
    """The order probe is enabled BEFORE the host, so reloading it makes the Shell disable and enable the host in the
    middle of the reload (the rebase). Calls that arrive during that must still wait for the reload instead of running
    beside it: they may only ever see the extension ACTIVE."""
    import threading

    order = "order-probe@hot-reload.test"
    path = EXTENSIONS / order / "extension.js"
    # the Shell enables extensions in the order of the directory listing at login, which is not ours to choose: turn the
    # host off and on again so that it is certainly the last one enabled, i.e. AFTER the order probe
    names = enabled_list()
    gsettings(
        "set", "org.gnome.shell", "enabled-extensions", str([name for name in names if name != hot_reload.HOST_UUID])
    )
    time.sleep(2.0)
    gsettings(
        "set",
        "org.gnome.shell",
        "enabled-extensions",
        str([*(n for n in names if n != hot_reload.HOST_UUID), hot_reload.HOST_UUID]),
    )
    deadline = time.monotonic() + 30
    while True:
        try:
            host.protocol()
            break
        except HostUnavailable:
            expect(time.monotonic() < deadline, "the host did not come back after being switched off and on")
            time.sleep(0.3)
    expect(host.state(order).state == "ACTIVE", f"the order probe is not active: {host.state(order)}")
    time.sleep(1.1)
    path.write_text(path.read_text().replace("// version: 0", "// version: 1"), encoding="utf-8")
    before = len(log_lines())
    outcome: list[object] = []
    seen: list[str] = []
    done = threading.Event()

    def reload_it() -> None:
        try:
            outcome.append(host.reload(order))
        finally:
            done.set()

    worker = threading.Thread(target=reload_it)
    worker.start()
    gaps = 0
    while not done.is_set():
        try:
            seen.append(host.state(order).state)
        except HostUnavailable:
            gaps += 1  # the host is switched off for a moment by the rebase: nothing to ask, and nothing queued
            time.sleep(0.05)
    worker.join(60)
    expect(not worker.is_alive(), "the reload never finished")
    window = [line for line in log_lines()[before:] if "HOTRELOAD-HOST" in line]
    expect(
        any("disable" in line for line in window) and any("enable" in line for line in window),
        f"the Shell did not toggle the host during the reload, so this stage proves nothing: {window}",
    )
    expect(
        set(seen) <= {"ACTIVE"},
        f"a State call ran beside the reload and saw the half-loaded extension: {sorted(set(seen))}",
    )
    expect(host.state(order).state == "ACTIVE", "the order probe is not active after the reload")
    results["queue"] = (
        f"{len(seen)} State calls during a reload that toggled the host, all ACTIVE ({gaps} while it was off)"
    )
    print(
        f"PASS queue: {len(seen)} calls during a reload that toggled the host waited for it ({gaps} found it off)",
        flush=True,
    )


def stage_first_import_failed(host: hot_reload.BusHost) -> None:
    """An extension whose FIRST import threw leaves its modules cached under the real path: the fixed code, with a
    changed library, must run as the new code and not as the cached half."""
    time.sleep(1.1)
    probe = EXTENSIONS / "first-import@hot-reload.test"
    directory = DATA / "first-import-source" / probe.name
    directory.mkdir(parents=True, exist_ok=True)
    probe.symlink_to(directory)
    (directory / "metadata.json").write_text(
        json.dumps(
            {
                "uuid": probe.name,
                "name": "First import",
                "description": "Test fixture for the hot-reload scenario",
                "shell-version": ["50"],
            }
        ),
        encoding="utf-8",
    )
    lib = "export const MARK = 'lib-%s';\n"
    main = (
        "import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';\n"
        "import {MARK} from './lib.js';\n"
        "import './broken.js';\n"
        "export default class P extends Extension {\n"
        "  enable() { console.log(`HOTRELOAD-FIRST ${MARK} enable`); }\n"
        "  disable() {}\n}\n"
    )
    (directory / "lib.js").write_text(lib % "one", encoding="utf-8")
    (directory / "broken.js").write_text("export default {{{", encoding="utf-8")
    (directory / "extension.js").write_text(main, encoding="utf-8")
    enable_in_settings(probe.name)
    result = hot_reload.sync([probe.name], code_changed=True, opener=lambda: host)
    expect(result.failed, f"an extension whose first import throws was not a failure: {result}")
    time.sleep(1.1)
    (directory / "broken.js").write_text("export const fine = 1;\n", encoding="utf-8")
    (directory / "lib.js").write_text(lib % "two", encoding="utf-8")
    before = len(log_lines())
    result = hot_reload.sync([probe.name], code_changed=False, opener=lambda: host)
    expect([o.status for o in result.outcomes] == [Status.RELOADED], f"the fixed extension was not reloaded: {result}")
    wait_log(r"HOTRELOAD-FIRST lib-two enable", before)  # the new library, not the cached lib-one
    results["first_import"] = "fixed after a failed first import, runs the new library"
    print("PASS first import: a fixed extension runs the NEW code after its first import threw", flush=True)


def stage_cycles(host: hot_reload.BusHost) -> None:
    summary: dict[str, object] = {}
    for uuid in REAL:
        info = host.state(uuid)
        expect(info.known and info.state == "ACTIVE", f"{uuid} is not ACTIVE before the cycles: {info}")
    # what a plain login-time load logs (the dock re-parents the overview's dash on a fresh enable): not the reload's doing
    login_kinds = {line for line in problems_since(0) if "reload-probe" not in line}
    sample_at = sorted({WARM_UP, (WARM_UP + CYCLES) // 2, CYCLES})
    for uuid in REAL:
        # the control: the Shell's own off/on of the same extension, which has no hot reload in it
        control_start = len(log_lines())
        control_series = {}
        for cycle in range(1, CYCLES + 1):
            stock_toggle(uuid)
            if cycle in sample_at:
                control_series[cycle] = settled_counters()
        control = problems_since(control_start)
        start_line = len(log_lines())
        series = {}
        rss_before = rss_mib()
        started = time.monotonic()
        for cycle in range(1, CYCLES + 1):
            report = host.reload(uuid)
            expect(
                report.after.state == "ACTIVE",
                f"{uuid} cycle {cycle}: state {report.after.state}: {report.after.failure}",
            )
            if cycle in sample_at:
                series[cycle] = settled_counters()
        seconds = time.monotonic() - started
        time.sleep(1.0)
        reload_problems = problems_since(start_line)
        generation = host.state(uuid).generation
        expect(shell_alive(), f"the Shell died during the cycles of {uuid}")
        first, last = series[sample_at[0]], series[sample_at[-1]]
        reload_growth = last["listeners"] - first["listeners"]
        control_growth = control_series[sample_at[-1]]["listeners"] - control_series[sample_at[0]]["listeners"]
        new_kinds = [line for line in reload_problems if line not in control and line not in login_kinds]
        entry = {
            "cycles": CYCLES,
            "seconds": round(seconds, 1),
            "generation": generation,
            "reload_listeners_actors": {cycle: [v["listeners"], v["actors"]] for cycle, v in series.items()},
            "stock_toggle_listeners_actors": {
                cycle: [v["listeners"], v["actors"]] for cycle, v in control_series.items()
            },
            "shell_rss_mib_before_after": [rss_before, rss_mib()],
            "problem_lines_stock_toggle": sum(control.values()),
            "problem_lines_reload": sum(reload_problems.values()),
            "problem_kinds_only_in_reload": new_kinds,
        }
        grown = {
            key: last["byType"].get(key, 0) - first["byType"].get(key, 0)
            for key in set(last["byType"]) | set(first["byType"])
            if last["byType"].get(key, 0) != first["byType"].get(key, 0)
        }
        entry["listener_growth_by_type"] = grown
        if uuid in KNOWN_LEAKS:
            entry["known_leak_of_the_extension_itself"] = KNOWN_LEAKS[uuid]
        summary[uuid] = entry
        print(f"{uuid}: {json.dumps(entry)}", flush=True)
        expect(last["actors"] == first["actors"], f"{uuid}: actors grew {first['actors']} -> {last['actors']}")
        expect(
            uuid in KNOWN_LEAKS or reload_growth <= max(control_growth, 0),  # the off/on series can also fall
            f"{uuid}: reloads leak more handlers ({reload_growth}) than the Shell's own off/on ({control_growth})",
        )
        expect(
            reload_growth == 0 or uuid in KNOWN_LEAKS,
            f"{uuid}: signal handlers grew {first['listeners']} -> {last['listeners']}: {grown}",
        )
        expect(
            not new_kinds,
            f"{uuid}: the reloads logged what neither a login-time load nor the stock off/on logs: {new_kinds[:3]}",
        )
    results["cycles"] = summary
    print(f"PASS cycles: {CYCLES} reloads of each of {len(REAL)} extensions, no growth, clean log", flush=True)


def main() -> None:
    host = wait_host()
    results["pid"] = SHELL_PID
    stage_discovery(host)
    stage_reload(host)
    stage_broken_edit(host)
    stage_stuck_in_error(host)
    stage_history(host)
    stage_queue_survives_a_host_toggle(host)
    stage_first_import_failed(host)
    if REAL:
        stage_cycles(host)
    OUT.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print("SCENARIO: PASS", flush=True)


main()
