"""``factorykit status`` (epic #174, issue #178).

The dashboard of :mod:`factory_kit.cli.render.status` over the driver's
read-only status data: ``build(recover=False)`` from
:mod:`factory_kit.run.cli`, then
:func:`~factory_kit.run.cli.status_payload`. This handler is the only
impure layer: it reads the manifest, the state directory, git and the
GitHub identity, then picks the output form.

- ``--format json`` prints the payload exactly as ``python3 -m
  factory_kit.run status --json`` does (``indent=2``, sorted keys).
- Text on a terminal (or under ``FORCE_COLOR``) is the styled box at the
  terminal width; piped text is the tab-separated plain form.

A build refusal (:class:`factory_kit.run.cli.Refusal`) maps to the
shared exit codes of :mod:`factory_kit.cli.exitcodes` through
:func:`factory_kit.cli.commands._refusal.refused`: 3 for a manifest or
``flow.extends`` base problem, 4 for an unreadable GitHub identity, 1
with an ``error:`` line on stderr for every other refusal.

``factory_kit.run.cli`` and the renderer are imported inside the
handler, so ``factorykit --help`` and ``--version`` never load them.
"""

import argparse
import json
import sys

from .. import style
from ..exitcodes import ExitCode
from ..options import Options
from ._refusal import refused

__all__ = ["cmd_status", "register"]


def register(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
             parent: argparse.ArgumentParser) -> None:
    """Mount ``status`` on the root parser (a :data:`COMMANDS` hook of
    :mod:`factory_kit.cli.main`)."""
    parser = subparsers.add_parser(
        "status", parents=[parent],
        help="the flow dashboard: stages, work, checks and stuck items",
        description="Where each work is in the flow, how long it has been "
                    "there, its checks and what is stuck. Read-only.")
    parser.add_argument("--board", help="kanban board slug")
    parser.set_defaults(func=cmd_status)


def cmd_status(args: argparse.Namespace, opts: Options) -> int:
    """Print the dashboard; 0 when it is printed, 1 on a refusal."""
    from factory_kit.run import cli as run_cli

    from ..render import status as render_status

    ns = argparse.Namespace(repo=opts.repo, state_dir=opts.state_dir,
                            state_dir_source=opts.sources.get("state_dir"),
                            profile=opts.profile,
                            board=getattr(args, "board", None))
    try:
        driver = run_cli.build(ns, recover=False, readonly=True)
    except run_cli.Refusal as exc:
        return refused(exc, opts)
    payload = run_cli.status_payload(driver)
    if opts.format == "json":
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
        return ExitCode.OK
    mode = style.decide(sys.stdout, fmt=opts.format, no_color=opts.no_color)
    print(render_status.render(payload, mode=mode))
    return ExitCode.OK
