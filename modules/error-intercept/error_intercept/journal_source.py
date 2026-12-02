"""Journald source for the `errors` topic: follow the journal, match rules, publish collapsed events.

`main(publish, ...)` is the whole program (`error-intercept journal`). `publish(event: dict) -> str` is the
seam owned by the module (it wraps `agent-sub publish`); every other collaborator (process runner, clock,
sleep, environment) is injectable, so the tests need no journalctl, no real time and no network.

Flow: two `journalctl -f -o json` followers (the user journal and the kernel ring) feed one queue; a single
consumer thread parses, matches (`journal_rules`), routes (or, when the owner exempts them, drops) nested test shells, collapses repeats,
rate-limits, and publishes with retry. See docs/specs/error-intercept-journal.md.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any, Callable, Iterable, Iterator, Optional

from error_intercept import journal_rules as jr

TOPIC = "errors"
MAX_LINE = 1 << 18  # 256 KiB: a message is cut to 16 KiB on parse, JSON escaping at most sextuples it
QUEUE_LINES = 200  # 200 lines x MAX_LINE stays far below the unit's MemoryMax
OUTPUT_FIELDS = (
    "MESSAGE,PRIORITY,SYSLOG_IDENTIFIER,_COMM,_EXE,_PID,_CMDLINE,_SYSTEMD_UNIT,_SYSTEMD_USER_UNIT,_TRANSPORT"
)
CRITICAL_RESERVE = 5  # bucket tokens only critical events may use
RETRY_BATCH = 5  # failed events retried per tick
RETRY_BATCH_FORCED = 20  # ... and at shutdown
RETRY_INTERVAL = 5.0  # seconds between retry batches
RESEED_INTERVAL = 5.0  # seconds between re-reads of the journal's shell pids
_CURSOR_FIELD = re.compile(rb'"__CURSOR"\s*:\s*"([^"\\]*)"')
STREAMS = (("user", ("--user",)), ("kernel", ("-k",)))
SESSION_SHELL_UNIT_PREFIX = "org.gnome.Shell@"
TAG_NESTED = "nested-test-shell"
TAG_FOREIGN = "not-session-shell"
TAG_UNVERIFIED = "shell-pid-unverified"
SEVERITY_RANK = {name: rank for rank, name in enumerate(jr.SEVERITIES)}

Publish = Callable[[dict], str]
Runner = Callable[[list], Any]


def popen_runner(argv: list) -> subprocess.Popen:
    """Default process runner: journalctl with a binary stdout pipe; stderr goes to our own (the journal)."""
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=1 << 16)


class Paths:
    """XDG locations of the module (state: cursor, DISABLED; config: user rules; data: shipped rules)."""

    def __init__(self, env: dict) -> None:
        home = Path(env.get("HOME") or os.path.expanduser("~"))
        state = Path(env.get("XDG_STATE_HOME") or home / ".local" / "state")
        config = Path(env.get("XDG_CONFIG_HOME") or home / ".config")
        self.state_dir = state / "error-intercept"
        self.config_dir = config / "error-intercept"
        data = env.get("ERROR_INTERCEPT_DATA_DIR")
        self.data_dir = Path(data) if data else Path(__file__).resolve().parent.parent / "data"
        self.cursor = self.state_dir / "journal.cursor"
        self.disabled = self.state_dir / "DISABLED"
        self.default_intercept = self.data_dir / jr.INTERCEPT_RULES_FILE
        self.user_intercept = self.config_dir / jr.INTERCEPT_RULES_FILE
        self.default_rules = self.data_dir / "journal-rules.json"
        self.user_rules = self.config_dir / "journal-rules.json"


class Backoff:
    """Exponential restart delay: 1, 2, 4 ... capped; a run that lasted `healthy_after` resets it."""

    def __init__(self, base: float = 1.0, cap: float = 60.0, healthy_after: float = 30.0) -> None:
        self.base, self.cap, self.healthy_after = base, cap, healthy_after
        self._next = base

    def delay(self, ran_for: float) -> float:
        if ran_for >= self.healthy_after:
            self._next = self.base
        delay = self._next
        self._next = min(self.cap, self._next * 2)
        return delay


class TokenBucket:
    """`burst` tokens, refilled at `per_minute`/60 per second. The caller supplies the time."""

    def __init__(self, per_minute: int, burst: int) -> None:
        self.rate = per_minute / 60.0
        self.burst = float(burst)
        self.tokens = float(burst)
        self.last: Optional[float] = None

    def _refill(self, now: float) -> None:
        if self.last is not None and now > self.last:
            self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now if self.last is None else max(self.last, now)

    def has_token(self, now: float) -> bool:
        self._refill(now)
        return self.tokens >= 1.0

    def take(self, now: float, reserve: float = 0.0) -> bool:
        """Take one token, but only while at least `reserve` tokens would remain."""
        self._refill(now)
        if self.tokens < 1.0 + reserve:
            return False
        self.tokens -= 1.0
        return True

    def configure(self, per_minute: int, burst: int) -> None:
        self.rate = per_minute / 60.0
        self.burst = float(burst)
        self.tokens = min(self.tokens, self.burst)


class CursorStore:
    """Per-stream journal cursors in one JSON file, written atomically and at most once a second
    unless forced (an event was just published, so a restart must not replay it).

    Followers (reader threads) drop a rejected cursor while the consumer thread advances and flushes, so
    every access goes through one lock. A write that fails (disk full, read-only) is counted and retried on
    the next flush instead of stopping the source."""

    def __init__(self, path: Optional[Path], clock: Callable[[], float]) -> None:
        self.path, self.clock = path, clock
        self.values: dict = {}
        self.dirty = False
        self.last_write = float("-inf")
        self.write_failures = 0
        self._lock = threading.RLock()
        if path is not None:
            self.values = self._load(path)

    @staticmethod
    def _load(path: Path) -> dict:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        values = doc.get("cursors") if isinstance(doc, dict) else None
        if not isinstance(values, dict):
            return {}
        return {k: v for k, v in values.items() if isinstance(k, str) and isinstance(v, str) and v}

    def get(self, stream: str) -> str:
        with self._lock:
            return self.values.get(stream, "")

    def set(self, stream: str, cursor: str) -> None:
        with self._lock:
            if self.values.get(stream, "") == cursor:
                return
            if cursor:
                self.values[stream] = cursor
            else:
                self.values.pop(stream, None)
            self.dirty = True

    def flush(self, force: bool = False) -> None:
        with self._lock:
            if self.path is None or not self.dirty:
                return
            now = self.clock()
            if not force and now - self.last_write < 1.0:
                return
            try:
                self._write()
            except OSError:
                self.write_failures += 1
                return
            self.dirty = False
            self.last_write = now

    def _write(self) -> None:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps({"v": 1, "cursors": self.values}), encoding="utf-8")
        os.replace(tmp, self.path)


class StopSwitch:
    """The `DISABLED` file: while it exists nothing is published (the source keeps following)."""

    def __init__(self, path: Optional[Path], clock: Callable[[], float]) -> None:
        self.path, self.clock = path, clock
        self._checked = float("-inf")
        self._active = False

    def active(self) -> bool:
        if self.path is None:
            return False
        now = self.clock()
        if now - self._checked >= 1.0 or now < self._checked:
            self._active = self.path.exists()
            self._checked = now
        return self._active


class RulesSource:
    """The current rule set; `reload_if_changed` picks up edits of the user file without a restart."""

    def __init__(
        self,
        paths: Paths,
        log: Callable[[str], None],
        default_path: Optional[Path] = None,
        user_path: Optional[Path] = None,
    ) -> None:
        self.default = default_path or paths.default_rules
        self.user = user_path if user_path is not None else paths.user_rules
        self.log = log
        self.ruleset = jr.load_ruleset(self.default, self.user, log)
        self.intercept = (paths.default_intercept, paths.user_intercept)
        self.nested_exempt = False
        self._load_intercept()
        self._stamp = self._stat()

    def _load_intercept(self) -> None:
        """The nested-shell switch lives in the module's intercept-rules.json; an invalid file means OFF."""
        self.nested_exempt, problems = jr.load_nested_exempt(*self.intercept)
        for problem in problems:
            self.log(f"intercept rules: {problem}; nested-shell exemption stays off")

    def _stat(self) -> tuple:
        stamp = []
        for path in (self.default, self.user, *self.intercept):
            try:
                info = path.stat()
                stamp.append((info.st_mtime_ns, info.st_size))
            except OSError:
                stamp.append(None)
        return tuple(stamp)

    def reload_if_changed(self) -> bool:
        stamp = self._stat()
        if stamp == self._stamp:
            return False
        self._stamp = stamp
        self._load_intercept()
        try:
            fresh = jr.load_ruleset(self.default, self.user, self.log)
        except jr.RulesError as exc:
            self.log(f"rules reload failed, keeping the previous rules: {exc}")
            return False
        if fresh.warnings:  # the user file is broken right now (maybe mid-edit): do not fall back to defaults
            self.log("rules reload failed, keeping the previous rules")
            return False
        self.ruleset = fresh
        self.log("rules reloaded")
        return True


class ShellPids:
    """Which gnome-shell pids are the session shell and which are nested test shells.

    The kernel `segfault at` line has only a pid; a crashed process has no /proc entry, so the answer
    comes from what the journal said about that pid earlier (`_CMDLINE`, `org.gnome.Shell@*` unit).
    """

    LIMIT = 2048

    def __init__(self, proc_cmdline: Callable[[int], Optional[str]]) -> None:
        self.proc_cmdline = proc_cmdline
        self.seen: "collections.OrderedDict[int, str]" = collections.OrderedDict()
        self.reseed: Optional[Callable[[], None]] = None
        self._last_reseed = float("-inf")

    def observe(self, entry: jr.Entry) -> None:
        if entry.pid is None or entry.transport == "kernel":
            return
        if not entry.exe.endswith("/gnome-shell"):
            return  # a headless Chrome or a recycled pid must not occupy (or poison) the table
        nested = jr.has_nested_marker(entry.cmdline)
        session = entry.exe.endswith("/gnome-shell") and entry.user_unit.startswith(SESSION_SHELL_UNIT_PREFIX)
        if not (nested or session):
            return
        self.seen[entry.pid] = "nested" if nested else "session"
        self.seen.move_to_end(entry.pid)
        while len(self.seen) > self.LIMIT:
            self.seen.popitem(last=False)

    def has_session(self) -> bool:
        return "session" in self.seen.values()

    def refresh(self, now: float) -> bool:
        """Re-read the journal's gnome-shell lines (at most every 30 s); True if it ran."""
        if self.reseed is None or now - self._last_reseed < RESEED_INTERVAL:
            return False
        self._last_reseed = now
        self.reseed()
        return True

    def classify(self, pid: int) -> str:
        """ "nested", "session" or "" (never seen)."""
        known = self.seen.get(pid)
        if known:
            return known
        cmdline = self.proc_cmdline(pid)
        if cmdline is not None and jr.has_nested_marker(cmdline):
            return "nested"
        return ""


def read_proc_cmdline(pid: int) -> Optional[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return raw.replace(b"\0", b" ").decode("utf-8", errors="replace")


class Collapser:
    """Repeats of one key inside its window are counted, then reported by ONE summary event.

    The first occurrence is published at once (a crash must not wait for the window to close). Windows are
    per (severity, key, tags): a nested shell's repeats never fold into the session shell's; an `info` event never folds into a `critical`
    window, nor the other way round.
    """

    def __init__(self, max_states: int) -> None:
        self.max_states = max_states
        self.open: "collections.OrderedDict[tuple, dict]" = collections.OrderedDict()
        self.flushed: list = []

    @staticmethod
    def _slot(event: dict) -> tuple:
        return (event["severity"], event["key"], tuple(event["data"]["tags"]))

    def admit(self, event: dict, window: float, now: float) -> bool:
        """True: publish this event (first of its slot). False: counted into the open window."""
        slot = self._slot(event)
        state = self.open.get(slot)
        if state is not None:
            if now - state["first"] < state["window"]:
                state["suppressed"] += 1
                return False
            self.flushed.extend(self._summaries([slot]))  # expired and not yet flushed by tick(): report it now
        if window > 0:
            self.open[slot] = {"first": now, "window": window, "suppressed": 0, "event": event}
        return True

    def take_flushed(self) -> list:
        out, self.flushed = self.flushed, []
        return out

    def forget(self, event: dict) -> None:
        self.open.pop(self._slot(event), None)

    def pop_expired(self, now: float) -> list:
        return self._summaries([k for k, s in self.open.items() if now - s["first"] >= s["window"]])

    def pop_overflow(self) -> list:
        extra = max(0, len(self.open) - self.max_states)
        return self._summaries(list(self.open)[:extra])

    def pop_all(self) -> list:
        return self._summaries(list(self.open))

    def _summaries(self, slots: Iterable[tuple]) -> list:
        out = []
        for slot in slots:
            state = self.open.pop(slot)
            if state["suppressed"]:
                out.append(summary_event(state["event"], state["suppressed"], state["window"]))
        return out


def summary_event(first: dict, repeats: int, window: float) -> dict:
    event = dict(first)
    head = first["text"].split("\n", 1)[0][:300]
    event["text"] = f"{head}\n(repeated {repeats} more time(s) within {window:g}s)"
    event["data"] = {**first["data"], "count": repeats + 1, "repeats": repeats, "window_s": window, "summary": True}
    return event


class RetryingPublisher:
    """Publish once; on failure keep the event and retry with exponential backoff. Never raises."""

    def __init__(
        self,
        publish: Publish,
        log: Callable[[str], None],
        stats: collections.Counter,
        max_backlog: int = 100,
        max_tries: int = 10,
    ) -> None:
        self.publish, self.log, self.stats = publish, log, stats
        self.max_tries = max_tries
        self.backlog: "collections.deque[dict]" = collections.deque(maxlen=max_backlog)
        self._gate = float("-inf")

    def send(self, event: dict, now: float) -> bool:
        try:
            self.publish(event)
        except Exception as exc:  # the seam is arbitrary code; the loop must survive any failure
            self.log(f"publish failed ({type(exc).__name__}: {str(exc)[:200]}); will retry")
            self._defer(event, now, tries=1)
            return False
        self.stats["published"] += 1
        return True

    def _defer(self, event: dict, now: float, tries: int) -> None:
        if len(self.backlog) == self.backlog.maxlen:
            self.stats["dropped_backlog"] += 1
        self.backlog.append({"event": event, "tries": tries, "due": now + self._delay(tries)})

    @staticmethod
    def _delay(tries: int) -> float:
        return min(300.0, 2.0**tries)

    def retry_due(self, now: float, force: bool = False) -> None:
        """Retry due events, a few per RETRY_INTERVAL so a recovered agent-sub is not hit by the whole backlog
        at once (the events already took their rate-limit tokens when they were first published)."""
        if not force and now < self._gate:
            return
        self._gate = now + RETRY_INTERVAL
        budget = RETRY_BATCH_FORCED if force else RETRY_BATCH
        for _ in range(len(self.backlog)):
            if budget <= 0:
                return
            item = self.backlog.popleft()
            if item["due"] > now and not force:
                self.backlog.append(item)
                continue
            budget -= 1
            self._retry(item, now)

    def _retry(self, item: dict, now: float) -> None:
        try:
            self.publish(item["event"])
        except Exception as exc:
            tries = item["tries"] + 1
            if tries > self.max_tries:
                self.stats["dropped_publish"] += 1
                self.log(f"giving up on an event after {self.max_tries} tries ({type(exc).__name__})")
                return
            self.backlog.append({"event": item["event"], "tries": tries, "due": now + self._delay(tries)})
            return
        self.stats["published"] += 1
        self.stats["retried_ok"] += 1


def source_name(rule: jr.Rule, ctx: dict) -> str:
    return jr.sanitize(jr.render(rule.source_template, ctx), 64).strip() or "journal"


def build_event(entry: jr.Entry, match: jr.Match, tags: list, downgrade: bool) -> dict:
    """The `errors` event for a matched entry, bounded and masked."""
    rule = match.rule
    assert rule is not None
    message = jr.sanitize(entry.message)
    ctx = {
        "ident": jr.sanitize(entry.identifier or entry.comm, 128),
        "comm": jr.sanitize(entry.comm, 128),
        "pid": str(entry.pid or ""),
        "unit": jr.sanitize(entry.user_unit or entry.unit, 128),
        "message": message,
        "first_line": message.split("\n", 1)[0],
        "msg": jr.normalise(entry.message),
        **{k: jr.sanitize(v, 200) for k, v in match.groups.items()},
        "rule": rule.id,
    }
    severity = "info" if downgrade else rule.severity
    text = jr.render(rule.text_template, ctx)
    if tags:
        text = f"[{', '.join(tags)}] {text}"
    return {
        "topic": TOPIC,
        "kind": rule.kind,
        "severity": severity,
        "source": source_name(rule, ctx),
        "key": jr.sanitize(jr.render(rule.key_template, ctx), 256).replace("\n", " "),
        "text": jr.sanitize(text),
        "data": {
            "rule": rule.id,
            "identifier": jr.sanitize(entry.identifier, 128),
            "comm": ctx["comm"],
            "pid": entry.pid,
            "priority": entry.priority,
            "unit": ctx["unit"],
            "ts": round(entry.ts, 3),
            "count": 1,
            "tags": tags,
        },
        "frames": [],
    }


class Engine:
    """Parse, match, downgrade, collapse, rate-limit, publish. Single-threaded; time comes from the caller."""

    def __init__(
        self,
        rules: RulesSource,
        publisher: RetryingPublisher,
        shells: ShellPids,
        cursors: CursorStore,
        switch: StopSwitch,
        clock: Callable[[], float],
        stats: collections.Counter,
        rate_per_min: Optional[int] = None,
        replay_time: bool = False,
    ) -> None:
        limits = rules.ruleset.limits
        self.rules, self.publisher, self.shells = rules, publisher, shells
        self.cursors, self.switch, self.clock, self.stats = cursors, switch, clock, stats
        self.replay_time = replay_time
        self.rate_override = rate_per_min
        self.bucket = TokenBucket(rate_per_min or limits["rate_per_min"], limits["burst"])
        self.collapser = Collapser(limits["max_collapse_states"])
        self.rate_dropped = 0
        self.rate_window_start: Optional[float] = None
        self._last_reload = float("-inf")

    def handle_raw(self, stream: str, raw: Any) -> None:
        try:
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            entry = jr.parse_entry(json.loads(text))
        except (ValueError, OverflowError, RecursionError):
            self.stats["malformed"] += 1
            return
        if entry is None:
            self.stats["no_message"] += 1
            return
        self.handle_entry(stream, entry)

    def handle_entry(self, stream: str, entry: jr.Entry) -> None:
        now = entry.ts if self.replay_time and entry.ts else self.clock()
        self.stats["seen"] += 1
        self.shells.observe(entry)
        published = False
        if self.switch.active():
            self.stats["held_by_switch"] += 1
        else:
            published = self._process(entry, now)
        if entry.cursor:
            self.cursors.set(stream, entry.cursor)
        self.cursors.flush(force=published)

    def _process(self, entry: jr.Entry, now: float) -> bool:
        match = self.rules.ruleset.match(entry)
        if match is None:
            return False
        if match.rule is None:
            self.stats["ignored"] += 1
            return False
        self.stats["matched"] += 1
        tags, downgrade = self._assess(entry, match)
        if TAG_NESTED in tags and self.rules.nested_exempt:
            self.stats["exempt_nested"] += 1  # the owner's switch: counted, not published
            return False
        event = build_event(entry, match, tags, downgrade)
        published = False
        if self.collapser.admit(event, match.rule.dedup_window_s, now):
            before = self.stats["rate_limited"]
            published = self._publish(event, now)
            if self.stats["rate_limited"] != before:
                self.collapser.forget(event)  # never sent: a later repeat must get its own chance
        else:
            self.stats["collapsed"] += 1
        # summaries of closed windows go after the event itself: they must not use the token a crash needs
        extras = self.collapser.take_flushed() + self.collapser.pop_overflow()
        return self._publish_all(extras, now) or published

    def _assess(self, entry: jr.Entry, match: jr.Match) -> tuple:
        """Nested test shells keep their rule's severity and get a tag (the optional exemption drops them in
        `_process`); a gnome-shell pid the journal never showed as the
        session shell (while the session shell is known) is a foreign instance, also `info`."""
        if jr.has_nested_marker(entry.cmdline):
            return [TAG_NESTED], False
        pid = match.groups.get("pid", "")
        if match.groups.get("exe") != "gnome-shell" or not pid.isdigit():
            return [], False
        verdict = self.shells.classify(int(pid))
        if not verdict and self.shells.refresh(self.clock()):  # the journal may know this pid by now
            verdict = self.shells.classify(int(pid))
        if verdict == "nested":
            return [TAG_NESTED], False
        if verdict == "session":
            return [], False
        if self.shells.has_session():
            return [TAG_FOREIGN], True
        return [TAG_UNVERIFIED], False

    def _reserve(self) -> float:
        """Tokens kept back for critical events (a third of a small bucket at most)."""
        return float(min(CRITICAL_RESERVE, int(self.bucket.burst) // 3))

    def _publish(self, event: dict, now: float) -> bool:
        """Critical events may use the whole bucket; everything else leaves a reserve so a flood of warnings
        cannot rate-limit the crash that matters."""
        reserve = 0.0 if event["severity"] == "critical" else self._reserve()
        if not self.bucket.take(now, reserve):
            if self.rate_dropped == 0:
                self.rate_window_start = now
            self.rate_dropped += 1
            self.stats["rate_limited"] += 1
            return False
        return self.publisher.send(event, now)

    def _publish_all(self, events: list, now: float) -> bool:
        sent = [self._publish(event, now) for event in events]
        return any(sent)

    def tick(self) -> None:
        """Called about once a second: close collapse windows, retry failed publishes, report drops."""
        now = self.clock()
        if not self.switch.active():
            self._publish_all(self.collapser.pop_expired(now), now)
            self.publisher.retry_due(now)
            self._report_rate_drops(now)
        if now - self._last_reload >= 30.0:
            self._last_reload = now
            if self.rules.reload_if_changed():
                self._apply_limits()
        self.cursors.flush()

    def _apply_limits(self) -> None:
        """A reloaded rules file may change `limits`; an explicit --rate-per-min keeps priority."""
        limits = self.rules.ruleset.limits
        self.bucket.configure(self.rate_override or limits["rate_per_min"], limits["burst"])
        self.collapser.max_states = limits["max_collapse_states"]

    def _report_rate_drops(self, now: float, force: bool = False) -> None:
        if self.rate_dropped == 0:
            return
        if not force and not self.bucket.take(now, self._reserve()):
            return
        count, since = self.rate_dropped, self.rate_window_start or now
        self.rate_dropped = 0
        text = (
            f"error-intercept journal source dropped {count} event(s) over its rate limit "
            f"({self.bucket.rate * 60:g}/min) since {since:.0f}; a rule is probably too broad."
        )
        event = {
            "topic": TOPIC,
            "kind": "rate-limit",
            "severity": "info",
            "source": "error-intercept-journal",
            "key": "journal-source|rate-limited",
            "text": text,
            "data": {"dropped": count, "count": count, "tags": []},
            "frames": [],
        }
        self.publisher.send(event, now)

    def close(self) -> None:
        """Shutdown: report open collapse windows, retry what failed once more, persist the cursor."""
        now = self.clock()
        if not self.switch.active():
            self._publish_all(self.collapser.pop_all(), now)
            self._report_rate_drops(now, force=True)
            self.publisher.retry_due(now, force=True)
        self.cursors.flush(force=True)


def bounded_lines(stream: IO[bytes], stop: threading.Event, stats: collections.Counter) -> Iterator[bytes]:
    """Lines of at most MAX_LINE bytes; longer ones are skipped (and counted), never held in memory."""
    while not stop.is_set():
        line = stream.readline(MAX_LINE + 1)
        if not line:
            return
        if len(line) > MAX_LINE and not line.endswith(b"\n"):
            stats["oversize"] += 1
            while line and not line.endswith(b"\n"):
                line = stream.readline(MAX_LINE)
            continue
        yield line


def line_cursor(line: bytes) -> str:
    """The `__CURSOR` of a raw journal JSON line ("" if it has none), without parsing the whole object."""
    found = _CURSOR_FIELD.search(line)
    return found.group(1).decode("utf-8", errors="replace") if found else ""


def journalctl_argv(selector: tuple, *, follow: bool, cursor: str = "", since: str = "") -> list:
    argv = ["journalctl", *selector, "-o", "json", "--all", "--no-pager", f"--output-fields={OUTPUT_FIELDS}"]
    if follow:
        argv.append("-f")
    if cursor:
        argv.append(f"--after-cursor={cursor}")
    else:
        argv.append(f"--since={since or 'now'}")
    return argv


class Follower:
    """Keeps one `journalctl -f` alive: restarts with backoff, resumes after the saved cursor."""

    def __init__(
        self,
        name: str,
        selector: tuple,
        runner: Runner,
        cursors: CursorStore,
        clock: Callable[[], float],
        sleep: Callable[[float], Any],
        stop: threading.Event,
        log: Callable[[str], None],
        stats: collections.Counter,
    ) -> None:
        self.name, self.selector, self.runner, self.cursors = name, selector, runner, cursors
        self.clock, self.sleep, self.stop, self.log, self.stats = clock, sleep, stop, log, stats
        self.proc: Any = None
        self.backoff = Backoff()
        self.rejected_cursor_exits = 0
        self.last_cursor = ""

    def lines(self) -> Iterator[bytes]:
        while not self.stop.is_set():
            # resume after the last line this reader handed over, not after the last one the consumer finished:
            # the queue between them still holds entries that would otherwise be read (and counted) twice
            cursor = self.last_cursor or self.cursors.get(self.name)
            started = self.clock()
            count = 0
            proc = self._start(cursor)
            if proc is not None:
                for line in bounded_lines(proc.stdout, self.stop, self.stats):
                    count += 1
                    self.last_cursor = line_cursor(line) or self.last_cursor
                    yield line
            returncode = self._finish(proc)
            if self.stop.is_set():
                return
            self._after_exit(cursor, count, returncode)
            self.sleep(self.backoff.delay(self.clock() - started))

    def _start(self, cursor: str) -> Any:
        try:
            self.proc = self.runner(journalctl_argv(self.selector, follow=True, cursor=cursor))
        except OSError as exc:
            self.log(f"{self.name}: cannot start journalctl: {exc}")
            self.proc = None
        return self.proc

    def _finish(self, proc: Any) -> Optional[int]:
        if proc is None:
            return None
        self.terminate()
        try:
            return proc.wait()
        except Exception:  # a dead or half-closed process object must not stop the restart loop
            return None

    def _after_exit(self, cursor: str, count: int, returncode: Optional[int]) -> None:
        self.stats["follower_restarts"] += 1
        self.log(f"{self.name}: journalctl exited (rc={returncode}, lines={count}); restarting")
        if cursor and count == 0 and returncode is not None and returncode > 0:
            self.rejected_cursor_exits += 1
        else:
            self.rejected_cursor_exits = 0
        if self.rejected_cursor_exits >= 2:  # one failure may be anything (a restart, an OOM kill); two are the cursor
            self.log(f"{self.name}: saved cursor was rejected twice; following from now")
            self.rejected_cursor_exits = 0
            self.last_cursor = ""
            self.cursors.set(self.name, "")
            self.cursors.flush(force=True)

    def terminate(self) -> None:
        proc = self.proc
        if proc is None:
            return
        try:
            proc.terminate()
        except OSError:
            pass


def seed_shell_pids(runner: Runner, shells: ShellPids, stats: collections.Counter, log: Callable[[str], None]) -> None:
    """One bounded read of this boot's gnome-shell journal lines, so the session shell's pid is known."""
    argv = [
        "journalctl",
        "--user",
        "-b",
        "-t",
        "gnome-shell",
        "-o",
        "json",
        "--all",
        "--no-pager",
        "-n",
        "20000",
        f"--output-fields={OUTPUT_FIELDS}",
    ]
    try:
        proc = runner(argv)
        for line in bounded_lines(proc.stdout, threading.Event(), stats):
            entry = _parse_quiet(line)
            if entry is not None:
                shells.observe(entry)
        proc.wait()
    except OSError as exc:
        log(f"cannot seed the shell pid table: {exc}")


def _parse_quiet(raw: bytes) -> Optional[jr.Entry]:
    try:
        return jr.parse_entry(json.loads(raw.decode("utf-8", errors="replace")))
    except ValueError:
        return None


def pump(follower: Follower, out: "queue.Queue", stop: threading.Event, log: Callable[[str], None]) -> None:
    try:
        for line in follower.lines():
            item = (follower.name, line)
            while not stop.is_set():
                try:
                    out.put(item, timeout=0.5)
                    break
                except queue.Full:
                    continue
    except Exception as exc:  # a reader thread dying silently would blind the source; stop and exit non-zero
        log(f"{follower.name}: reader stopped: {type(exc).__name__}: {exc}")
        follower.stats["reader_crashed"] += 1
        stop.set()


def install_signals(stop: threading.Event) -> Callable[[], None]:
    """SIGTERM/SIGINT set the stop flag. Returns a restore function (no-op off the main thread)."""
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = {sig: signal.signal(sig, lambda *_: stop.set()) for sig in (signal.SIGTERM, signal.SIGINT)}

    def restore() -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    return restore


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="error-intercept journal", description="Follow the journal and publish errors.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--stdin", action="store_true", help="read recorded `journalctl -o json` lines from stdin")
    mode.add_argument("--replay", metavar="FILE", help="read recorded JSON lines from FILE")
    mode.add_argument("--once", action="store_true", help="read the journal once (needs --since) and exit")
    p.add_argument("--since", metavar="TIME", help="start time for --once (journalctl --since syntax)")
    p.add_argument("--dry-run", action="store_true", help="print events as JSON lines instead of publishing")
    p.add_argument("--rate-per-min", type=int, metavar="N", help="event rate limit (default: rules file, 30)")
    p.add_argument("--rules", metavar="FILE", help="shipped rules file (default: the module's data dir)")
    p.add_argument("--user-rules", metavar="FILE", help="user override file")
    p.add_argument("--no-kernel", action="store_true", help="do not follow the kernel ring")
    return p


def _parse_args(argv: Optional[list], stderr: IO[str]) -> Optional[argparse.Namespace]:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return None
    if args.once and not args.since:
        print("error-intercept journal: --once needs --since", file=stderr)
        return None
    if args.rate_per_min is not None and args.rate_per_min <= 0:
        print("error-intercept journal: --rate-per-min must be positive", file=stderr)
        return None
    return args


def dry_run_publisher(stdout: IO[str]) -> Publish:
    def publish(event: dict) -> str:
        stdout.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        stdout.flush()
        return "dry-run"

    return publish


def _drain_queue(q: "queue.Queue", engine: Engine, log: Callable[[str], None]) -> None:
    while True:
        try:
            stream, line = q.get_nowait()
        except queue.Empty:
            return
        handle_safely(engine, stream, line, log)


def handle_safely(engine: Engine, stream: str, line: bytes, log: Callable[[str], None]) -> None:
    """One bad entry (a rule/template bug) must not take the source down: count it and go on."""
    try:
        engine.handle_raw(stream, line)
    except Exception as exc:
        engine.stats["engine_errors"] += 1
        if engine.stats["engine_errors"] <= 5:
            log(f"entry skipped after an internal error: {type(exc).__name__}: {exc}")


def run_live(engine: Engine, followers: list, stop: threading.Event, log: Callable[[str], None]) -> None:
    q: "queue.Queue" = queue.Queue(maxsize=QUEUE_LINES)
    threads = [
        threading.Thread(target=pump, args=(f, q, stop, log), daemon=True, name=f"journal-{f.name}") for f in followers
    ]
    for thread in threads:
        thread.start()
    try:
        while not stop.is_set():
            try:
                stream, line = q.get(timeout=0.5)
                handle_safely(engine, stream, line, log)
            except queue.Empty:
                pass
            engine.tick()
    finally:
        stop.set()
        for follower in followers:
            follower.terminate()
        for thread in threads:
            thread.join(timeout=5)
        _drain_queue(q, engine, log)


def run_stream(engine: Engine, source: IO[bytes], stop: threading.Event, stats: collections.Counter) -> None:
    for line in bounded_lines(source, stop, stats):
        engine.handle_raw("replay", line)


def run_once(
    engine: Engine, args: argparse.Namespace, runner: Runner, stop: threading.Event, stats: collections.Counter
) -> None:
    for name, selector in STREAMS:
        if stop.is_set():
            return
        if name == "kernel" and args.no_kernel:
            continue
        proc = runner(journalctl_argv(selector, follow=False, since=args.since))
        for line in bounded_lines(proc.stdout, stop, stats):
            engine.handle_raw(name, line)
        if stop.is_set():
            proc.terminate()  # a full pipe would otherwise keep journalctl (and our wait) blocked forever
        if proc.wait() not in (0, None) and not stop.is_set():
            stats["read_failed"] += 1


def _summary_line(stats: collections.Counter) -> str:
    keys = (
        "seen",
        "matched",
        "ignored",
        "exempt_nested",
        "published",
        "collapsed",
        "rate_limited",
        "held_by_switch",
        "malformed",
        "no_message",
        "oversize",
        "dropped_publish",
        "dropped_backlog",
    )
    return "journal: " + " ".join(f"{k}={stats[k]}" for k in keys)


def main(
    publish: Publish,
    *,
    argv: Optional[list] = None,
    runner: Runner = popen_runner,
    clock: Callable[[], float] = time.time,
    sleep: Optional[Callable[[float], Any]] = None,
    env: Optional[dict] = None,
    stdin: Optional[IO[bytes]] = None,
    stdout: Optional[IO[str]] = None,
    stderr: Optional[IO[str]] = None,
    proc_cmdline: Callable[[int], Optional[str]] = read_proc_cmdline,
) -> int:
    """Run the journal source. Returns 0 after a clean stop, 1 if a reader thread died (systemd restarts the
    service), 2 on bad arguments or unusable shipped rules."""
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    args = _parse_args(argv, err)
    if args is None:
        return 2

    def log(message: str) -> None:
        print(f"error-intercept-journal: {message}", file=err)
        err.flush()

    paths = Paths(dict(os.environ if env is None else env))
    try:
        rules = RulesSource(
            paths, log, Path(args.rules) if args.rules else None, Path(args.user_rules) if args.user_rules else None
        )
    except jr.RulesError as exc:
        log(f"unusable rules: {exc}")
        return 2
    replay = args.stdin or bool(args.replay) or args.once
    stats: collections.Counter = collections.Counter()
    stop = threading.Event()
    persist = not (replay or args.dry_run)
    cursors = CursorStore(paths.cursor if persist else None, clock)
    publisher = RetryingPublisher(dry_run_publisher(out) if args.dry_run else publish, log, stats)
    shells = ShellPids(proc_cmdline)
    engine = Engine(
        rules,
        publisher,
        shells,
        cursors,
        StopSwitch(None if args.dry_run else paths.disabled, clock),
        clock,
        stats,
        args.rate_per_min,
        replay_time=replay,
    )
    restore = install_signals(stop)
    try:
        _run(args, engine, runner, stop, stats, (sleep or stop.wait), clock, cursors, shells, log, stdin)
    finally:
        restore()
        engine.close()
    if replay or args.dry_run:
        print(_summary_line(stats), file=err)
    return 1 if stats["reader_crashed"] or stats["read_failed"] else 0


def _run(
    args: argparse.Namespace,
    engine: Engine,
    runner: Runner,
    stop: threading.Event,
    stats: collections.Counter,
    sleep: Callable[[float], Any],
    clock: Callable[[], float],
    cursors: CursorStore,
    shells: ShellPids,
    log: Callable[[str], None],
    stdin: Optional[IO[bytes]],
) -> None:
    if args.replay:
        with open(args.replay, "rb") as handle:
            run_stream(engine, handle, stop, stats)
    elif args.stdin:
        run_stream(engine, stdin or sys.stdin.buffer, stop, stats)
    elif args.once:
        run_once(engine, args, runner, stop, stats)
    else:
        shells.reseed = lambda: seed_shell_pids(runner, shells, stats, log)
        shells.refresh(clock())
        selected = [s for s in STREAMS if not (s[0] == "kernel" and args.no_kernel)]
        followers = [Follower(n, sel, runner, cursors, clock, sleep, stop, log, stats) for n, sel in selected]
        run_live(engine, followers, stop, log)
