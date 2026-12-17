"""``factorykit setup`` (epic #174, issue #179).

Mounts the ten commands of :mod:`factory_kit.setup.cli` — plan, apply,
readiness, status, uninstall, remove, upgrade, migrate, repair and
rollback — with the arguments :func:`~factory_kit.setup.cli.register_subcommands`
gives both entry points, and runs the same ``run_<command>`` cores. The old
entry point, ``python3 -m factory_kit.setup``, is unchanged.

The global options replace setup's own: ``--repo`` is the repository,
``--profile`` the operator profile and ``--state-dir`` the state directory.
``setup-state.json``, ``registrations.json``, ``intake.db`` (when present,
and never the profile's) and the flow.extends base cache all live in that
state directory, where ``factorykit status`` reads them; ``--state``, ``--registrations`` and
``--intake-db`` still override one file each.

The commands that write to the repository or the setup state (apply,
readiness, remove, migrate, repair and rollback) never take the
repository from the working directory: without ``--repo`` or
``FACTORYKIT_REPO`` they stop with exit 3 before anything runs. A
repository that is not a directory also exits 3 before anything runs,
for every command that reads it. ``status`` re-verifies owned files on
disk only when the repository was given.

Output:

- ``--format json`` prints the payload exactly as the old entry point
  prints it (``indent=2``, sorted keys), for every command.
- Text for plan, readiness and status is the box of
  :mod:`factory_kit.cli.render.setup` on a terminal (or under ``FORCE_COLOR``)
  and its tab-separated plain form when piped. The other seven commands
  print their JSON payload in every format.
- What the old entry point writes to stderr as ``✗`` / ``○`` lines goes to
  stderr as ``error:`` and status lines.
- After plan, uninstall and upgrade, the next step is a ``factorykit``
  command line naming this repo and state directory: inside the box of
  a plan, else ``hint:`` lines on stderr. The JSON keeps its
  ``review_hint``, which names the old entry point.

Exit codes are the core's: 0 yes, 1 no, 2 usage, 3 input error, 4
unable (:class:`~factory_kit.cli.exitcodes.ExitCode`, docs/cli.md); a
missing or bad repository is 3, an unexpected exception 4 and Ctrl+C
130. :mod:`factory_kit.setup.cli`
is imported when the command is mounted, since its arguments are built
there; the renderer is imported inside the handler.
"""

import argparse
import json
import shlex
import sys
from pathlib import Path

from .. import style
from ..exitcodes import InputError
from ..options import Options, require_repo_dir

__all__ = ["NEEDS_REPO", "cmd_setup", "register"]

#: The commands that write to the repository or the setup state. They
#: never take the repository from the working directory.
NEEDS_REPO = frozenset({"apply", "readiness", "remove", "migrate", "repair",
                        "rollback"})


def register(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
             parent: argparse.ArgumentParser) -> None:
    """Mount ``setup`` and its ten commands on the root parser (a
    :data:`~factory_kit.cli.main.COMMANDS` hook)."""
    from factory_kit.setup import cli as setup_cli

    parser = subparsers.add_parser(
        "setup", parents=[parent],
        help="reviewed setup: plan, apply, readiness and the setup ledger",
        description="Reviewed additive setup and substantive readiness. "
                    "The same commands as 'python3 -m factory_kit.setup', "
                    "with the global options for the repo, profile and "
                    "state directory.")
    commands = parser.add_subparsers(
        dest="setup_command", metavar="<command>", required=True,
        help="run 'factorykit setup <command> --help' for its options")
    setup_cli.register_subcommands(
        commands, parent=parent,
        funcs=dict.fromkeys(setup_cli.CORES, cmd_setup))


def _repo_explicit(opts: Options) -> bool:
    """Whether the repository came from ``--repo`` or ``FACTORYKIT_REPO``
    rather than the working directory."""
    return opts.sources.get("repo") != "cwd"


def _namespace(args: argparse.Namespace, opts: Options, *,
               repo: str | None) -> argparse.Namespace:
    """The arguments the setup cores read, filled from ``opts``: every
    setup file under ``opts.state_dir`` unless its own flag names it."""
    state_dir = Path(opts.state_dir)
    ns = argparse.Namespace(**vars(args))
    ns.repo = repo
    ns.profile = opts.profile
    ns.state_dir = opts.state_dir
    ns.state_dir_source = opts.sources.get("state_dir")
    # Leave the per-file defaults unset: the setup cores resolve them
    # from ns.state_dir at the moment they write. In particular apply
    # claims an unbound checkout only after the plan validates; filling
    # these paths here would accidentally pin the read-only preview.
    ns.state = getattr(args, "state", None)
    ns.registrations = getattr(args, "registrations", None)
    intake = state_dir / "intake.db"
    ns.intake_db = getattr(args, "intake_db", None) or \
        (str(intake) if intake.is_file() else None)
    # Never the profile's intake.db, which the old entry point falls back to.
    ns.intake_fallback = False
    return ns


def _factorykit(opts: Options, *command: str) -> list[str]:
    """``factorykit`` with the profile, then ``command`` with the repo and a
    state directory that is not the profile's own."""
    argv = ["factorykit"]
    if opts.sources.get("profile") != "default":
        argv += ["--profile", opts.profile]
    argv += [*command, "--repo", opts.repo]
    if opts.sources.get("state_dir") in ("flag", "env", "manifest"):
        # A checkout-derived directory is implicit for this same repo and
        # profile; only an operator-chosen directory must be repeated.
        argv += ["--state-dir", opts.state_dir]
    return argv


def _next_steps(command: str, args: argparse.Namespace,
                opts: Options) -> list[str]:
    """The ``factorykit`` commands that act on a reviewed plan from
    ``plan``, ``uninstall`` or ``upgrade``. The payload's own ``review_hint``
    names the old entry point without the repo or state directory, which
    would write the ledger under the profile instead of this state
    directory, so these replace it on screen."""
    accept = {"plan": ("apply", "--accepted-by <you>"),
              "uninstall": ("remove", "--history retain|export|delete "
                                      "--accepted-by <you>"),
              "upgrade": ("migrate", "--accepted-by <you>")}.get(command)
    if accept is None:
        return []
    out = getattr(args, "out", None)
    steps = []
    if out:
        plan_file = shlex.quote(out)
    else:
        plan_file = "<file>"
    if not out and command == "plan" and opts.format != "json":
        # A plan's text on stdout is its render, not the plan, so it is
        # saved first; --manifest is the one argument that shapes it.
        # uninstall and upgrade print the plan JSON itself in every
        # format, so they need no save step.
        save = _factorykit(opts, "setup", command)
        if getattr(args, "manifest", None):
            save += ["--manifest", args.manifest]
        steps.append("save: " + shlex.join(save) + " --out <file>")
    steps.append("accept: " + shlex.join(_factorykit(opts, "setup", accept[0]))
                 + f" --plan {plan_file} {accept[1]}")
    return steps


def cmd_setup(args: argparse.Namespace, opts: Options) -> int:
    """Run one setup command and print its outcome; its exit code."""
    from factory_kit.setup import cli as setup_cli

    from ..render import setup as render_setup

    command = args.setup_command
    err_mode = style.decide(sys.stderr, fmt=opts.format,
                            no_color=opts.no_color)
    if command in NEEDS_REPO and not _repo_explicit(opts):
        raise InputError(
            f"factorykit setup {command} needs the repository",
            hint="pass --repo <the repository root> or set FACTORYKIT_REPO")

    def note(level: str, text: str) -> None:
        line = style.error_line(text, err_mode) if level == "error" \
            else style.status("ok", text, err_mode)
        print(line, file=sys.stderr)

    repo = opts.repo if command != "status" or _repo_explicit(opts) \
        else None
    if repo is not None:
        require_repo_dir(opts)
    outcome = setup_cli.CORES[command](
        _namespace(args, opts, repo=repo), note)
    steps = _next_steps(command, args, opts) if outcome.code in (0, 1) \
        and (outcome.payload is not None or getattr(args, "out", None)) \
        else []
    if outcome.payload is not None and opts.format != "json" and \
            command in render_setup.COMMANDS:
        mode = style.decide(sys.stdout, fmt=opts.format,
                            no_color=opts.no_color)
        print(render_setup.render(command, outcome.payload, mode=mode,
                                  next_steps=steps))
        return outcome.code
    if outcome.payload is not None:
        print(json.dumps(outcome.payload, indent=2, sort_keys=True))
    for step in steps:
        print(style.hint_line(step, err_mode), file=sys.stderr)
    return outcome.code
