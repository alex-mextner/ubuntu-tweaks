"""``ubuntu-tweak apply [--commit] [--no-sudo]``: preview or run the plan.

Accessed via: ``bin/ubuntu-tweak apply``.

Without ``--commit`` it prints the plan and changes nothing; with ``--commit`` it executes it and
prints ``N changed`` (a second run prints ``0 changed``). ``--no-sudo`` skips root actions and
says so; otherwise root is obtained once, before the first root action (``elevation``, exit 6 when it
cannot be). The work is in ``ubuntu_tweaks.reconcile``, imported lazily because it needs PyGObject.
"""

from __future__ import annotations

import argparse

from ubuntu_tweaks.context import Context


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "apply", help="show the plan that makes the system match modules + profile (--commit runs it)"
    )
    parser.add_argument("--commit", action="store_true", help="execute the plan (default: preview only)")
    parser.add_argument("--no-sudo", action="store_true", help="skip actions that need root and say so")
    parser.set_defaults(handler=run, plans_links=True)  # links into the stable checkout (spec *Checkout*)


def run(ctx: Context, args: argparse.Namespace) -> int:
    from ubuntu_tweaks.commands._support import require_gi, root_session

    require_gi()
    from ubuntu_tweaks import reconcile

    with root_session(args, "apply --commit", skip="apply --commit --no-sudo") as root:
        return reconcile.apply(ctx, commit=args.commit, no_sudo=args.no_sudo, root=root)
