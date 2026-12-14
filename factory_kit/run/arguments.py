"""Argument registration for the live driver's subcommands (issue #180).

``python3 -m factory_kit.run`` and ``factorykit run`` build their
subcommand parsers from the same adders, so a flag is declared once.
This module imports only argparse and the event vocabulary, so the
``factorykit`` parser can mount ``run`` without loading
:mod:`factory_kit.run.cli` and the driver behind it.

Each adder takes ``common``: True (the default) also adds ``--repo``
(required) first and, for ``tick``, ``watch`` and ``status``,
``--json`` last, as ``python3 -m factory_kit.run`` declares them.
``factorykit run`` passes False: its global options already carry
``--repo`` and ``--json`` (``--format json``).
"""

import argparse
from collections.abc import Callable

from factory_kit.events.schema import FLOW_OVERRIDE_REASONS

__all__ = ["SUBCOMMANDS"]

#: The help string every subcommand gives ``--actor`` but ``reject``.
_ACTOR_HELP = "GitHub login (default: the credential's verified login)"


def _skip_list(text: str) -> list[str]:
    """``--skip triage,plan`` → a list of stage names (argparse type)."""
    from . import override as _override
    try:
        return _override.parse_skip(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def _issue_number(text: str) -> int:
    """An issue number: a positive integer (argparse type)."""
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not an issue number — give a positive integer")
    return number


def _repo_and_board(parser: argparse.ArgumentParser, common: bool) -> None:
    if common:
        parser.add_argument("--repo", required=True)
    parser.add_argument("--board", help="kanban board slug")


def add_tick_arguments(parser: argparse.ArgumentParser, *,
                       common: bool = True) -> None:
    _repo_and_board(parser, common)
    if common:
        parser.add_argument("--json", action="store_true",
                            help="also print the per-tick report")


def add_watch_arguments(parser: argparse.ArgumentParser, *,
                        common: bool = True) -> None:
    _repo_and_board(parser, common)
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--max-passes", type=int, default=0)
    parser.add_argument("--until-idle", action="store_true")
    if common:
        parser.add_argument("--json", action="store_true")


def add_status_arguments(parser: argparse.ArgumentParser, *,
                         common: bool = True) -> None:
    _repo_and_board(parser, common)
    if common:
        parser.add_argument("--json", action="store_true",
                            help="the stage view plus the per-work blocks "
                                 "as JSON")


def add_approve_arguments(parser: argparse.ArgumentParser, *,
                          common: bool = True) -> None:
    _repo_and_board(parser, common)
    parser.add_argument("--request", required=True,
                        help="merge or gate request id")
    parser.add_argument("--actor", help=_ACTOR_HELP)


def add_reject_arguments(parser: argparse.ArgumentParser, *,
                         common: bool = True) -> None:
    _repo_and_board(parser, common)
    parser.add_argument("--request", required=True)
    parser.add_argument("--actor")
    parser.add_argument("--reason", help="rejection detail")


def add_retry_arguments(parser: argparse.ArgumentParser, *,
                        common: bool = True) -> None:
    _repo_and_board(parser, common)
    parser.add_argument("--issue", required=True, type=int)
    parser.add_argument("--actor", help=_ACTOR_HELP)


def add_triage_confirm_arguments(parser: argparse.ArgumentParser, *,
                                 common: bool = True) -> None:
    _repo_and_board(parser, common)
    parser.add_argument("--issue", required=True, type=_issue_number,
                        help="the issue number")
    parser.add_argument("--actor", help=_ACTOR_HELP)


def add_override_arguments(parser: argparse.ArgumentParser, *,
                           common: bool = True) -> None:
    _repo_and_board(parser, common)
    parser.add_argument("--issue", required=True, type=_issue_number,
                        help="the issue number")
    parser.add_argument("--skip", required=True, type=_skip_list,
                        help="comma-separated stages to skip: triage, plan")
    parser.add_argument("--reason", required=True,
                        choices=FLOW_OVERRIDE_REASONS,
                        help="why the task leaves the flow (enumerated)")
    parser.add_argument("--actor", help=_ACTOR_HELP)


#: Each driver subcommand in help order: its name, its help line and
#: the adder that declares its flags.
SUBCOMMANDS: tuple[tuple[str, str, Callable[..., None]], ...] = (
    ("tick", "one bounded pass", add_tick_arguments),
    ("watch", "tick on an interval", add_watch_arguments),
    ("status", "work per stage, age, attempts, last event and stuck items",
     add_status_arguments),
    ("approve", "operator decision on a request", add_approve_arguments),
    ("reject", "operator rejection", add_reject_arguments),
    ("retry", "operator-authorized generation retry for an issue",
     add_retry_arguments),
    ("triage-confirm",
     "re-confirm an opted-in issue whose triage verdict is needs-human, "
     "so it dispatches", add_triage_confirm_arguments),
    ("override",
     "operator-only, per-task flow override: skip optional stages "
     "(triage, plan) for one issue's current work", add_override_arguments),
)
