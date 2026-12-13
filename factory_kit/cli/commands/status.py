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
shared exit codes of :mod:`factory_kit.cli.exitcodes`:

- ``manifest-missing``, ``manifest-invalid``, ``manifest-unreadable``
  and the ``flow.extends`` base codes (``schema.FLOW_BASE_CODES``):
  exit 3, an input error;
- ``identity-unreadable`` (the GitHub identity could not be read):
  exit 4, unable;
- every other refusal (``registration-not-enabled``,
  ``identity-mismatch``, ``missing-worker-profile``, ...): exit 1, the
  answer is no, with an ``error:`` line on stderr.

``factory_kit.run.cli`` and the renderer are imported inside the
handler, so ``factorykit --help`` and ``--version`` never load them.
"""

import argparse
import json
import os
import shlex
import sys

from .. import style
from ..exitcodes import ExitCode, InputError, UnableError
from ..options import Options

__all__ = ["cmd_status", "register"]

#: How to fix each refusal that is not an input error.
#: ``registration-not-enabled`` is built per call by :func:`_hint`.
_HINTS = {
    "identity-unreadable": "check 'gh auth status' and the network",
    "identity-mismatch":
        "identity.repo_id in .factory-kit.yml must name this GitHub "
        "repository",
    "missing-worker-profile":
        "create the Hermes profile runtime.roles names, or change it in "
        ".factory-kit.yml",
}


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


def _readiness_command(opts: Options) -> str:
    """The ``factory_kit.setup readiness`` command line for the repo and
    state this status run read, shell-quoted.

    ``--repo`` is required by ``setup readiness``. ``--profile`` is a
    root option of ``factory_kit.setup``, so it goes before
    ``readiness``; it is named only when the profile did not come from
    the default. A state directory that is not the profile's own is
    passed as ``--state-dir`` (the flow.extends base cache) and
    ``--registrations`` inside it, since ``setup`` otherwise writes the
    registration under the profile and status would not find it."""
    argv = ["python3", "-m", "factory_kit.setup"]
    if opts.sources.get("profile") != "default":
        argv += ["--profile", opts.profile]
    argv += ["readiness", "--repo", opts.repo]
    if opts.sources.get("state_dir") != "profile":
        argv += ["--state-dir", opts.state_dir, "--registrations",
                 os.path.join(opts.state_dir, "registrations.json")]
    return shlex.join(argv)


def _hint(reason: str, opts: Options) -> str | None:
    if reason == "registration-not-enabled":
        return ("register the repo and pass readiness: "
                + _readiness_command(opts))
    return _HINTS.get(reason)


def _input_hint(reason: str, opts: Options) -> str:
    repo = opts.repo
    if reason == "manifest-invalid":
        return f"fix {repo}/.factory-kit.yml"
    if reason.startswith("manifest-"):
        # A missing file is reported as manifest-unreadable too.
        return (f"pass --repo <the repository root>; "
                f"{repo}/.factory-kit.yml must exist and be readable")
    return ("refresh the cached flow.extends base: "
            + _readiness_command(opts))


def cmd_status(args: argparse.Namespace, opts: Options) -> int:
    """Print the dashboard; 0 when it is printed, 1 on a refusal."""
    from factory_kit.config.schema import FLOW_BASE_CODES
    from factory_kit.run import cli as run_cli

    from ..render import status as render_status

    ns = argparse.Namespace(repo=opts.repo, state_dir=opts.state_dir,
                            profile=opts.profile,
                            board=getattr(args, "board", None))
    try:
        driver = run_cli.build(ns, recover=False)
    except run_cli.Refusal as exc:
        message = f"{exc.reason}: {exc.detail}" if exc.detail else exc.reason
        if exc.reason.startswith("manifest-") or \
                exc.reason in FLOW_BASE_CODES:
            raise InputError(message,
                             hint=_input_hint(exc.reason, opts))
        if exc.reason == "identity-unreadable":
            raise UnableError(message, hint=_HINTS[exc.reason])
        mode = style.decide(sys.stderr, fmt=opts.format,
                            no_color=opts.no_color)
        print(style.error_line(message, mode), file=sys.stderr)
        hint = _hint(exc.reason, opts)
        if hint is not None:
            print(style.hint_line(hint, mode), file=sys.stderr)
        return ExitCode.NO
    payload = run_cli.status_payload(driver)
    if opts.format == "json":
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
        return ExitCode.OK
    mode = style.decide(sys.stdout, fmt=opts.format, no_color=opts.no_color)
    print(render_status.render(payload, mode=mode))
    return ExitCode.OK
