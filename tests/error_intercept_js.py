"""Runs the pure modules of the error-intercept shell extension under whichever JavaScript runtime is installed."""

import json
import shutil
import subprocess
from pathlib import Path

from ubuntu_tweaks.context import REPO_ROOT

EXTENSION = REPO_ROOT / "gnome-extensions/error-intercept@ubuntu-tweaks"
RUNNER = REPO_ROOT / "tests/error_intercept_runner.mjs"

# gjs first: it is the engine the Shell runs the extension on. bun and node run the same modules (they import
# nothing from gi:// or resource://) and keep the tests useful on a machine without GNOME.
RUNTIMES = (("gjs", ["gjs", "-m"]), ("bun", ["bun"]), ("node", ["node"]))


def runtime() -> list[str] | None:
    for binary, argv in RUNTIMES:
        if shutil.which(binary):
            return argv
    return None


def run_jobs(jobs: list[dict], argv: list[str] | None = None) -> list:
    """One JS process for all ``jobs``; returns one result per job, in order."""
    command = [*(argv or runtime() or []), str(RUNNER)]
    done = subprocess.run(
        command,
        input=json.dumps({"jobs": jobs}),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if done.returncode != 0:
        raise AssertionError(f"{command} exited {done.returncode}: {done.stderr.strip()}")
    return json.loads(done.stdout)["results"]


def call(module: str, fn: str, *args: object, argv: list[str] | None = None) -> object:
    return run_jobs([{"op": "call", "module": module, "fn": fn, "args": list(args)}], argv)[0]


def shipped_rules() -> dict:
    return json.loads((EXTENSION / "window-rules.json").read_text(encoding="utf-8"))


def extension_sources() -> list[Path]:
    return sorted(EXTENSION.glob("*.js"))
