"""Severity, kind and dedup key of a crash report.

Accessed via: ``apport_source`` after ``sanitize``; the tests.

Rules, first match wins:

1. a crash of the desktop itself (gnome-shell, mutter, Xwayland, gnome-session, gdm): ``critical``;
2. any other crash, and every report that has only an ``UnreportableReason`` or a package problem: ``warning``.

The key is ``<executable>|<signal>|<top frame function>``: no pid, no address, no time, so that the library's
dedup folds the same crash into one event. A nested test shell (gnome-shell or mutter with ``--headless``, ``--virtual-monitor`` or ``--nested`` as a whole
argument of ProcCmdline) is NOT downgraded: it keeps the severity above, gets the tag ``nested-test-shell`` (context for
the agent only) and ``|nested`` appended to the key, so its event never absorbs a crash of the real session shell.
Dropping nested shells to the audit log is the optional ``nested_test_shell.exempt`` rule (``rules.py``), applied by
``apport_source``, not here.

Public API: ``Classification(kind, severity, source, key, signal, function, tags, nested)`` and
``classify(fields) -> Classification`` (the PARSED fields: routing must not depend on how much the sanitizer clips); ``NESTED_FLAGS``, ``NESTED_CAPABLE``, ``DESKTOP_PROCESSES``.
"""

from __future__ import annotations

import os
import re
import signal as signal_module
from dataclasses import dataclass

from error_intercept.crash_report import first_function
from error_intercept.sanitize import clean_line

NESTED_FLAGS = ("--headless", "--virtual-monitor", "--nested")
NESTED_CAPABLE = frozenset({"gnome-shell", "mutter"})
NESTED_TAG = "nested-test-shell"
DESKTOP_PROCESSES = frozenset(
    {"gnome-shell", "mutter", "Xwayland", "gnome-session-binary", "gdm-wayland-session", "gdm"}
)
KINDS = {"Crash": "crash", "Package": "package-problem", "KernelCrash": "kernel-crash", "KernelOops": "kernel-crash"}
FIELD_LIMIT = 200
_ADDRESS = re.compile(r"0x[0-9a-fA-F]+")


@dataclass(frozen=True)
class Classification:
    kind: str
    severity: str
    source: str
    key: str
    signal: str
    function: str
    tags: tuple[str, ...]
    nested: bool


def signal_name(fields: dict[str, str]) -> str:
    named = fields.get("SignalName", "").strip()
    if named:
        return named
    number = fields.get("Signal", "").strip()
    if number.isdigit():
        try:
            return signal_module.Signals(int(number)).name
        except ValueError:
            return f"SIG{number}"
    return number or "none"


def arguments(cmdline: str) -> list[str]:
    """ProcCmdline as an argument list, decoded the way apport wrote it: the arguments are joined with spaces and only
    a backslash and a space inside one are escaped with a backslash (``session\\ --nested`` is ONE argument). Quotes
    are ordinary characters there, so this is not shell parsing."""
    words: list[str] = []
    word: list[str] = []
    escaped = False
    for char in cmdline:
        if escaped:
            word.append(char if char in "\\ " else "\\" + char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char.isspace():
            if word:
                words.append("".join(word))
                word = []
        else:
            word.append(char)
    if escaped:
        word.append("\\")
    if word:
        words.append("".join(word))
    return words


def is_nested(exe: str, cmdline: str) -> bool:
    """A test instance of the shell: only a shell takes these flags (``firefox --headless`` is a real crash)."""
    if exe not in NESTED_CAPABLE:
        return False
    return any(token == flag or token.startswith(flag + "=") for token in arguments(cmdline) for flag in NESTED_FLAGS)


def executable(fields: dict[str, str]) -> str:
    path = fields.get("ExecutablePath", "").strip()
    return os.path.basename(path) if path else "unknown"


def _safe(value: str) -> str:
    return clean_line(value, FIELD_LIMIT)


def classify(fields: dict[str, str]) -> Classification:
    exe = executable(fields)
    name = signal_name(fields)
    function = _ADDRESS.sub("", first_function(fields.get("StacktraceTop", ""))).strip() or "unknown"
    nested = is_nested(exe, fields.get("ProcCmdline", ""))
    crashed = name != "none"
    if crashed and exe in DESKTOP_PROCESSES:
        severity = "critical"
    else:
        severity = "warning"
    tags = tuple(tag for tag in (NESTED_TAG if nested else "", *fields.get("Tags", "").split()) if tag)
    kind = KINDS.get(fields.get("ProblemType", ""), "report")
    key = f"{exe}|{name}|{function}" + ("|nested" if nested else "")
    # routing above used the parsed values; what is serialized (event, audit log, dedup key) is masked like any field
    return Classification(
        kind,
        severity,
        _safe(exe),
        _safe(key),
        _safe(name),
        _safe(function),
        tuple(_safe(tag) for tag in tags),
        nested,
    )
