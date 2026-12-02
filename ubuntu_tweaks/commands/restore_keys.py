"""``ubuntu-tweak restore-keys [--last | --run NAME] [--commit]``: put back the list settings the engine replaced.

Accessed via: ``bin/ubuntu-tweak restore-keys``.

Before the engine replaces an array-typed dconf key (``enabled-extensions``, ...) it saves the previous value
(``key_backup``). Without flags this lists the backup runs, newest first (a restore run is tagged). ``--last`` shows
what the newest run that is not a restore changed and the value each key had before it (per key, the first backup of
that run); ``--last --commit`` writes those values back through ``/usr/bin/dconf`` and saves the values it replaces as a
new, tagged backup run, so a restore can be undone with ``--run <that run> --commit`` and repeating ``--last --commit``
never flips the keys back. ``--run NAME`` picks any listed run. A key that had no user value is reset. Preview by
default, like every command. Exit 2 when there is nothing to restore, the run is unknown, or ``--commit`` comes without
``--last`` or ``--run``.
Public API: ``register``, ``run``.
"""

from __future__ import annotations

import argparse

from ubuntu_tweaks import env_guard, key_backup
from ubuntu_tweaks.commands._support import say
from ubuntu_tweaks.context import Context
from ubuntu_tweaks.errors import ConfigError
from ubuntu_tweaks.process import CommandError
from ubuntu_tweaks.process import run as run_command


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "restore-keys", help="list the saved previous values of replaced list settings, or restore them"
    )
    parser.add_argument(
        "--last", action="store_true", help="the newest run: show, or with --commit restore, each key's old value"
    )
    parser.add_argument(
        "--run", metavar="NAME", help="a listed run instead of the newest (also a restore run, to undo it)"
    )
    parser.add_argument("--all", action="store_true", help="list every run, not only the newest ten")
    parser.add_argument("--commit", action="store_true", help="write the values back (default: preview only)")
    parser.set_defaults(handler=run, standalone=True)


_LISTED = 10


def _list(args_all: bool) -> int:
    found = key_backup.runs()
    if not found:
        say("info", f"no key backups under {key_backup.backup_root()}")
        return 0
    shown = found if args_all else found[:_LISTED]
    for directory in shown:
        keys = sorted({entry.key for entry in key_backup.entries_of(directory)})
        tag = " (restore)" if key_backup.is_restore(directory) else ""
        print(f"{directory.name}{tag}: {', '.join(keys) or '(unreadable)'}")
    say(
        "info",
        "`ubuntu-tweak restore-keys --last` shows the newest change; add --commit to restore it (`--run NAME` for another)",
    )
    return 0


def _restore(entry: key_backup.Entry) -> None:
    try:
        current = run_command(["dconf", "read", entry.key], capture=True).strip()
        key_backup.record(entry.key, current or None)
        if entry.state == "unset":
            run_command(["dconf", "reset", entry.key])
        else:
            run_command(["dconf", "write", entry.key, str(entry.value)])
    except CommandError as error:
        raise ConfigError(f"cannot restore {entry.key}: {error}") from error


def run(ctx: Context | None, args: argparse.Namespace) -> int:
    if args.commit and not (args.last or args.run):
        raise ConfigError("--commit restores one run: use `restore-keys --last --commit` or `--run NAME --commit`")
    if not (args.last or args.run):
        return _list(args.all)
    if args.run:
        chosen = key_backup.find_run(args.run)
        if chosen is None:
            raise ConfigError(f"no key backup run named {args.run}: `ubuntu-tweak restore-keys` lists them")
    else:
        chosen = key_backup.last_run()
    entries = key_backup.run_entries(chosen) if chosen is not None else []
    if not entries:
        raise ConfigError(f"nothing to restore: no readable key backup under {key_backup.backup_root()}")
    for entry in entries:
        print(f"{entry.key} -> {'reset (it had no user value)' if entry.state == 'unset' else entry.value}")
    if not args.commit:
        say("info", "preview: nothing was written; add --commit to write these values back")
        return 0
    env_guard.require_dconf_write_target(via_cli=True)
    if chosen is not None:
        key_backup.hold(chosen)
    key_backup.mark_restore()
    for entry in entries:
        _restore(entry)
        say("ok", f"restored {entry.key}")
    return 0
