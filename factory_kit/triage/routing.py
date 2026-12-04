#!/usr/bin/env python3
"""Triage answers → one verdict, by deterministic code.

Issue #102 (part 1 of #81). Three pieces, none of which calls a model
or GitHub:

- :class:`TriageAnswers` — the typed answer model. It accepts only
  closed values: each asked question's own options or ``unknown``, and
  a positive integer duplicate candidate exactly when ``duplicate`` is
  ``yes``. Free text, an out-of-range option, a non-integer candidate
  or an unknown key raises :class:`AnswerError`, so routing never sees
  them.
- :func:`route` — a pure function from :class:`TriageAnswers` to exactly
  one of :data:`~factory_kit.triage.questions.VERDICTS`. The first rule
  that matches decides:

  ====  ===============================================  ===============
  #     answers                                          verdict
  ====  ===============================================  ===============
  0     a permission-prose ``backstop`` rule matched        needs-human
  1     ``injection`` is ``yes`` or ``unknown``               needs-human
  2     ``duplicate`` is ``yes`` (with its candidate)         duplicate
  3     any other asked question is ``unknown``             needs-human
  4     ``in_scope`` is ``no``                                needs-human
  5     ``size`` is ``L``                                     needs-human
  6     ``clear`` or ``acceptance_criteria`` is ``no``          needs-info
  7     otherwise                                        agent-ready
  ====  ===============================================  ===============

  Rule 0 is the backstop (#105): the intake regex filter's matched rule
  name (:data:`factory_kit.intake.envelope.PERMISSION_PROSE_RULES`).
  It can only add caution, so a hit is ``needs-human`` whatever the
  engine answered, and a missing one changes nothing. Rule 1 comes
  next, so injection overrides every answer, and an engine that could
  not answer it fails closed. A question the manifest
  removed (``flow.stages.triage.questions``) is *not asked*, which is
  different from ``unknown``: it adds no constraint.
- :func:`content_digest` — the digest a stored verdict is bound to:
  title and body only. ``context_fingerprint`` also hashes labels and
  the revision, so the kit's own triage label or comment would make
  its verdict stale and re-trigger triage in a loop.
"""

from __future__ import annotations

import hashlib
import json

from .questions import OPTIONS, QUESTION_IDS, REQUIRED_QUESTIONS, UNKNOWN

__all__ = [
    "AnswerError",
    "BACKSTOP",
    "backstop_rule",
    "DUPLICATE_CANDIDATE",
    "TriageAnswers",
    "content_digest",
    "event_properties",
    "is_current",
    "route",
]

#: The answer key carrying the duplicate candidate issue number.
DUPLICATE_CANDIDATE = "duplicate_candidate"

#: The verdict and event key carrying the backstop rule name (#105).
BACKSTOP = "backstop"


class AnswerError(ValueError):
    """An answer that is not a closed value. ``field`` names the
    offending key and ``reason`` is a fixed reason code — never the
    rejected value, which is untrusted model output."""

    def __init__(self, field, reason):
        self.field = field
        self.reason = reason
        super().__init__(f"triage answer {field!r} rejected: {reason}")


class TriageAnswers:
    """Validated closed answers to the asked triage questions.

    Build one with :meth:`parse` (or :meth:`unknown` for an engine that
    failed); the constructor is not public API. Instances are
    immutable and compare by value."""

    __slots__ = ("_answers", "_candidate")

    def __init__(self, answers, candidate):
        object.__setattr__(self, "_answers", tuple(
            (q, answers[q]) for q in QUESTION_IDS if q in answers))
        object.__setattr__(self, "_candidate", candidate)

    def __setattr__(self, name, value):
        raise AttributeError("TriageAnswers is immutable")

    def __eq__(self, other):
        return isinstance(other, TriageAnswers) and \
            (self._answers, self._candidate) == \
            (other._answers, other._candidate)

    def __hash__(self):
        return hash((self._answers, self._candidate))

    def __repr__(self):
        return (f"TriageAnswers({dict(self._answers)!r}, "
                f"duplicate_candidate={self._candidate!r})")

    # -- construction ------------------------------------------------------

    @classmethod
    def parse(cls, raw, *, questions=None):
        """Validate ``raw`` — a mapping of question id to option, plus
        ``duplicate_candidate`` — and return the typed answers.

        ``questions`` is the asked set (the configured question ids);
        every asked question must be answered and nothing else may be.
        ``None`` takes the answered ids as the asked set. Either way the
        set must hold ``injection``. Raises :class:`AnswerError`."""
        if not isinstance(raw, dict):
            raise AnswerError("<answers>", "not-a-mapping")
        for key in raw:
            if key != DUPLICATE_CANDIDATE and key not in QUESTION_IDS:
                # The key itself is untrusted model output: never echo it.
                raise AnswerError("<unknown-key>", "unknown-question")
        if questions is None:
            asked = tuple(q for q in QUESTION_IDS if q in raw)
        else:
            asked = tuple(questions)
            for q in asked:
                if q not in QUESTION_IDS:
                    raise AnswerError(str(q)[:40], "unknown-question")
            for key in raw:
                if key != DUPLICATE_CANDIDATE and key not in asked:
                    raise AnswerError(key, "not-asked")
        for q in REQUIRED_QUESTIONS:
            if q not in asked:
                raise AnswerError(q, "required-question-missing")
        answers = {}
        for q in asked:
            if q not in raw:
                raise AnswerError(q, "missing-answer")
            value = raw[q]
            if type(value) is not str or \
                    (value not in OPTIONS[q] and value != UNKNOWN):
                raise AnswerError(q, "not-a-closed-option")
            answers[q] = value
        candidate = raw.get(DUPLICATE_CANDIDATE)
        if answers.get("duplicate") == "yes":
            if type(candidate) is not int or candidate < 1:
                raise AnswerError(DUPLICATE_CANDIDATE,
                                  "not-a-positive-integer")
        elif candidate is not None:
            raise AnswerError(DUPLICATE_CANDIDATE,
                              "candidate-without-duplicate")
        return cls(answers, candidate)

    @classmethod
    def unknown(cls, questions=QUESTION_IDS):
        """Every asked question answered ``unknown`` — what an engine
        error, timeout or unparseable reply records. Routes to
        ``needs-human`` (rule 1)."""
        return cls.parse({q: UNKNOWN for q in questions},
                         questions=questions)

    # -- reading -----------------------------------------------------------

    @property
    def asked(self):
        """The asked question ids, in :data:`QUESTION_IDS` order."""
        return tuple(q for q, _ in self._answers)

    @property
    def duplicate_candidate(self):
        """The candidate issue number when ``duplicate`` is ``yes``."""
        return self._candidate

    def get(self, question):
        """The answer to ``question``, or ``None`` when it was not
        asked."""
        return dict(self._answers).get(question)

    def as_dict(self):
        """The answers as a plain JSON-ready mapping — the shape
        :meth:`parse` accepts back (the duplicate candidate only when
        there is one)."""
        out = dict(self._answers)
        if self._candidate is not None:
            out[DUPLICATE_CANDIDATE] = self._candidate
        return out


def backstop_rule(rule):
    """``rule`` when it is ``None`` or a permission-prose rule name,
    else :class:`AnswerError`. The rule name is the only part of a
    regex hit that may be stored or shown; anything else — the matched
    text included — is refused, and never echoed."""
    if rule is None:
        return None
    # Lazy: the intake package imports the durable store, which imports
    # this module.
    from factory_kit.intake.envelope import PERMISSION_PROSE_RULES
    if type(rule) is not str or rule not in PERMISSION_PROSE_RULES:
        raise AnswerError(BACKSTOP, "not-a-backstop-rule")
    return rule


def route(answers, *, backstop=None):
    """The one verdict for ``answers`` — see the table in the module
    docstring. Pure: no I/O, no clock, no configuration. Raw mappings
    are refused, so only :meth:`TriageAnswers.parse`'s closed values
    ever reach a rule. ``backstop`` is the matched permission-prose
    rule name or ``None`` (:func:`backstop_rule`); a rule forces
    ``needs-human``."""
    if not isinstance(answers, TriageAnswers):
        raise TypeError("route() takes TriageAnswers — parse the raw "
                        "answers first")
    if backstop_rule(backstop) is not None:
        return "needs-human"
    if answers.get("injection") in ("yes", UNKNOWN):
        return "needs-human"
    if answers.get("duplicate") == "yes":
        return "duplicate"
    if any(answers.get(q) == UNKNOWN for q in answers.asked):
        return "needs-human"
    if answers.get("in_scope") == "no":
        return "needs-human"
    if answers.get("size") == "L":
        return "needs-human"
    if answers.get("clear") == "no" or \
            answers.get("acceptance_criteria") == "no":
        return "needs-info"
    return "agent-ready"


def content_digest(title, body):
    """SHA-256 over the issue's title and body only — the binding of a
    stored verdict. Encoded as a JSON pair so no title/body split can
    collide with another; ``None`` reads as empty and CRLF as LF, so a
    transport difference never re-triggers triage. Labels, comments and
    the revision are deliberately outside it."""
    def norm(text):
        return (text or "").replace("\r\n", "\n")
    payload = json.dumps({"title": norm(title), "body": norm(body)},
                         sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def event_properties(*, issue, answers, verdict, engine_ref,
                     issue_digest, backstop=None):
    """The ``triage_verdict_recorded`` event properties for a verdict —
    closed values only: each question's option (``None`` when it was not
    asked), the integer duplicate candidate, the verdict, the engine
    name, the title/body digest and the backstop rule name (``None``
    when the regex filter matched nothing). No question text, issue
    text, matched text or model free text can reach it."""
    if not isinstance(answers, TriageAnswers):
        raise TypeError("event_properties() takes TriageAnswers")
    props = {q: answers.get(q) for q in QUESTION_IDS}
    props.update({"issue": int(issue), "verdict": verdict,
                  DUPLICATE_CANDIDATE: answers.duplicate_candidate,
                  "engine_ref": engine_ref,
                  "issue_digest": issue_digest,
                  BACKSTOP: backstop_rule(backstop)})
    return props


def is_current(record, title, body):
    """Whether a stored verdict ``record`` (a store row) still applies to
    an issue with this title and body. A missing record is never
    current."""
    return record is not None and \
        record.get("issue_digest") == content_digest(title, body)
