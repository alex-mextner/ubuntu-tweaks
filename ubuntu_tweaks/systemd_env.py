"""Parse ``systemctl --user show-environment``: ``NAME=value`` lines, a value systemd quotes decoded.

Accessed via: ``graphical_env`` (the display variables of ``finish``) and ``env_guard.manager_problems`` (the
``env-check`` of the autoheal unit).

Assumptions: systemd writes a value with a space or a special character as ``$'...'`` with C escapes (a path like
``/home/me/My Session/Xauthority``); anything else is taken as it is. Lines are split on ``\\n`` only, not
``splitlines()``: U+2028 and the like are valid inside a path.
Public API: ``parse_show_environment(text) -> dict[str, str]``.
"""

from __future__ import annotations

import os
import re

_ESCAPE = re.compile(rb"\\(x[0-9a-fA-F]{2}|[0-7]{1,3}|.)", re.DOTALL)
_SIMPLE_ESCAPES = {b"a": b"\a", b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"v": b"\v"}


def _unescape(match: re.Match[bytes]) -> bytes:
    code = match.group(1)
    if code[:1] == b"x":
        return bytes([int(code[1:], 16)])
    if code[:1].isdigit():
        return bytes([int(code, 8) & 0xFF])
    return _SIMPLE_ESCAPES.get(code, code)  # \\ \' \" and any other escaped character stand for themselves


def _unquote(value: str) -> str:
    """What systemd wrote as a shell word: a value with a space or a special character comes as ``$'...'`` with C
    escapes (a path like ``/home/me/My Session/Xauthority``); anything else is taken as it is."""
    if len(value) < 3 or not (value.startswith("$'") and value.endswith("'")):
        return value
    return os.fsdecode(_ESCAPE.sub(_unescape, os.fsencode(value[2:-1])))


def parse_show_environment(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in text.split("\n"):
        name, separator, value = line.partition("=")
        if separator and value:
            found[name] = _unquote(value)
    return found
