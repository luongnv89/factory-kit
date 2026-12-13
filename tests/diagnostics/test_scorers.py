#!/usr/bin/env python3
"""Deterministic lane scorers (#160).

Acceptance mapping:

- AC1 — each scorer is a pure function of durable rows/events: two runs,
  and a run on a reopened store, give the same result.
- AC2 — first-attempt success, one review round and no findings is the
  top Efficiency label.
- AC3 — every implementation attempt used, or a reopened finding, scores
  below the passing score with the matching reason code.
- AC4 — files outside the plan fail Scope discipline with
  ``out-of-plan-files``.
- AC5 — missing inputs give ``insufficient-evidence``, never a failing
  score.
- AC6 — recorded scores are a closed ``lane_scored`` shape that
  ``validate_event`` accepts and ``is_aggregate_safe`` passes.
- AC8 — every label of every scorer is exercised.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.diagnostics import scorers  # noqa: E402
from factory_kit.durable import store as durable  # noqa: E402
from factory_kit.events import schema  # noqa: E402

LIMITS = {"implementation_attempts": 2, "active_worker_seconds": 3600.0,
          "wall_seconds": 86400.0}
HEAD = "a" * 40
HEAD2 = "b" * 40
GUARD_OK = {"name": "Test guard", "status": "completed",
            "conclusion": "success", "required": True}
GUARD_FAILED = dict(GUARD_OK, conclusion="failure")
CI_FAILED = {"name": "ci", "status": "completed", "conclusion": "failure",
             "required": True}
CI_PENDING = {"name": "ci", "status": "in_progress", "conclusion": None,
              "required": True}
CI_OK = dict(CI_FAILED, conclusion="success")


class ScorerFixture(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "i.db"
        self.store = durable.IntakeStore(self.path)
        self.addCleanup(lambda: self.store.close())
        self._n = 0

    def _work(self, issue=42, generation=1, state="completed",
              reason=None):
        key = durable.work_key_for("gh:R_1", issue, generation)
        self.store.insert_work(
            key, "gh:R_1", "R_1", issue, generation, f"task-{issue}",
            "pending", "fp", f"rev-{issue}", "{}", "cfgd", "pold")
        if state != "pending":
            self.store.set_work_state(key, state, reason=reason)
        return key

    def _attempt(self, key, role, limits=LIMITS):
        """One finished attempt. Attempts only start on active work, so
        a finished lane is briefly re-activated and then restored."""
        self._n += 1
        aid = f"{role}-{self._n}"
        prior = self.store.get_work(key)
        self.store.set_work_state(key, "active")
        begun = self.store.begin_execution_attempt(
            key, attempt_id=aid, role=role, task_id="task-x",
            generation=prior["generation"], session_id=f"sess-{aid}", runtime="hermes",
            model="gpt-6-luna", skills="{}", config_digest="cfgd",
            policy_digest="pold", workspace="/tmp/ws",
            limits=json.dumps(limits), now_epoch=1000.0)
        assert begun["outcome"] == "active", begun
        self.store.finish_execution_attempt(
            aid, verdict="completed", outcome="completed",
            active_seconds=60.0, usage=None, duration_s=60.0)
        self.store.set_work_state(key, prior["state"],
                                  reason=prior["parked_reason"])
        return aid

    def _lane(self, key, *, impl=1, reviews=1, limits=LIMITS,
              plan=True):
        """Attempts in lane order, each review recorded at HEAD."""
        for i in range(max(impl, reviews)):
            if i < impl:
                self._attempt(key, "implementation", limits)
            if i < reviews:
                aid = self._attempt(key, "review", limits)
                out = self.store.record_review(
                    f"rev-{aid}", work_key=key, attempt_id=aid,
                    session_id=f"sess-{aid}", verdict="approved",
                    sha=HEAD)
                assert out["outcome"] == "recorded", out
        if plan:
            self.store.record_plan(
                f"plan-{key}", work_key=key,
                generation=self.store.get_work(key)["generation"],
                binding_fingerprint="f" * 64, plan_digest="d" * 64,
                files=["src/app.py"])

    def _round(self, key, attempt_id, *findings):
        self.store.record_review_round(
            key, generation=1, attempt_id=attempt_id, head_sha=HEAD,
            findings=[dict({"severity": "minor", "path": "src/app.py",
                            "line": 1, "evidence": "e"}, **f)
                      for f in findings])

    def _evidence(self, key, eid, status, checks, head=HEAD):
        with self.store.transact() as tx:
            tx.record_evidence(eid, work_key=key, seq=tx.next_seq(),
                               head_sha=head, checks=checks,
                               status=status, reason=status)

    def _label(self, scorer, key):
        return {"efficiency": scorers.score_efficiency,
                "scope-discipline": scorers.score_scope_discipline,
                "test-signal": scorers.score_test_signal}[scorer](
                    self.store, key)


# ---------------------------------------------------------------------------
# Efficiency
# ---------------------------------------------------------------------------

class TestEfficiency(ScorerFixture):

    def test_first_attempt_one_review_no_findings_is_top_label(self):
        key = self._work()
        self._lane(key)
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got, scorers.LaneScore(
            scorer="efficiency", label="efficient", score=1.0,
            passed=True, reason_codes=()))
        self.assertEqual(got.label, scorers.EFFICIENCY.top)

    def test_limit_of_one_first_attempt_is_still_top_label(self):
        key = self._work()
        self._lane(key, limits=dict(LIMITS, implementation_attempts=1))
        self.assertEqual(scorers.score_efficiency(self.store, key).label,
                         "efficient")

    def test_every_attempt_used_fails_with_all_attempts_used(self):
        key = self._work()
        self._lane(key, impl=2, reviews=2)
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got.label, "heavy-rework")
        self.assertLess(got.score, scorers.PASSING_SCORE)
        self.assertFalse(got.passed)
        self.assertEqual(got.reason_codes,
                         ("all-attempts-used", "extra-review-rounds"))

    def test_attempts_exhausted_park_fails_at_a_limit_of_one(self):
        key = self._work(state="parked", reason="attempts-exhausted")
        self._lane(key, limits=dict(LIMITS, implementation_attempts=1))
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got.label, "heavy-rework")
        self.assertEqual(got.reason_codes, ("all-attempts-used",))

    def test_verification_attempts_exhausted_park_fails(self):
        key = self._work(
            state="parked",
            reason="verification-review-changes-requested:"
                   "attempts-exhausted")
        self._lane(key, limits=dict(LIMITS, implementation_attempts=1))
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got.label, "heavy-rework")
        self.assertEqual(got.reason_codes, ("all-attempts-used",))

    def test_every_attempt_used_without_a_review_fails(self):
        # A scope steer fenced the live second implementation attempt
        # and, with no attempt left, parked the lane before any review.
        key = self._work()
        self._attempt(key, "implementation")
        self.store.set_work_state(key, "active")
        begun = self.store.begin_execution_attempt(
            key, attempt_id="implementation-live", role="implementation",
            task_id="task-x", generation=1, session_id="sess-live",
            runtime="hermes", model="gpt-6-luna", skills="{}",
            config_digest="cfgd", policy_digest="pold",
            workspace="/tmp/ws", limits=json.dumps(LIMITS),
            now_epoch=1000.0)
        self.assertEqual(begun["outcome"], "active")
        reason = "steer-budget-exhausted:implementation_attempts"
        with self.store.transact() as tx:
            tx.fence_attempts_tx(key, "steer:s-1")
            tx.set_work_state(key, "parked", reason=reason)
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got, scorers.LaneScore(
            scorer="efficiency", label="heavy-rework", score=0.3,
            passed=False, reason_codes=("all-attempts-used",)))
        self.assertLess(got.score, scorers.PASSING_SCORE)

    def test_attempts_exhausted_park_without_a_review_fails(self):
        # At a limit of one only the park reason names the exhaustion.
        key = self._work(state="parked", reason="attempts-exhausted")
        self._attempt(key, "implementation",
                      dict(LIMITS, implementation_attempts=1))
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got.label, "heavy-rework")
        self.assertFalse(got.passed)
        self.assertEqual(got.reason_codes, ("all-attempts-used",))

    def test_unreviewed_lane_short_of_exhaustion_is_insufficient(self):
        cases = {
            "limit of one, completed": ("completed", None),
            "limit of one, parked for another reason":
                ("parked", "implementation-failed"),
        }
        for issue, (name, (state, reason)) in enumerate(
                cases.items(), start=1):
            with self.subTest(case=name):
                key = self._work(issue=issue, state=state, reason=reason)
                self._attempt(key, "implementation",
                              dict(LIMITS, implementation_attempts=1))
                got = scorers.score_efficiency(self.store, key)
                self.assertEqual(got.label, "insufficient-evidence")
                self.assertTrue(got.passed)
                self.assertEqual(got.reason_codes, ())

    def test_other_park_reasons_are_not_exhaustion(self):
        key = self._work(state="parked",
                         reason="budget-exhausted:wall_seconds")
        self._lane(key, limits=dict(LIMITS, implementation_attempts=1))
        self.assertEqual(scorers.score_efficiency(self.store, key).label,
                         "efficient")

    def test_reopened_finding_fails_with_finding_reopened(self):
        key = self._work()
        self._lane(key, reviews=2)
        first, second = [a["attempt_id"] for a in
                         self.store.attempt_record_rows(key)
                         if a["role"] == "review"]
        self._round(key, first, {"id": "F1", "category": "correctness"})
        self._round(key, second, {"id": "F1", "category": "correctness"})
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got.label, "heavy-rework")
        self.assertFalse(got.passed)
        self.assertIn("finding-reopened", got.reason_codes)

    def test_reopened_finding_still_counts_after_it_closes(self):
        key = self._work()
        self._lane(key, reviews=3)
        reviews = [a["attempt_id"] for a in
                   self.store.attempt_record_rows(key)
                   if a["role"] == "review"]
        self._round(key, reviews[0], {"id": "F1", "category": "docs"})
        self._round(key, reviews[1], {"id": "F1", "category": "docs"})
        self.store.record_review_round(
            key, generation=1, attempt_id=reviews[2], head_sha=HEAD,
            findings=[], resolved=("F1",))
        self.assertEqual(self.store.open_findings(key, 1), [])
        self.assertIn("finding-reopened",
                      scorers.score_efficiency(self.store, key)
                      .reason_codes)

    def test_rework_under_the_limit_is_some_rework_and_passes(self):
        key = self._work()
        self._lane(key, impl=2, reviews=2,
                   limits=dict(LIMITS, implementation_attempts=3))
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got.label, "some-rework")
        self.assertEqual(got.score, scorers.PASSING_SCORE)
        self.assertTrue(got.passed)
        self.assertEqual(got.reason_codes,
                         ("extra-implementation-attempts",
                          "extra-review-rounds"))

    def test_required_check_failures_before_first_green(self):
        key = self._work()
        self._lane(key)
        # One head observed failing twice counts once; a pending check
        # is no failure; a failure after the first verified head is not
        # "before the first green".
        self._evidence(key, "ev-1", "failed", [CI_FAILED])
        self._evidence(key, "ev-2", "failed", [CI_FAILED])
        self._evidence(key, "ev-3", "verified", [CI_OK], head=HEAD2)
        self._evidence(key, "ev-4", "failed", [CI_FAILED], head=HEAD2)
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got.label, "some-rework")
        self.assertEqual(got.reason_codes, ("required-check-failures",))

    def test_failure_after_the_first_green_is_not_counted(self):
        key = self._work()
        self._lane(key)
        self._evidence(key, "ev-1", "verified", [CI_OK])
        self._evidence(key, "ev-2", "failed", [CI_FAILED], head=HEAD2)
        self.assertEqual(scorers.score_efficiency(self.store, key).label,
                         "efficient")

    def test_pending_or_unrequired_checks_are_not_failures(self):
        key = self._work()
        self._lane(key)
        self._evidence(key, "ev-1", "blocked",
                       [CI_PENDING, dict(CI_PENDING, status=None)])
        self._evidence(key, "ev-2", "failed",
                       [dict(CI_FAILED, name="lint", required=False)])
        self.assertEqual(scorers.score_efficiency(self.store, key).label,
                         "efficient")

    def test_retried_generation_is_some_rework(self):
        key = self._work(generation=2)
        self._lane(key)
        self.store.record_event("generation_retried", work_key=key)
        got = scorers.score_efficiency(self.store, key)
        self.assertEqual(got.label, "some-rework")
        self.assertEqual(got.reason_codes, ("generation-retried",))

    def test_missing_inputs_are_insufficient_evidence(self):
        cases = {
            "no attempts": lambda k: None,
            "no review attempt": lambda k: self._attempt(
                k, "implementation"),
            "no limits snapshot": lambda k: self._lane(
                k, limits={"wall_seconds": 86400.0}),
        }
        for issue, (name, build) in enumerate(cases.items(), start=1):
            with self.subTest(case=name):
                key = self._work(issue=issue)
                build(key)
                got = scorers.score_efficiency(self.store, key)
                self.assertEqual(got.label, "insufficient-evidence")
                self.assertTrue(got.passed)
                self.assertGreaterEqual(got.score, scorers.PASSING_SCORE)
                self.assertEqual(got.reason_codes, ())


# ---------------------------------------------------------------------------
# Scope discipline
# ---------------------------------------------------------------------------

class TestScopeDiscipline(ScorerFixture):

    def _oop(self, key, attempt_id):
        self.store.record_scope_findings(
            key, generation=1, attempt_id=attempt_id, head_sha=HEAD,
            findings=[{"id": "oop-0123456789ab", "severity": "minor",
                       "category": "scope", "path": "other.py",
                       "line": None, "evidence": "outside the plan"}])

    def _review_id(self, key):
        return [a["attempt_id"] for a in self.store.attempt_record_rows(key)
                if a["role"] == "review"][0]

    def test_planned_reviewed_lane_without_findings_is_in_scope(self):
        key = self._work()
        self._lane(key)
        got = scorers.score_scope_discipline(self.store, key)
        self.assertEqual((got.label, got.score, got.passed),
                         ("in-scope", 1.0, True))

    def test_files_outside_the_plan_fail_with_out_of_plan_files(self):
        key = self._work()
        self._lane(key)
        self._oop(key, self._review_id(key))
        got = scorers.score_scope_discipline(self.store, key)
        self.assertEqual(got.label, "out-of-scope")
        self.assertFalse(got.passed)
        self.assertLess(got.score, scorers.PASSING_SCORE)
        self.assertEqual(got.reason_codes, ("out-of-plan-files",))

    def test_out_of_plan_files_fail_without_a_review_record(self):
        # The driver writes the out-of-plan findings before the review
        # record; a refused record parks the lane with none on file.
        key = self._work(state="parked",
                         reason="review-record:verdict-mismatch")
        rid = self._attempt(key, "review")
        self.store.record_plan(
            f"plan-{key}", work_key=key, generation=1,
            binding_fingerprint="f" * 64, plan_digest="d" * 64,
            files=["src/app.py"])
        self.assertEqual(self.store.review_rows(key), [])
        self.assertEqual(
            scorers.score_scope_discipline(self.store, key).label,
            "insufficient-evidence")
        self._oop(key, rid)
        got = scorers.score_scope_discipline(self.store, key)
        self.assertEqual(got, scorers.LaneScore(
            scorer="scope-discipline", label="out-of-scope", score=0.3,
            passed=False, reason_codes=("out-of-plan-files",)))
        self.assertLess(got.score, scorers.PASSING_SCORE)

    def test_out_of_plan_finding_without_a_plan_is_insufficient(self):
        key = self._work()
        self._lane(key, plan=False)
        self._oop(key, self._review_id(key))
        got = scorers.score_scope_discipline(self.store, key)
        self.assertEqual((got.label, got.passed),
                         ("insufficient-evidence", True))

    def test_reviewer_scope_finding_is_drift(self):
        key = self._work()
        self._lane(key)
        self._round(key, self._review_id(key),
                    {"id": "S1", "category": "scope"})
        got = scorers.score_scope_discipline(self.store, key)
        self.assertEqual((got.label, got.passed), ("scope-drift", True))
        self.assertEqual(got.reason_codes, ("scope-findings",))

    def test_declined_disposition_is_drift(self):
        key = self._work()
        self._lane(key)
        self._round(key, self._review_id(key),
                    {"id": "C1", "category": "correctness"})
        self.store.dispose_findings(
            key, generation=1, attempt_id="fix-1", head_sha=HEAD2,
            dispositions={"C1": {"disposition": "declined",
                                 "commit": None, "test": None,
                                 "reason": "not this issue"}})
        got = scorers.score_scope_discipline(self.store, key)
        self.assertEqual(got.label, "scope-drift")
        self.assertEqual(got.reason_codes, ("declined-findings",))

    def test_declined_disposition_survives_a_reopen(self):
        """A reopen supersedes the declined row and adds one with no
        disposition: the superseded round still counts."""
        key = self._work()
        self._lane(key, reviews=2)
        first, second = [a["attempt_id"] for a in
                         self.store.attempt_record_rows(key)
                         if a["role"] == "review"]
        self._round(key, first, {"id": "C1", "category": "correctness"})
        self.store.dispose_findings(
            key, generation=1, attempt_id="fix-1", head_sha=HEAD2,
            dispositions={"C1": {"disposition": "declined",
                                 "commit": None, "test": None,
                                 "reason": "not this issue"}})
        self._round(key, second, {"id": "C1", "category": "correctness"})
        self.assertIsNone(self.store.findings_rows(key, 1)[0]
                          ["disposition"])
        self.assertEqual(
            scorers.score_scope_discipline(self.store, key).reason_codes,
            ("declined-findings",))

    def test_missing_plan_or_review_is_insufficient_evidence(self):
        no_plan = self._work(issue=1)
        self._lane(no_plan, plan=False)
        no_review = self._work(issue=2)
        self._lane(no_review, reviews=0)
        for key in (no_plan, no_review):
            with self.subTest(work_key=key):
                got = scorers.score_scope_discipline(self.store, key)
                self.assertEqual(got.label, "insufficient-evidence")
                self.assertTrue(got.passed)


# ---------------------------------------------------------------------------
# Test signal
# ---------------------------------------------------------------------------

class TestTestSignal(ScorerFixture):

    def test_clean_review_and_green_guard_is_strong(self):
        key = self._work()
        self._lane(key)
        self._evidence(key, "ev-1", "verified", [GUARD_OK])
        got = scorers.score_test_signal(self.store, key)
        self.assertEqual((got.label, got.score, got.passed),
                         ("strong", 1.0, True))

    def test_guard_observation_alone_is_evidence(self):
        key = self._work()
        self._evidence(key, "ev-1", "verified", [GUARD_OK])
        self.assertEqual(scorers.score_test_signal(self.store, key).label,
                         "strong")

    def test_tests_finding_is_weak(self):
        key = self._work()
        self._lane(key)
        rid = [a["attempt_id"] for a in self.store.attempt_record_rows(key)
               if a["role"] == "review"][0]
        self._round(key, rid, {"id": "T1", "category": "tests"})
        got = scorers.score_test_signal(self.store, key)
        self.assertEqual((got.label, got.passed), ("weak", True))
        self.assertEqual(got.reason_codes, ("tests-findings",))

    def test_guard_failure_before_green_is_failing(self):
        key = self._work()
        self._lane(key)
        self._evidence(key, "ev-1", "failed", [GUARD_FAILED])
        self._evidence(key, "ev-2", "verified", [GUARD_OK], head=HEAD2)
        got = scorers.score_test_signal(self.store, key)
        self.assertEqual(got.label, "failing")
        self.assertFalse(got.passed)
        self.assertEqual(got.reason_codes, ("test-guard-failed",))

    def test_no_review_and_no_guard_is_insufficient_evidence(self):
        key = self._work()
        self._attempt(key, "implementation")
        self._evidence(key, "ev-1", "failed", [CI_FAILED])
        got = scorers.score_test_signal(self.store, key)
        self.assertEqual((got.label, got.passed),
                         ("insufficient-evidence", True))


# ---------------------------------------------------------------------------
# Every label, determinism, closed shape
# ---------------------------------------------------------------------------

class TestEveryLabel(ScorerFixture):
    """AC8 — each declared label of each scorer is reached by a lane."""

    def _scenarios(self):
        oop = {"id": "oop-0123456789ab", "severity": "minor",
               "category": "scope", "path": "x", "line": None,
               "evidence": "e"}

        def review(key):
            return [a["attempt_id"] for a in
                    self.store.attempt_record_rows(key)
                    if a["role"] == "review"][0]
        return {
            ("efficiency", "efficient"): lambda k: self._lane(k),
            ("efficiency", "some-rework"): lambda k: self._lane(
                k, impl=2, reviews=2,
                limits=dict(LIMITS, implementation_attempts=3)),
            ("efficiency", "heavy-rework"): lambda k: self._lane(
                k, impl=2, reviews=2),
            ("efficiency", "insufficient-evidence"): lambda k: None,
            ("scope-discipline", "in-scope"): lambda k: self._lane(k),
            ("scope-discipline", "scope-drift"): lambda k: (
                self._lane(k), self._round(
                    k, review(k), {"id": "S1", "category": "scope"})),
            ("scope-discipline", "out-of-scope"): lambda k: (
                self._lane(k), self.store.record_scope_findings(
                    k, generation=1, attempt_id=review(k),
                    head_sha=HEAD, findings=[oop])),
            ("scope-discipline", "insufficient-evidence"):
                lambda k: self._lane(k, plan=False),
            ("test-signal", "strong"): lambda k: self._lane(k),
            ("test-signal", "weak"): lambda k: (
                self._lane(k), self._round(
                    k, review(k), {"id": "T1", "category": "tests"})),
            ("test-signal", "failing"): lambda k: (
                self._lane(k),
                self._evidence(k, f"ev-{k}", "failed", [GUARD_FAILED])),
            ("test-signal", "insufficient-evidence"): lambda k: None,
        }

    def test_every_declared_label_is_reached(self):
        scenarios = self._scenarios()
        declared = {(s.name, label) for s in scorers.SCORERS
                    for label in s.labels}
        self.assertEqual(set(scenarios), declared)
        for issue, ((name, label), build) in enumerate(
                sorted(scenarios.items()), start=1):
            with self.subTest(scorer=name, label=label):
                key = self._work(issue=issue)
                build(key)
                got = self._label(name, key)
                self.assertEqual(got.label, label)
                table = {s.name: s.labels for s in scorers.SCORERS}
                self.assertEqual(got.score, table[name][label])
                self.assertEqual(got.passed,
                                 got.score >= scorers.PASSING_SCORE)

    def test_declared_vocabulary_matches_the_event_schema(self):
        self.assertEqual(tuple(s.name for s in scorers.SCORERS),
                         schema.LANE_SCORERS)
        self.assertEqual(
            {label for s in scorers.SCORERS for label in s.labels},
            set(schema.LANE_SCORE_LABELS))
        self.assertEqual(
            {code for s in scorers.SCORERS for code in s.reasons},
            set(schema.LANE_SCORE_REASONS))
        self.assertEqual(
            {v for s in scorers.SCORERS for v in s.labels.values()}
            | {scorers.PASSING_SCORE}, set(schema.LANE_SCORE_VALUES))
        for s in scorers.SCORERS:
            with self.subTest(scorer=s.name):
                self.assertEqual(s.labels[s.top], max(s.labels.values()))
                self.assertGreaterEqual(s.labels[scorers.INSUFFICIENT],
                                        scorers.PASSING_SCORE)


class TestDeterminism(ScorerFixture):

    def test_same_rows_give_the_same_scores_on_rerun_and_reopen(self):
        key = self._work()
        self._lane(key, impl=2, reviews=2)
        self._evidence(key, "ev-1", "failed", [GUARD_FAILED, CI_FAILED])
        first = scorers.score_lane(self.store, key)
        self.assertEqual(scorers.score_lane(self.store, key), first)
        self.store.close()
        self.store = durable.IntakeStore(self.path)
        self.assertEqual(scorers.score_lane(self.store, key), first)
        self.assertEqual([r.label for r in first],
                         ["heavy-rework", "in-scope", "failing"])


class TestLaneScoredShape(unittest.TestCase):
    """AC6 — the closed ``lane_scored`` shape."""

    BASE = {"work_key": "w", "scorer": "efficiency",
            "label": "heavy-rework", "score": 0.3, "passing_score": 0.7,
            "passed": False, "reason_codes": ["all-attempts-used"]}

    def test_every_declared_result_validates_and_is_aggregate_safe(self):
        for s in scorers.SCORERS:
            for label in s.labels:
                for codes in ((), s.reasons):
                    result = scorers._result(s, label, codes)
                    props = result.as_properties()
                    with self.subTest(scorer=s.name, label=label,
                                      codes=codes):
                        self.assertEqual(schema.validate_event(
                            "lane_scored", dict(props, work_key="w")),
                            {"ok": True})
                        self.assertTrue(schema.is_aggregate_safe(props))
                        self.assertEqual("reason_codes" in props,
                                         bool(codes))

    def test_free_text_and_unknown_values_are_refused(self):
        bad = {
            "scorer": "vibes",
            "label": "the lane looked fine to me",
            "score": 0.55,
            "passing_score": 0.5,
            "reason_codes": ["needs more tests, maybe"],
        }
        for field, value in bad.items():
            with self.subTest(field=field):
                check = schema.validate_event(
                    "lane_scored", dict(self.BASE, **{field: value}))
                self.assertEqual(check.get("reason"), "invalid-value")
                self.assertEqual(check.get("field"), field)

    def test_empty_reason_codes_is_no_value(self):
        check = schema.validate_event(
            "lane_scored", dict(self.BASE, reason_codes=[]))
        self.assertEqual(check["reason"], "invalid-value")

    def test_required_fields(self):
        for field in ("work_key", "scorer", "label", "score",
                      "passing_score", "passed"):
            props = dict(self.BASE)
            del props[field]
            with self.subTest(field=field):
                check = schema.validate_event("lane_scored", props)
                self.assertEqual(check["missing"], [field])


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

class TestRecordLaneScores(ScorerFixture):

    def _events(self, key=None):
        return [e for e in self.store.event_rows("lane_scored")
                if key is None or e["work_key"] == key]

    def test_records_one_valid_event_per_scorer_once(self):
        key = self._work()
        self._lane(key, impl=2, reviews=2)
        self.assertEqual(scorers.record_lane_scores(self.store, key),
                         ["efficiency", "scope-discipline",
                          "test-signal"])
        self.assertEqual(scorers.record_lane_scores(self.store, key), [])
        events = self._events(key)
        self.assertEqual(len(events), 3)
        expected = {r.scorer: r.as_properties()
                    for r in scorers.score_lane(self.store, key)}
        for e in events:
            detail = json.loads(e["detail"])
            self.assertEqual(detail, expected[detail["scorer"]])
            self.assertTrue(schema.validate_event(
                "lane_scored", dict(detail, work_key=e["work_key"]))["ok"])
            self.assertTrue(schema.is_aggregate_safe(detail))
        efficiency = [json.loads(e["detail"]) for e in events
                      if json.loads(e["detail"])["scorer"] ==
                      "efficiency"][0]
        self.assertEqual(efficiency["reason_codes"],
                         ["all-attempts-used", "extra-review-rounds"])

    def test_refuses_a_lane_not_in_a_scored_state(self):
        for state in ("pending", "active"):
            with self.subTest(state=state):
                key = self._work(issue=len(state), state=state)
                self._lane(key)
                self.assertEqual(
                    scorers.record_lane_scores(self.store, key), [])
                self.assertEqual(self._events(key), [])
        self.assertEqual(
            scorers.record_lane_scores(self.store, "gh:R_1#9:g1"), [])

    def test_parked_lane_is_scored(self):
        self.assertIn("parked", scorers.SCORED_STATES)
        key = self._work(state="parked", reason="attempts-exhausted")
        self._lane(key, impl=2, reviews=2)
        self.assertEqual(len(scorers.record_lane_scores(self.store, key)),
                         3)

    def test_sweep_scores_each_finished_lane_once(self):
        done = self._work(issue=1)
        self._lane(done)
        active = self._work(issue=2, state="active")
        canceled = self._work(issue=3, state="canceled")
        self.assertEqual(scorers.record_terminal_lane_scores(self.store),
                         [done, canceled])
        self.assertEqual(scorers.record_terminal_lane_scores(self.store),
                         [])
        self.assertEqual(self._events(active), [])
        self.assertEqual(len(self._events()), 6)
        self.store.set_work_state(active, "completed")
        self.assertEqual(scorers.record_terminal_lane_scores(self.store),
                         [active])


if __name__ == "__main__":
    unittest.main()
