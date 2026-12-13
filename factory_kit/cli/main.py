"""The ``factorykit`` root command (epic #174, issue #175).

``python3 -m factory_kit`` runs :func:`main`. :func:`build_parser`
builds the root parser with the global options of
:mod:`factory_kit.cli.options` and mounts each subcommand through a
hook in :data:`COMMANDS`. ``--help`` and ``--version`` exit inside
argparse, before :func:`main` resolves any option, so they never read
the manifest or touch the state directory. With no subcommand,
``factorykit`` prints its help and exits 0.
"""

import argparse
import sys
from collections.abc import Callable, Sequence

from factory_kit import VERSION

from . import options, style

__all__ = ["COMMANDS", "build_parser", "main"]

#: Subcommand hooks, called in order as ``register(subparsers, parent)``.
#: A hook adds its parser with ``parents=[parent]`` and sets
#: ``func=handler``; :func:`main` calls ``handler(args, opts)`` with the
#: resolved :class:`~factory_kit.cli.options.Options` and exits with the
#: int it returns.
COMMANDS: list[Callable[
    ["argparse._SubParsersAction[argparse.ArgumentParser]",
     argparse.ArgumentParser], None]] = []

#: Exit status for an input error: a bad variable or manifest value.
EXIT_INPUT = 3


def build_parser() -> argparse.ArgumentParser:
    """The root ``factorykit`` parser, every :data:`COMMANDS` hook
    mounted."""
    parent = options.global_parent()
    parser = argparse.ArgumentParser(
        prog="factorykit", parents=[parent],
        description="The factory-kit command line.")
    parser.add_argument("-V", "--version", action="version",
                        version=f"factorykit {VERSION}")
    subparsers = parser.add_subparsers(
        dest="command", metavar="<command>",
        help="run 'factorykit <command> --help' for its options")
    for register in COMMANDS:
        register(subparsers, parent)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        opts = options.resolve(args)
    except options.OptionError as exc:
        mode = style.decide(sys.stderr,
                            no_color=getattr(args, "no_color", False))
        print(style.error_line(exc.message, mode), file=sys.stderr)
        if exc.hint:
            print(style.hint_line(exc.hint, mode), file=sys.stderr)
        return EXIT_INPUT
    return args.func(args, opts)
