"""The ``factorykit`` root command (epic #174, issue #175).

``python3 -m factory_kit`` runs :func:`main`. :func:`build_parser`
builds the root parser with the global options of
:mod:`factory_kit.cli.options` and mounts each subcommand through a
hook in :data:`COMMANDS`. ``--help`` and ``--version`` exit inside
argparse, before :func:`main` resolves any option, so they never read
the manifest or touch the state directory. With no subcommand,
``factorykit`` prints its help and exits 0. Everything after parsing
runs inside :func:`~factory_kit.cli.exitcodes.run_guarded`, which maps
errors, Ctrl+C and crashes to the shared exit codes (issue #177).
"""

import argparse
from collections.abc import Callable, Sequence

from factory_kit import VERSION

from . import exitcodes, options
from .commands import (
    completion,
    discover_harnesses,
    doctor,
    guard,
    init,
    run,
    serve,
    setup,
    status,
)

__all__ = ["COMMANDS", "build_parser", "main"]

#: Subcommand hooks, called in order as ``register(subparsers, parent)``.
#: A hook adds its parser with ``parents=[parent]`` and sets
#: ``func=handler``; :func:`main` calls ``handler(args, opts)`` with the
#: resolved :class:`~factory_kit.cli.options.Options` and exits with the
#: int it returns (see :class:`~factory_kit.cli.exitcodes.ExitCode`).
COMMANDS: list[
    Callable[
        [
            "argparse._SubParsersAction[argparse.ArgumentParser]",
            argparse.ArgumentParser,
        ],
        None,
    ]
] = [
    init.register,
    status.register,
    serve.register,
    guard.register,
    doctor.register,
    discover_harnesses.register,
    run.register,
    setup.register,
    completion.register,
]


def build_parser() -> argparse.ArgumentParser:
    """The root ``factorykit`` parser, every :data:`COMMANDS` hook
    mounted."""
    parent = options.global_parent()
    # argparse colours help and usage errors itself under FORCE_COLOR,
    # before --json, --no-color or TERM=dumb can be read, so it never
    # colours them (btop checks 1-3). Every subparser inherits this
    # through add_subparsers; tests/cli/test_style_e2e.py walks them all.
    parser = argparse.ArgumentParser(
        prog="factorykit",
        parents=[parent],
        color=False,
        description="The factory-kit command line.",
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"factorykit {VERSION}"
    )
    subparsers = parser.add_subparsers(
        dest="command",
        metavar="<command>",
        help="run 'factorykit <command> --help' for its options",
    )
    for register in COMMANDS:
        register(subparsers, parent)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    verbose = getattr(args, "verbose", 0)
    # Two guarded steps: an error from resolve() itself is styled with
    # the raw flags; everything after it with the resolved options, so
    # json from FACTORYKIT_FORMAT or the manifest keeps stderr plain.
    resolved: list[options.Options] = []

    def resolve() -> int:
        resolved.append(options.resolve(args))
        return exitcodes.ExitCode.OK

    code = exitcodes.run_guarded(
        resolve,
        verbose=verbose,
        fmt=getattr(args, "format", "text"),
        no_color=getattr(args, "no_color", False),
    )
    if not resolved:
        return code
    opts = resolved[0]
    return exitcodes.run_guarded(
        lambda: args.func(args, opts),
        verbose=verbose,
        fmt=opts.format,
        no_color=opts.no_color,
    )
