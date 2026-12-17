"""How a driver build refusal exits under ``factorykit`` (issues #178, #180).

``factorykit status`` and ``factorykit run`` share :func:`refused`,
which maps a :class:`factory_kit.run.cli.Refusal` to the exit codes of
:mod:`factory_kit.cli.exitcodes`:

- ``manifest-missing``, ``manifest-invalid``, ``manifest-unreadable``
  and the ``flow.extends`` base codes (``schema.FLOW_BASE_CODES``):
  exit 3, an input error;
- ``identity-unreadable`` (the GitHub identity could not be read):
  exit 4, unable;
- every other refusal (``registration-not-enabled``,
  ``identity-mismatch``, ``missing-worker-profile``,
  ``driver-already-running``, ...): exit 1, the answer is no, with an
  ``error:`` line on stderr and a ``hint:`` line when one is known.
"""

import os
import shlex
import sys
from typing import Protocol

from .. import style
from ..exitcodes import ExitCode, InputError, UnableError
from ..options import Options

__all__ = ["input_hint", "readiness_command", "refused"]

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
    "driver-already-running":
        "wait for the running 'run tick' or 'run watch' on this state "
        "directory to finish, or stop it",
}


class RefusalLike(Protocol):
    """The shape of :class:`factory_kit.run.cli.Refusal`, named here so
    this module does not import the driver."""

    reason: str
    detail: str | None


def readiness_command(opts: Options) -> str:
    """The ``factory_kit.setup readiness`` command line for the repo and
    state this run read, shell-quoted.

    ``--repo`` is required by ``setup readiness``. ``--profile`` is a
    root option of ``factory_kit.setup``, so it goes before
    ``readiness``; it is named only when the profile did not come from
    the default. A state directory that is not the profile's own is
    passed as ``--state-dir`` (the flow.extends base cache) and
    ``--registrations`` inside it, since ``setup`` otherwise writes the
    registration under the profile and the driver would not find it."""
    argv = ["python3", "-m", "factory_kit.setup"]
    if opts.sources.get("profile") != "default":
        argv += ["--profile", opts.profile]
    argv += ["readiness", "--repo", opts.repo]
    if opts.sources.get("state_dir") in ("flag", "env", "manifest"):
        argv += ["--state-dir", opts.state_dir, "--registrations",
                 os.path.join(opts.state_dir, "registrations.json")]
    return shlex.join(argv)


def _hint(reason: str, opts: Options) -> str | None:
    if reason == "registration-not-enabled":
        return ("register the repo and pass readiness: "
                + readiness_command(opts))
    return _HINTS.get(reason)


def input_hint(reason: str, opts: Options) -> str:
    """The hint of an input-error refusal: a manifest or a
    ``flow.extends`` base code."""
    repo = opts.repo
    if reason == "manifest-invalid":
        return f"fix {repo}/.factory-kit.yml"
    if reason.startswith("manifest-"):
        # A missing file is reported as manifest-unreadable too.
        return (f"pass --repo <the repository root>; "
                f"{repo}/.factory-kit.yml must exist and be readable")
    return ("refresh the cached flow.extends base: "
            + readiness_command(opts))


def refused(exc: RefusalLike, opts: Options) -> int:
    """Report the refusal ``exc``: raise :class:`InputError` or
    :class:`UnableError` for exit 3 or 4, else print the ``error:`` and
    ``hint:`` lines on stderr and return 1."""
    from factory_kit.config.schema import FLOW_BASE_CODES

    message = f"{exc.reason}: {exc.detail}" if exc.detail else exc.reason
    if exc.reason.startswith("manifest-") or exc.reason in FLOW_BASE_CODES:
        raise InputError(message, hint=input_hint(exc.reason, opts))
    if exc.reason == "identity-unreadable":
        raise UnableError(message, hint=_HINTS[exc.reason])
    mode = style.decide(sys.stderr, fmt=opts.format, no_color=opts.no_color)
    print(style.error_line(message, mode), file=sys.stderr)
    hint = _hint(exc.reason, opts)
    if hint is not None:
        print(style.hint_line(hint, mode), file=sys.stderr)
    return ExitCode.NO
