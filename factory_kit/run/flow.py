#!/usr/bin/env python3
"""The declared flow at run time — stage sequence and transition routing.

Issue #88. :mod:`factory_kit.config.flow` validates the ``flow:`` group;
this module is what the driver reads from it:

- :func:`driver_stages` — the post-lane stages the driver runs, in the
  effective flow's order. The lane (implement → review) hands off at
  the ``reviewed`` queue state; the driver then records the review
  and runs the kit stages.
- :func:`post_lane_states` — the queue states that hand work to the
  driver, derived from the enabled stages (``reviewed`` after the
  review stage, ``awaiting-approval`` at the approve gate), plus
  :data:`GATE_STATE` (``awaiting-gate``, #100) for work a declared
  gate holds before a stage.
- :func:`gate_hold_reason` / :func:`gate_hold` — the queue reason that
  records which side holds ``awaiting-gate`` work (the lane or the
  driver) and before which stage.
- :func:`triage_hold` — the one triage eligibility hold (#104) the lane
  and the router share: while the triage stage is enabled, work about to
  be dispatched whose issue's stored verdict is ``needs-human`` waits
  until an operator re-confirms that verdict
  (:meth:`factory_kit.triage.service.TriageService.reconfirm`). The work
  stays ``pending`` with the queue reason ``triage-needs-human``; no
  attempt starts and no queue state is added. A hold is not a park:
  nothing re-admits a parked row, while a held row dispatches on the
  next pass after the re-confirmation.
- :class:`TransitionRouter` — evaluates a stage's declared transitions.
  A ``when:`` rule is a closed yes/no question for a classifier port;
  its answer is recorded as a typed ``flow_transition_decided`` event
  and only *routes*. The target stage then checks its own
  deterministic preconditions and refuses before any attempt starts
  when they fail: a durable triage hold (:func:`triage_hold`) keeps
  the work ``pending`` (``held``), other live work parks with a named
  reason — including a ``needs-human`` verdict passed in with no
  stored one behind it, which no lane pass would hold; work that is
  missing or no longer live (blocked, parked, quarantined, canceled,
  completed) is refused without being re-parked, so a terminal or
  contained state is never overwritten. A
  classifier error, timeout or unparseable answer takes the full,
  non-skipping path.

Semantic rules never authorize: authorization, the generation fence
and the triage verdict are read from durable rows and typed values,
never from the classifier.
"""

from __future__ import annotations

from factory_kit.config import flow as _flow

from . import override as _override

__all__ = [
    "LANE_STAGES",
    "DRIVER_STAGES",
    "HANDOFF_STATES",
    "GATE_STATE",
    "GATE_OWNERS",
    "LIVE_STATES",
    "ANSWERS",
    "TRIAGE_HOLD_REASON",
    "TransitionRouter",
    "driver_stages",
    "gate_hold",
    "gate_hold_reason",
    "parse_answer",
    "post_lane_states",
    "triage_hold",
]

#: Agent stages the execution lane owns end to end (dispatch + attempts).
LANE_STAGES = ("triage", "plan", "implement")

#: Stages the driver runs after the lane hand-off, by flow name. The
#: driver's half of ``review`` records the finished review attempt
#: against the exact head.
DRIVER_STAGES = ("review", "publish", "verify", "preview", "approve",
                 "merge")

#: Queue states at which a stage hands work to the driver.
HANDOFF_STATES = {"review": "reviewed", "approve": "awaiting-approval"}

#: The queue state of work a declared gate holds before a stage (#100).
#: The work row keeps its state (``pending`` before dispatch, ``active``
#: after), so a hold is never terminal. It is not keyed by a stage in
#: :data:`HANDOFF_STATES` because any gated stage can hold; the queue
#: reason (:func:`gate_hold_reason`) names which one.
GATE_STATE = "awaiting-gate"

#: Who re-admits held work: the lane (gates before ``triage``, ``plan``,
#: ``implement`` and the review session) or the driver (gates before a
#: driver stage).
GATE_OWNERS = ("lane", "driver")

#: The closed answers a ``when:`` decision can record.
ANSWERS = ("yes", "no", "unknown")

#: Work states a stage may start from; every other state is not live.
LIVE_STATES = ("pending", "active")

#: The queue reason of work a triage ``needs-human`` verdict holds
#: (#104), and the precondition reason the router reports for it.
TRIAGE_HOLD_REASON = "triage-needs-human"

#: Longest classifier reference recorded on an event.
_REF_MAX = 120


def driver_stages(effective):
    """The driver's stage names, in the effective flow's order."""
    return tuple(s for s in _flow.sequence(effective)
                 if s in DRIVER_STAGES)


def post_lane_states(effective):
    """The queue states that hand work to the driver. ``awaiting-gate``
    is always one, so held work is never stranded by a config edit that
    removes its gate; the driver drives it only when :func:`gate_hold`
    names the driver (the lane re-admits its own holds)."""
    return tuple(HANDOFF_STATES[s] for s in _flow.sequence(effective)
                 if s in HANDOFF_STATES) + (GATE_STATE,)


def gate_hold_reason(owner, stage):
    """The queue reason of held work: ``gate:<owner>:<stage>``."""
    if owner not in GATE_OWNERS:
        raise ValueError(f"unknown gate owner {owner!r}")
    return f"gate:{owner}:{stage}"


def gate_hold(queue):
    """``(owner, stage)`` for a queue row in :data:`GATE_STATE`, else
    ``None``. A held row whose reason does not parse reads as
    ``("driver", None)``: the driver re-evaluates it from scratch, the
    fail-closed side, rather than the lane dispatching it."""
    if not queue or queue.get("state") != GATE_STATE:
        return None
    parts = str(queue.get("reason") or "").split(":")
    if len(parts) == 3 and parts[0] == "gate" and \
            parts[1] in GATE_OWNERS and parts[2]:
        return parts[1], parts[2]
    return "driver", None


def _fresh(store, work):
    """Whether ``work`` is about to be freshly dispatched: ``pending``,
    or ``active`` with no started attempt record (a finished plan
    attempt, #107, is not one: :meth:`IntakeStore.started_attempts`)."""
    if work.get("state") == "pending":
        return True
    return work.get("state") == "active" and \
        store.started_attempts(work["work_key"]) == 0


def triage_hold(store, effective, work):
    """``TRIAGE_HOLD_REASON`` when the triage stage holds ``work``, else
    ``None`` (#104).

    Only while ``triage`` is an enabled stage of ``effective``'s flow,
    and only for work about to be freshly dispatched — ``pending``, or
    ``active`` with no attempt record (the activation crash window).
    In-flight work, including a review-session gate hold, is never
    held. The work's issue must have a stored verdict of
    ``needs-human`` with no re-confirmation recorded for that verdict's
    digest. The stored verdict is the only source: a work row carries
    no live title/body digest, so between an issue edit and its
    re-triage the previous verdict (and its re-confirmation) stands.

    An operator's flow override that skips ``triage`` (#92,
    :func:`factory_kit.run.override.skips`) lifts the hold for the work
    it is bound to."""
    if work is None or effective is None or \
            "triage" not in _flow.sequence(effective) or \
            not _fresh(store, work):
        return None
    # An operator's flow override that skips triage for this work's
    # current binding (#92) lifts the hold; nothing else can.
    if _override.skips(store, effective, work.get("work_key"), "triage"):
        return None
    verdict = store.triage_verdict(work["repo_id"], work["issue"])
    if verdict is None or verdict["verdict"] != "needs-human":
        return None
    if store.triage_reconfirmation(work["repo_id"], work["issue"],
                                   verdict["issue_digest"]) is not None:
        return None
    return TRIAGE_HOLD_REASON


def parse_answer(raw):
    """``"yes"``/``"no"`` for a closed answer, else ``None``.

    Strict: surrounding whitespace, case and one trailing period are
    forgiven; anything else (a sentence, "probably", a non-string) is
    unparseable and takes the full path."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().lower()
    if text.endswith("."):
        text = text[:-1].rstrip()
    return text if text in ("yes", "no") else None


class TransitionRouter:
    """Route work out of a flow stage through its declared transitions.

    - ``store`` — the :class:`IntakeStore` (work, fence and event rows).
    - ``registrations`` — the :class:`RegistrationStore` (active
      generation).
    - ``effective`` — the validated effective config.
    - ``classifier`` — the classifier port: ``classify(question,
      subject)`` returns the answer text and ``ref`` names the
      classifier (model + prompt revision). It enforces its own timeout
      and raises :class:`TimeoutError` when it expires. ``None`` means
      no classifier: every rule takes the full path.
    - ``park`` — ``fn(work_key, reason, detail)`` that parks the work
      durably (the driver's ``_park``); defaults to the same
      transaction the driver commits.
    """

    def __init__(self, store, registrations, effective, *,
                 classifier=None, park=None, log=None):
        self.store = store
        self.registrations = registrations
        self.effective = effective
        self.classifier = classifier
        self._park_fn = park or self._park
        self._log = log or (lambda msg: None)

    # -- routing ---------------------------------------------------------

    def route(self, work_key, from_stage, subject=None, *,
              triage_verdict=None):
        """Decide the next stage after ``from_stage`` for ``work_key``.

        ``subject`` is the untrusted classifier input (issue text) —
        handed to the port only, never recorded. ``triage_verdict`` is
        the typed verdict a triage stage produced, if any.

        Returns ``{"outcome": "routed", "target", "route", "rule_id"}``
        or, when the target stage refuses, ``{"outcome": "parked",
        "target", "reason", ...}`` for live work and ``{"outcome":
        "refused", ...}`` (no state change) for work that is missing or
        not live; ``target`` is ``None`` past the end of the flow.

        A ``triage-needs-human`` refusal backed by the durable hold
        (:func:`triage_hold`: a stored, unconfirmed ``needs-human``
        verdict on work about to be freshly dispatched) is an
        eligibility hold, not a park (#104): ``{"outcome": "held",
        "reason": "triage-needs-human", ...}``. The work is left (or, from
        the activation crash window, put back) ``pending`` with queue
        reason ``triage-needs-human``; the lane skips it on the same
        stored verdict and dispatches it once that verdict is
        re-confirmed. A ``needs-human`` ``triage_verdict`` argument
        with no durable hold behind it — no stored verdict, or work
        already in flight — parks, since nothing would keep the lane
        from dispatching it.
        """
        seq = _flow.sequence(self.effective)
        if from_stage not in seq:
            raise ValueError(f"stage {from_stage!r} is not enabled in "
                             "the effective flow")
        flow = _flow.flow_of(self.effective)
        nxt = seq.index(from_stage) + 1
        target = seq[nxt] if nxt < len(seq) else None
        route, chosen = "full", None
        for rule_id in sorted(flow.get("transitions") or {}):
            rule = flow["transitions"][rule_id]
            if rule["from"] != from_stage:
                continue
            answer, cause = self._ask(rule["when"], subject)
            skip_to = self._enabled_at_or_after(rule["to"], seq) \
                if answer == "yes" else None
            decided = "skip" if skip_to is not None else "full"
            self._record(work_key, from_stage, rule_id, answer, cause,
                         decided, skip_to if skip_to else target)
            if skip_to is not None:
                route, chosen, target = "skip", rule_id, skip_to
                break
        result = {"target": target, "route": route, "rule_id": chosen}
        if target is not None:
            ok, reason = self.preconditions(
                work_key, target, triage_verdict=triage_verdict)
            if not ok:
                refused = f"flow-refused:{target}:{reason}"
                work = self.store.get_work(work_key)
                if work is None or work.get("state") not in LIVE_STATES:
                    # Never overwrite a terminal/contained state.
                    self._log(f"{work_key}: {refused} (not re-parked)")
                    return {"outcome": "refused", "reason": refused,
                            **result}
                if reason == TRIAGE_HOLD_REASON and triage_hold(
                        self.store, self.effective, work) is not None:
                    self._hold(work)
                    return {"outcome": "held", "reason": reason,
                            **result}
                self._park_fn(work_key, refused,
                              f"the {target!r} stage refused: {reason}")
                return {"outcome": "parked", "reason": refused,
                        **result}
        return {"outcome": "routed", **result}

    def _enabled_at_or_after(self, stage, seq):
        order = _flow.flow_of(self.effective)["order"]
        for name in order[order.index(stage):]:
            if name in seq:
                return name
        return None

    def _ask(self, question, subject):
        """``(answer, cause)`` — a closed answer, or ``unknown`` with
        the named cause. Never raises."""
        if self.classifier is None:
            return "unknown", "classifier-unavailable"
        try:
            raw = self.classifier.classify(question, subject)
        except TimeoutError:
            return "unknown", "classifier-timeout"
        except Exception as exc:  # noqa: BLE001 — any failure is "unknown"
            self._log(f"flow classifier error: {type(exc).__name__}")
            return "unknown", "classifier-error"
        answer = parse_answer(raw)
        if answer is None:
            return "unknown", "classifier-unparseable"
        return answer, None

    def _classifier_ref(self):
        if self.classifier is None:
            return "none"
        ref = getattr(self.classifier, "ref", None) or \
            type(self.classifier).__name__
        return str(ref)[:_REF_MAX]

    def _record(self, work_key, stage, rule_id, answer, cause, route,
                target):
        self.store.record_typed_event(
            "flow_transition_decided", work_key=work_key,
            properties={"stage": stage, "rule_id": rule_id,
                        "answer": answer, "cause": cause,
                        "classifier_ref": self._classifier_ref(),
                        "route": route,
                        "target_stage": target or "end"})

    # -- the target stage's deterministic preconditions ------------------

    def preconditions(self, work_key, stage, *, triage_verdict=None):
        """``(ok, reason)`` — whether ``stage`` may start for the work.

        Read from durable rows and typed values only: the work exists
        and is live, execution is opted in and the work carries its
        authorization evidence, its generation is the registration's
        active one and is not fenced, and no triage verdict holds it:
        neither the durable hold (:func:`triage_hold`) nor a
        ``triage_verdict`` of ``needs-human``. The argument can only add
        that block — any other value never clears a stored,
        unconfirmed ``needs-human``."""
        work = self.store.get_work(work_key)
        if work is None:
            return False, "work-missing"
        if work.get("state") not in LIVE_STATES:
            return False, f"work-{work.get('state')}"
        authz = (self.effective or {}).get("authorization") or {}
        if authz.get("execution_opt_in") is not True or \
                not work.get("authorization_evidence"):
            return False, "not-authorized"
        reg = self.registrations.get(work["repo_id"]) \
            if self.registrations is not None else None
        if reg is None or \
                work.get("generation") != reg.get("active_generation"):
            return False, "generation-superseded"
        fence = self.store.fence_state(work_key)
        if fence and fence.get("fenced"):
            return False, "generation-fenced"
        if triage_verdict == "needs-human" or \
                triage_hold(self.store, self.effective, work) is not None:
            return False, TRIAGE_HOLD_REASON
        return True, None

    def _hold(self, work):
        """Record a triage hold as the lane does: an ``active`` row from
        the activation crash window returns to ``pending``, and the
        queue entry reads ``queued`` / ``triage-needs-human`` —
        written only when it differs, so a repeated hold rewrites
        nothing."""
        revert = work.get("state") == "active"
        queued = self.store.queue_entry(work["work_key"]) or {}
        requeue = not (queued.get("state") == "queued" and
                       queued.get("reason") == TRIAGE_HOLD_REASON and
                       queued.get("detail") is None)
        if not revert and not requeue:
            return
        with self.store.transact() as tx:
            if revert:
                tx.set_work_state(work["work_key"], "pending")
            if requeue:
                tx.enqueue_work(work["work_key"], tx.next_seq(),
                                state="queued",
                                reason=TRIAGE_HOLD_REASON)
        self._log(f"{work['work_key']}: held — {TRIAGE_HOLD_REASON}")

    def _park(self, work_key, reason, detail):
        with self.store.transact() as tx:
            tx.set_work_state(work_key, "parked", reason=reason)
            tx.enqueue_work(work_key, tx.next_seq(), state="parked",
                            reason=reason)
            tx.record_event("work_parked", work_key=work_key,
                            reason=reason, detail=detail)
        self._log(f"{work_key}: parked — {reason}")
