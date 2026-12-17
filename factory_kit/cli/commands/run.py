"""``factorykit run`` — the live driver (epic #174, issue #180).

The subcommands of ``python3 -m factory_kit.run``, mounted under
``factorykit run`` from the same adders
(:data:`factory_kit.run.arguments.SUBCOMMANDS`). ``--repo``,
``--profile``, ``--state-dir`` and ``--json`` are the global options,
so each may come before or after ``run``; ``--json`` is
``--format json``.

- ``status``, ``approve``, ``reject``, ``retry``, ``triage-confirm`` and
  ``override`` run the handlers of :mod:`factory_kit.run.cli` and print
  what they print, with the same exit codes.
- ``tick`` and ``watch`` hold the run lock and drive the driver
  themselves, so the driver's timestamped log goes to stderr and stdout
  holds only the result. ``tick --format json`` prints the report as
  ``python3 -m factory_kit.run tick --json`` does.
- ``watch`` appends exactly one line per pass and never redraws: the
  :func:`~factory_kit.cli.render.run.render_pass` line, or under
  ``--format json`` one compact JSON object (``{"pass": N, ...report}``)
  per line. It stops after ``--max-passes`` or, with ``--until-idle``,
  on the first idle pass, and exits 0; Ctrl+C exits 130.

Exit codes follow the shared table (docs/cli.md). A ``--repo`` that is
not a directory exits 3 before the driver is built or the run lock
taken. A build refusal exits through
:func:`~factory_kit.cli.commands._refusal.refused`: a missing or bad
manifest is 3, an unreadable GitHub identity 4, and every other refusal
(``driver-already-running`` included) 1, with an ``error:`` line. An
unexpected exception exits 4 and Ctrl+C 130, through
:func:`~factory_kit.cli.exitcodes.run_guarded`.
``factory_kit.run.cli`` and the renderer are imported inside the
handlers, so ``factorykit --help`` and ``--version`` never load them.
"""

import argparse
import json
import os
import sys
import time
from collections.abc import Callable

from factory_kit.run.arguments import SUBCOMMANDS

from .. import style
from ..exitcodes import ExitCode
from ..options import Options, require_repo_dir
from ._refusal import refused

__all__ = ["register"]

Handler = Callable[[argparse.Namespace, Options], int]


def _legacy_args(args: argparse.Namespace,
                 opts: Options) -> argparse.Namespace:
    """``args`` with the resolved options in the attributes the
    :mod:`factory_kit.run.cli` handlers read."""
    ns = argparse.Namespace(**vars(args))
    ns.repo = opts.repo
    ns.state_dir = opts.state_dir
    ns.state_dir_source = opts.sources.get("state_dir")
    ns.profile = opts.profile
    ns.json = opts.format == "json"
    return ns


def _stderr_log(message: str) -> None:
    """The driver's log line, on stderr (resolved per call)."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"[{stamp}] {message}", file=sys.stderr, flush=True)


def _delegate(name: str) -> Handler:
    """A handler that runs ``run_cli.<name>`` on the legacy arguments."""
    def handler(args: argparse.Namespace, opts: Options) -> int:
        from factory_kit.run import cli as run_cli

        require_repo_dir(opts)
        try:
            return int(getattr(run_cli, name)(_legacy_args(args, opts)))
        except run_cli.Refusal as exc:
            return refused(exc, opts)
    return handler


def cmd_tick(args: argparse.Namespace, opts: Options) -> int:
    """One bounded pass; under ``--format json`` the report."""
    from factory_kit.run import cli as run_cli

    require_repo_dir(opts)
    ns = _legacy_args(args, opts)
    try:
        fd = run_cli._locked(ns, None)
        try:
            report = run_cli.build(ns, log=_stderr_log).tick()
        finally:
            os.close(fd)
    except run_cli.Refusal as exc:
        return refused(exc, opts)
    if ns.json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return ExitCode.OK


def cmd_watch(args: argparse.Namespace, opts: Options) -> int:
    """Tick every ``--interval`` seconds, one stdout line per pass."""
    from factory_kit.run import cli as run_cli

    from ..render import run as render_run

    require_repo_dir(opts)
    ns = _legacy_args(args, opts)
    try:
        fd = run_cli._locked(ns, None)
        try:
            driver = run_cli.build(ns, log=_stderr_log)
            mode = style.decide(sys.stdout, fmt=opts.format,
                                no_color=opts.no_color)
            passes = 0
            while True:
                report = driver.tick()
                passes += 1
                if ns.json:
                    line = json.dumps({"pass": passes, **report},
                                      sort_keys=True, default=str)
                else:
                    line = render_run.render_pass(passes, report,
                                                  at=time.time(), mode=mode)
                print(line, flush=True)
                if ns.max_passes and passes >= ns.max_passes:
                    return ExitCode.OK
                if ns.until_idle and run_cli.is_idle(report):
                    return ExitCode.OK
                time.sleep(ns.interval)
        finally:
            os.close(fd)
    except run_cli.Refusal as exc:
        return refused(exc, opts)


_HANDLERS: dict[str, Handler] = {
    "tick": cmd_tick,
    "watch": cmd_watch,
    "status": _delegate("cmd_status"),
    "approve": _delegate("cmd_approve"),
    "reject": _delegate("cmd_reject"),
    "retry": _delegate("cmd_retry"),
    "triage-confirm": _delegate("cmd_triage_confirm"),
    "override": _delegate("cmd_override"),
}


def register(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
             parent: argparse.ArgumentParser) -> None:
    """Mount ``run`` and its subcommands on the root parser (a
    :data:`COMMANDS` hook of :mod:`factory_kit.cli.main`)."""
    parser = subparsers.add_parser(
        "run", parents=[parent],
        help="the live driver: tick, watch and operator decisions",
        description="The live factory-kit driver — one bounded pass over "
                    "intake→lane→publish→verify→preview→approval→merge→"
                    "recovery, on demand or on an interval, and the "
                    "operator's decisions.")
    nested = parser.add_subparsers(
        dest="run_command", metavar="<run-command>", required=True,
        help="run 'factorykit run <run-command> --help' for its options")
    for name, help_text, add_arguments in SUBCOMMANDS:
        sub = nested.add_parser(name, parents=[parent], help=help_text,
                                description=help_text)
        add_arguments(sub, common=False)
        sub.set_defaults(func=_HANDLERS[name])
