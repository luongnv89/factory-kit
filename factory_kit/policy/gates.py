#!/usr/bin/env python3
"""Declared flow gates: pure matchers and the add-only evaluation.

Issue #98 (part 1 of #89). A gate under ``flow.gates.<id>`` names who
must approve (``require``) before a stage (``before``) when a change
matches it. :mod:`factory_kit.config.flow` validates the declaration;
this module answers one question, which declared gates apply to a
change, and nothing else. It does no I/O, keeps no state, mints no
approval, and imports nothing from ``factory_kit.config`` or
``factory_kit.run`` (config.flow imports this package, never the
reverse).

Evaluation can only add a gate:

- The matchers (``paths``, ``labels``, ``max_changed_lines``,
  ``max_changed_files``) are alternatives. One matching applies the
  gate.
- A deterministic match applies the gate whatever the classifier
  answers.
- A ``when:`` gate applies unless its answer is an explicit "no". A
  "yes", an "unknown", a missing answer, an error, a non-string or an
  unparseable answer all apply it (fail closed).
- An unknown fact (``None`` in :class:`GateFacts`) matches every
  matcher that needs it.
- There is no satisfy, waive or remove function. A label can add a
  gate but can never satisfy one, because anyone with triage rights can
  set an issue label.

The merge approval is not a declared gate. ``approve`` and ``merge``
are mandatory stages that config.flow never lets a flow disable or
skip, so nothing passed here can remove it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from factory_kit.policy import globs

__all__ = [
    "DIFF_MATCHERS",
    "MATCHERS",
    "GateFacts",
    "deterministic_match",
    "files_match",
    "is_explicit_no",
    "labels_match",
    "lines_match",
    "matched_files",
    "paths_match",
    "plan_paths_match",
    "required_gates",
]

#: The deterministic matchers a gate may declare.
MATCHERS = ("paths", "labels", "max_changed_lines", "max_changed_files")

#: Matchers that read the change itself, so they need a diff or, before
#: ``implement``, the approved plan's file list (#82).
DIFF_MATCHERS = ("paths", "max_changed_lines", "max_changed_files")

#: Characters that make a plan entry (#108) a pattern rather than one
#: path: a plan listing one is an unknown file set.
PLAN_PATTERN_CHARS = frozenset("*?[]{},")


@dataclasses.dataclass(frozen=True)
class GateFacts:
    """What gates are matched against. ``None`` means unknown, and an
    unknown fact matches every matcher that reads it.

    - ``changed_files``: repo-relative POSIX paths. A rename lists both
      its old and its new path, so a gate on either side matches.
    - ``listing_complete``: whether the collector vouches that
      ``changed_files`` lists every changed file. Only ``True`` lets a
      ``paths`` matcher answer "no match"; otherwise the files count as
      unknown. A capped or truncated listing must leave it ``False``.
    - ``labels``: the issue's label names.
    - ``changed_lines``: added plus deleted lines.
    - ``changed_file_count``: the number of changed files.
      ``max_changed_files`` uses the larger of it and the number of
      distinct listed paths (a rename may count as two).
    - ``plan_entries``: ``changed_files`` is a plan's file list (#108),
      read before ``implement``, not a diff. An entry may name a
      directory, so a ``paths`` glob applies to it when it matches the
      entry or could match a file under it
      (:func:`plan_paths_match`); an entry with a pattern character
      (:data:`PLAN_PATTERN_CHARS`) makes the listing unknown; and the
      file count is always unknown, since a directory entry hides how
      many files it holds.

    An explicit empty diff is ``GateFacts(changed_files=(),
    listing_complete=True, labels=(), changed_lines=0)``.
    Malformed facts raise at construction, never later as a silent
    "no match".
    """

    changed_files: tuple | None = None
    listing_complete: bool = False
    labels: frozenset | None = None
    changed_lines: int | None = None
    changed_file_count: int | None = None
    plan_entries: bool = False

    def __post_init__(self):
        files = self.changed_files
        if files is not None:
            if isinstance(files, str):
                raise TypeError("changed_files must be a collection of "
                                "paths, not a string")
            files = tuple(files)
            for path in files:
                globs.check_path(path)
            object.__setattr__(self, "changed_files", files)
        labels = self.labels
        if labels is not None:
            if isinstance(labels, str):
                raise TypeError("labels must be a collection of label "
                                "names, not a string")
            labels = frozenset(labels)
            for label in labels:
                if not isinstance(label, str):
                    raise TypeError(f"a label must be a string, got "
                                    f"{label!r}")
            object.__setattr__(self, "labels", labels)
        if type(self.listing_complete) is not bool:
            raise TypeError("listing_complete must be true or false")
        if type(self.plan_entries) is not bool:
            raise TypeError("plan_entries must be true or false")
        for name in ("changed_lines", "changed_file_count"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name} must be a non-negative int, or "
                                 f"None when unknown; got {value!r}")

    @property
    def listed_files(self):
        """The changed files when the collector vouched for a complete
        listing, else ``None`` (unknown)."""
        if self.changed_files is None or not self.listing_complete:
            return None
        if self.plan_entries and any(
                PLAN_PATTERN_CHARS.intersection(entry)
                for entry in self.changed_files):
            return None
        return self.changed_files

    @property
    def file_count(self):
        """The changed-file count, or ``None`` when unknown (always, for
        a plan's entries)."""
        if self.plan_entries:
            return None
        listed = None if self.listed_files is None \
            else len(set(self.listed_files))
        counts = [n for n in (listed, self.changed_file_count)
                  if n is not None]
        return max(counts) if counts else None


def paths_match(patterns, changed_files):
    """Whether any changed file matches any glob. Unknown files
    (``None``) match; no changed files match nothing."""
    if changed_files is None:
        return True
    return any(globs.match_any(patterns, path) for path in changed_files)


def plan_paths_match(patterns, entries):
    """Whether any glob applies to any plan entry (#108): it matches the
    entry as a file, or could match a file under the entry as a
    directory. Unknown entries (``None``) match; no entries match
    nothing."""
    if entries is None:
        return True
    return any(globs.match_any(patterns, entry) or
               any(globs.could_match_under(p, entry) for p in patterns)
               for entry in entries)


def labels_match(gate_labels, labels):
    """Whether the issue carries any of ``gate_labels``. GitHub label
    names are unique ignoring case, so the comparison ignores case.
    Unknown labels (``None``) match."""
    if labels is None:
        return True
    wanted = {label.casefold() for label in gate_labels}
    return any(label.casefold() in wanted for label in labels)


def lines_match(limit, changed_lines):
    """Whether the change is above ``limit`` lines. At the limit is not
    a match. An unknown count (``None``) matches."""
    return changed_lines is None or changed_lines > limit


def files_match(limit, changed_file_count):
    """Whether the change touches more than ``limit`` files. At the
    limit is not a match. An unknown count (``None``) matches."""
    return changed_file_count is None or changed_file_count > limit


def matched_files(gate, changed_files):
    """The sorted changed files a gate's ``paths`` match, for binding
    an approval to the matched set (#99)."""
    return globs.matched_paths(gate.get("paths") or (), changed_files)


def _declared(gate):
    return [name for name in MATCHERS
            if gate.get(name) not in (None, [], ())]


def deterministic_match(gate, facts):
    """Whether any of the gate's declared matchers matches ``facts``."""
    checks = {
        "paths": lambda: (plan_paths_match if facts.plan_entries
                          else paths_match)(gate["paths"],
                                            facts.listed_files),
        "labels": lambda: labels_match(gate["labels"], facts.labels),
        "max_changed_lines": lambda: lines_match(
            gate["max_changed_lines"], facts.changed_lines),
        "max_changed_files": lambda: files_match(
            gate["max_changed_files"], facts.file_count),
    }
    return any(checks[name]() for name in _declared(gate))


def is_explicit_no(answer):
    """Whether a classifier answer is exactly "no". Surrounding
    whitespace, case and one trailing period are forgiven, as in
    ``run.flow.parse_answer``; anything else is not a "no"."""
    if not isinstance(answer, str):
        return False
    text = answer.strip().lower()
    if text.endswith("."):
        text = text[:-1].rstrip()
    return text == "no"


def required_gates(gates, facts, answers):
    """The sorted ids of the declared gates that apply.

    ``gates`` is the effective ``flow.gates`` map, ``facts`` a
    :class:`GateFacts`, and ``answers`` maps a gate id to its
    classifier answer for that gate's ``when:`` question. Anything that
    is not a mapping counts as no answers at all. A gate applies when
    a matcher matches; otherwise, a ``when:`` gate applies unless its
    answer is an explicit "no"; a gate with neither (which validation
    never accepts) applies. Inputs are never modified.
    """
    if not isinstance(facts, GateFacts):
        raise TypeError(f"facts must be GateFacts, got "
                        f"{type(facts).__name__}")
    if not isinstance(answers, Mapping):
        answers = {}
    applies = []
    for gate_id, gate in gates.items():
        if not isinstance(gate, Mapping):
            raise TypeError(f"gate {gate_id!r} must be a mapping")
        if deterministic_match(gate, facts):
            applies.append(gate_id)
        elif gate.get("when") is not None:
            if not is_explicit_no(answers.get(gate_id)):
                applies.append(gate_id)
        elif not _declared(gate):
            applies.append(gate_id)
    return tuple(sorted(applies))
