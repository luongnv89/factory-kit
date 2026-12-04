#!/usr/bin/env python3
"""Typed implementation plan — the plan stage's record shape (#106,
part 1 of #82).

A plan is what a planning attempt says it will do before any code is
written: the files it will change, the step-by-step tasks, the parent
acceptance-criterion ids each task covers, the tests it will add and
the risks it sees. This module owns that shape and nothing else — no
I/O, no store, no GitHub:

- :func:`parse_plan` / :func:`plan_from_metadata` — the only way a
  worker's metadata becomes a :class:`Plan`. Every section is required,
  every field is typed and size-capped, paths must be repo-relative
  (no absolute path, no ``..`` segment, no backslash), and an unknown
  key anywhere is rejected. Nothing passes through as free form.
- :func:`plan_digest` — a stable SHA-256 over the canonical plan: the
  same plan has the same digest whatever key order the worker used.
- :func:`render_plan_comment` — the plan comment body, built from the
  typed fields only. It takes no issue text, so it cannot echo any.
  Its first line is the stable :data:`PLAN_MARKER`, so a re-plan edits
  the same comment in place (#107); the digest rides the second line.
- :func:`render_plan_brief` — the plan section of an implementation or
  review brief (#107), from the typed fields only.
- :func:`out_of_plan` — the changed files no plan entry matches
  (#109). The driver records one :data:`OUT_OF_PLAN_FINDING` per file
  in the review record.
- :func:`binding_fingerprint` — the issue-content fingerprint a plan
  is bound to: title, body and the labels the kit did not apply. It
  leaves out the revision (``updatedAt``) and the kit's own labels,
  because the kit's plan comment and its ``planned`` label bump both:
  binding to intake's ``context_fingerprint`` would make the kit
  invalidate its own plan. A title or body edit still changes it.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from factory_kit.policy import globs as _globs
from factory_kit.policy.gates import PLAN_PATTERN_CHARS

__all__ = [
    "KIT_LABELS",
    "PLAN_LABEL",
    "PLAN_SECTIONS",
    "TASK_KEYS",
    "PLAN_MARKER",
    "PLAN_DIGEST_LINE",
    "PLAN_ROLE",
    "PLAN_SKILL",
    "PLAN_FAILURE_REASONS",
    "OUT_OF_PLAN_FINDING",
    "MAX_FILES",
    "MAX_TASKS",
    "MAX_TESTS",
    "MAX_RISKS",
    "MAX_CRITERIA_PER_TASK",
    "MAX_PATH_CHARS",
    "MAX_TEXT_CHARS",
    "PlanError",
    "Plan",
    "PlanTask",
    "parse_plan",
    "plan_from_metadata",
    "plan_digest",
    "render_plan_comment",
    "render_plan_brief",
    "binding_fingerprint",
    "out_of_plan",
]

#: The label the kit puts on an issue once its plan is posted (part 2).
PLAN_LABEL = "planned"

#: Labels the kit itself applies. They never enter
#: :func:`binding_fingerprint`, so applying one cannot invalidate the
#: plan it announces. Intake adds its configured opt-in label.
KIT_LABELS = frozenset({PLAN_LABEL})

#: The plan's sections, in rendering order. All are required; ``risks``
#: may be an empty list (a plan can see no risk), the others may not.
PLAN_SECTIONS = ("files", "tasks", "tests", "risks")

#: Keys a task object must carry, and the only ones it may.
TASK_KEYS = ("id", "summary", "criteria")

#: First line of a rendered plan comment: stable for every plan of an
#: issue, so the comment upsert (``RemotePort.upsert_issue_comment``)
#: finds the kit's one plan comment and a re-plan edits it in place.
PLAN_MARKER = "<!-- factory-kit:plan v1 -->"

#: Second line of a rendered plan comment. Carries the digest only.
PLAN_DIGEST_LINE = "<!-- factory-kit:plan-digest {digest} -->"

#: The attempt-ledger role of a planning session (#107). It is the plan
#: stage's own name, never the runtime role the stage binds: a plan
#: attempt never counts as an implementation attempt.
PLAN_ROLE = "plan"

#: The skill a planning session force-loads when the stage names none.
PLAN_SKILL = "issue-analysis"

#: Why the plan stage parked work (#107). ``plan-failed``: the session
#: did not start, could not be collected or reported failure;
#: ``plan-blocked``: the session blocked; ``plan-invalid:<reason>``:
#: its plan did not parse (``<reason>`` is a :class:`PlanError`
#: reason); ``plan-unavailable``: the plan stage is enabled but the
#: lane has no remote or binding seam to plan with.
PLAN_FAILURE_REASONS = ("plan-failed", "plan-blocked", "plan-invalid",
                        "plan-unavailable")

#: The review finding for one changed file that no plan entry matches
#: (#109). It is reported only: on its own it blocks nothing.
OUT_OF_PLAN_FINDING = "out-of-plan: {path}"

MAX_FILES = 50
MAX_TASKS = 30
MAX_TESTS = 30
MAX_RISKS = 15
MAX_CRITERIA_PER_TASK = 20
MAX_PATH_CHARS = 200
MAX_TEXT_CHARS = 300

_TASK_ID_RE = re.compile(r"^T[1-9][0-9]{0,2}$")
_CRITERION_RE = re.compile(r"^AC?[1-9][0-9]{0,2}$")
# Repo-relative path or glob: letters, digits and the punctuation real
# paths and globs use. No whitespace, backslash, backtick, control
# character or colon (so no drive letter and no URL scheme).
_PATH_CHARS_RE = re.compile(r"^[A-Za-z0-9._\-/*?\[\]{},+@=]+$")
_CONTROL_RE = re.compile(
    "[\x00-\x1f\x7f\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}]")


class PlanError(ValueError):
    """Worker metadata is not a valid plan.

    ``reason`` is one of :attr:`REASONS` and ``field`` names where it
    failed, e.g. ``tasks[2].summary``. Neither ever carries the rejected
    value.
    """

    REASONS = ("not-a-mapping", "missing-section", "unknown-key",
               "bad-type", "empty-section", "oversize", "bad-path",
               "bad-text", "bad-id", "duplicate-id")

    def __init__(self, reason, field):
        if reason not in self.REASONS:
            raise ValueError(f"unknown plan error reason {reason!r}")
        super().__init__(f"{reason}: {field}")
        self.reason = reason
        self.field = field


@dataclass(frozen=True)
class PlanTask:
    """One step of the plan and the criterion ids it covers."""

    id: str
    summary: str
    criteria: tuple = ()

    def as_dict(self):
        return {"id": self.id, "summary": self.summary,
                "criteria": list(self.criteria)}


@dataclass(frozen=True)
class Plan:
    """A parsed plan. Build one with :func:`parse_plan` only."""

    files: tuple
    tasks: tuple
    tests: tuple
    risks: tuple = ()

    def as_dict(self):
        return {"files": list(self.files),
                "tasks": [t.as_dict() for t in self.tasks],
                "tests": list(self.tests),
                "risks": list(self.risks)}

    @property
    def criteria(self):
        """Every criterion id some task covers, in first-seen order."""
        seen = []
        for task in self.tasks:
            for cid in task.criteria:
                if cid not in seen:
                    seen.append(cid)
        return tuple(seen)


def _key_name(key, parent=None):
    """A field path for an unknown key — only when the key is a short
    identifier, so a rejected value never rides the error text."""
    name = key if isinstance(key, str) and re.match(
        r"^[A-Za-z_][A-Za-z0-9_]{0,31}$", key) else "?"
    return f"{parent}.{name}" if parent else name


def _list(raw, field, *, cap, allow_empty=False):
    if not isinstance(raw, list):
        raise PlanError("bad-type", field)
    if not raw and not allow_empty:
        raise PlanError("empty-section", field)
    if len(raw) > cap:
        raise PlanError("oversize", field)
    return raw


def _text(raw, field):
    if not isinstance(raw, str):
        raise PlanError("bad-type", field)
    if len(raw) > MAX_TEXT_CHARS:
        raise PlanError("oversize", field)
    value = raw.strip()
    if not value or _CONTROL_RE.search(value):
        raise PlanError("bad-text", field)
    return value


def _path(raw, field):
    if not isinstance(raw, str):
        raise PlanError("bad-type", field)
    if len(raw) > MAX_PATH_CHARS:
        raise PlanError("oversize", field)
    if not raw or not _PATH_CHARS_RE.fullmatch(raw) or raw.startswith("/"):
        raise PlanError("bad-path", field)
    for part in raw.split("/"):
        # An empty segment is "//" or a trailing "/"; "." and ".." are
        # never part of a canonical repo-relative path.
        if part in ("", ".", ".."):
            raise PlanError("bad-path", field)
    return raw


def _task(raw, field):
    if not isinstance(raw, dict):
        raise PlanError("bad-type", field)
    for key in raw:
        if key not in TASK_KEYS:
            raise PlanError("unknown-key", _key_name(key, field))
    for key in TASK_KEYS:
        if key not in raw:
            raise PlanError("missing-section", f"{field}.{key}")
    tid = raw["id"]
    if not isinstance(tid, str) or not _TASK_ID_RE.fullmatch(tid):
        raise PlanError("bad-id", f"{field}.id")
    crit = _list(raw["criteria"], f"{field}.criteria",
                 cap=MAX_CRITERIA_PER_TASK, allow_empty=True)
    ids = []
    for j, cid in enumerate(crit):
        if not isinstance(cid, str) or not _CRITERION_RE.fullmatch(cid):
            raise PlanError("bad-id", f"{field}.criteria[{j}]")
        if cid in ids:
            raise PlanError("duplicate-id", f"{field}.criteria[{j}]")
        ids.append(cid)
    return PlanTask(id=tid,
                    summary=_text(raw["summary"], f"{field}.summary"),
                    criteria=tuple(ids))


def parse_plan(raw) -> Plan:
    """Parse one plan mapping into a :class:`Plan`, or raise
    :class:`PlanError`. The mapping must have exactly the keys in
    :data:`PLAN_SECTIONS`."""
    if not isinstance(raw, dict):
        raise PlanError("not-a-mapping", "plan")
    for key in raw:
        if key not in PLAN_SECTIONS:
            raise PlanError("unknown-key", _key_name(key))
    for key in PLAN_SECTIONS:
        if key not in raw:
            raise PlanError("missing-section", key)

    files = []
    for i, item in enumerate(_list(raw["files"], "files",
                                   cap=MAX_FILES)):
        path = _path(item, f"files[{i}]")
        if path in files:
            raise PlanError("duplicate-id", f"files[{i}]")
        files.append(path)

    tasks, task_ids = [], set()
    for i, item in enumerate(_list(raw["tasks"], "tasks",
                                   cap=MAX_TASKS)):
        task = _task(item, f"tasks[{i}]")
        if task.id in task_ids:
            raise PlanError("duplicate-id", f"tasks[{i}].id")
        task_ids.add(task.id)
        tasks.append(task)

    tests = tuple(_text(item, f"tests[{i}]") for i, item in enumerate(
        _list(raw["tests"], "tests", cap=MAX_TESTS)))
    risks = tuple(_text(item, f"risks[{i}]") for i, item in enumerate(
        _list(raw["risks"], "risks", cap=MAX_RISKS, allow_empty=True)))
    return Plan(files=tuple(files), tasks=tuple(tasks), tests=tests,
                risks=risks)


def plan_from_metadata(metadata) -> Plan:
    """Read the plan out of a worker's result metadata: the ``plan``
    key only. Other metadata keys (the verdict, usage) belong to the
    lane and are never merged into the plan."""
    if not isinstance(metadata, dict):
        raise PlanError("not-a-mapping", "metadata")
    if "plan" not in metadata:
        raise PlanError("missing-section", "plan")
    return parse_plan(metadata["plan"])


def _canonical(plan) -> str:
    return json.dumps(plan.as_dict(), sort_keys=True,
                      separators=(",", ":"), ensure_ascii=True)


def plan_digest(plan) -> str:
    """Stable SHA-256 hex digest of a parsed plan."""
    if not isinstance(plan, Plan):
        raise TypeError("plan_digest takes a parsed Plan")
    return hashlib.sha256(_canonical(plan).encode("utf-8")).hexdigest()


_MD_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "@": "&#64;",
               "`": "&#96;", "[": "&#91;", "]": "&#93;",
               "*": "&#42;", "_": "&#95;", "|": "&#124;", "#": "&#35;",
               "~": "&#126;", "!": "&#33;", ":": "&#58;", ".": "&#46;"}


def _md(text) -> str:
    """Inline-safe markdown: no HTML, mention, link, autolink, image,
    emphasis or heading can come out of a plan field. ':' and '.' are
    entities so GFM never sees a URL scheme or a "www." prefix."""
    return "".join(_MD_ESCAPES.get(ch, ch) for ch in text)


def render_plan_comment(plan) -> str:
    """The plan comment body. Every line is a fixed string from here or
    a typed field of ``plan``: paths sit in code spans (they cannot hold
    a backtick) and text goes through :func:`_md`."""
    if not isinstance(plan, Plan):
        raise TypeError("render_plan_comment takes a parsed Plan")
    lines = [PLAN_MARKER,
             PLAN_DIGEST_LINE.format(digest=plan_digest(plan)),
             "## Plan", "", "### Files to change", ""]
    lines += [f"- `{path}`" for path in plan.files]
    lines += ["", "### Tasks", ""]
    for task in plan.tasks:
        covers = ", ".join(task.criteria) if task.criteria else "none"
        lines.append(f"- **{task.id}** {_md(task.summary)}"
                     f" (covers: {covers})")
    lines += ["", "### Tests to add", ""]
    lines += [f"- {_md(t)}" for t in plan.tests]
    lines += ["", "### Risks", ""]
    lines += [f"- {_md(r)}" for r in plan.risks] or ["- none stated"]
    return "\n".join(lines) + "\n"


def render_plan_brief(plan) -> str:
    """The plan section of an implementation or review brief (#107).
    Built from the typed fields of a parsed :class:`Plan` only — it
    takes no issue text — with each task's criterion ids, so the
    session sees which acceptance criteria each task covers."""
    if not isinstance(plan, Plan):
        raise TypeError("render_plan_brief takes a parsed Plan")
    lines = ["Files to change:"]
    lines += [f"- {path}" for path in plan.files]
    lines += ["", "Tasks (criteria each task covers):"]
    for task in plan.tasks:
        covers = ", ".join(task.criteria) if task.criteria else "none"
        lines.append(f"- {task.id}: {task.summary} (covers: {covers})")
    lines += ["", "Tests to add:"]
    lines += [f"- {t}" for t in plan.tests]
    lines += ["", "Risks:"]
    lines += [f"- {r}" for r in plan.risks] or ["- none stated"]
    return "\n".join(lines) + "\n"


def binding_fingerprint(title, body, labels, *, kit_labels=KIT_LABELS):
    """SHA-256 over the issue content a plan is bound to: title, body
    and the sorted labels not in ``kit_labels``. The revision is not an
    input, so a comment (it only bumps ``updatedAt``) or a kit label
    never changes it."""
    skip = {str(x) for x in (kit_labels or ())}
    h = hashlib.sha256()
    h.update(b"factory-kit:plan-binding:v1\x00")
    h.update((title or "").encode("utf-8"))
    h.update(b"\x00")
    h.update((body or "").encode("utf-8"))
    h.update(b"\x00")
    for label in sorted({str(x) for x in (labels or ())} - skip):
        h.update(label.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


def _entry_covers(entry, path):
    """Whether one plan entry covers one changed path: the same path, a
    glob that matches it (:func:`factory_kit.policy.globs.match`), or a
    directory the path is under (#108 lets an entry name a directory).
    An entry the glob syntax rejects, such as one with ``[`` or ``{``,
    only covers its own exact path."""
    if entry == path:
        return True
    if not PLAN_PATTERN_CHARS.intersection(entry) and \
            path.startswith(entry + "/"):
        return True
    if _globs.lint_glob(entry) is not None:
        return False
    try:
        return _globs.match(entry, path)
    except ValueError:      # a path git would never print: not covered
        return False


def out_of_plan(changed_files, plan_entries):
    """The sorted, de-duplicated ``changed_files`` that no entry of
    ``plan_entries`` covers (#109). Pure: no I/O.

    ``changed_files`` is what ``git diff --name-only --no-renames``
    lists, so a deleted file is listed under its old path and a renamed
    file under both its old and its new path; each is checked on its
    own. An empty plan leaves every changed file out of plan, and an
    empty diff leaves none."""
    for name, value in (("changed_files", changed_files),
                        ("plan_entries", plan_entries)):
        if isinstance(value, str):
            raise TypeError(f"{name} must be a collection of paths, not "
                            "a string")
    entries = tuple(plan_entries)
    for entry in entries:
        if not isinstance(entry, str):
            raise TypeError(f"a plan entry must be a string, got "
                            f"{type(entry).__name__}")
    out = set()
    for path in changed_files:
        if not isinstance(path, str):
            raise TypeError(f"a changed file must be a string, got "
                            f"{type(path).__name__}")
        if not any(_entry_covers(entry, path) for entry in entries):
            out.add(path)
    return tuple(sorted(out))
