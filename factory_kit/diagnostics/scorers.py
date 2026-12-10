#!/usr/bin/env python3
"""Deterministic lane scorers (#160).

Each scorer grades one finished lane from rows and events the store
already holds — no model call, no clock, no configuration read. A
scorer declares, in code, its labels and the score each maps to, its
passing score and its closed reason codes, so a result is reproducible
and aggregate-safe: re-running a scorer over the same store gives the
same :class:`LaneScore`.

- **Efficiency** — implementation attempts used against the bound
  ``limits.implementation_attempts``, review rounds, reopened findings
  (#84), required-check failures before the first verified head, and a
  retried generation.
- **Scope discipline** — out-of-plan files (#109), ``declined`` fix
  dispositions and the reviewer's ``scope`` findings.
- **Test signal** (partial) — ``tests`` findings and ``Test guard``
  check failures (#79).

A scorer whose inputs are missing gives ``insufficient-evidence``,
scored as passing, so unknown data never reads as failure.

:func:`record_lane_scores` writes one ``lane_scored`` event per scorer
for a lane in :data:`SCORED_STATES`, once; :func:`record_terminal_lane_scores`
is the sweep the run driver calls every tick.
"""

from __future__ import annotations

import json as _json
from dataclasses import dataclass

__all__ = [
    "SCORED_STATES",
    "PASSING_SCORE",
    "INSUFFICIENT",
    "TEST_GUARD_CHECK",
    "EFFICIENCY",
    "SCOPE_DISCIPLINE",
    "TEST_SIGNAL",
    "SCORERS",
    "LaneScore",
    "score_efficiency",
    "score_scope_discipline",
    "score_test_signal",
    "score_lane",
    "record_lane_scores",
    "record_terminal_lane_scores",
]

#: Work states a lane is scored in: every state that ends the lane's
#: generation. ``parked`` is included — an attempts-exhausted lane ends
#: parked, and no lane, driver or service path takes a parked row out of
#: ``parked`` (a retry is a new generation) — so a recorded score does
#: not go stale.
#: Mirrors :data:`factory_kit.execution.limits.TERMINAL_WORK_STATES`,
#: named here so diagnostics needs no import from the execution package.
SCORED_STATES = ("completed", "parked", "quarantined", "blocked",
                 "canceled")

#: Every scorer's passing score: a label scoring at least this passes.
PASSING_SCORE = 0.7

#: The shared label for missing inputs — scored as passing.
INSUFFICIENT = "insufficient-evidence"

#: The required check the test guard (#79) reports under.
TEST_GUARD_CHECK = "Test guard"

#: Check conclusions that are not a failure.
_PASSING_CONCLUSIONS = ("success", "neutral", "skipped")


@dataclass(frozen=True)
class _Scorer:
    name: str
    labels: dict          # label -> declared score
    top: str              # the label of a lane with nothing to fix
    reasons: tuple        # closed reason codes, in report order


EFFICIENCY = _Scorer(
    name="efficiency",
    labels={"efficient": 1.0, "some-rework": 0.7, "heavy-rework": 0.3,
            INSUFFICIENT: 1.0},
    top="efficient",
    reasons=("all-attempts-used", "finding-reopened",
             "extra-implementation-attempts", "extra-review-rounds",
             "required-check-failures", "generation-retried"))

SCOPE_DISCIPLINE = _Scorer(
    name="scope-discipline",
    labels={"in-scope": 1.0, "scope-drift": 0.7, "out-of-scope": 0.3,
            INSUFFICIENT: 1.0},
    top="in-scope",
    reasons=("out-of-plan-files", "declined-findings", "scope-findings"))

TEST_SIGNAL = _Scorer(
    name="test-signal",
    labels={"strong": 1.0, "weak": 0.7, "failing": 0.3,
            INSUFFICIENT: 1.0},
    top="strong",
    reasons=("test-guard-failed", "tests-findings"))

#: Every scorer, in report order.
SCORERS = (EFFICIENCY, SCOPE_DISCIPLINE, TEST_SIGNAL)

#: Efficiency reason codes that put a lane below the passing score.
_HEAVY_REWORK = ("all-attempts-used", "finding-reopened")


@dataclass(frozen=True)
class LaneScore:
    """One scorer's grade of one lane. ``reason_codes`` is a tuple in
    the scorer's declared order — empty when there is nothing to fix."""

    scorer: str
    label: str
    score: float
    passed: bool
    reason_codes: tuple = ()

    def as_properties(self):
        """The closed ``lane_scored`` event shape: no reason codes
        means no ``reason_codes`` key (an empty list is no value)."""
        props = {"scorer": self.scorer, "label": self.label,
                 "score": self.score, "passing_score": PASSING_SCORE,
                 "passed": self.passed}
        if self.reason_codes:
            props["reason_codes"] = list(self.reason_codes)
        return props


def _result(scorer, label, codes=()):
    score = scorer.labels[label]
    return LaneScore(scorer=scorer.name, label=label, score=score,
                     passed=score >= PASSING_SCORE,
                     reason_codes=tuple(c for c in scorer.reasons
                                        if c in codes))


def _json_or_none(text):
    if not text:
        return None
    try:
        return _json.loads(text)
    except ValueError:
        return None


def _first_limit(attempts):
    """``implementation_attempts`` from the first attempt's limits
    snapshot — the bound total (a steer adds its remaining budget
    beside it, never in place of it). ``None`` when no attempt carries
    one: the limit is unknown, never assumed."""
    for rec in attempts:
        snap = _json_or_none(rec.get("limits"))
        if isinstance(snap, dict) and \
                isinstance(snap.get("implementation_attempts"), int):
            return snap["implementation_attempts"]
    return None


def _failing_check(check, name=None):
    """A finished check that did not pass: a required one, or the check
    ``name``. A check with no conclusion has not finished."""
    if not isinstance(check, dict):
        return False
    if not (check.get("name") == name if name is not None
            else check.get("required")):
        return False
    return check.get("status") in (None, "completed") and \
        check.get("conclusion") is not None and \
        check.get("conclusion") not in _PASSING_CONCLUSIONS


def _failed_before_green(store, work_key, name=None):
    """Whether an observation before the first verified one carries a
    finished, failing check — a required check, or the check ``name``.
    A pending check is not a failure."""
    for row in store.evidence_rows(work_key):
        if row["status"] == "verified":
            return False
        checks = _json_or_none(row.get("checks")) or []
        if any(_failing_check(c, name) for c in checks):
            return True
    return False


def _work_events(store, kind, work_key):
    return [e for e in store.event_rows(kind)
            if e.get("work_key") == work_key]


def score_efficiency(store, work_key):
    """Efficiency: ``efficient`` for a first-attempt success with one
    review round and nothing reopened; ``heavy-rework`` when the lane
    used every implementation attempt (a limit above one, or a park
    whose reason names ``attempts-exhausted`` — the lane's own, or
    verification's ``review-changes-requested:attempts-exhausted``) or
    a finding was reopened; ``some-rework``
    for any other rework. No implementation attempt or no limits
    snapshot is ``insufficient-evidence``; so is a lane with no review
    attempt, unless it used every implementation attempt — that reads
    from the attempts and the park reason alone, so it still fails."""
    work = store.get_work(work_key)
    attempts = store.attempt_record_rows(work_key)
    impl = sum(1 for a in attempts if a["role"] == "implementation")
    reviews = sum(1 for a in attempts if a["role"] == "review")
    limit = _first_limit(attempts)
    if work is None or not impl or limit is None:
        return _result(EFFICIENCY, INSUFFICIENT)
    exhausted = (limit > 1 and impl >= limit) or "attempts-exhausted" in \
        (work.get("parked_reason") or "").split(":")
    if not reviews and not exhausted:
        return _result(EFFICIENCY, INSUFFICIENT)
    codes = set()
    if exhausted:
        codes.add("all-attempts-used")
    elif impl > 1:
        codes.add("extra-implementation-attempts")
    if _work_events(store, "finding_reopened", work_key):
        codes.add("finding-reopened")
    if reviews > 1:
        codes.add("extra-review-rounds")
    if _failed_before_green(store, work_key):
        codes.add("required-check-failures")
    if _work_events(store, "generation_retried", work_key):
        codes.add("generation-retried")
    if codes & set(_HEAVY_REWORK):
        return _result(EFFICIENCY, "heavy-rework", codes)
    return _result(EFFICIENCY, "some-rework" if codes else "efficient",
                   codes)


def _findings(store, work):
    """Every finding row of the work's generation, superseded rounds
    included, so a later fix or close never erases the signal."""
    return store.findings_rows(work["work_key"], work["generation"],
                               live=False)


def score_scope_discipline(store, work_key):
    """Scope discipline: ``out-of-scope`` when the lane changed a file
    outside its plan (``out-of-plan-files``); ``scope-drift`` for a
    declined fix disposition or a reviewer ``scope`` finding;
    ``in-scope`` otherwise. Out-of-plan files are measured against a
    plan, so a lane with no plan record is ``insufficient-evidence``;
    so is a lane with no review record, unless its out-of-plan files
    are already recorded — they are written before the review record,
    so a lane parked on a refused record still fails."""
    work = store.get_work(work_key)
    if work is None or not store.plan_rows(work_key):
        return _result(SCOPE_DISCIPLINE, INSUFFICIENT)
    rows = _findings(store, work)
    if not store.review_rows(work_key) and not any(
            r["category"] == "scope" and r["finding_id"].startswith("oop-")
            for r in rows):
        return _result(SCOPE_DISCIPLINE, INSUFFICIENT)
    codes = set()
    for row in rows:
        if row["category"] == "scope":
            codes.add("out-of-plan-files"
                      if row["finding_id"].startswith("oop-")
                      else "scope-findings")
        if row["disposition"] == "declined":
            codes.add("declined-findings")
    if "out-of-plan-files" in codes:
        return _result(SCOPE_DISCIPLINE, "out-of-scope", codes)
    return _result(SCOPE_DISCIPLINE, "scope-drift" if codes else "in-scope",
                   codes)


def score_test_signal(store, work_key):
    """Test signal (partial): ``failing`` when the ``Test guard`` check
    failed on a head before the first verified one; ``weak`` for a
    reviewer ``tests`` finding; ``strong`` otherwise. With no review
    record and no ``Test guard`` observation it is
    ``insufficient-evidence``."""
    work = store.get_work(work_key)
    if work is None:
        return _result(TEST_SIGNAL, INSUFFICIENT)
    guard_seen = any(
        isinstance(c, dict) and c.get("name") == TEST_GUARD_CHECK
        for row in store.evidence_rows(work_key)
        for c in (_json_or_none(row.get("checks")) or []))
    if not guard_seen and not store.review_rows(work_key):
        return _result(TEST_SIGNAL, INSUFFICIENT)
    codes = set()
    if _failed_before_green(store, work_key, TEST_GUARD_CHECK):
        codes.add("test-guard-failed")
    if any(r["category"] == "tests" for r in _findings(store, work)):
        codes.add("tests-findings")
    if "test-guard-failed" in codes:
        return _result(TEST_SIGNAL, "failing", codes)
    return _result(TEST_SIGNAL, "weak" if codes else "strong", codes)


_SCORE_FNS = {EFFICIENCY.name: score_efficiency,
              SCOPE_DISCIPLINE.name: score_scope_discipline,
              TEST_SIGNAL.name: score_test_signal}


def score_lane(store, work_key):
    """Every scorer's grade of one lane, in :data:`SCORERS` order."""
    return [_SCORE_FNS[s.name](store, work_key) for s in SCORERS]


def _recorded(store):
    """``(work_key, scorer)`` pairs that already have a ``lane_scored``
    event."""
    done = set()
    for e in store.event_rows("lane_scored"):
        detail = _json_or_none(e.get("detail")) or {}
        done.add((e.get("work_key"), detail.get("scorer")))
    return done


def record_lane_scores(store, work_key):
    """Record one ``lane_scored`` event per scorer for a lane in
    :data:`SCORED_STATES`, in one transaction. Idempotent: a scorer
    already recorded for the lane is skipped. A lane not yet in a
    scored state records nothing, so an early grade is never frozen.
    Returns the scorer names recorded."""
    written = []
    with store.transact() as tx:
        work = tx.get_work(work_key)
        if work is None or work["state"] not in SCORED_STATES:
            return written
        done = {s for (k, s) in _recorded(tx) if k == work_key}
        for result in score_lane(tx, work_key):
            if result.scorer in done:
                continue
            tx.record_typed_event("lane_scored", work_key=work_key,
                                  properties=result.as_properties())
            written.append(result.scorer)
    return written


def record_terminal_lane_scores(store):
    """The sweep: score every lane in :data:`SCORED_STATES` that lacks
    a recorded score. One read of the recorded scores per sweep, so a
    pass over already-scored lanes writes and scores nothing. Returns
    the work keys that got a score."""
    done = _recorded(store)
    names = [s.name for s in SCORERS]
    scored = []
    for work in store.work_rows():
        key = work["work_key"]
        if work["state"] not in SCORED_STATES or \
                all((key, n) in done for n in names):
            continue
        if record_lane_scores(store, key):
            scored.append(key)
    return scored
