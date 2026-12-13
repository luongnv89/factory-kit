"""The ``factorykit status`` dashboard (epic #174, issue #178).

Pure: :func:`render` and :func:`render_plain` take the payload
:func:`factory_kit.run.cli.status_payload` returns (the ``run status
--json`` shape: the stage view plus ``repo`` and the ``work`` blocks)
and return text. They read no store, clock, stream or environment.

:func:`render` draws one :func:`~factory_kit.cli.style.box` titled with
the repo name:

- a summary (repo, work and stuck counts, flow, remote), after the
  driver's pause banner when the remote is not fresh;
- ``stages``: each flow stage, then each held or done bucket that holds
  work, with its count, a share meter (its count over all work; an
  empty meter at 0% when there is no work) and the oldest age in it;
- ``work``: one row per stage item, the issue led by a state symbol
  (● moving or done, ▲ held or waiting at a gate, ✗ stuck);
- ``checks``: one row per ``Driver.status()`` block — head SHA, PR,
  verification, preview, approval, merge and queue reason;
- ``stuck``: one row per stuck item; the footer lists the stuck issues.

Each section follows the tiers of :func:`~factory_kit.cli.style.table`
inside the one frame: the full table at 80 cells, low-priority columns
hidden and named on a ``hidden:`` line at 60, and under 60 one stacked
``key: value`` block per record whose values wrap and are never cut, so
every field of every record is shown. No line is wider than
``mode.width``.

:func:`render_plain` is the piped form: one tab-separated record per
line, its type first (``banner``, ``stage``, ``work``, ``check``,
``stuck``), no header, frame or SGR, the same at any width.

Free text (reasons, the banner) passes through
:func:`factory_kit.diagnostics.views.redact`; identifiers, SHAs and URLs
do not, as in ``run status --json``. A missing value renders ``-``; an
unmeasured age or time renders ``unknown``, as ``run status`` does.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from factory_kit.diagnostics import views

from .. import style
from ..style import RULE, Column, Mode

__all__ = ["MISSING", "render", "render_plain"]

#: How a missing value (``None``) renders.
MISSING = "-"

_HELD = frozenset(views.HELD_BUCKETS)

# Column names stay within 10 cells: at 24 columns a stacked label gets
# half the width, and a longer name would be cut.
STAGE_COLUMNS = (
    Column("stage"), Column("count"),
    Column("share", kind="meter", priority=2),
    Column("oldest", priority=3))
WORK_COLUMNS = (
    Column("issue"), Column("stage", min_width=9),
    Column("state", min_width=9), Column("age", priority=2),
    Column("last event", priority=2), Column("tries", priority=3),
    Column("reason", priority=3), Column("work key", priority=4),
    Column("queue", priority=4),
    Column("gates", priority=5), Column("plan gate", priority=5),
    Column("stuck", priority=5), Column("override", priority=5))
CHECK_COLUMNS = (
    Column("issue"), Column("head"), Column("pr", priority=2),
    Column("verify", priority=2), Column("preview", priority=3),
    Column("approval", priority=3), Column("merge", priority=3),
    Column("queue note", priority=4))
STUCK_COLUMNS = (
    Column("issue"), Column("stage"), Column("reasons"),
    Column("work key", priority=2))


def _value(value: Any) -> str:
    if value is None:
        return MISSING
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (list, tuple)):
        return ", ".join(_value(v) for v in value) or "none"
    return str(value)


def _free(value: Any) -> str:
    return MISSING if value is None else views.redact(value)


def _last_event(last: Mapping[str, Any] | None) -> str:
    if last is None:
        return "unknown"
    if last.get("age_s") is None:
        return f"{_value(last.get('kind'))}, age unknown"
    return f"{_value(last.get('kind'))} {views._fmt_age(last['age_s'])} ago"


def _tries(attempts: Mapping[str, Any]) -> str:
    impl = attempts.get("implementation") or {}
    review = attempts.get("review") or {}
    limit = impl.get("limit")
    return (f"impl {_value(impl.get('used'))}/"
            f"{'unknown' if limit is None else limit}, "
            f"review {_value(review.get('used'))}")


def _parts(*values: str | None) -> str:
    """``values`` joined by commas; :data:`MISSING` when none is set."""
    if all(v is None for v in values):
        return MISSING
    return ", ".join(_value(v) for v in values)


def _override(override: Mapping[str, Any] | None) -> str:
    if not override:
        return MISSING
    return (f"skips {_value(override.get('skipped_stages'))} "
            f"({_value(override.get('override_reason'))}, "
            f"{_value(override.get('state'))}) "
            f"{_value(override.get('override_id'))} by "
            f"{_value(override.get('actor_ref'))}")


def _groups(view: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The flow stages, then the held and done buckets holding work."""
    flow = view.get("flow") or []
    return [g for g in view.get("stages") or []
            if g.get("stage") in flow or g.get("items")]


def _stage_rows(view: Mapping[str, Any]) -> list[list[Any]]:
    groups = _groups(view)
    total = sum(int(g.get("count") or 0) for g in view.get("stages") or [])
    rows: list[list[Any]] = []
    for group in groups:
        count = int(group.get("count") or 0)
        items = group.get("items") or []
        ages = [i.get("age_in_stage_s") for i in items]
        known = [a for a in ages if a is not None]
        oldest = (MISSING if not items else
                  views._fmt_age(max(known) if known else None))
        share = count * 100 / total if total else 0
        rows.append([_value(group.get("stage")), count, share, oldest])
    return rows


def _level(item: Mapping[str, Any]) -> str:
    if item.get("stuck"):
        return "fail"
    held = item.get("stage") in _HELD or item.get("gate_requests")
    return "warn" if held else "ok"


def _work_rows(view: Mapping[str, Any],
               mode: Mode | None) -> list[list[Any]]:
    """One row per stage item; ``mode`` None is plain, with no state
    symbol before the issue."""
    rows: list[list[Any]] = []
    for group in view.get("stages") or []:
        for item in group.get("items") or []:
            issue = _value(item.get("issue"))
            if mode is not None:
                glyph = style.symbol(_level(item), replace(mode, tier="none"))
                issue = f"{glyph} #{issue}"
            rows.append([
                issue, _value(item.get("stage")), _value(item.get("state")),
                views._fmt_age(item.get("age_in_stage_s")),
                _last_event(item.get("last_event")),
                _tries(item.get("attempts") or {}),
                _free(item.get("state_reason")),
                _value(item.get("work_key")),
                _value(item.get("queue_state")),
                _value(item.get("gate_requests") or []),
                _value(bool(item.get("awaiting_plan_approval"))),
                _value(item.get("stuck") or []),
                _override(item.get("flow_override"))])
    return rows


def _preview(preview: Mapping[str, Any]) -> str:
    smoke = preview.get("smoke_age_s")
    return _parts(preview.get("state"), preview.get("url"),
                  None if smoke is None else
                  f"smoke {views._fmt_age(smoke)} ago")


def _approval(approval: Mapping[str, Any]) -> str:
    expires = approval.get("expires_epoch")
    return _parts(approval.get("state"), approval.get("request_id"),
                  None if expires is None else
                  f"expires {views._fmt_epoch(expires)}")


def _check_rows(view: Mapping[str, Any], *,
                plain: bool) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for block in view.get("work") or []:
        verification = block.get("verification") or {}
        preview = block.get("preview") or {}
        approval = block.get("approval") or {}
        merge = block.get("merge") or {}
        verify = _value(verification.get("status"))
        if verification.get("reason") is not None:
            verify += f": {_free(verification.get('reason'))}"
        pr = block.get("linked_pr")
        issue = _value(block.get("issue"))
        rows.append([
            issue if plain else f"#{issue}",
            _value(block.get("head_sha")),
            MISSING if pr is None else (str(pr) if plain else f"#{pr}"),
            verify,
            _preview(preview), _approval(approval),
            _parts(merge.get("state"), merge.get("merge_sha")),
            _free(block.get("queue_reason"))])
    return rows


def _stuck_rows(view: Mapping[str, Any], *,
                plain: bool) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for entry in view.get("stuck") or []:
        issue = _value(entry.get("issue"))
        rows.append([issue if plain else f"#{issue}",
                     _value(entry.get("stage")),
                     _value(entry.get("reasons") or []),
                     _value(entry.get("work_key"))])
    return rows


def _summary(view: Mapping[str, Any]) -> list[str]:
    total = sum(int(g.get("count") or 0) for g in view.get("stages") or [])
    flow = ", ".join(_value(s) for s in view.get("flow") or []) or "none"
    lines = [f"repo {_value(view.get('repo'))}",
             f"{total} work, {len(view.get('stuck') or [])} stuck; "
             f"flow: {flow}"]
    remote = view.get("remote")
    if remote:
        lines.append(
            f"remote {_value(remote.get('remote_state'))} since "
            f"{_value(remote.get('since'))}; last success "
            f"{views._fmt_epoch(remote.get('last_success_epoch'))}")
    else:
        lines.append("remote unknown; no reconciliation has completed")
    return lines


def _inner(mode: Mode) -> int:
    return mode.width - 4 if mode.width >= style.FRAME_WIDTH else mode.width


def _wrapped(text: str, role: str, mode: Mode) -> list[str]:
    """Raw ``text`` escaped, wrapped at spaces to the box's inner width
    (a longer word is hard-broken), then painted —
    :func:`~factory_kit.cli.style.box` does not escape lines."""
    width = _inner(mode)
    lines: list[str] = []
    current = ""
    for word in style.escape(text).split(" "):
        joined = f"{current} {word}" if current else word
        if style.cell_width(joined) <= width:
            current = joined
            continue
        if current:
            lines.append(current)
        *full, current = style.wrap_cells(word, width)
        lines += full
    lines.append(current)
    return [style.paint(role, line, mode) for line in lines]


def _table_lines(columns: Sequence[Column], rows: Sequence[Sequence[Any]],
                 mode: Mode) -> list[str]:
    """:func:`~factory_kit.cli.style.table`'s tiers without its frame, so
    several tables share the dashboard's one box."""
    inner = _inner(mode)
    layout = None
    if mode.width >= style.HIDE_WIDTH:
        layout = style._layout(columns, rows, inner,
                               shrink_first=mode.width >= style.FULL_WIDTH)
    if layout is None:
        return style._stacked(columns, rows, inner, mode)
    return style._tabular(columns, rows, *layout, inner, mode)


def _section(heading: str, columns: Sequence[Column],
             rows: Sequence[Sequence[Any]], mode: Mode) -> list[str]:
    lines = [RULE, *_wrapped(heading, "title", mode)]
    if not rows:
        return lines + _wrapped("none", "dim", mode)
    return lines + _table_lines(columns, rows, mode)


def render(view: Mapping[str, Any], *, mode: Mode) -> str:
    """The styled dashboard for ``view`` at ``mode.width``; a plain
    ``mode`` gives :func:`render_plain`."""
    if not mode.styled:
        return render_plain(view)
    body: list[str] = []
    if view.get("banner"):
        body += _wrapped(_free(view["banner"]), "warn", mode)
    for line in _summary(view):
        body += _wrapped(line, "value", mode)
    body += _section("stages", STAGE_COLUMNS, _stage_rows(view), mode)
    body += _section("work", WORK_COLUMNS, _work_rows(view, mode), mode)
    body += _section("checks", CHECK_COLUMNS,
                     _check_rows(view, plain=False), mode)
    stuck = _stuck_rows(view, plain=False)
    if stuck:
        body += _section("stuck", STUCK_COLUMNS, stuck, mode)
    footer = "stuck: " + (", ".join(row[0] for row in stuck) or "none")
    name = _value(view.get("repo")).rstrip("/").rsplit("/", 1)[-1]
    lines = style.box(name, body, footer=footer, mode=mode)
    # Below the frame width nothing closes a line, so a wrapped value
    # could end in a space.
    return "\n".join(line.rstrip(" ") for line in lines)


def render_plain(view: Mapping[str, Any]) -> str:
    """``view`` as tab-separated records, one per line, every field."""
    records: list[list[Any]] = []
    if view.get("banner"):
        records.append(["banner", _free(view["banner"])])
    records += [["stage", name, count, f"{math.floor(share + 0.5)}%", oldest]
                for name, count, share, oldest in _stage_rows(view)]
    records += [["work", *row] for row in _work_rows(view, None)]
    records += [["check", *row] for row in _check_rows(view, plain=True)]
    records += [["stuck", *row] for row in _stuck_rows(view, plain=True)]
    return "\n".join(style.plain_record(r) for r in records)
