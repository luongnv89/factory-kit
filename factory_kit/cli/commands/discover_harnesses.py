"""``factorykit discover-harnesses`` (issue #243).

Read-only discovery of the harness runtimes available on this machine,
plus a runtime configuration proposal built only from what is found.
The main agent runs it when setting up a project to learn which
harnesses exist here before writing a manifest.

Each known harness runtime (:data:`KNOWN_HARNESSES`) is probed on PATH:
its binary is resolved with ``which`` and, when present, ``--version``
is run and parsed the way ``setup readiness`` parses it. Every harness
gets its own record, so each discovered harness is identified
distinctly by its ``runtime.name`` value, its binary, its version and
whether it is usable (present and at or above its minimum version).

The proposal names only usable harnesses — the constraint that the
configuration use existing harnesses already on the machine. When no
harness is usable the proposal is ``null`` and nothing is named.

- ``--format json`` prints ``{"harnesses": [...], "proposed_config":
  {...} | null}`` (``indent=2``, sorted keys).
- Text on a terminal (or under ``FORCE_COLOR``) is one styled
  ``<symbol> <level>  <runtime>  <detail>`` line per harness plus a
  final ``proposed`` line; piped text is one tab-separated
  ``runtime level detail`` record per line.

The exit is 0 when a configuration can be proposed (at least one usable
harness), else 1. Discovery reads the machine only through a
:class:`Probes` seam (``which``, ``run``), so tests run it against fake
tools. :func:`default_probes` imports ``factory_kit.setup.readiness``
only when discovery runs, so ``factorykit --help`` never loads it.
"""

import argparse
import json
import shutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypedDict

from .. import style
from ..exitcodes import ExitCode
from ..options import Options

__all__ = [
    "HarnessSpec",
    "KNOWN_HARNESSES",
    "Probes",
    "cmd_discover_harnesses",
    "default_probes",
    "discover",
    "propose_config",
    "register",
    "render",
]


class RunResult(TypedDict):
    """What ``setup readiness``'s runner returns for one command."""

    ok: bool
    code: int | None
    out: str


@dataclass(frozen=True)
class Probes:
    """How discovery reads the machine. ``which(name)`` resolves a tool
    on PATH (None when absent) and ``run(argv)`` returns the
    ``{"ok", "code", "out"}`` dict of ``setup readiness``'s runner."""

    which: Callable[[str], str | None]
    run: Callable[[list[str]], RunResult]


def default_probes() -> Probes:
    """The real machine: :func:`shutil.which` and the readiness runner."""
    from factory_kit.setup import readiness

    return Probes(which=shutil.which, run=readiness._run)


@dataclass(frozen=True)
class HarnessSpec:
    """One known harness runtime and the PATH binary that provides it."""

    runtime: str  # the config ``runtime.name`` value
    binary: str  # the executable looked up on PATH


#: The known harness runtimes, in preference order. Mirrors
#: ``config.schema.SUPPORTED_RUNTIMES``; each names the binary that
#: provides it. Discovery reports only these — an admitted runtime
#: fragment, never a probe for arbitrary executables.
KNOWN_HARNESSES = (
    HarnessSpec(runtime="hermes-kanban", binary="hermes"),
    HarnessSpec(runtime="vibe", binary="vibe"),
)


def _min_versions() -> dict[str, tuple[int, ...]]:
    """``runtime.name`` -> minimum accepted version. Imported lazily so
    ``factorykit --help`` never loads ``setup.readiness``."""
    from factory_kit.setup.readiness import HERMES_MIN_VERSION
    from factory_kit.execution.vibe import VIBE_MIN_VERSION

    return {
        "hermes-kanban": HERMES_MIN_VERSION,
        "vibe": VIBE_MIN_VERSION,
    }


def _first_line(text: str) -> str:
    return text.splitlines()[0] if text else ""


def _dotted(version: Sequence[int]) -> str:
    return ".".join(map(str, version))


def discover(probes: Probes | None = None) -> list[dict]:
    """Probe each known harness; return one record per harness, in
    :data:`KNOWN_HARNESSES` order. A record carries ``runtime``,
    ``binary``, ``found``, ``path``, ``version`` (dotted or None),
    ``usable`` and a human ``detail``."""
    if probes is None:
        probes = default_probes()
    from factory_kit.setup.readiness import _semver

    pins = _min_versions()
    records = []
    for spec in KNOWN_HARNESSES:
        pin = pins.get(spec.runtime)
        path = probes.which(spec.binary)
        if path is None:
            records.append(
                {
                    "runtime": spec.runtime,
                    "binary": spec.binary,
                    "found": False,
                    "path": None,
                    "version": None,
                    "usable": False,
                    "detail": f"{spec.binary} not found on PATH",
                }
            )
            continue
        result = probes.run([path, "--version"])
        version = _semver(_first_line(result["out"]) or None) if result["ok"] else None
        usable = version is not None and pin is not None and version >= pin
        if not result["ok"]:
            detail = _first_line(result["out"]) or f"{spec.binary} --version failed"
        elif version is None:
            detail = f"{spec.binary} --version printed no version"
        elif pin is not None and version < pin:
            detail = f"{spec.binary} {_dotted(version)}; need >= {_dotted(pin)}"
        else:
            detail = f"{spec.binary} {_dotted(version)}"
        records.append(
            {
                "runtime": spec.runtime,
                "binary": spec.binary,
                "found": True,
                "path": path,
                "version": _dotted(version) if version else None,
                "usable": usable,
                "detail": detail,
            }
        )
    return records


def propose_config(records: Sequence[dict]) -> dict | None:
    """A ``runtime`` config fragment built only from usable discovered
    harnesses, or None when none is usable. The first usable harness in
    discovery order is proposed; a harness that is not on the machine is
    never named."""
    for record in records:
        if record["usable"]:
            return {"runtime": {"name": record["runtime"]}}
    return None


def _level(record: dict) -> str:
    if record["usable"]:
        return "ok"
    return "warn" if record["found"] else "fail"


def render(
    records: Sequence[dict], proposal: dict | None, mode: style.Mode
) -> list[str]:
    """One line per harness plus a final ``proposed`` line: styled, or
    plain ``runtime level detail`` records."""
    if proposal is not None:
        proposed = ("proposed", "ok", f"runtime.name: {proposal['runtime']['name']}")
    else:
        proposed = ("proposed", "fail", "no usable harness found; nothing proposed")
    rows = [(r["runtime"], _level(r), r["detail"]) for r in records]
    rows.append(proposed)
    if not mode.styled:
        return [style.plain_record(list(row)) for row in rows]
    name_w = max(len(row[0]) for row in rows)
    lines = []
    for name, level, detail in rows:
        badge = style.status(level, level, mode)
        pad = " " * (len("fail") - len(level))
        lines.append(
            f"{badge}{pad}  {style.escape(name).ljust(name_w)}  {style.escape(detail)}"
        )
    return lines


def register(
    subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
    parent: argparse.ArgumentParser,
) -> None:
    """Mount ``discover-harnesses`` on the root parser (a
    :data:`COMMANDS` hook of :mod:`factory_kit.cli.main`)."""
    parser = subparsers.add_parser(
        "discover-harnesses",
        parents=[parent],
        help="list the harness runtimes on this machine and propose a config",
        description="Read-only discovery of the harness runtimes "
        "available on this machine, and a runtime "
        "configuration proposal built only from the "
        "harnesses found. Exits 0 when a configuration can "
        "be proposed, 1 when no usable harness is present.",
    )
    parser.set_defaults(func=cmd_discover_harnesses)


def cmd_discover_harnesses(args: argparse.Namespace, opts: Options) -> int:
    """Print the discovery and proposal; 0 when a config is proposed,
    else 1."""
    records = discover()
    proposal = propose_config(records)
    if opts.format == "json":
        print(
            json.dumps(
                {"harnesses": records, "proposed_config": proposal},
                indent=2,
                sort_keys=True,
            )
        )
    else:
        mode = style.decide(sys.stdout, fmt=opts.format, no_color=opts.no_color)
        print("\n".join(render(records, proposal, mode)))
    return ExitCode.OK if proposal is not None else ExitCode.NO
