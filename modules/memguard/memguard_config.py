#!/usr/bin/env python3
# installed by ubuntu-tweaks/memguard -> /usr/local/lib/memguard/memguard_config.py
"""memguard daemon config: /etc/memguard/memguard.toml over DEFAULTS, user overrides, rendering.

DEFAULTS is the spec's TOML block (docs/specs/memguard.md, "The memguard daemon") as a dict
of sections; its [swap] section *is* memguard_swap.DEFAULTS, so swap-drain and the daemon
cannot disagree on a threshold. `load_config` reads the installed file, `merge_overrides`
applies `[modules.memguard.config]` of ~/.config/ubuntu-tweaks/config.toml (same
section/key shape), `render` writes the merged result back as TOML with the spec's
comments: install.sh renders the shipped memguard.toml plus the user's overrides into
/etc/memguard/memguard.toml, and the shipped file is `render(DEFAULTS)` (a test keeps it so).

A known key of the wrong type, or an unknown key in a known section, is a ConfigError (a
typo must not silently disable a threshold); unknown sections pass through verbatim.
Stdlib only.

CLI (used by install.sh):
  memguard_config.py --render FILE [--user-config FILE]      merged TOML on stdout
  memguard_config.py --get section.key [--config FILE] [--user-config FILE]
"""

import argparse
import copy
import datetime
import sys
import tomllib

import memguard_swap

CONFIG_PATH = memguard_swap.CONFIG_PATH
USER_CONFIG_PATH = "~/.config/ubuntu-tweaks/config.toml"
USER_SECTION = ("modules", "memguard", "config")

DEFAULTS = {
    "daemon": {
        "interval_s": 2,
        "ring_s": 60,
        "heartbeat_s": 30,
        "log": "/var/log/memguard/memguard.log",
    },
    "warn": {
        "low_avail_pct": 25,
        "top_share_pct": 30,
        "top_abs_gb": 8,
        "growth_gb": 4,
        "growth_window_s": 30,
        "fall_gb_per_min": 6,
        "swapfree_pct": 30,
        "swap_blame_gb": 0.5,
        "class_max_gb": 16,
        "notify_cooldown_s": 180,
        "repeat_cooldown_s": 900,
        "repeat_delta_gb": 1,
        "kill_min_gb": 0.5,
    },
    "critical": {
        "avail_pct": 10,
        "psi_full_avg10": 20,
        "freeze_until_avail_pct": 30,
        "resume_countdown_s": 30,
        "cooldown_s": 180,
    },
    "swap": memguard_swap.DEFAULTS,
}

HEADER = """\
# installed by ubuntu-tweaks/memguard -> /etc/memguard/memguard.toml
# Every key below is shown with its default (memguard_config.DEFAULTS); a missing key or file
# means the default. ~/.config/ubuntu-tweaks/config.toml [modules.memguard.config] overrides
# per section and key; re-run modules/memguard/install.sh after editing either file.
"""

# The rendered layout per known section: the comment after `[section]`, the column the
# trailing comments align to, then rows in file order: a key with its trailing comment,
# ("#", text) a comment line (empty text: a blank line), ("#>", text) a comment continuation
# aligned to the column.
LAYOUT = {
    "daemon": (
        "",
        30,
        [
            ("interval_s", ""),
            ("ring_s", "per-cgroup history window"),
            ("heartbeat_s", "status line cadence in the log (0 = off)"),
            ("log", ""),
        ],
    ),
    "warn": (
        "heuristics a–e of mem-sentinel, per class",
        30,
        [
            ("low_avail_pct", "(a) avail < 25 % and the largest class holds"),
            ("top_share_pct", "    ≥ 30 % of used memory or ≥ 8 GB"),
            ("top_abs_gb", ""),
            ("growth_gb", "(b) class grew ≥ 4 GB within growth_window_s"),
            ("growth_window_s", ""),
            ("fall_gb_per_min", "(c) MemAvailable falling ≥ 6 GB/min → fastest-growing class"),
            ("swapfree_pct", "(d) SwapFree < 30 % → the class holding the most swap (≥ swap_blame_gb)"),
            ("swap_blame_gb", "    (d) names only a class that itself holds this much swap: on a full"),
            ("#>", "    swap the largest class is often not the one swapped out"),
            ("class_max_gb", "(e) one class ≥ 16 GB"),
            ("notify_cooldown_s", "per class and per notify target"),
            ("repeat_cooldown_s", "a notify with the same reasons and the same footprint (± repeat_delta_gb)"),
            ("repeat_delta_gb", "as the last one to that class says nothing new: hold it this long"),
            ("kill_min_gb", "a child below this anon RSS is not worth naming as the process to kill"),
        ],
    ),
    "critical": (
        "heuristic f",
        30,
        [
            ("avail_pct", "avail < 10 % (~1 min above earlyoom's 4 %)"),
            ("psi_full_avg10", "or PSI memory full avg10 > 20 % (thrash has begun)"),
            ("freeze_until_avail_pct", "freeze biggest classes until avail ≥ 30 %"),
            ("resume_countdown_s", "auto-resume countdown once recovered; dialog can cancel"),
            ("cooldown_s", "broadcast / notify rate limit at critical"),
        ],
    ),
    "swap": (
        "",
        33,
        [
            ("#", "--- drain conditions: swap-drain runs only when all hold; each skip logs the failing one ---"),
            ("drain_min_used_gb", "SwapUsed >= this ..."),
            ("drain_below_free_pct", "... or SwapFree below this % of SwapTotal"),
            ("drain_headroom_gb", "MemAvailable - SwapUsed(device) >= max(this GB,"),
            ("drain_headroom_pct", "  this % of MemTotal): RAM keeps headroom after the pages return"),
            ("psi_some_avg60_max", "/proc/pressure/memory some avg60 below this"),
            ("psi_full_avg10_max", "... and full avg10 below this"),
            ("fall_gb_per_min_max", "MemAvailable not falling faster (sampled for fall_window_s)"),
            ("fall_window_s", ""),
            ("drain_cooldown_min", "since the last drain finished (done or aborted)"),
            ("#", "Shared non-blocking flock on each, held for the whole drain: a heavy run queued with"),
            ("#", "`flock /tmp/3d-cli-heavy.lock <cmd>` waits for the drain instead of starting mid-drain;"),
            ("#", "a held lock skips the drain (heavy-lock). A missing file is created as `user` (never as root)."),
            ("heavy_locks", ""),
            ("#", "Live heavy runners (pytest, bun test, review seats, ...) counted by the heavy-op gate's own"),
            ("#", "scan, run as `user`; at the gate's RIG_HEAVY_OP_MAX_LIVE (or heavy_max_live) the drain skips"),
            ("#", '(heavy-run). "auto" = the "cmd" of heavy_hook; "" = no scan. A scan that cannot run (hook'),
            ("#", "moved, gate broken) also skips: fail closed."),
            ("heavy_gate", ""),
            ("heavy_hook", ""),
            ("heavy_max_live", "0 = the gate's own limit"),
            ("user", "desktop user: runs the heavy scan, owns the polkit rule"),
            ("#", ""),
            ("#", "--- watchdog: SIGTERM to swapoff (the device stays on, nothing is lost) when any trips ---"),
            ("abort_avail_gb", "MemAvailable below max(this GB,"),
            ("abort_avail_pct", "  this % of MemTotal)"),
            ("abort_psi_full_avg10", "PSI full avg10 above this"),
            ("abort_after_min", "the drain has run longer than this"),
            ("#", ""),
            ("#", "--- trigger: the daemon starts swap-drain.service between timer runs when the conditions hold ---"),
            ("trigger", "false = the 10-min swap-drain.timer alone"),
            ("trigger_stable_s", "the drain conditions held this long without a break"),
            ("trigger_retry_min", "at most one start per this many minutes"),
        ],
    ),
}

# A key missing from LAYOUT would silently vanish from the rendered file (and a stray one
# would KeyError at render time): refuse to import instead.
for _name, (_, _, _rows) in LAYOUT.items():
    _keys = {k for k, _ in _rows if not k.startswith("#")}
    assert _keys == set(DEFAULTS[_name]), f"LAYOUT[{_name!r}] keys {_keys ^ set(DEFAULTS[_name])} differ from DEFAULTS"
assert set(LAYOUT) == set(DEFAULTS), "LAYOUT and DEFAULTS list different sections"
del _name, _rows, _keys


class ConfigError(ValueError):
    """A key of memguard.toml (or the user override) that cannot be used: `key` is
    "section.key" (or "section" when the section itself is not a table)."""

    def __init__(self, key, detail):
        super().__init__(f"{key}: {detail}")
        self.key = key


def _apply(base, data, where):
    """`data` (parsed TOML, the shape of DEFAULTS) over `base`, as a fresh dict. A known
    section is judged by memguard_swap.apply_section (the rule swap-drain applies to [swap]:
    every key known to DEFAULTS and of the default's type); an unknown section replaces the
    base one verbatim."""
    cfg = copy.deepcopy(base)  # lists inside DEFAULTS (heavy_locks) must not be shared
    for name, table in data.items():
        if name not in DEFAULTS:
            cfg[name] = table
            continue
        try:
            cfg[name] = memguard_swap.apply_section(DEFAULTS[name], table, where, name, base=cfg[name])
        except ValueError as e:
            bad = (
                next(
                    (
                        k
                        for k in table
                        if k not in DEFAULTS[name] or not memguard_swap.same_type(DEFAULTS[name][k], table[k])
                    ),
                    None,
                )
                if isinstance(table, dict)
                else None
            )
            raise ConfigError(f"{name}.{bad}" if bad is not None else name, str(e)) from None
    return cfg


def load_config(path=CONFIG_PATH):
    """memguard.toml over DEFAULTS; a missing file means DEFAULTS (always a fresh copy)."""
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        data = {}
    return _apply(DEFAULTS, data, path)


def merge_overrides(base, user_cfg_toml, where=USER_CONFIG_PATH):
    """`[modules.memguard.config]` of the user's config.toml text applied over `base`."""
    data = tomllib.loads(user_cfg_toml)
    for part in USER_SECTION:
        data = data.get(part) if isinstance(data, dict) else None
        if data is None:
            return base
    if not isinstance(data, dict):
        raise ConfigError(
            ".".join(USER_SECTION), f"{where}: [{'.'.join(USER_SECTION)}] must be a table, got {type(data).__name__}"
        )
    return _apply(base, data, where)


# ----------------------------------------------------------------------------- rendering
_ESCAPES = {"\\": "\\\\", '"': '\\"', "\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}


def _toml_string(s):
    """A TOML basic string: backslash and quote escaped, control characters (U+0000-U+001F,
    U+007F) as \\uXXXX, everything else (non-ASCII included) verbatim."""
    return (
        '"'
        + "".join(_ESCAPES.get(c) or (f"\\u{ord(c):04X}" if ord(c) < 0x20 or ord(c) == 0x7F else c) for c in s)
        + '"'
    )


def _toml_key(key):
    """Bare when TOML allows it, otherwise a quoted key (dots, spaces, ...)."""
    return key if key and all(c.isascii() and (c.isalnum() or c in "-_") for c in key) else _toml_string(key)


def _toml_value(value):
    """`value` as TOML text: every type tomllib can produce (an unknown section may carry
    any of them), so tomllib.loads(render(cfg)) == cfg."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    return "{" + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items()) + "}"


def _render_known(name, table):
    comment, column, rows = LAYOUT[name]
    lines = [f"[{name}]".ljust(column) + f"# {comment}" if comment else f"[{name}]"]
    for key, trailing in rows:
        if key == "#":
            lines.append(f"# {trailing}" if trailing else "")
        elif key == "#>":
            lines.append(" " * column + f"# {trailing}")
        else:
            row = f"{key} = {_toml_value(table[key])}"
            lines.append(row.ljust(column) + f"# {trailing}" if trailing else row)
    return lines


def render(cfg):
    """`cfg` (the shape of DEFAULTS) as memguard.toml text: header, any top-level value that
    is not a table (TOML wants those before the first table header), the known sections with
    the spec's comments in LAYOUT order, then any other table. tomllib.loads of the result
    equals `cfg`."""
    blocks = [HEADER.rstrip("\n")]
    loose = [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in cfg.items() if not isinstance(v, dict)]
    if loose:
        blocks.append("\n".join(loose))
    for name in LAYOUT:
        if name in cfg:
            blocks.append("\n".join(_render_known(name, cfg[name])))
    for name, table in cfg.items():
        if name not in LAYOUT and isinstance(table, dict):
            lines = [f"[{_toml_key(name)}]"]
            lines.extend(f"{_toml_key(key)} = {_toml_value(value)}" for key, value in table.items())
            blocks.append("\n".join(lines))
    return "\n\n".join(blocks) + "\n"


# ----------------------------------------------------------------------------- CLI
def main(argv=None):
    p = argparse.ArgumentParser(description="memguard.toml: render the merged file or read one key")
    p.add_argument("--config", default=CONFIG_PATH, help="base memguard.toml (default: %(default)s)")
    p.add_argument(
        "--user-config", metavar="FILE", help="config.toml whose [modules.memguard.config] overrides the base"
    )
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--render", metavar="FILE", help="print FILE merged with --user-config as TOML")
    g.add_argument("--get", metavar="SECTION.KEY", help="print one value (lists: one item per line)")
    args = p.parse_args(argv)
    try:
        cfg = load_config(args.render or args.config)
        if args.user_config:
            with open(args.user_config, encoding="utf-8") as f:
                cfg = merge_overrides(cfg, f.read(), args.user_config)
    except (ConfigError, tomllib.TOMLDecodeError, OSError) as e:
        print(f"memguard_config: {e}", file=sys.stderr)
        return 1
    if args.render:
        sys.stdout.write(render(cfg))
        return 0
    section, _, key = args.get.partition(".")
    if section not in cfg or key not in cfg[section]:
        p.error(f"--get {args.get}: no such key")
    value = cfg[section][key]
    for item in value if isinstance(value, list) else [value]:
        print(item if isinstance(item, str) else _toml_value(item))
    return 0


if __name__ == "__main__":
    sys.exit(main())
