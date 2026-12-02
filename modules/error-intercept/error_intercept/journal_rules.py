"""Pure journald rules for the `errors` topic: parse an entry, match it against rules, build the key.

No I/O except `load_ruleset` (reads two JSON files). Everything else is deterministic so the tests can
feed recorded journal lines. The follower, dedup, rate limit and publishing live in `journal_source`.

Schema (version 1), shipped in data/journal-rules.json, overridden per id by
$XDG_CONFIG_HOME/error-intercept/journal-rules.json:

    {"version": 1, "limits": {...}, "rules": [{id, enabled, match, kind, severity, key_template,
     dedup_window_s, text_template, source_template}], "ignore": [{id, enabled, match, reason}]}

`match` fields are ANDed; each is a list of regexes ORed (`re.search`): identifier, message, unit, comm,
transport, exe, plus a number `priority_max` (syslog priority, lower is worse). Named groups of the first
matching message regex become template variables. Rules are tried in file order; the first match wins.
`_EXE`, `_TRANSPORT` and `_CMDLINE` are filled in by journald from the kernel's view of the sending process,
and a process cannot change them (`_COMM` it can: `prctl(PR_SET_NAME)`), but `SYSLOG_IDENTIFIER` and the
message are client-controlled, so a rule that must not be forgeable matches `exe` or `transport` too.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

SCHEMA_VERSION = 1
SEVERITIES = ("info", "warning", "critical")
MAX_TEXT = 2048
MAX_MATCH_CHARS = 4096
MAX_ENTRY_CHARS = 16384  # a message is cut here on parse, before any regex sees it
MAX_KEY_MESSAGE = 160
MASK = "[masked]"
NESTED_ARGV_MARKERS = ("--headless", "--virtual-monitor", "--nested")
DEFAULT_LIMITS = {"rate_per_min": 30, "burst": 30, "max_collapse_states": 512}
_MATCH_LISTS = ("identifier", "message", "unit", "comm", "transport", "exe")

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_HOME = re.compile(r"/home/[^/\s\"']+")
_SECRET_PATTERNS = (
    (
        re.compile(r"(?i)\b(authorization)([\"']?\s*[:=]\s*)(?:\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\r\n]*)"),
        r"\1\2" + MASK,
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer " + MASK),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), MASK),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), MASK),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), MASK),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), MASK),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), MASK),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), MASK),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"), MASK),
    (
        re.compile(
            r"(?i)((?:token|secret|passw(?:or)?d|api[_-]?key|private[_-]?key)[\w-]*+)([\"']?\s*[=:]\s*)"
            r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\s,;}]+)"
        ),
        r"\1\2" + MASK,
    ),
    (re.compile(r"://[^/\s:@]+:[^/\s@]+@"), "://" + MASK + "@"),
)

_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_ADDR = re.compile(r"\b0[xX][0-9a-fA-F]+\b")
_HEX_RUN = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b")
_PID_BRACKET = re.compile(r"\[\d+\]")
_PATH_ID_SEGMENT = re.compile(r"(?<=/)(?=[^/\s]*(?:\d{3,}|[0-9a-f]{8,}))[^/\s\"']+")
_DIGITS = re.compile(r"\d+")
_SPACES = re.compile(r"\s+")
_TEMPLATE_VAR = re.compile(r"\{(\w+)(?:\|([^{}]*))?\}")


class RulesError(ValueError):
    """The shipped rules file is unusable (a bug, so the service refuses to start)."""


@dataclass(frozen=True)
class Entry:
    """The journal fields the rules look at, already decoded."""

    message: str
    identifier: str = ""
    comm: str = ""
    pid: Optional[int] = None
    priority: int = 6
    ts: float = 0.0
    unit: str = ""
    user_unit: str = ""
    cmdline: str = ""
    exe: str = ""
    transport: str = ""
    cursor: str = ""


@dataclass(frozen=True)
class Matcher:
    """One `match` object: ANDed fields, each a list of compiled regexes ORed."""

    patterns: dict[str, tuple[re.Pattern[str], ...]]
    priority_max: Optional[int] = None

    def search(self, entry: Entry, message: str) -> Optional[dict[str, str]]:
        """Return the named groups when the entry matches, else None."""
        if self.priority_max is not None and entry.priority > self.priority_max:
            return None
        values = {
            "identifier": entry.identifier,
            "message": message,
            "comm": entry.comm,
            "unit": entry.user_unit or entry.unit,
            "transport": entry.transport,
            "exe": entry.exe,
        }
        groups: dict[str, str] = {}
        for name, regexes in self.patterns.items():
            found = _first_hit(regexes, values[name])
            if found is None:
                return None
            groups.update(found)
        return groups


@dataclass(frozen=True)
class Rule:
    id: str
    enabled: bool
    matcher: Matcher
    kind: str
    severity: str
    key_template: str
    dedup_window_s: float
    text_template: str
    source_template: str


@dataclass(frozen=True)
class IgnoreRule:
    id: str
    enabled: bool
    matcher: Matcher
    reason: str


@dataclass(frozen=True)
class Match:
    rule: Optional[Rule]
    groups: dict[str, str]
    ignored_by: str = ""


@dataclass
class RuleSet:
    rules: list[Rule] = field(default_factory=list)
    ignores: list[IgnoreRule] = field(default_factory=list)
    limits: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_LIMITS))
    warnings: list[str] = field(default_factory=list)

    def match(self, entry: Entry) -> Optional[Match]:
        """First ignore hit, else first enabled rule hit, else None."""
        message = entry.message[:MAX_MATCH_CHARS]
        for ignore in self.ignores:
            if ignore.enabled and ignore.matcher.search(entry, message) is not None:
                return Match(None, {}, ignored_by=ignore.id)
        for rule in self.rules:
            if not rule.enabled:
                continue
            groups = rule.matcher.search(entry, message)
            if groups is not None:
                return Match(rule, groups)
        return None


def _first_hit(regexes: Iterable[re.Pattern[str]], text: str) -> Optional[dict[str, str]]:
    for regex in regexes:
        found = regex.search(text)
        if found is not None:
            return {k: v for k, v in found.groupdict().items() if v is not None}
    return None


def decode_message(value: Any) -> Optional[str]:
    """MESSAGE is a string, or a list of byte values when it is not valid UTF-8; null/missing means none."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        if not all(isinstance(b, int) and 0 <= b <= 255 for b in value):
            return None
        return bytes(value).decode("utf-8", errors="replace")
    return None


def _field(obj: dict[str, Any], name: str) -> str:
    value = obj.get(name)
    if isinstance(value, list):
        value = decode_message(value)
    return value if isinstance(value, str) else ""


def _int(value: Any, default: Optional[int]) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def parse_entry(obj: Any) -> Optional[Entry]:
    """Decode one `journalctl -o json` object; None when it has no usable MESSAGE."""
    if not isinstance(obj, dict):
        return None
    message = decode_message(obj.get("MESSAGE"))
    if message is None:
        return None
    usec = _int(obj.get("__REALTIME_TIMESTAMP"), 0) or 0
    return Entry(
        message=_CONTROL.sub("", message[:MAX_ENTRY_CHARS]),
        identifier=_field(obj, "SYSLOG_IDENTIFIER"),
        comm=_field(obj, "_COMM"),
        pid=_int(_field(obj, "_PID"), None),
        priority=_int(_field(obj, "PRIORITY"), 6) or 0,
        ts=usec / 1_000_000.0,
        unit=_field(obj, "_SYSTEMD_UNIT"),
        user_unit=_field(obj, "_SYSTEMD_USER_UNIT"),
        cmdline=_field(obj, "_CMDLINE"),
        exe=_field(obj, "_EXE"),
        transport=_field(obj, "_TRANSPORT"),
        cursor=_field(obj, "__CURSOR"),
    )


def mask_secrets(text: str) -> str:
    """Last line of defence: tokens, Authorization headers, `*_KEY=`/`password=` shapes, URL credentials."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def sanitize(text: str, limit: int = MAX_TEXT) -> str:
    """Mask secrets and home dirs, drop control bytes, cap at `limit` characters with a visible marker."""
    text = _HOME.sub("~", mask_secrets(_CONTROL.sub("", text)))
    if len(text) <= limit:
        return text
    dropped = len(text) - limit
    return text[:limit] + f"\n[truncated {dropped} chars]"


def normalise(message: str) -> str:
    """Signature of a message: first line with pids, addresses, ids and numbers stripped."""
    line = mask_secrets(message.split("\n", 1)[0])
    line = _UUID.sub("<uuid>", line)
    line = _HEX_ADDR.sub("0x", line)
    line = _PID_BRACKET.sub("[]", line)
    line = _PATH_ID_SEGMENT.sub("<id>", line)
    line = _HEX_RUN.sub("<hex>", line)
    line = _DIGITS.sub("N", line)
    return _SPACES.sub(" ", line).strip()[:MAX_KEY_MESSAGE]


def render(template: str, context: dict[str, str]) -> str:
    """Substitute `{name}` or `{name|fallback}` from context; unknown or empty names give the fallback (or
    nothing). No attribute access, no format specs."""

    def substitute(found: re.Match[str]) -> str:
        return context.get(found.group(1), "") or (found.group(2) or "")

    return _TEMPLATE_VAR.sub(substitute, template)


def has_nested_marker(cmdline: str) -> bool:
    """True when a command line is a nested/headless test shell (`--headless`, `--virtual-monitor`, `--nested`)."""
    return any(marker in cmdline for marker in NESTED_ARGV_MARKERS)


def _compile_matcher(raw: Any, where: str) -> Matcher:
    if not isinstance(raw, dict):
        raise RulesError(f"{where}: match must be an object")
    unknown = set(raw) - set(_MATCH_LISTS) - {"priority_max"}
    if unknown:
        raise RulesError(f"{where}: unknown match keys {sorted(unknown)}")
    patterns: dict[str, tuple[re.Pattern[str], ...]] = {}
    for name in _MATCH_LISTS:
        items = raw.get(name)
        if items is None:
            continue
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items) or not items:
            raise RulesError(f"{where}: match.{name} must be a non-empty list of regex strings")
        try:
            patterns[name] = tuple(re.compile(i) for i in items)
        except (re.error, OverflowError, RecursionError) as exc:
            raise RulesError(f"{where}: match.{name}: bad regex: {exc}") from exc
    priority_max = raw.get("priority_max")
    if priority_max is not None and (not isinstance(priority_max, int) or isinstance(priority_max, bool)):
        raise RulesError(f"{where}: priority_max must be an integer")
    if not patterns and priority_max is None:
        raise RulesError(f"{where}: match is empty (it would match every line)")
    return Matcher(patterns, priority_max)


def _flag(raw: dict[str, Any], where: str) -> bool:
    """`enabled` must be a real boolean: `"false"` is a truthy string and would switch a rule ON."""
    value = raw.get("enabled", True)
    if not isinstance(value, bool):
        raise RulesError(f"{where}: enabled must be true or false")
    return value


def _compile_rule(raw: dict[str, Any]) -> Rule:
    rid = raw.get("id")
    if not isinstance(rid, str) or not rid:
        raise RulesError("rule without id")
    where = f"rule {rid}"
    severity = raw.get("severity", "warning")
    if severity not in SEVERITIES:
        raise RulesError(f"{where}: severity must be one of {SEVERITIES}")
    window = raw.get("dedup_window_s", 60)
    if not isinstance(window, (int, float)) or isinstance(window, bool) or not math.isfinite(window) or window < 0:
        raise RulesError(f"{where}: dedup_window_s must be a finite number >= 0")
    return Rule(
        id=rid,
        enabled=_flag(raw, where),
        matcher=_compile_matcher(raw.get("match"), where),
        kind=str(raw.get("kind", "journal-error")),
        severity=severity,
        key_template=str(raw.get("key_template", "{rule}|{ident}|{msg}")),
        dedup_window_s=float(window),
        text_template=str(raw.get("text_template", "{ident}[{pid}]: {message}")),
        source_template=str(raw.get("source_template", "{ident}")),
    )


def _compile_ignore(raw: dict[str, Any]) -> IgnoreRule:
    rid = raw.get("id")
    if not isinstance(rid, str) or not rid:
        raise RulesError("ignore entry without id")
    return IgnoreRule(
        rid,
        _flag(raw, f"ignore {rid}"),
        _compile_matcher(raw.get("match"), f"ignore {rid}"),
        str(raw.get("reason", "")),
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RulesError(f"{path}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("version") != SCHEMA_VERSION:
        raise RulesError(f"{path}: expected an object with version {SCHEMA_VERSION}")
    return doc


def _object(raw: Any, where: str, required: bool = False) -> dict[str, Any]:
    """A JSON object; absent (null) counts as empty unless `required`."""
    if raw is None and not required:
        return {}
    if not isinstance(raw, dict):
        raise RulesError(f"{where} must be an object")
    return raw


def _object_list(raw: Any, where: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise RulesError(f"{where} must be a list of objects")
    return raw


def _merge_by_id(base: list[dict[str, Any]], override: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """User entries replace shipped ones field by field (`match` key by key); unknown ids are appended."""
    merged = [dict(item) for item in base]
    index = {item.get("id"): i for i, item in enumerate(merged)}
    for item in override:
        if not isinstance(item.get("id"), str):
            raise RulesError("user entry without a string id")
        slot = index.get(item["id"])
        if slot is None:
            index[item["id"]] = len(merged)
            merged.append(dict(item))
            continue
        combined = {**merged[slot], **{k: v for k, v in item.items() if k != "match"}}
        if "match" in item:
            combined["match"] = {
                **_object(merged[slot].get("match"), f"{item['id']}: match"),
                **_object(item["match"], f"{item['id']}: match", required=True),
            }
        merged[slot] = combined
    return merged


def _compile(doc: dict[str, Any], user: Optional[dict[str, Any]]) -> RuleSet:
    rules_raw = _object_list(doc.get("rules"), "rules")
    ignore_raw = _object_list(doc.get("ignore"), "ignore")
    limits = {**DEFAULT_LIMITS, **_object(doc.get("limits"), "limits")}
    if user is not None:
        rules_raw = _merge_by_id(rules_raw, _object_list(user.get("rules"), "user rules"))
        ignore_raw = _merge_by_id(ignore_raw, _object_list(user.get("ignore"), "user ignore"))
        limits.update(_object(user.get("limits"), "user limits"))
    bad = [k for k, v in limits.items() if k not in DEFAULT_LIMITS or not isinstance(v, int) or v <= 0]
    if bad:
        raise RulesError(f"limits: unknown or non-positive keys {sorted(bad)}")
    return RuleSet([_compile_rule(r) for r in rules_raw], [_compile_ignore(i) for i in ignore_raw], limits)


def _compile_safely(doc: dict[str, Any], user: Optional[dict[str, Any]]) -> RuleSet:
    """`_compile`, with any shape error the explicit checks missed reported as `RulesError`."""
    try:
        return _compile(doc, user)
    except RulesError:
        raise
    except (TypeError, ValueError, AttributeError, OverflowError, RecursionError, KeyError) as exc:
        raise RulesError(f"malformed rules ({type(exc).__name__}: {exc})") from exc


def load_ruleset(
    default_path: Path, user_path: Optional[Path] = None, warn: Callable[[str], None] = lambda message: None
) -> RuleSet:
    """Shipped rules plus the optional user override. A broken user file falls back to the shipped rules
    (and warns); a broken shipped file raises `RulesError`."""
    default = _read_json(default_path)
    if user_path is not None and user_path.exists():
        try:
            return _compile_safely(default, _read_json(user_path))
        except RulesError as exc:
            message = f"ignoring user rules, using shipped defaults: {exc}"
            warn(message)
            ruleset = _compile_safely(default, None)
            ruleset.warnings.append(message)
            return ruleset
    return _compile_safely(default, None)


INTERCEPT_RULES_FILE = "intercept-rules.json"


def load_nested_exempt(shipped: Path, user: Optional[Path]) -> tuple[bool, list[str]]:
    """The `nested_test_shell.exempt` switch of intercept-rules.json: (exempt, problems).

    Local reader of a file the module branch (apport path) owns: shipped file first, then the user override
    field by field (the user's value wins). Default OFF. A file that is not valid (not JSON, wrong version, `exempt`
    not a boolean, unknown `mode`) never switches it on: the switch is off and the problem is listed.
    """
    problems: list[str] = []
    merged: dict[str, Any] = {}
    for label, path in (("shipped rules", shipped), ("user rules", user)):
        if path is None:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"{label}: unreadable ({exc})")
            continue
        try:
            doc = json.loads(text)
        except ValueError as exc:
            problems.append(f"{label}: not valid JSON ({exc})")
            continue
        if not isinstance(doc, dict) or doc.get("version") != SCHEMA_VERSION:
            problems.append(f"{label}: must be an object with version {SCHEMA_VERSION}")
            continue
        section = doc.get("nested_test_shell", {})
        if not isinstance(section, dict):
            problems.append(f"{label}: nested_test_shell must be an object")
            continue
        bad = False
        if "exempt" in section and not isinstance(section["exempt"], bool):
            problems.append(f"{label}: nested_test_shell.exempt must be true or false, got {section['exempt']!r}")
            bad = True
        if "mode" in section and section["mode"] != "drop":
            problems.append(f"{label}: nested_test_shell.mode must be 'drop', got {section['mode']!r}")
            bad = True
        merged.update(section)
        if bad:
            merged["exempt"] = False
    return merged.get("exempt") is True, problems
