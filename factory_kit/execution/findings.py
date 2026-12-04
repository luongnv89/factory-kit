#!/usr/bin/env python3
"""Structured review findings and fix dispositions (#84).

A review session reports its findings in a closed, factory-kit-owned
shape, and a fix attempt answers every open finding with a disposition.
Both are worker output: this module parses them fail-closed, in the
style of :func:`factory_kit.execution.plan.parse_plan` — a value that
does not fit the shape raises :class:`FindingsError` and is never read
as "no findings".

The shape (metadata keys of the worker's result):

- review: ``structured_findings`` — a list of ``{"id", "severity",
  "category", "path", "line", "evidence"}``; ``resolved_findings`` —
  the ids of earlier findings the re-review confirms resolved;
  ``reviewed_sha`` — the head the review read.
- fix (implementation) attempt: ``dispositions`` — a list of ``{"id",
  "disposition", "commit", "test", "reason"}``; ``head_sha`` — the
  fix head.

Only the lane commits a finding's lifecycle (open → disposed → closed
or reopened); a disposition alone never closes a critical or major
finding — the re-review on the fix head does.
"""

from __future__ import annotations

import re

from . import plan as _plan

__all__ = [
    "BLOCKING_SEVERITIES",
    "CATEGORIES",
    "DISPOSITIONS",
    "FINDING_KEYS",
    "DISPOSITION_KEYS",
    "MAX_FINDINGS",
    "OPEN_STATUSES",
    "SEVERITIES",
    "STATUSES",
    "FindingsError",
    "parse_findings",
    "parse_review",
    "parse_fix",
    "summarize",
]

SEVERITIES = ("critical", "major", "minor", "nit")
#: An open finding at one of these severities blocks hand-off and
#: approval.
BLOCKING_SEVERITIES = ("critical", "major")
CATEGORIES = ("correctness", "security", "tests", "scope", "docs")
DISPOSITIONS = ("fixed", "declined")
#: A finding's durable lifecycle. ``superseded`` marks an earlier
#: round's row once a later round re-reported the same id.
STATUSES = ("open", "disposed", "reopened", "closed", "superseded")
#: The statuses that still need an answer (a disposition) and that the
#: gates read as open.
OPEN_STATUSES = ("open", "disposed", "reopened")

FINDING_KEYS = ("id", "severity", "category", "path", "line", "evidence")
DISPOSITION_KEYS = ("id", "disposition", "commit", "test", "reason")

#: The same per-review cap the legacy findings list keeps (#109).
MAX_FINDINGS = 20
MAX_LINE = 10_000_000

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")


class FindingsError(ValueError):
    """Worker metadata is not a valid findings report or disposition
    set. ``reason`` is one of :attr:`REASONS`; ``field`` names where it
    failed. Neither carries the rejected value."""

    REASONS = _plan.PlanError.REASONS + (
        "bad-value", "missing-disposition", "unknown-finding",
        "conflicting-id", "missing-head")

    def __init__(self, reason, field):
        if reason not in self.REASONS:
            raise ValueError(f"unknown findings error reason {reason!r}")
        super().__init__(f"{reason}: {field}")
        self.reason = reason
        self.field = field


def _wrap(fn, raw, field):
    try:
        return fn(raw, field)
    except _plan.PlanError as exc:
        raise FindingsError(exc.reason, exc.field) from None


def _closed_mapping(raw, field, keys, required):
    if not isinstance(raw, dict):
        raise FindingsError("bad-type", field)
    for key in raw:
        if key not in keys:
            raise FindingsError("unknown-key", _plan._key_name(key, field))
    for key in required:
        if key not in raw:
            raise FindingsError("missing-section", f"{field}.{key}")


def _id(raw, field):
    if not isinstance(raw, str) or not _ID_RE.fullmatch(raw):
        raise FindingsError("bad-id", field)
    return raw


def _enum(raw, field, allowed):
    if raw not in allowed:
        raise FindingsError("bad-value", field)
    return raw


def _list(raw, field):
    if not isinstance(raw, list):
        raise FindingsError("bad-type", field)
    if len(raw) > MAX_FINDINGS:
        raise FindingsError("oversize", field)
    return raw


def _ids(raw, field):
    out = []
    for i, item in enumerate(_list(raw, field)):
        fid = _id(item, f"{field}[{i}]")
        if fid in out:
            raise FindingsError("duplicate-id", f"{field}[{i}]")
        out.append(fid)
    return tuple(out)


def _sha(raw, field):
    if not isinstance(raw, str) or not _SHA_RE.fullmatch(raw):
        raise FindingsError("missing-head", field)
    return raw


def _finding(raw, field):
    _closed_mapping(raw, field, FINDING_KEYS, FINDING_KEYS)
    line = raw["line"]
    # ``None`` is a finding about the whole file; ``bool`` is not a line.
    if line is not None and (type(line) is not int or
                             not 1 <= line <= MAX_LINE):
        raise FindingsError("bad-value", f"{field}.line")
    return {"id": _id(raw["id"], f"{field}.id"),
            "severity": _enum(raw["severity"], f"{field}.severity",
                              SEVERITIES),
            "category": _enum(raw["category"], f"{field}.category",
                              CATEGORIES),
            "path": _wrap(_plan._path, raw["path"], f"{field}.path"),
            "line": line,
            "evidence": _wrap(_plan._text, raw["evidence"],
                              f"{field}.evidence")}


def parse_findings(raw, field="structured_findings"):
    """A list of findings in the closed shape, as plain dicts, or raise
    :class:`FindingsError`. Ids are unique within the list."""
    out, seen = [], set()
    for i, item in enumerate(_list(raw, field)):
        finding = _finding(item, f"{field}[{i}]")
        if finding["id"] in seen:
            raise FindingsError("duplicate-id", f"{field}[{i}].id")
        seen.add(finding["id"])
        out.append(finding)
    return tuple(out)


def parse_review(metadata, verdict):
    """Read a review result's findings report.

    Returns ``{"findings": (...), "resolved": (...), "reviewed_sha"}``.
    A ``changes-requested`` verdict must carry the structured list (an
    absent one is never "no findings"); any other verdict may omit it.
    A present key is always parsed fail-closed, and a report that
    names any finding must name the head it read."""
    meta = metadata if isinstance(metadata, dict) else {}
    if verdict == "changes-requested" and "structured_findings" not in meta:
        raise FindingsError("missing-section", "structured_findings")
    findings = parse_findings(meta["structured_findings"]) \
        if "structured_findings" in meta else ()
    resolved = _ids(meta["resolved_findings"], "resolved_findings") \
        if "resolved_findings" in meta else ()
    for fid in resolved:
        if any(f["id"] == fid for f in findings):
            raise FindingsError("conflicting-id", "resolved_findings")
    sha = meta.get("reviewed_sha")
    if findings or resolved:
        sha = _sha(sha, "reviewed_sha")
    elif not isinstance(sha, str) or not sha:
        sha = None
    return {"findings": findings, "resolved": resolved,
            "reviewed_sha": sha}


def _disposition(raw, field):
    _closed_mapping(raw, field, DISPOSITION_KEYS, ("id", "disposition"))
    kind = _enum(raw["disposition"], f"{field}.disposition", DISPOSITIONS)
    out = {"id": _id(raw["id"], f"{field}.id"), "disposition": kind,
           "commit": None, "test": None, "reason": None}
    if kind == "fixed":
        # A fix names the commit and the test that fails before it and
        # passes after.
        for key in ("commit", "test"):
            if raw.get(key) is None:
                raise FindingsError("missing-section", f"{field}.{key}")
        out["commit"] = _sha(raw["commit"], f"{field}.commit")
        out["test"] = _wrap(_plan._text, raw["test"], f"{field}.test")
    else:
        if raw.get("reason") is None:
            raise FindingsError("missing-section", f"{field}.reason")
    if raw.get("reason") is not None:
        out["reason"] = _wrap(_plan._text, raw["reason"], f"{field}.reason")
    return out


def parse_fix(metadata, open_ids):
    """Validate a fix attempt's dispositions against the open finding
    ids. Every open id needs exactly one disposition and no other id
    may appear. Returns ``{"dispositions": {id: dict}, "head_sha"}``
    or raises :class:`FindingsError`."""
    meta = metadata if isinstance(metadata, dict) else {}
    if "dispositions" not in meta:
        raise FindingsError("missing-section", "dispositions")
    out = {}
    for i, item in enumerate(_list(meta["dispositions"], "dispositions")):
        disp = _disposition(item, f"dispositions[{i}]")
        if disp["id"] in out:
            raise FindingsError("duplicate-id", f"dispositions[{i}].id")
        if disp["id"] not in open_ids:
            raise FindingsError("unknown-finding", f"dispositions[{i}].id")
        out[disp["id"]] = disp
    for fid in open_ids:
        if fid not in out:
            raise FindingsError("missing-disposition", "dispositions")
    return {"dispositions": out,
            "head_sha": _sha(meta.get("head_sha"), "head_sha")}


def summarize(rows, limit=MAX_FINDINGS):
    """One bounded line naming findings by id, severity and location —
    never their evidence text (it is worker output)."""
    parts = []
    for row in rows[:limit]:
        where = row["path"] + (f":{row['line']}" if row.get("line")
                               else "")
        parts.append(f"{row['finding_id']} {row['severity']} {where}")
    more = len(rows) - limit
    return ", ".join(parts) + (f" (+{more} more)" if more > 0 else "")
