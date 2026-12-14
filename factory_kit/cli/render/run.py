"""One line per ``factorykit run watch`` pass (epic #174, issue #180).

Pure: :func:`render_pass` takes the pass number, the report
:meth:`factory_kit.run.driver.Driver.tick` returns and the pass time,
and returns one line with no newline. It reads no store, clock, stream
or environment, so the caller decides the time and the mode.

- Styled (a terminal, or ``FORCE_COLOR``): a status symbol (✗ when the
  pass reported an error, ▲ when it parked work, ● otherwise), the pass
  number, the UTC time of day, the lane outcome, each count that is not
  0 (work driven, dispatched, errors, parked) and the first error, fit
  to ``mode.width``.
- Plain (piped or a machine format): one
  :func:`~factory_kit.cli.style.plain_record`: ``pass``, the number,
  the time, the lane outcome, the stage, dispatch, error and park
  counts, and the first error (``-`` when there is none).

The lane outcome is :data:`MISSING` when the lane did not run: work
was in flight, or the remote was not fresh. Free text passes through
:func:`~factory_kit.cli.style.escape` (a newline becomes ``\\n``), so a
pass is always one line, and through
:func:`factory_kit.diagnostics.views.redact`, as in ``run status``.
"""

import time
from collections.abc import Mapping
from typing import Any

from factory_kit.diagnostics import views

from .. import style
from ..style import Mode

__all__ = ["MISSING", "render_pass"]

#: How a missing value renders.
MISSING = "-"


def _first_error(errors: list[Mapping[str, Any]]) -> str:
    """The first error as ``<where>: <type>: <detail>``, with how many
    more follow; :data:`MISSING` when there is none."""
    if not errors:
        return MISSING
    first = errors[0]
    where = first.get("stage") or first.get("work_key")
    parts = [str(part) for part in (where, first.get("error"),
                                    first.get("detail")) if part]
    text = views.redact(": ".join(parts) or "error")
    if len(errors) > 1:
        text += f" (+{len(errors) - 1} more)"
    return text


def render_pass(number: int, report: Mapping[str, Any], *, at: float,
                mode: Mode) -> str:
    """Pass ``number`` of a watch, whose tick returned ``report`` at
    epoch ``at``, as one line for ``mode``."""
    lane = report["lane"]
    outcome = MISSING if lane is None else str(lane.get("outcome")
                                               or MISSING)
    dispatched = 0 if lane is None else len(lane.get("dispatched") or [])
    stages = len(report["stages"])
    errors = report["errors"]
    parks = len(report["parks"])
    error = _first_error(errors)
    if not mode.styled:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
        return style.plain_record(["pass", number, stamp, outcome, stages,
                                   dispatched, len(errors), parks, error])
    level = "fail" if errors else "warn" if parks else "ok"
    head = f"{style.symbol(level, mode)} " \
        + style.paint("label", f"pass {number}", mode)
    fields = [
        head,
        style.paint("dim", time.strftime("%H:%M:%SZ", time.gmtime(at)), mode),
        style.paint("value", style.escape(outcome), mode)]
    # Only the counts that are not 0, so the error still has room at 80.
    for label, count, role in (("driven", stages, "value"),
                               ("dispatched", dispatched, "value"),
                               ("errors", len(errors), "fail"),
                               ("parked", parks, "warn")):
        if count:
            fields.append(style.paint(role, f"{label} {count}", mode))
    if errors:
        fields.append(style.paint("fail", style.escape(error), mode))
    return style.fit("  ".join(fields), mode.width, mode)
