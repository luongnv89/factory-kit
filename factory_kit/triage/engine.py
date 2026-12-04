#!/usr/bin/env python3
"""The triage engine port — closed questions in, closed answers out.

Issue #103 (part 2 of #81). An engine answers the configured closed
questions about one issue. Whatever it does inside, the port hands back
only :class:`~factory_kit.triage.routing.TriageAnswers`: a closed option
per asked question, or ``unknown``. The engine's own reply — model
free text, a summary, a rationale — never leaves this module, so the
renderer, the store and the events cannot receive it.

Fail closed: an engine error, a timeout or a reply that does not parse
into closed values records every asked question as ``unknown``, which
routing sends to ``needs-human`` (rule 1, the injection question).

Two engines ship, selected by ``flow.stages.triage.engine``:

- :class:`HermesTriageEngine` (``hermes-issue-triage``, the default) —
  IDD's approved ``issue-triage`` skill through the Hermes runtime,
  under the triage stage's role (``runtime.roles.triage``). It pays for
  no service of its own: the model is the one the role pins. The
  session is one-shot in a ``scratch`` workspace, so it can never write
  to the repository (:meth:`HermesKanbanWorker.triage_session
  <factory_kit.execution.worker.HermesKanbanWorker.triage_session>`).
  It never blocks the reconcile pass: a session still running answers
  :class:`EnginePending` and the next pass reads it again under the same
  idempotency key.
- :class:`ScriptedEngine` (``scripted``) — fixed answers, for tests and
  dry runs. With no script it answers ``unknown``, never ``agent-ready``.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass

from factory_kit.config.flow import flow_of
from factory_kit.execution.worker import TriageRequest, WorkerError

from .questions import DEFAULT_ENGINE, OPTIONS, QUESTION_IDS, UNKNOWN
from .routing import DUPLICATE_CANDIDATE, AnswerError, TriageAnswers

__all__ = [
    "CAUSES",
    "EngineError",
    "EnginePending",
    "HermesTriageEngine",
    "ScriptedEngine",
    "TriageEngine",
    "TriageSubject",
    "asked_questions",
    "engine_for",
]

#: Why an engine's answers were recorded as ``unknown`` — the closed
#: cause the ``triage_verdict_recorded`` event carries.
CAUSES = ("engine-error", "engine-timeout", "engine-unparseable")


class EngineError(Exception):
    """The engine could not answer. ``cause`` is one of :data:`CAUSES`;
    the message never carries the engine's reply."""

    def __init__(self, cause, message=""):
        if cause not in CAUSES:
            cause = "engine-error"
        self.cause = cause
        super().__init__(message or cause)


class EnginePending(Exception):
    """The engine has not answered yet — ask again on a later pass.
    Nothing is recorded for the issue meanwhile."""


@dataclass(frozen=True)
class TriageSubject:
    """The issue an engine is asked about. ``title`` and ``body`` are
    untrusted issue text: an engine may read them, nothing it returns may
    carry them. ``issue_digest`` is the title/body digest the verdict is
    bound to (:func:`~factory_kit.triage.routing.content_digest`)."""

    repository: str
    issue: int
    title: str
    body: str
    issue_digest: str


def asked_questions(questions):
    """The asked question ids of a configured ``questions`` map, in
    :data:`~factory_kit.triage.questions.QUESTION_IDS` order."""
    return tuple(q for q in QUESTION_IDS if q in (questions or {}))


class TriageEngine:
    """The engine port. Subclasses implement :meth:`raw_answer`; callers
    use :meth:`answer` (or :meth:`answer_with_cause`), which turn every
    failure into ``unknown`` answers."""

    #: The engine name a manifest selects — recorded as ``engine_ref``.
    name = None

    def raw_answer(self, questions, subject):
        """The engine's raw answer mapping (question id → option, plus
        ``duplicate_candidate``). May raise :class:`EngineError` or
        :class:`EnginePending`."""
        raise NotImplementedError

    def answer(self, questions, subject):
        """Closed answers to ``questions`` (question id → configured
        text) about ``subject``. Never raises but
        :class:`EnginePending`."""
        return self.answer_with_cause(questions, subject)[0]

    def answer_with_cause(self, questions, subject):
        """``(answers, cause)`` — ``cause`` is ``None`` when the engine
        answered, else one of :data:`CAUSES` and every answer is
        ``unknown``."""
        asked = asked_questions(questions)
        try:
            raw = self.raw_answer(questions, subject)
        except EnginePending:
            raise
        except EngineError as exc:
            return TriageAnswers.unknown(asked), exc.cause
        except Exception:
            # Any other failure inside an engine is still an engine
            # error: fail closed rather than crash the pass.
            return TriageAnswers.unknown(asked), "engine-error"
        try:
            return TriageAnswers.parse(raw, questions=asked), None
        except AnswerError:
            return TriageAnswers.unknown(asked), "engine-unparseable"


class ScriptedEngine(TriageEngine):
    """Fixed answers for tests and dry runs.

    ``script`` is ``None`` (every asked question ``unknown``), a raw
    answer mapping, or a callable ``(questions, subject) -> mapping``.
    A callable may raise :class:`EngineError` / :class:`EnginePending` to
    script a failure. ``calls`` records the issue number of every
    question round, so a test can prove no engine call happened."""

    name = "scripted"

    def __init__(self, script=None):
        self.script = script
        self.calls = []

    def raw_answer(self, questions, subject):
        self.calls.append(subject.issue)
        script = self.script
        if callable(script):
            return script(questions, subject)
        if script is None:
            return {q: UNKNOWN for q in asked_questions(questions)}
        return dict(script)


def _options_line(qid):
    return " | ".join(OPTIONS[qid] + (UNKNOWN,))


class HermesTriageEngine(TriageEngine):
    """The free default: the ``issue-triage`` skill through Hermes,
    under the triage stage's role and that role's pinned model.

    One kanban task per (issue, title/body digest, question set): the
    idempotency key is derived from them, so a restart or a later pass
    reads the same task instead of paying for a second session, and an
    edit asks again. A task still running answers :class:`EnginePending`;
    one that outlives ``timeout_s`` (measured from the first pass that
    saw it pending) is cancelled and recorded as ``engine-timeout``."""

    name = "hermes-issue-triage"

    def __init__(self, worker, *, role, model, skills=(),
                 max_runtime_minutes=10, timeout_s=900.0, clock=None):
        self.worker = worker
        self.role = role
        self.model = model
        self.skills = tuple(skills or ())
        self.max_runtime_minutes = int(max_runtime_minutes)
        self.timeout_s = float(timeout_s)
        self._clock = clock or time.time
        self._first_pending = {}       # idempotency key -> epoch

    @staticmethod
    def session_key(questions, subject):
        """The kanban idempotency key for one question round."""
        seed = json.dumps({"digest": subject.issue_digest,
                           "questions": dict(questions or {})},
                          sort_keys=True, separators=(",", ":"))
        tail = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
        return f"fk-triage-{int(subject.issue)}-{tail}"

    def raw_answer(self, questions, subject):
        session = getattr(self.worker, "triage_session", None)
        if session is None:
            raise EngineError("engine-error", "worker has no triage session")
        if not self.model:
            raise EngineError("engine-error", "triage role pins no model")
        key = self.session_key(questions, subject)
        request = TriageRequest(
            key=key, repository=subject.repository, issue=subject.issue,
            title=subject.title, body=subject.body,
            questions=tuple((q, questions[q], OPTIONS[q] + (UNKNOWN,))
                            for q in asked_questions(questions)),
            role=self.role, model=self.model, skills=self.skills,
            max_runtime_minutes=self.max_runtime_minutes)
        try:
            outcome = session(request)
        except WorkerError as exc:
            raise EngineError("engine-error", type(exc).__name__) from exc
        state = (outcome or {}).get("state")
        if state == "pending":
            first = self._first_pending.setdefault(key, self._clock())
            if self._clock() - first <= self.timeout_s:
                raise EnginePending(key)
            self._first_pending.pop(key, None)
            cancel = getattr(self.worker, "cancel_triage", None)
            if cancel is not None and outcome.get("task_id"):
                try:
                    cancel(outcome["task_id"])
                except WorkerError:
                    pass
            raise EngineError("engine-timeout")
        self._first_pending.pop(key, None)
        if state != "done":
            raise EngineError("engine-error", f"session {state}")
        metadata = outcome.get("metadata")
        answers = metadata.get("answers") if isinstance(metadata, dict) \
            else None
        if not isinstance(answers, dict):
            raise EngineError("engine-unparseable")
        raw = dict(answers)
        candidate = metadata.get(DUPLICATE_CANDIDATE)
        if candidate is not None:
            raw[DUPLICATE_CANDIDATE] = candidate
        return raw


def engine_for(effective, *, worker=None, scripted=None, clock=None):
    """The engine ``flow.stages.triage.engine`` selects for
    ``effective``. ``scripted`` overrides the scripted engine's
    script holder (a :class:`ScriptedEngine`); the Hermes engine runs
    under the stage's role and that role's pinned model."""
    stage = (flow_of(effective).get("stages") or {}).get("triage") or {}
    name = stage.get("engine") or DEFAULT_ENGINE
    if name == "scripted":
        return scripted if scripted is not None else ScriptedEngine()
    if name == "hermes-issue-triage":
        role = stage.get("role") or "triage"
        roles = ((effective or {}).get("runtime") or {}).get("roles") or {}
        spec = roles.get(role) or {}
        approved = ((effective or {}).get("skills") or {}) \
            .get("approved") or {}
        return HermesTriageEngine(worker, role=role,
                                  model=spec.get("model"),
                                  skills=tuple(approved), clock=clock)
    raise ValueError(f"unknown triage engine {name!r}")
