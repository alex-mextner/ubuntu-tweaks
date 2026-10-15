#!/usr/bin/env python3
"""memguard policy: policy.d loading and merging, class matching.

Policy is `[[class]]` tables in TOML files (docs/specs/memguard.md, "Policy model"):
/etc/memguard/policy.d (shipped: modules/memguard/policy.d) then ~/.config/memguard/policy.d.
`load_policy` merges the files lexically within each directory, directories in the given
order, and a class with the same `name` replaces the earlier one in place (so the user can
re-tune a shipped class without moving it); `[oomd] pressure_kill` lists are unioned.

A class matches a unit when every given `match` key matches: `cgroup` is a glob on the
cgroup path (fnmatch, `*` crosses `/`), `comm`/`cmdline` are regexes searched against any
pid of the unit, `uid` is exact. `classify` tries `protect = true` classes first regardless
of order (they take their pids and cgroups away from every other class), then `ignore = true`
classes the same way (returned as such so the caller drops the unit from accounting), then
the first match in merged order.

Loading is pure: a bad file raises PolicyError(file, reason) and the caller's previous
Policy is untouched. Stdlib only.
"""

import fnmatch
import os
import re
import tomllib
from dataclasses import dataclass, field

STAGES = ("warn", "high", "critical")
ACTIONS = ("notify", "freeze", "kill")
MATCH_KEYS = ("cgroup", "comm", "cmdline", "uid")
CLASS_KEYS = ("name", "match", "display", "protect", "ignore", "actions")


class PolicyError(ValueError):
    """A policy file that cannot be used; `file` is its path."""

    def __init__(self, file, reason):
        super().__init__(f"{file}: {reason}")
        self.file = file


@dataclass
class Match:
    cgroup: str | None = None
    comm: re.Pattern | None = None
    cmdline: re.Pattern | None = None
    uid: int | None = None


@dataclass
class Action:
    stage: str
    do: str
    exec: str | None = None


@dataclass
class PolicyClass:
    name: str
    match: Match
    display: dict = field(default_factory=dict)
    protect: bool = False
    ignore: bool = False
    actions: list[Action] = field(default_factory=list)


@dataclass
class Policy:
    classes: list[PolicyClass] = field(default_factory=list)
    oomd_pressure_kill: list[str] = field(default_factory=list)

    def cgroup_globs(self):
        return [c.match.cgroup for c in self.classes if c.match.cgroup is not None]


@dataclass
class UnitFacts:
    cgroup: str | None
    comms: list[str]
    cmdlines: list[str]
    uid: int | None


def _table(value, what):
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be a table, got {type(value).__name__}")
    return value


def _list(value, what):
    if not isinstance(value, list):
        raise ValueError(f"{what} must be an array of tables, got {type(value).__name__}")
    return value


def _regex(value, key):
    if not isinstance(value, str):
        raise ValueError(f"match.{key} must be a string")
    try:
        return re.compile(value)
    except (re.error, OverflowError, RecursionError) as e:  # re raises all three on bad patterns
        raise ValueError(f"match.{key}: invalid regex {value!r}: {e}") from None


def _parse_match(raw):
    raw = _table(raw, "match")
    unknown = sorted(set(raw) - set(MATCH_KEYS))
    if unknown:
        raise ValueError(f"match: unknown key {unknown[0]!r} (known: {', '.join(MATCH_KEYS)})")
    m = Match()
    if "cgroup" in raw:
        if not isinstance(raw["cgroup"], str):
            raise ValueError("match.cgroup must be a string")
        m.cgroup = raw["cgroup"]
    if "comm" in raw:
        m.comm = _regex(raw["comm"], "comm")
    if "cmdline" in raw:
        m.cmdline = _regex(raw["cmdline"], "cmdline")
    if "uid" in raw:
        if not isinstance(raw["uid"], int) or isinstance(raw["uid"], bool):
            raise ValueError("match.uid must be an integer")
        m.uid = raw["uid"]
    return m


def _parse_action(raw, i):
    raw = _table(raw, f"actions[{i}]")
    stage, do = raw.get("stage"), raw.get("do")
    if stage not in STAGES:
        raise ValueError(f"actions[{i}].stage must be one of {', '.join(STAGES)}, got {stage!r}")
    if do not in ACTIONS:
        raise ValueError(f"actions[{i}].do must be one of {', '.join(ACTIONS)}, got {do!r}")
    exec_ = raw.get("exec")
    if exec_ is not None and not isinstance(exec_, str):
        raise ValueError(f"actions[{i}].exec must be a string")
    return Action(stage=stage, do=do, exec=exec_)


def _parse_class(raw, i):
    raw = _table(raw, f"class[{i}]")
    name = raw.get("name")
    if not isinstance(name, str) or not name:
        raise ValueError(f"class[{i}]: name must be a non-empty string")
    unknown = sorted(set(raw) - set(CLASS_KEYS))
    if unknown:
        raise ValueError(f"class {name!r}: unknown key {unknown[0]!r} (known: {', '.join(CLASS_KEYS)})")
    if "match" not in raw:
        raise ValueError(f"class {name!r}: match required")
    try:
        match = _parse_match(raw["match"])
        actions = [_parse_action(a, j) for j, a in enumerate(_list(raw.get("actions", []), "actions"))]
    except ValueError as e:
        raise ValueError(f"class {name!r}: {e}") from None
    display = _table(raw.get("display", {}), f"class {name!r}: display")
    for flag in ("protect", "ignore"):
        if not isinstance(raw.get(flag, False), bool):
            raise ValueError(f"class {name!r}: {flag} must be a boolean")
    return PolicyClass(
        name=name,
        match=match,
        display=dict(display),
        protect=raw.get("protect", False),
        ignore=raw.get("ignore", False),
        actions=actions,
    )


def _parse_file(path):
    """(classes, pressure_kill) of one file; any problem is a PolicyError naming the file."""
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
        classes = [_parse_class(c, i) for i, c in enumerate(_list(data.get("class", []), "class"))]
        oomd = _table(data.get("oomd", {}), "oomd")
        kill = oomd.get("pressure_kill", [])
        if not isinstance(kill, list) or not all(isinstance(s, str) for s in kill):
            raise ValueError("oomd.pressure_kill must be a list of strings")
    except (OSError, tomllib.TOMLDecodeError, ValueError, RecursionError) as e:  # tomllib recurses on nesting
        raise PolicyError(path, str(e) or type(e).__name__) from None
    return classes, kill


def policy_files(dirs):
    """The files `load_policy` reads, in merge order: `*.toml`, editor dotfiles (`.#x.toml`)
    skipped. An absent directory contributes none (the user dir is optional); any other
    listing failure is a PolicyError naming the directory, so a reload never replaces a
    working policy with an empty one."""
    out = []
    for d in dirs:
        d = os.path.expanduser(d)
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".toml") and not n.startswith("."))
        except FileNotFoundError:
            continue
        except OSError as e:
            raise PolicyError(d, str(e)) from None
        out.extend(os.path.join(d, n) for n in names)
    return out


def load_policy(dirs):
    classes = []
    index = {}
    pressure_kill = []
    for path in policy_files(dirs):
        file_classes, kill = _parse_file(path)
        for cls in file_classes:
            if cls.name in index:
                classes[index[cls.name]] = cls
            else:
                index[cls.name] = len(classes)
                classes.append(cls)
        pressure_kill.extend(s for s in kill if s not in pressure_kill)
    return Policy(classes=classes, oomd_pressure_kill=pressure_kill)


def matches(match, facts):
    """Every given key of `match` holds for `facts`; a match with no keys matches nothing."""
    given = False
    if match.cgroup is not None:
        given = True
        if facts.cgroup is None or not fnmatch.fnmatchcase(facts.cgroup, match.cgroup):
            return False
    if match.comm is not None:
        given = True
        if not any(match.comm.search(c) for c in facts.comms):
            return False
    if match.cmdline is not None:
        given = True
        if not any(match.cmdline.search(c) for c in facts.cmdlines):
            return False
    if match.uid is not None:
        given = True
        if facts.uid != match.uid:
            return False
    return given


def classify(policy, facts):
    """The class of a unit: protect classes first, then ignore classes (both take their
    units away from every other class, whatever the merge order), then the first match in
    merged order; None when no class names it."""
    tiers = (lambda c: c.protect, lambda c: c.ignore and not c.protect, lambda c: not (c.protect or c.ignore))
    for pick in tiers:
        for cls in policy.classes:
            if pick(cls) and matches(cls.match, facts):
                return cls
    return None
