#!/usr/bin/env python3
# installed by ubuntu-tweaks/memguard -> /usr/local/lib/memguard/memguard_policy.py
"""memguard policy: policy.d loading and merging, class matching.

Policy is `[[class]]` tables in TOML files (docs/specs/memguard.md, "Policy model"):
/etc/memguard/policy.d (shipped: modules/memguard/policy.d) then ~/.config/memguard/policy.d.
`load_policy` merges the files lexically within each directory, directories in the given
order, and a class with the same `name` replaces the earlier one in place (so the user can
re-tune a shipped class without moving it); `[oomd] pressure_kill` lists are unioned.

A class matches a unit when every given `match` key matches: `cgroup` is a glob on the
cgroup path with `glob.glob(recursive=True)` semantics (`*` and `?` stay inside one path
segment, a whole `**` segment spans any number of segments, so `app-*.scope` cannot swallow
a scope nested inside an `app-*.slice`; `cgroup_glob_match` is the matcher the sampler's
enumeration agrees with), `comm`/`cmdline` are regexes searched against any
pid of the unit, `uid` is exact. `classify` tries `protect = true` classes first regardless
of order (they take their pids and cgroups away from every other class), then `ignore = true`
classes the same way (returned as such so the caller drops the unit from accounting), then
the first match in merged order.

Policy can be written by an unprivileged user and is acted on by the root daemon, so the
parser is the first guard: `match.cgroup` may not name a `..` segment or otherwise leave the
cgroup root (the sampler and the action layer check the resolved path again), and
`[oomd] pressure_kill` names must be plain `*.slice` unit names, since they become root-written
drop-in paths. Each class remembers its `tier` ("system" for the first directory given,
"user" for any later one) and `owner_uid` (its file's owner), so an action `exec` from a user
file never runs as anyone but that user.

Loading is pure: a bad file raises PolicyError(file, reason) and the caller's previous
Policy is untouched. Stdlib only. `python3 memguard_policy.py --count DIR...` prints the
number of classes the directories contribute (the installer's migration gate).
"""

import fnmatch
import glob
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field

STAGES = ("warn", "high", "critical", "unheeded", "resolved", "killed")
ACTIONS = ("notify", "freeze", "kill", "kill_unit")
# Which actions each stage takes: `unheeded` (a finding that outlived its grace period) is the one
# stage that kills the whole unit, `resolved` and `killed` only tell a hook (ticket #143).
STAGE_ACTIONS = {
    "warn": ("notify", "freeze", "kill"),
    "high": ("notify", "freeze", "kill"),
    "critical": ("notify", "freeze", "kill"),
    "unheeded": ("kill_unit",),
    "resolved": ("notify",),
    "killed": ("notify",),
}
MAX_GRACE_S = 86400
MATCH_KEYS = ("cgroup", "comm", "cmdline", "uid")
CLASS_KEYS = ("name", "match", "display", "protect", "ignore", "actions")
SLICE_NAME_RE = re.compile(r"^[A-Za-z0-9_.:@-]+\.slice$")


class PolicyError(ValueError):
    """A policy file that cannot be used; `file` is its path."""

    def __init__(self, file, reason):
        super().__init__(f"{file}: {reason}")
        self.file = file


@dataclass
class Match:
    cgroup: str | None = None
    cgroup_re: re.Pattern | None = None  # cgroup_glob_regex(cgroup), compiled once at load
    comm: re.Pattern | None = None
    cmdline: re.Pattern | None = None
    uid: int | None = None


@dataclass
class Action:
    stage: str
    do: str
    exec: str | None = None
    grace_s: float | None = None  # `unheeded -> kill_unit` only: seconds a finding may last before the kill


@dataclass
class PolicyClass:
    name: str
    match: Match
    display: dict = field(default_factory=dict)
    protect: bool = False
    ignore: bool = False
    actions: list[Action] = field(default_factory=list)
    tier: str = "system"  # "system" | "user": which policy directory the class came from
    owner_uid: int = 0  # the owner of the file that defined it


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


def _check_cgroup_pattern(pattern):
    """A `match.cgroup` glob that stays inside the cgroup root: no `..` segment, and the
    normalised pattern does not climb above where it starts."""
    segs = pattern.lstrip("/").split("/")
    if ".." in segs or os.path.normpath("/" + pattern.lstrip("/")).startswith("/.."):
        raise ValueError(f"match.cgroup {pattern!r} escapes the cgroup root ('..' segment)")


def _parse_match(raw):
    raw = _table(raw, "match")
    unknown = sorted(set(raw) - set(MATCH_KEYS))
    if unknown:
        raise ValueError(f"match: unknown key {unknown[0]!r} (known: {', '.join(MATCH_KEYS)})")
    m = Match()
    if "cgroup" in raw:
        if not isinstance(raw["cgroup"], str):
            raise ValueError("match.cgroup must be a string")
        _check_cgroup_pattern(raw["cgroup"])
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
    if do not in STAGE_ACTIONS[stage]:
        raise ValueError(f"actions[{i}]: stage {stage} takes {' or '.join(STAGE_ACTIONS[stage])}, not {do!r}")
    exec_ = raw.get("exec")
    if exec_ is not None and not isinstance(exec_, str):
        raise ValueError(f"actions[{i}].exec must be a string")
    if stage == "resolved" and not exec_:
        raise ValueError(
            f"actions[{i}]: stage resolved needs an exec hook (the default desktop notice is closed instead)"
        )
    grace = raw.get("grace_s")
    if do == "kill_unit":
        if isinstance(grace, bool) or not isinstance(grace, (int, float)) or not 0 < grace <= MAX_GRACE_S:
            raise ValueError(
                f"actions[{i}].grace_s must be a number of seconds between 0 and {MAX_GRACE_S}, got {grace!r}"
            )
    elif grace is not None:
        raise ValueError(f"actions[{i}].grace_s only goes with kill_unit")
    return Action(stage=stage, do=do, exec=exec_, grace_s=grace)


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


def _parse_file(path, tier):
    """(classes, pressure_kill) of one file; any problem is a PolicyError naming the file."""
    try:
        with open(path, "rb") as f:
            owner_uid = os.fstat(f.fileno()).st_uid
            data = tomllib.load(f)
        classes = [_parse_class(c, i) for i, c in enumerate(_list(data.get("class", []), "class"))]
        oomd = _table(data.get("oomd", {}), "oomd")
        kill = oomd.get("pressure_kill", [])
        if not isinstance(kill, list) or not all(isinstance(s, str) for s in kill):
            raise ValueError("oomd.pressure_kill must be a list of strings")
        for name in kill:
            if not SLICE_NAME_RE.match(name):
                raise ValueError(f"oomd.pressure_kill: {name!r} is not a slice unit name ([A-Za-z0-9_.:@-]+.slice)")
    except (OSError, tomllib.TOMLDecodeError, ValueError, RecursionError) as e:  # tomllib recurses on nesting
        raise PolicyError(path, str(e) or type(e).__name__) from None
    for cls in classes:
        cls.tier, cls.owner_uid = tier, owner_uid
    return classes, kill


def policy_files(dirs):
    """The (file, tier) pairs `load_policy` reads, in merge order: `*.toml`, editor dotfiles
    (`.#x.toml`) skipped; the first directory is the "system" tier, every later one "user".
    An absent directory contributes none (the user dir is optional); any other listing
    failure is a PolicyError naming the directory, so a reload never replaces a working
    policy with an empty one."""
    out = []
    for i, d in enumerate(dirs):
        d = os.path.expanduser(d)
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".toml") and not n.startswith("."))
        except FileNotFoundError:
            continue
        except OSError as e:
            raise PolicyError(d, str(e)) from None
        out.extend((os.path.join(d, n), "system" if i == 0 else "user") for n in names)
    return out


def load_policy(dirs):
    classes = []
    index = {}
    pressure_kill = []
    for path, tier in policy_files(dirs):
        file_classes, kill = _parse_file(path, tier)
        for cls in file_classes:
            if cls.name in index:
                classes[index[cls.name]] = cls
            else:
                index[cls.name] = len(classes)
                classes.append(cls)
        pressure_kill.extend(s for s in kill if s not in pressure_kill)
    return Policy(classes=classes, oomd_pressure_kill=pressure_kill)


def _segment_matches(pattern, name):
    """One path segment against one pattern segment the way `glob` does: fnmatch (its `*`
    cannot reach a `/`, `**` within a name is a plain `*`), a magic pattern never names a
    dot-prefixed entry (glob skips hidden names unless the pattern segment is itself literal)."""
    if name.startswith(".") and not pattern.startswith(".") and glob.has_magic(pattern):
        return False
    return fnmatch.fnmatchcase(name, pattern)


def cgroup_glob_match(pattern, path):
    """`path` (a cgroup relative to the root, no trailing slash) matches the `match.cgroup`
    glob `pattern` exactly when `glob.glob(pattern, root_dir=root, recursive=True)` would list
    it: segment by segment, a whole `**` segment spanning any number of segments (including
    none, so `x/**` names `x` itself). Dynamic programming over segments — no regex over the
    whole path, so no pattern can make a tick backtrack."""
    pats = [p for p in pattern.split("/") if p]
    segs = path.split("/")
    # ok[j] = the first i pattern segments match the first j path segments
    ok = [True] + [False] * len(segs)
    for pat in pats:
        if pat == "**":
            # spans any run of non-hidden segments after a matched prefix
            reach = False
            for j in range(len(segs) + 1):
                if j and (not reach or segs[j - 1].startswith(".")):
                    reach = False
                reach = reach or ok[j]
                ok[j] = reach
        else:
            prev = ok
            ok = [False] * (len(segs) + 1)
            for j in range(1, len(segs) + 1):
                ok[j] = prev[j - 1] and _segment_matches(pat, segs[j - 1])
    return ok[len(segs)]


def matches(match, facts):
    """Every given key of `match` holds for `facts`; a match with no keys matches nothing."""
    given = False
    if match.cgroup is not None:
        given = True
        if facts.cgroup is None or not cgroup_glob_match(match.cgroup, facts.cgroup):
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


def main(argv):
    """`--count DIR...`: print how many classes the directories define (merged); a policy
    that does not load is an error on stderr and exit 1."""
    if len(argv) < 2 or argv[0] != "--count":
        print("usage: memguard_policy.py --count DIR...", file=sys.stderr)
        return 2
    try:
        print(len(load_policy(argv[1:]).classes))
    except PolicyError as e:
        print(f"memguard policy: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
