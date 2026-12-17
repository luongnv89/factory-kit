"""``factorykit doctor`` (epic #174, issue #182).

Read-only environment checks, one line each. ``--scope all`` keeps the
legacy order: ``python``, ``git``, ``gh-auth``, ``hermes``,
``state-dir`` and ``manifest``. ``local`` runs only Python, git, the
state directory and the manifest; ``execution`` adds Hermes to those;
``publication`` adds GitHub authentication. The checks are:

- ``python``: the interpreter is at least :data:`PYTHON_MIN_VERSION`;
- ``git``: ``git`` is on PATH and ``git --version`` runs;
- ``gh-auth``: ``gh`` is on PATH and ``gh auth status`` exits 0;
- ``hermes``: ``hermes --version`` reads at least
  :data:`factory_kit.setup.readiness.HERMES_MIN_VERSION`, parsed the way
  ``setup readiness`` parses it;
- ``state-dir``: the state directory is writable, or does not exist yet
  under a writable parent (warn). It is never created;
- ``manifest``: ``<repo>/.factory-kit.yml`` validates. A missing file or
  a ``flow.extends`` base cache problem (missing, changed, or invalid
  for this manifest: any ``FlowBaseError``) warns; an invalid or
  unreadable file fails.

Each check is a ``{"name", "level", "detail"}`` dict, ``level`` one of
``ok``, ``warn`` or ``fail`` (:data:`factory_kit.cli.style.LEVELS`).
The exit is 1 (no) when any check fails, else 0; warnings alone exit 0.

- ``--format json`` prints the list of checks (``indent=2``, sorted
  keys).
- Text on a terminal (or under ``FORCE_COLOR``) is one
  ``<symbol> <level>  <name>  <detail>`` line per check (``● ok``,
  ``▲ warn``, ``✗ fail``); piped text is one tab-separated
  ``name level detail`` record per check.

The checks read the machine only through a :class:`Probes` seam
(``which``, ``run``, ``version_info``, ``access``), so tests run them
against fake tools. :func:`default_probes` imports
``factory_kit.setup.readiness`` (and the publication remote it loads)
only when the checks run, so ``factorykit --help`` never loads it.
"""

import argparse
import json
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

from .. import style
from ..exitcodes import ExitCode
from ..options import MANIFEST, Options

__all__ = ["cmd_doctor", "register"]

#: The oldest Python factory-kit runs on.
PYTHON_MIN_VERSION = (3, 14)

#: Write and search: what creating a file in a directory needs.
_WRITABLE = os.W_OK | os.X_OK

Check = dict[str, str]


class RunResult(TypedDict):
    """What ``setup readiness``'s runner returns for one command."""

    ok: bool
    code: int | None
    out: str


@dataclass(frozen=True)
class Probes:
    """How the checks read the machine. ``which(name)`` resolves a tool
    on PATH (None when absent), ``run(argv)`` returns the
    ``{"ok", "code", "out"}`` dict of ``setup readiness``'s runner,
    ``version_info`` is the interpreter version and ``access(path,
    mode)`` is :func:`os.access`."""

    which: Callable[[str], str | None]
    run: Callable[[list[str]], RunResult]
    version_info: tuple[int, ...]
    access: Callable[[str, int], bool]


def default_probes() -> Probes:
    """The real machine: :func:`shutil.which`, the readiness runner,
    :data:`sys.version_info` and :func:`os.access`."""
    from factory_kit.setup import readiness

    return Probes(which=shutil.which, run=readiness._run,
                  version_info=tuple(sys.version_info[:3]),
                  access=os.access)


def register(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
             parent: argparse.ArgumentParser) -> None:
    """Mount ``doctor`` on the root parser (a :data:`COMMANDS` hook of
    :mod:`factory_kit.cli.main`)."""
    parser = subparsers.add_parser(
        "doctor", parents=[parent],
        help="check Python, git, gh auth, Hermes, the state directory "
             "and .factory-kit.yml",
        description="One line per environment check: ok, warn or fail. "
                    "Exits 1 when any check fails. Read-only.")
    parser.add_argument("--scope", choices=("local", "execution",
                                             "publication", "all"),
                        default="all",
                        help="which capability diagnostics to run "
                             "(default: all)")
    parser.set_defaults(func=cmd_doctor)


def _check(name: str, level: str, detail: str) -> Check:
    return {"name": name, "level": level, "detail": detail}


def _first_line(text: str) -> str:
    return text.splitlines()[0] if text else ""


def _dotted(version: Sequence[int]) -> str:
    return ".".join(map(str, version))


def check_python(probes: Probes) -> Check:
    found = _dotted(probes.version_info)
    if tuple(probes.version_info) < PYTHON_MIN_VERSION:
        return _check("python", "fail",
                      f"python {found}; factory-kit needs >= "
                      f"{_dotted(PYTHON_MIN_VERSION)}")
    return _check("python", "ok", f"python {found}")


def check_git(probes: Probes) -> Check:
    git = probes.which("git")
    if git is None:
        return _check("git", "fail", "git not found on PATH; install git")
    result = probes.run([git, "--version"])
    if not result["ok"]:
        return _check("git", "fail", f"git --version failed: "
                      f"{_first_line(result['out']) or 'no output'}")
    return _check("git", "ok", _first_line(result["out"]) or git)


def check_gh_auth(probes: Probes) -> Check:
    gh = probes.which("gh")
    if gh is None:
        return _check("gh-auth", "fail",
                      "gh not found on PATH; install the GitHub CLI")
    result = probes.run([gh, "auth", "status"])
    if result["ok"]:
        return _check("gh-auth", "ok", "gh is authenticated")
    if result["code"] is None:
        # The runner's own reason (timed out, an OS error), never gh's
        # output, which can name the token.
        return _check("gh-auth", "fail",
                      f"gh auth status did not run: {result['out']}")
    return _check("gh-auth", "fail",
                  "gh is not authenticated; run 'gh auth login'")


def check_hermes(probes: Probes) -> Check:
    from factory_kit.setup.readiness import HERMES_MIN_VERSION, _semver

    pin = _dotted(HERMES_MIN_VERSION)
    hermes = probes.which("hermes")
    if hermes is None:
        return _check("hermes", "fail", f"hermes not found on PATH; "
                      f"install Hermes >= {pin}")
    # The version half of readiness._collect_hermes, so a real
    # `hermes --version` reads the same here as in setup readiness.
    result = probes.run([hermes, "--version"])
    if not result["ok"]:
        return _check("hermes", "fail", _first_line(result["out"])
                      or "hermes --version failed")
    version = _semver(_first_line(result["out"]) or None)
    if version is None:
        return _check("hermes", "fail",
                      "hermes --version printed no version")
    if version < HERMES_MIN_VERSION:
        return _check("hermes", "fail", f"hermes {_dotted(version)}; "
                      f"upgrade Hermes to >= {pin}")
    return _check("hermes", "ok", f"hermes {_dotted(version)}")


def check_state_dir(state_dir: str, probes: Probes) -> Check:
    """Read-only: the directory is never created."""
    path = Path(state_dir)
    if path.exists():
        if not path.is_dir():
            return _check("state-dir", "fail",
                          f"{path} is not a directory")
        if probes.access(str(path), _WRITABLE):
            return _check("state-dir", "ok", f"{path} is writable")
        return _check("state-dir", "fail", f"{path} is not writable")
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if parent.is_dir() and probes.access(str(parent), _WRITABLE):
        return _check("state-dir", "warn",
                      f"{path} does not exist yet; {parent} is writable")
    return _check("state-dir", "fail",
                  f"{path} does not exist and {parent} is not writable")


def check_manifest(opts: Options) -> Check:
    """``<repo>/.factory-kit.yml`` loaded as the driver loads it, with
    the errors mapped as :func:`factory_kit.run.cli._manifest` maps
    them."""
    from factory_kit.config import flow_extends
    from factory_kit.config.schema import (ConfigError, FlowBaseError,
                                           load_manifest_file)

    from ._refusal import readiness_command

    path = os.path.join(opts.repo, MANIFEST)
    # yamlmini reports a missing file as a ParseError, like any other
    # unreadable one, so a missing manifest is told apart up front.
    if not os.path.lexists(path):
        return _check("manifest", "warn", f"{path} does not exist")
    try:
        load_manifest_file(
            path, flow_base=flow_extends.cache_reader(opts.state_dir))
    except FlowBaseError as exc:
        return _check("manifest", "warn",
                      f"{exc.code}: refresh the cached flow.extends base: "
                      f"{readiness_command(opts)}")
    except ConfigError as exc:
        return _check("manifest", "fail", str(exc))
    except Exception as exc:
        return _check("manifest", "fail", f"unreadable: {exc}")
    return _check("manifest", "ok", f"{path} is valid")


def run_checks(opts: Options, probes: Probes | None = None, *,
               scope: str = "all") -> list[Check]:
    """The checks for ``scope``: local state and manifest are common;
    GitHub authentication is publication diagnostics and Hermes is
    execution diagnostics. ``all`` preserves the legacy order."""
    if probes is None:
        probes = default_probes()
    checks = [check_python(probes), check_git(probes)]
    if scope in ("all", "publication"):
        check = check_gh_auth(probes)
        if scope == "publication" and check["level"] == "fail":
            check = dict(check, detail=check["detail"] +
                         "; install the GitHub CLI and run "
                         "'gh auth login' — publication diagnostics do "
                         "not grant merge or publication authority")
        checks.append(check)
    if scope in ("all", "execution"):
        check = check_hermes(probes)
        if scope == "execution" and check["level"] == "fail":
            check = dict(check, detail=check["detail"] +
                         "; install Hermes or fix PATH, then configure "
                         "the profile and provider login the manifest "
                         "requires")
        checks.append(check)
    checks += [check_state_dir(opts.state_dir, probes),
               check_manifest(opts)]
    return checks


def render(checks: Sequence[Check], mode: style.Mode) -> list[str]:
    """One line per check: styled, or a plain ``name level detail``
    record. A styled line is never cut, so a long detail keeps its
    remedy; the terminal wraps it."""
    if not mode.styled:
        return [style.plain_record([c["name"], c["level"], c["detail"]])
                for c in checks]
    name_w = max(len(c["name"]) for c in checks)
    lines = []
    for c in checks:
        badge = style.status(c["level"], c["level"], mode)
        pad = " " * (len("fail") - len(c["level"]))
        lines.append(f"{badge}{pad}  {style.escape(c['name']).ljust(name_w)}"
                     f"  {style.escape(c['detail'])}")
    return lines


def cmd_doctor(args: argparse.Namespace, opts: Options) -> int:
    """Print the checks; 1 when any fails, else 0."""
    checks = run_checks(opts, scope=getattr(args, "scope", "all"))
    if opts.format == "json":
        print(json.dumps(checks, indent=2, sort_keys=True))
    else:
        mode = style.decide(sys.stdout, fmt=opts.format,
                            no_color=opts.no_color)
        print("\n".join(render(checks, mode)))
    if any(c["level"] == "fail" for c in checks):
        return ExitCode.NO
    return ExitCode.OK
