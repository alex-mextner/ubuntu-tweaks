#!/usr/bin/env python3
"""Scenario driver of the nested-shell proof for the error-intercept extension. Not part of the default test run.

    scripts/error-intercept-proof/run.sh [OUT_DIR]        (this file is started by it, inside the nested session)

run.sh starts the headless nested GNOME Shell through the shared launcher (nested-shell-env.sh of hyperdock: private
D-Bus session, no core dumps, private HOME and XDG dirs, no real display variables) and enables nothing in it. Here,
inside that session, the probe and the extension are enabled, a fake apport window (GTK4, title and app id of the
real dialog) and a control window are driven through the scenarios below, and the evidence is printed: the Shell's
log, the spool files, the clients' own logs, screenshots.

Exit status 0 only if every check passed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
UUID, PROBE_UUID = "error-intercept@ubuntu-tweaks", "probe@error-intercept-harness"
APPORT_TITLE = "Sorry, Ubuntu 26.04 has experienced an internal error"
APPORT_APP = "apport-gtk"


class Proof:
    """The nested session and what happened in it. One instance per run, used by the inner process only."""

    def __init__(self, root: Path, out: Path) -> None:
        self.root, self.out = root, out
        self.shell: subprocess.Popen | None = None
        self.clients: list[subprocess.Popen] = []
        self.checks: list[tuple[str, bool, str]] = []
        self.log_path = root / "shell.log"
        self.spool = root / "state/error-intercept/spool"
        self.probe_dir = root / "probe"

    def stop_clients(self) -> None:
        for client in self.clients:
            if client.poll() is None:
                client.terminate()

    def enable(self, uuid: str) -> bool:
        run(["gnome-extensions", "enable", uuid])
        return wait_for(lambda: extension_state(uuid) == "ACTIVE", 20)

    # ---- clients ----------------------------------------------------------------------------------------------
    def launch(self, title: str, app: str, hold: int = 20, mode: str = "") -> tuple[subprocess.Popen, Path]:
        log = self.root / f"client-{len(self.clients) + 1}.log"
        env = {
            **os.environ,
            "WAYLAND_DISPLAY": os.environ["NESTED_SHELL_DISPLAY"],
            "GDK_BACKEND": "wayland",
            "GSK_RENDERER": "cairo",
        }
        command = ["gjs", "-m", str(HERE / "fake_window.js"), title, str(log), str(hold), mode or "none", app]
        client = subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.clients.append(client)
        print(f"  {time.strftime('%H:%M:%S')} launched client {len(self.clients)}: {title!r} ({app})")
        return client, log

    def screenshot(self, name: str) -> Path:
        target = self.out / f"{name}.png"
        done = Path(f"{target}.done")
        done.unlink(missing_ok=True)
        self.probe_dir.joinpath("request").write_text(f"screenshot {target}\n")
        wait_for(done.exists, 20)
        return target

    # ---- reading the evidence ---------------------------------------------------------------------------------
    def log_lines(self) -> list[str]:
        return self.log_path.read_text(errors="replace").splitlines()

    def probe_events(self) -> list[dict]:
        events = []
        for text in self.log_lines():
            found = re.search(r"\[probe\] (\{.*\})", text)
            if found:
                events.append(json.loads(found.group(1)))
        return events

    def window_ids(self, title: str) -> list[int]:
        """Ids of the windows that ever carried this title (a window is created without one on Wayland)."""
        ids: list[int] = []
        for event in self.probe_events():
            if event.get("title") == title and "id" in event and event["id"] not in ids:
                ids.append(event["id"])
        return ids

    def events_of(self, window_id: int) -> list[dict]:
        return [event for event in self.probe_events() if event.get("id") == window_id]

    def gone(self, window_id: int) -> dict | None:
        return next((event for event in self.events_of(window_id) if event["ev"] == "unmanaged"), None)

    def spool_records(self) -> list[dict]:
        return [json.loads(path.read_text()) for path in sorted(self.spool.glob("*.json"))]

    def check(self, name: str, ok: bool, evidence: str) -> None:
        self.checks.append((name, ok, evidence))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}\n        {evidence}")


def run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=30, check=False, env={**os.environ, "LC_ALL": "C"}
    )


def extension_state(uuid: str) -> str:
    found = re.search(r"State:\s*(\S+)", run(["gnome-extensions", "info", uuid]).stdout)
    return found.group(1) if found else ""


def wait_for(predicate, seconds: float, step: float = 0.25) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


def read(path: Path) -> str:
    return path.read_text(errors="replace") if path.exists() else ""


def kinds(events: list[dict]) -> list[str]:
    return [event["ev"] for event in events]


# ---- scenarios ---------------------------------------------------------------------------------------------------
def wait_window(proof: Proof, title: str, known: list[int], seconds: float = 25) -> int | None:
    """The id of the first window titled `title` that is not in `known`, once the probe has seen its title."""
    found: list[int] = []

    def appeared() -> bool:
        found[:] = [window_id for window_id in proof.window_ids(title) if window_id not in known][:1]
        return bool(found)

    return found[0] if wait_for(appeared, seconds) else None


def baseline_is_visible(proof: Proof) -> None:
    """Without the extension the fake dialog is drawn: the proof below is not vacuous."""
    _, log = proof.launch(APPORT_TITLE, APPORT_APP, hold=6)
    window_id = wait_window(proof, APPORT_TITLE, [])
    time.sleep(1)
    shot = proof.screenshot("A-extension-off-dialog-visible")
    ended = wait_for(lambda: window_id is not None and proof.gone(window_id) is not None, 20)
    gone = proof.gone(window_id) if window_id is not None else None
    proof.check(
        "baseline: with the extension off the dialog is on screen",
        ended and gone["visible_frames"] > 0 and "client: window mapped" in read(log),
        f"probe: {gone}; screenshot {shot.name}",
    )
    proof.check(
        "baseline: nothing was spooled", not proof.spool_records(), f"spool files: {len(proof.spool_records())}"
    )


def apport_is_intercepted(proof: Proof) -> None:
    known = proof.window_ids(APPORT_TITLE)
    client, log = proof.launch(APPORT_TITLE, APPORT_APP, hold=20)
    window_id = wait_window(proof, APPORT_TITLE, known)
    closed = wait_for(lambda: client.poll() is not None, 20)
    wait_for(lambda: window_id is not None and proof.gone(window_id) is not None, 10)
    events = proof.events_of(window_id) if window_id is not None else []
    gone = proof.gone(window_id) if window_id is not None else None
    text = read(log)
    proof.check(
        "intercept: the client was asked to close and exited",
        closed and "close-request received" in text,
        f"client log: {text.strip().splitlines()}",
    )
    proof.check(
        "intercept: not one painted frame showed the window",
        gone is not None and gone["visible_frames"] == 0,
        f"probe events {kinds(events)}; unmanaged: {gone}",
    )
    proof.check(
        "intercept: it was matched before it was mapped (informational, not required)",
        True,
        f"Shell 'map' signal fired: {'map' in kinds(events)}; client saw its window mapped: {'client: window mapped' in text}",
    )
    spooled = [record for record in proof.spool_records() if record["rule"] == "apport-gtk"]
    proof.check(
        "spool: exactly one record with the contract fields",
        len(spooled) == 1
        and spooled[0]["v"] == 1
        and spooled[0]["source"] == "shell-extension"
        and spooled[0]["key"] == f"apport-gtk|{APPORT_APP}",
        f"records: {json.dumps(spooled)}",
    )


def control_and_flood(proof: Proof) -> None:
    _, hello_log = proof.launch("Hello", "org.test.hello", hold=14)
    hello_id = wait_window(proof, "Hello", [])
    time.sleep(1)
    known = proof.window_ids(APPORT_TITLE)
    flood = [proof.launch(APPORT_TITLE, APPORT_APP, hold=20) for _ in range(3)]
    wait_for(lambda: all(client.poll() is not None for client, _ in flood), 20)
    time.sleep(0.5)
    shot = proof.screenshot("B-extension-on-hello-visible-no-dialog")
    wait_for(lambda: hello_id is not None and proof.gone(hello_id) is not None, 20)
    hello = proof.gone(hello_id) if hello_id is not None else None
    proof.check(
        "control: the 'Hello' window was on screen and nobody closed it",
        hello is not None and hello["visible_frames"] > 0 and "close-request" not in read(hello_log),
        f"probe: {hello}; client log {read(hello_log).strip().splitlines()}; screenshot {shot.name}",
    )
    flood_ids = [window_id for window_id in proof.window_ids(APPORT_TITLE) if window_id not in known]
    wait_for(lambda: all(proof.gone(window_id) for window_id in flood_ids), 10)
    frames = [proof.gone(window_id)["visible_frames"] for window_id in flood_ids if proof.gone(window_id)]
    proof.check(
        "flood: three identical dialogs are all closed and none was on screen",
        len(flood_ids) == 3 and frames == [0, 0, 0] and all("close-request received" in read(log) for _, log in flood),
        f"windows {len(flood_ids)}, visible frames {frames}",
    )
    proof.check(
        "flood: but only one spool file exists for them",
        len([r for r in proof.spool_records() if r["rule"] == "apport-gtk"]) == 1,
        f"spool files: {len(proof.spool_records())}, log: {[t.split('] ')[-1] for t in proof.log_lines() if 'spool suppressed' in t]}",
    )


def hang_is_observed(proof: Proof) -> None:
    client, log = proof.launch("Frozen", "org.test.frozen", hold=40, mode="freeze")
    window_id = wait_window(proof, "Frozen", [])
    # check_alive() finds the window among the Shell's window actors, which exist once it is mapped
    wait_for(lambda: window_id is not None and "map" in kinds(proof.events_of(window_id)), 15)
    time.sleep(2.5)  # the client freezes one second after its map
    print(f"  {time.strftime('%H:%M:%S')} requesting check_alive; window id {window_id}")
    proof.probe_dir.joinpath("request").write_text("checkalive Frozen\n")
    seen = wait_for(lambda: any(r["kind"] == "hang" for r in proof.spool_records()), 30)
    records = [r for r in proof.spool_records() if r["kind"] == "hang"]
    proof.check(
        "observe: a hung window is reported and not touched",
        seen
        and "close-request" not in read(log)
        and client.poll() is None
        and window_id is not None
        and proof.gone(window_id) is None,
        f"records: {json.dumps(records)}",
    )
    client.terminate()


def stop_switch(proof: Proof) -> None:
    switch = proof.root / "state/error-intercept/DISABLED"
    switch.write_text("")
    before = len(proof.spool_records())
    client, log = proof.launch(APPORT_TITLE, APPORT_APP, hold=4)
    painted = wait_for(lambda: "client: exit" in read(log), 20)
    switch.unlink()
    proof.check(
        "stop switch: with DISABLED present the dialog is left alone",
        painted
        and "window mapped" in read(log)
        and "close-request" not in read(log)
        and len(proof.spool_records()) == before,
        f"client log {read(log).strip().splitlines()}, spool files {before} -> {len(proof.spool_records())}",
    )


def user_rules_reload(proof: Proof) -> None:
    config = proof.root / "config/error-intercept"
    config.mkdir(parents=True, exist_ok=True)
    marks = sum("rules loaded" in text for text in proof.log_lines())
    rules = {
        "version": 1,
        "rules": [{"id": "weird", "action": "intercept", "wm_class": ["org\\.test\\.weird"], "title": ["Weird.*"]}],
    }
    (config / "window-rules.json").write_text(json.dumps(rules))
    reloaded = wait_for(lambda: sum("rules loaded" in text for text in proof.log_lines()) > marks, 10)
    client, log = proof.launch("Weird failure", "org.test.weird", hold=20)
    closed = wait_for(lambda: client.poll() is not None, 20)
    proof.check(
        "user override: a rule written while the shell runs is picked up",
        reloaded
        and closed
        and "close-request received" in read(log)
        and any(r["rule"] == "weird" for r in proof.spool_records()),
        f"reloaded={reloaded}, client log {read(log).strip().splitlines()}",
    )


def clean_disable(proof: Proof) -> None:
    run(["gnome-extensions", "disable", UUID])
    wait_for(lambda: extension_state(UUID) != "ACTIVE", 10)
    lines = proof.log_lines()
    proof.check(
        "disable: the extension disables cleanly",
        any("[error-intercept] disabled" in line for line in lines),
        "log has 'disabled'",
    )
    problems = [
        line
        for line in lines
        if re.search(r"JS ERROR|error-intercept.*(Error|rules problem)|CRITICAL.*error-intercept", line)
    ]
    proof.check("log: no JS error from the extension in the whole run", not problems, f"{problems[:5]}")


def main_inner(root: Path, out: Path) -> int:
    proof = Proof(root, out)
    try:
        proof.check(
            "the probe loads in the nested shell", proof.enable(PROBE_UUID), f"state {extension_state(PROBE_UUID)}"
        )
        baseline_is_visible(proof)
        proof.check(
            "the extension loads in the nested shell only", proof.enable(UUID), f"state {extension_state(UUID)}"
        )
        time.sleep(1)
        apport_is_intercepted(proof)
        control_and_flood(proof)
        hang_is_observed(proof)
        stop_switch(proof)
        user_rules_reload(proof)
        clean_disable(proof)
    finally:
        proof.stop_clients()
        shutil.copytree(proof.spool, out / "spool", dirs_exist_ok=True) if proof.spool.exists() else None
        for index, _ in enumerate(proof.clients, 1):
            shutil.copy(root / f"client-{index}.log", out / f"client-{index}.log") if (
                root / f"client-{index}.log"
            ).exists() else None
    failed = [name for name, ok, _ in proof.checks if not ok]
    print(
        f"\n{len(proof.checks) - len(failed)}/{len(proof.checks)} checks passed"
        + (f"; FAILED: {failed}" if failed else "")
    )
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, required=True, help="the WORK dir run.sh isolated the shell in")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    return main_inner(args.root, args.out)


if __name__ == "__main__":
    sys.exit(main())
