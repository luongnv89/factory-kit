"""``factorykit guard`` (epic #174, issue #181).

Runs the test guard, :mod:`factory_kit.verification.testguard`, on the
repository that ``--repo`` names (default: the working directory),
without changing the guard: it fails a pull request that deletes tests,
adds skip or focus markers, or lowers a test file's assertion or test
count, and reads its config from the base revision's
``.factory-kit.yml`` only.

The guard's flags are mirrored one for one, except its ``--repo
OWNER/NAME``, which is ``--github-repo`` here because ``--repo`` is
the global repository-root option. The ``--pr`` co-flags are checked
here, so a usage error names this command's flags. The guard runs in
this process with the working directory set to the repository, and its
JSON verdict (stdout) and finding lines (stderr) pass through
unchanged, as does its exit code:

    0  passed, or failed with an authorized override
    1  findings and no override
    2  usage error
    3  input error: the base revision has no valid .factory-kit.yml, or
       a bad global option, variable or working-tree ``cli:`` value
    4  unable: a git command failed, or an unexpected error
    130 interrupted

Trust: Python imports from the directory it is launched in. Launched
inside the checkout under judgement, ``python3 -m factory_kit guard``
can run that checkout's own ``factory_kit/``, guard code included. To
judge an untrusted checkout, run the kit's own code: ``python3 -P -m
factory_kit guard`` with the kit on ``PYTHONPATH``, or launch from
outside the checkout and pass ``--repo``. This command does not
replace the ``Test guard`` workflow step.

The guard module is imported inside the handler, so ``factorykit
--help`` and ``--version`` never load it.
"""

import argparse
import os

from ..exitcodes import InputError
from ..options import Options

__all__ = ["cmd_guard", "register"]

#: (this command's attribute, the guard's flag), in the guard's order.
_FORWARD = (
    ("base", "--base"),
    ("head", "--head"),
    ("pr", "--pr"),
    ("github_repo", "--repo"),
    ("head_repo", "--head-repo"),
    ("head_ref", "--head-ref"),
    ("workflow", "--workflow"),
)


def register(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
             parent: argparse.ArgumentParser) -> None:
    """Mount ``guard`` on the root parser (a :data:`COMMANDS` hook of
    :mod:`factory_kit.cli.main`)."""
    parser = subparsers.add_parser(
        "guard", parents=[parent],
        help="fail a pull request that weakens its own tests",
        description="Run the test guard on --repo: fail when the range "
                    "deletes tests or their support files, adds skip or "
                    "focus markers, or lowers a test file's assertion or "
                    "test count. Config comes from the base revision's "
                    ".factory-kit.yml. To judge an untrusted checkout, run "
                    "'python3 -P -m factory_kit guard' with the kit on "
                    "PYTHONPATH, or launch from outside the checkout.",
        epilog="exit codes: 0 passed or overridden, 1 findings, 2 usage, "
               "3 input error, 4 unable, 130 interrupted")
    parser.add_argument("--base", required=True,
                        help="base revision (the pull request's base SHA)")
    parser.add_argument("--head", required=True,
                        help="head revision (the pull request's head SHA)")
    parser.add_argument("--pr", type=int,
                        help="pull request number; enables the "
                             "test-change-approved override")
    parser.add_argument("--github-repo", metavar="OWNER/NAME",
                        help="the base repository on GitHub (with --pr)")
    parser.add_argument("--head-repo", metavar="OWNER/NAME",
                        help="the repository the head branch lives in "
                             "(with --pr)")
    parser.add_argument("--head-ref", metavar="BRANCH",
                        help="head branch name (with --pr)")
    parser.add_argument("--workflow", metavar="FILE.yml",
                        help="file name of the guard workflow, e.g. "
                             "test-guard.yml (with --pr)")
    parser.set_defaults(func=cmd_guard, guard_parser=parser)


def _check_override_args(parser: argparse.ArgumentParser,
                         args: argparse.Namespace) -> None:
    """The guard's own ``--pr`` checks, with this command's flag
    names; :meth:`~argparse.ArgumentParser.error` exits 2. The patterns
    are the guard's own, so the two checks cannot drift apart."""
    if args.pr is None:
        return
    from factory_kit.verification import testguard

    if args.pr <= 0:
        parser.error("--pr must be a positive pull request number")
    for flag, value in (("--github-repo", args.github_repo),
                        ("--head-repo", args.head_repo)):
        if not value or not testguard._NWO_RE.match(value):
            parser.error(f"{flag} OWNER/NAME is required with --pr")
    if not args.head_ref:
        parser.error("--head-ref BRANCH is required with --pr")
    if not args.workflow or not testguard._WORKFLOW_RE.match(
            args.workflow):
        parser.error("--workflow FILE.yml is required with --pr, e.g. "
                     "--workflow test-guard.yml")


def guard_argv(args: argparse.Namespace) -> list[str]:
    """The guard's command line for ``args``, each flag as
    ``--flag=value`` so a value that starts with ``-`` is never read
    as a flag."""
    argv = []
    for attr, flag in _FORWARD:
        value = getattr(args, attr, None)
        if value is not None:
            argv.append(f"{flag}={value}")
    return argv


def cmd_guard(args: argparse.Namespace, opts: Options) -> int:
    """Run the guard on ``opts.repo`` and return its exit code."""
    _check_override_args(args.guard_parser, args)
    if not os.path.isdir(opts.repo):
        raise InputError(f"--repo {opts.repo} is not a directory",
                         hint="pass --repo <the repository root>")
    # Imported before the chdir, so the import never resolves against
    # the repository under judgement.
    from factory_kit.verification import testguard

    argv = guard_argv(args)
    previous = os.getcwd()
    os.chdir(opts.repo)
    try:
        return testguard.main(argv)
    finally:
        os.chdir(previous)
