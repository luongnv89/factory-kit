"""``factorykit init --local`` (issue #217).

Prepares the local observation binding for a git checkout without
enabling execution. The command first performs the same read-only
observation as ``factorykit status``; only then does checkout-aware
state resolution publish the checkout binding. It never creates an
intake database, writes a manifest, or accepts any execution authority.
Explicit, legacy and manifest-selected state directories are reused as
they are.
"""

import argparse
import json
import shlex
from pathlib import Path

from ..exitcodes import ExitCode, InputError
from ..options import Options, require_repo_dir
from ._refusal import refused

__all__ = ["cmd_init", "register"]


def register(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
             parent: argparse.ArgumentParser) -> None:
    """Mount ``init`` on the root parser (a :data:`COMMANDS` hook)."""
    parser = subparsers.add_parser(
        "init", parents=[parent],
        help="prepare local observation without enabling execution")
    parser.add_argument("--local", action="store_true", required=True,
                        help="prepare only the local observation binding")
    parser.set_defaults(func=cmd_init)


def _serve_command(opts: Options) -> list[str]:
    command = ["factorykit", "serve", "--repo", opts.repo]
    if opts.sources.get("profile") in {"flag", "env"}:
        command += ["--profile", opts.profile]
    if opts.sources.get("state_dir") in {"flag", "env"}:
        command += ["--state-dir", opts.state_dir]
    return command


def cmd_init(args: argparse.Namespace, opts: Options) -> int:
    """Prepare local observation and print how to reopen its dashboard."""
    from factory_kit.config import paths
    from factory_kit.run import cli as run_cli

    require_repo_dir(opts)
    try:
        if not paths.is_git_checkout(opts.repo):
            raise InputError(
                f"{opts.repo} is not a git checkout",
                hint="run git init or pass --repo <a git checkout>")
        ns = argparse.Namespace(
            repo=opts.repo, state_dir=opts.state_dir,
            state_dir_source=opts.sources.get("state_dir"),
            profile=opts.profile, board=None)
        try:
            run_cli.observe_status(ns)
        except run_cli.Refusal as exc:
            return refused(exc, opts)
        if opts.sources.get('state_dir') == 'checkout':
            state = paths.checkout_state(opts.repo, opts.profile,
                                         initialize=True)
        else:
            state = paths.CheckoutState(
                Path(opts.state_dir),
                'legacy' if opts.sources.get('state_dir') == 'profile'
                else 'explicit')
    except paths.StateError as exc:
        raise InputError(
            str(exc),
            hint="pass --state-dir explicitly after choosing the state owner"
        ) from exc

    command = _serve_command(opts)
    payload = {
        "observation_only": True,
        "state_dir": str(state.path),
        "state_owner": state.kind,
        "serve": shlex.join(command),
        "stop": "Ctrl+C",
        "execution": "requires a separate explicit approval",
        "hosted_writes": "require a separate explicit approval",
    }
    if opts.format == "json":
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print("Local observation only; this command does not enable "
              "execution.")
        print(f"State directory: {state.path}")
        print(f"Reopen the dashboard with: {payload['serve']}")
        print("Stop the dashboard with Ctrl+C. Execution and hosted writes "
              "each require a separate explicit approval.")
    return ExitCode.OK
