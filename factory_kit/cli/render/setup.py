"""The ``factorykit setup`` renders (epic #174, issue #179).

Pure: :func:`render` and :func:`render_plain` take one of the payloads
:mod:`factory_kit.setup.cli` prints as JSON and return text. They read no
store, clock, stream or environment. Three payloads have a render:

- ``plan`` — :func:`factory_kit.setup.plan.inspect`: whether it is
  appliable, its digest and manifest, then its entries, conflicts,
  findings and notes;
- ``readiness`` — :func:`factory_kit.setup.readiness.run_setup_checked`
  and the reduced ``record_flow_base_blocked`` report: the verdict, the
  version set, each prerequisite check and each blocker;
- ``status`` — the setup ledger: owned files (with their state on disk
  when the repo was given), remote effects, migrations and events.

:func:`render` draws one :func:`~factory_kit.cli.style.box` per payload. Each
section follows the tiers of :func:`~factory_kit.cli.style.table`: the full
table at 80 cells, low-priority columns hidden at 60, and under 60 one
stacked ``key: value`` block per record, so every field is shown. No line
is wider than ``mode.width``. ``next_steps`` are command lines the caller built
for the operator's next step; they are shown as given.

:func:`render_plain` is the piped form: one tab-separated record per line,
its type first, no header, frame or SGR, the same at any width. A missing
value renders ``-``.
"""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .. import style
from ..style import RULE, Column, Mode

__all__ = ["COMMANDS", "MISSING", "render", "render_plain"]

#: How a missing value (``None``) renders.
MISSING = "-"

# Column names stay within 10 cells: at 24 columns a stacked label gets
# half the width, and a longer name would be cut.
ENTRY_COLUMNS = (
    Column("kind"), Column("action"), Column("id"),
    Column("target", priority=2), Column("reason", priority=3))
SOURCE_COLUMNS = (Column("source"), Column("detail"))
CHECK_COLUMNS = (
    Column("check"), Column("status", min_width=7),
    Column("detail", priority=2))
BLOCKER_COLUMNS = (
    Column("code"), Column("detail"), Column("remedy", priority=2))
OWNED_COLUMNS = (
    Column("path"), Column("state"), Column("sha256", priority=2),
    Column("kind", priority=3))
EFFECT_COLUMNS = (
    Column("effect"), Column("kind", priority=2), Column("action"),
    Column("status"), Column("recorded", priority=3))
MIGRATION_COLUMNS = (
    Column("migration"), Column("stage"),
    Column("by", priority=2), Column("updated", priority=3))
EVENT_COLUMNS = (Column("at"), Column("event"), Column("result"))

_PASS = frozenset({"pass", "ok", "ready", "unchanged"})


def _value(value: Any) -> str:
    if value is None:
        return MISSING
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (list, tuple)):
        return ", ".join(_value(v) for v in value) or "none"
    return str(value)


def _level(status: Any) -> str:
    """``ok`` for a passing status, ``fail`` for a blocking one, else
    ``warn``."""
    if status in _PASS:
        return "ok"
    if status in ("blocked", "fail", "failed", "not-ready", "missing"):
        return "fail"
    return "warn"


def _short(digest: Any) -> str:
    return MISSING if not digest else str(digest)[:12]


def _wrapped(text: str, role: str, mode: Mode) -> list[str]:
    """Raw ``text`` escaped, wrapped at spaces to the box's inner width
    (a longer word is hard-broken), then painted."""
    width = style.inner_width(mode.width)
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


def _section(heading: str, columns: Sequence[Column],
             rows: Sequence[Sequence[Any]], mode: Mode) -> list[str]:
    lines = [RULE, *_wrapped(heading, "title", mode)]
    if not rows:
        return lines + _wrapped("none", "dim", mode)
    return lines + style.table_body(columns, rows, mode)


def _texts(heading: str, texts: Sequence[str], role: str,
           mode: Mode) -> list[str]:
    lines = [RULE, *_wrapped(heading, "title", mode)]
    for text in texts:
        lines += _wrapped(text, role, mode)
    return lines


def _boxed(title: str, body: list[str], footer: str, mode: Mode) -> str:
    lines = style.box(title, body, footer=footer, mode=mode)
    # Below the frame width nothing closes a line, so a wrapped value
    # could end in a space.
    return "\n".join(line.rstrip(" ") for line in lines)


# -- plan -----------------------------------------------------------------

def _entry_rows(view: Mapping[str, Any]) -> list[list[str]]:
    return [[_value(e.get("kind")), _value(e.get("action")),
             _value(e.get("id")), _value(e.get("path")),
             _value(e.get("reason"))]
            for e in view.get("entries") or []]


def _conflict_detail(conflict: Mapping[str, Any]) -> str:
    detail = _value(conflict.get("detail"))
    if conflict.get("key") is not None:
        detail += (f" ({_value(conflict.get('key'))}, owned by "
                   f"{_value(conflict.get('owner'))})")
    problems = conflict.get("problems") or []
    if problems:
        detail += ": " + "; ".join(
            f"{_value(p.get('path'))}: {_value(p.get('message'))}"
            for p in problems)
    return detail


def _conflict_rows(view: Mapping[str, Any]) -> list[list[str]]:
    return [[_value(c.get("source")), _conflict_detail(c)]
            for c in view.get("conflicts") or []]


def _finding_rows(view: Mapping[str, Any]) -> list[list[str]]:
    return [[_value(f.get("source")), _value(f.get("detail"))]
            for f in view.get("findings") or []]


def _plan_summary(view: Mapping[str, Any]) -> list[str]:
    manifest = view.get("manifest") or {}
    preserved = len(view.get("preserved") or [])
    more = " (list truncated)" if view.get("preserved_truncated") else ""
    return [
        f"appliable {_value(bool(view.get('appliable')))}; digest "
        f"{_short(view.get('plan_digest'))}",
        f"manifest {_value(manifest.get('source'))}",
        f"{len(view.get('entries') or [])} entries, "
        f"{len(view.get('conflicts') or [])} conflicts, "
        f"{len(view.get('findings') or [])} findings; {preserved} files "
        f"preserved{more}"]


def _plan_footer(view: Mapping[str, Any]) -> str:
    if view.get("appliable"):
        return "appliable"
    return f"not appliable: {len(view.get('conflicts') or [])} conflicts"


def _render_plan(view: Mapping[str, Any], mode: Mode,
                 next_steps: Sequence[str]) -> str:
    role = "ok" if view.get("appliable") else "fail"
    summary = _plan_summary(view)
    body = _wrapped(summary[0], role, mode)
    for line in summary[1:]:
        body += _wrapped(line, "value", mode)
    body += _section("entries", ENTRY_COLUMNS, _entry_rows(view), mode)
    body += _section("conflicts", SOURCE_COLUMNS, _conflict_rows(view),
                     mode)
    body += _section("findings", SOURCE_COLUMNS, _finding_rows(view),
                     mode)
    notes = [_value(n) for n in view.get("notes") or []]
    if notes:
        body += _texts("notes", notes, "value", mode)
    if next_steps:
        body += _texts("next", next_steps, "accent", mode)
    return _boxed("setup plan", body, _plan_footer(view), mode)


def _plain_plan(view: Mapping[str, Any],
                next_steps: Sequence[str]) -> list[list[Any]]:
    manifest = view.get("manifest") or {}
    records: list[list[Any]] = [[
        "plan", _value(bool(view.get("appliable"))),
        _value(view.get("plan_digest")), _value(manifest.get("source")),
        len(view.get("preserved") or []),
        _value(bool(view.get("preserved_truncated")))]]
    records += [["entry", *row] for row in _entry_rows(view)]
    records += [["conflict", *row] for row in _conflict_rows(view)]
    records += [["finding", *row] for row in _finding_rows(view)]
    records += [["note", _value(n)] for n in view.get("notes") or []]
    records += [["next", step] for step in next_steps]
    return records


# -- readiness ------------------------------------------------------------

def _check_rows(view: Mapping[str, Any],
                mode: Mode | None) -> list[list[str]]:
    """One row per prerequisite check; ``mode`` None is plain, with no
    state symbol before the name."""
    rows = []
    for outcome in view.get("prerequisite_outcomes") or []:
        name = _value(outcome.get("name"))
        if mode is not None:
            glyph = style.symbol(_level(outcome.get("status")),
                                 Mode(styled=True, tier="none",
                                      glyphs=mode.glyphs, width=mode.width))
            name = f"{glyph} {name}"
        rows.append([name, _value(outcome.get("status")),
                     _value(outcome.get("detail"))])
    return rows


def _blocker_rows(view: Mapping[str, Any]) -> list[list[str]]:
    return [[_value(b.get("code")), _value(b.get("detail")),
             _value(b.get("remediation"))]
            for b in view.get("blockers") or []]


def _versions(view: Mapping[str, Any]) -> str:
    versions = view.get("version_set") or {}
    hermes = versions.get("hermes")
    if isinstance(hermes, (list, tuple)):
        hermes = ".".join(str(part) for part in hermes)
    skills = versions.get("skills")
    parts = [f"kit {_value(versions.get('kit'))}",
             f"schema {_value(versions.get('schema'))}",
             f"runtime {_value(versions.get('runtime'))}",
             f"hermes {_value(hermes)}"]
    if skills is not None:
        parts.append(f"{len(skills)} skill pins")
    return "versions: " + ", ".join(parts)


def _readiness_summary(view: Mapping[str, Any]) -> list[str]:
    registration = view.get("registration") or {}
    return [
        f"verdict {_value(view.get('verdict'))}; dispatch "
        f"{_value(view.get('dispatch'))}",
        f"project {_value(view.get('project_id'))}; registration "
        f"{_value(registration.get('status'))}",
        f"checked {_value(view.get('checked_at'))}; canary scan "
        f"{_value(view.get('canary_scan'))}",
        _versions(view)]


def _blocker_codes(view: Mapping[str, Any]) -> list[str]:
    codes = view.get("blocker_codes") or [
        b.get("code") for b in view.get("blockers") or []]
    return [_value(code) for code in dict.fromkeys(codes)]


def _render_readiness(view: Mapping[str, Any], mode: Mode,
                      next_steps: Sequence[str]) -> str:
    ready = view.get("verdict") == "ready"
    summary = _readiness_summary(view)
    body = _wrapped(summary[0], "ok" if ready else "fail", mode)
    for line in summary[1:]:
        body += _wrapped(line, "value", mode)
    body += _section("checks", CHECK_COLUMNS, _check_rows(view, mode),
                     mode)
    body += _section("blockers", BLOCKER_COLUMNS, _blocker_rows(view),
                     mode)
    if next_steps:
        body += _texts("next", next_steps, "accent", mode)
    codes = _blocker_codes(view)
    footer = "ready" if ready and not codes else \
        "blockers: " + (", ".join(codes) or "none")
    return _boxed("setup readiness", body, footer, mode)


def _plain_readiness(view: Mapping[str, Any],
                     next_steps: Sequence[str]) -> list[list[Any]]:
    registration = view.get("registration") or {}
    records: list[list[Any]] = [[
        "readiness", _value(view.get("verdict")),
        _value(view.get("dispatch")), _value(view.get("project_id")),
        _value(registration.get("status")),
        _value(view.get("canary_scan")), _value(view.get("checked_at"))]]
    records.append(["versions", _versions(view).split(": ", 1)[1]])
    records += [["check", *row] for row in _check_rows(view, None)]
    records += [["blocker", *row] for row in _blocker_rows(view)]
    records += [["next", step] for step in next_steps]
    return records


# -- status ---------------------------------------------------------------

def _owned_rows(view: Mapping[str, Any]) -> list[list[str]]:
    states = view.get("ownership_state") or {}
    return [[_value(path), _value(states.get(path)),
             _short((record or {}).get("sha256")),
             _value((record or {}).get("kind"))]
            for path, record in sorted((view.get("ownership") or {})
                                       .items())]


def _effect_rows(view: Mapping[str, Any]) -> list[list[str]]:
    rows = []
    for effect_id, effect in sorted((view.get("remote_effects") or {})
                                    .items()):
        entry = effect.get("entry") or {}
        removal = effect.get("removal") or {}
        rows.append([_value(effect_id), _value(entry.get("kind")),
                     _value(entry.get("action")),
                     _value(removal.get("status") or entry.get("status")),
                     _value(effect.get("recorded_at"))])
    return rows


def _migration_rows(view: Mapping[str, Any]) -> list[list[str]]:
    return [[_value(migration_id), _value(m.get("stage")),
             _value(m.get("accepted_by")), _value(m.get("updated_at"))]
            for migration_id, m in sorted((view.get("migrations") or {})
                                          .items())]


def _event_result(event: Mapping[str, Any]) -> str:
    for key in ("outcome", "verdict", "stage"):
        if event.get(key) is not None:
            return _value(event[key])
    return MISSING


def _event_rows(view: Mapping[str, Any]) -> list[list[str]]:
    return [[_value(e.get("at")), _value(e.get("event")), _event_result(e)]
            for e in view.get("events") or []]


def _status_summary(view: Mapping[str, Any]) -> list[str]:
    migrations = view.get("migrations") or {}
    return [
        f"project {_value(view.get('project_id'))}",
        f"{len(view.get('ownership') or {})} owned files, "
        f"{len(view.get('remote_effects') or {})} remote effects, "
        f"{len(view.get('applied_plans') or [])} applied plans",
        f"{len(migrations)} migrations, "
        f"{len(view.get('open_migrations') or [])} open; "
        f"{len(view.get('events') or [])} events"]


def _render_status(view: Mapping[str, Any], mode: Mode,
                   next_steps: Sequence[str]) -> str:
    body: list[str] = []
    for line in _status_summary(view):
        body += _wrapped(line, "value", mode)
    body += _section("owned files", OWNED_COLUMNS, _owned_rows(view), mode)
    body += _section("remote effects", EFFECT_COLUMNS, _effect_rows(view),
                     mode)
    body += _section("migrations", MIGRATION_COLUMNS,
                     _migration_rows(view), mode)
    body += _section("events", EVENT_COLUMNS, _event_rows(view), mode)
    if next_steps:
        body += _texts("next", next_steps, "accent", mode)
    footer = "open migrations: " + _value(
        list(view.get("open_migrations") or []))
    return _boxed("setup status", body, footer, mode)


def _plain_status(view: Mapping[str, Any],
                  next_steps: Sequence[str]) -> list[list[Any]]:
    records: list[list[Any]] = [[
        "ledger", _value(view.get("project_id")),
        len(view.get("applied_plans") or []),
        _value(list(view.get("open_migrations") or []))]]
    records += [["owned", *row] for row in _owned_rows(view)]
    records += [["effect", *row] for row in _effect_rows(view)]
    records += [["migration", *row] for row in _migration_rows(view)]
    records += [["event", *row] for row in _event_rows(view)]
    records += [["next", step] for step in next_steps]
    return records


_STYLED: dict[str, Callable[[Mapping[str, Any], Mode, Sequence[str]],
                            str]] = {
    "plan": _render_plan,
    "readiness": _render_readiness,
    "status": _render_status,
}
_PLAIN: dict[str, Callable[[Mapping[str, Any], Sequence[str]],
                           list[list[Any]]]] = {
    "plan": _plain_plan,
    "readiness": _plain_readiness,
    "status": _plain_status,
}

#: The setup commands with a render; the others print their JSON.
COMMANDS = tuple(_STYLED)


def render(command: str, view: Mapping[str, Any], *, mode: Mode,
           next_steps: Sequence[str] = ()) -> str:
    """The styled box for ``command``'s payload ``view`` at
    ``mode.width``; a plain ``mode`` gives :func:`render_plain`. Raises
    :class:`KeyError` for a command not in :data:`COMMANDS`."""
    if not mode.styled:
        return render_plain(command, view, next_steps=next_steps)
    return _STYLED[command](view, mode, next_steps)


def render_plain(command: str, view: Mapping[str, Any], *,
                 next_steps: Sequence[str] = ()) -> str:
    """``view`` as tab-separated records, one per line, every field."""
    records = _PLAIN[command](view, next_steps)
    return "\n".join(style.plain_record(r) for r in records)
