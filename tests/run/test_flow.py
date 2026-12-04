#!/usr/bin/env python3
"""The driver reads the declared flow (issue #88).

- AC5 — the driver's stage sequence and hand-off queue states come from
  ``effective["flow"]``; ``_POST_LANE_STATES`` is gone; the default flow
  runs today's stages.
- AC6/AC7 — a ``when:`` answer is recorded as a typed
  ``flow_transition_decided`` event and only routes: a target stage
  whose deterministic preconditions fail (not authorized, triage
  ``needs-human`` passed in with no stored verdict, fenced or
  superseded generation) refuses, the work parks with a named reason,
  and no attempt starts.
- #104 — a stored triage ``needs-human`` verdict is an eligibility
  hold, not a park: it holds work about to be dispatched (the
  ``triage_verdict`` argument can only add the block), the work stays
  ``pending`` with queue reason ``triage-needs-human`` and is not
  eligible for the lane, and a re-confirmed verdict routes.
- AC8 — a classifier error, timeout or unparseable answer takes the
  full, non-skipping path.

The router runs over the same wired driver world as
``tests/run/test_driver.py``, with a scripted classifier port. The plan
stage has no implementation yet (#82), so the tests register a stub for
the validation step.
"""

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.config import flow, schema, yamlmini  # noqa: E402
from factory_kit.run import driver as driver_mod  # noqa: E402
from factory_kit.run import flow as run_flow  # noqa: E402
from factory_kit.run.driver import Driver  # noqa: E402

from factory_kit.triage.routing import TriageAnswers, content_digest  # noqa: E402,E501

from tests.run.test_driver import MANIFEST, DriverWorld  # noqa: E402

RULE = "skip-plan-when-small"
QUESTION = ("Is the issue small, unambiguous and limited to one "
            "module? (yes/no)")


def flow_effective(base_raw=None):
    """A v2 effective config: triage + plan enabled (stubs registered),
    one transition from triage over plan to implement."""
    raw = copy.deepcopy(base_raw) if base_raw is not None \
        else yamlmini.load_file(MANIFEST)
    raw["factory_kit"] = 2
    raw["flow"] = {
        "stages": {
            "triage": {"enabled": True, "role": "review"},
            "plan": {"enabled": True, "role": "implementation"},
        },
        "transitions": {RULE: {"from": "triage", "to": "implement",
                               "when": QUESTION}},
    }
    with flow.registered_stage("triage", "test-stub"), \
            flow.registered_stage("plan", "test-stub"):
        return schema.validate(raw)


class ScriptedClassifier:
    """The classifier port: one scripted outcome per call — a string
    answer, or an exception instance to raise."""

    ref = "scripted-classifier:v1"

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def classify(self, question, subject):
        self.calls.append((question, subject))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class DefaultFlowSequence(unittest.TestCase):
    """AC5 — the driver derives its stages from the effective flow."""

    def test_post_lane_constant_is_gone(self):
        self.assertFalse(hasattr(driver_mod, "_POST_LANE_STATES"))

    def test_default_flow_derives_todays_sequence(self):
        eff = schema.load_manifest_file(MANIFEST)
        self.assertEqual(run_flow.driver_stages(eff),
                         ("review", "publish", "verify", "preview",
                          "approve", "merge"))
        self.assertEqual(run_flow.post_lane_states(eff),
                         ("reviewed", "awaiting-approval",
                          "awaiting-gate"))
        # A pre-v2 effective map (no flow key) derives the same.
        legacy = {k: v for k, v in eff.items() if k != "flow"}
        self.assertEqual(run_flow.driver_stages(legacy),
                         run_flow.driver_stages(eff))

    def test_optional_stages_stay_with_the_lane(self):
        eff = flow_effective()
        self.assertEqual(flow.sequence(eff)[:3],
                         ("triage", "plan", "implement"))
        self.assertEqual(run_flow.driver_stages(eff),
                         ("review", "publish", "verify", "preview",
                          "approve", "merge"))


class GateHoldReason(unittest.TestCase):
    """#100 — the ``awaiting-gate`` queue reason names who holds the work
    and before which stage."""

    def test_round_trip(self):
        for owner, stage in (("lane", "implement"), ("lane", "review"),
                             ("driver", "merge")):
            queue = {"state": run_flow.GATE_STATE,
                     "reason": run_flow.gate_hold_reason(owner, stage)}
            self.assertEqual(run_flow.gate_hold(queue), (owner, stage))

    def test_only_the_gate_state_is_a_hold(self):
        self.assertIsNone(run_flow.gate_hold(None))
        self.assertIsNone(run_flow.gate_hold(
            {"state": "reviewed", "reason": "gate:lane:implement"}))

    def test_an_unreadable_reason_is_the_drivers(self):
        for reason in (None, "", "gate", "gate:nobody:merge",
                       "gate:lane:", "x:lane:merge"):
            with self.subTest(reason=reason):
                self.assertEqual(run_flow.gate_hold(
                    {"state": run_flow.GATE_STATE, "reason": reason}),
                    ("driver", None))

    def test_unknown_owner_is_refused(self):
        with self.assertRaises(ValueError):
            run_flow.gate_hold_reason("operator", "merge")


class DriverReadsTheFlow(DriverWorld):

    def test_driver_binds_the_effective_flow(self):
        self.assertEqual(self.driver._driver_stages,
                         run_flow.driver_stages(self.eff))
        self.assertEqual(self.driver._post_lane_states,
                         ("reviewed", "awaiting-approval",
                          "awaiting-gate"))

    def test_stage_handlers_run_in_flow_order(self):
        work_key = self._accept(42)
        self.driver.tick()
        calls = []
        for name in self.driver._driver_stages:
            original = getattr(self.driver, f"_stage_{name}")

            def wrapped(ctx, stages, _name=name, _orig=original):
                calls.append(_name)
                return _orig(ctx, stages)
            setattr(self.driver, f"_stage_{name}", wrapped)
        self.remote.checks[self._head(work_key)] = [
            {"id": "1", "name": "Code Quality & Build",
             "status": "completed", "conclusion": "success",
             "app": "github-actions", "details_url": "https://ci/1"},
            {"id": "2", "name": "Security Scan",
             "status": "completed", "conclusion": "success",
             "app": "github-actions", "details_url": "https://ci/2"},
            {"id": "3", "name": "Test guard",
             "status": "completed", "conclusion": "success",
             "app": "github-actions", "details_url": "https://ci/3"}]
        report = self.driver.tick()
        self.assertEqual(calls, ["review", "publish", "verify",
                                 "preview", "approve"])
        names = [s["stage"] for s in report["stages"][work_key]]
        self.assertEqual(names, ["head", "review", "publish", "verify",
                                 "preview", "approval", "approval"])


class RouterWorld(DriverWorld):
    """A driver bound to a v2 flow with a scripted classifier."""

    def _router_driver(self, classifier):
        self.flow_eff = flow_effective()
        return Driver(str(self.repo), store=self.store,
                      registrations=self.registrations,
                      effective=self.flow_eff, services=self.services,
                      worker=self.worker, remote=self.remote,
                      now=self._now, log=self.logs.append,
                      classifier=classifier)

    def _decisions(self, work_key):
        out = []
        for row in self.store.event_rows("flow_transition_decided"):
            if row["work_key"] == work_key:
                out.append(json.loads(row["detail"]))
        return out


class TransitionRouting(RouterWorld):
    """AC6 — the decision is a typed event; a yes skips the plan."""

    def test_yes_skips_plan_and_records_closed_values(self):
        work_key = self._accept(42)
        classifier = ScriptedClassifier("Yes")
        drv = self._router_driver(classifier)
        out = drv.route(work_key, "triage",
                        subject="untrusted issue text")
        self.assertEqual(out["outcome"], "routed")
        self.assertEqual(out["route"], "skip")
        self.assertEqual(out["target"], "implement")
        self.assertEqual(out["rule_id"], RULE)
        self.assertEqual(classifier.calls,
                         [(QUESTION, "untrusted issue text")])
        [event] = self._decisions(work_key)
        self.assertEqual(event, {
            "stage": "triage", "rule_id": RULE, "answer": "yes",
            "cause": None, "classifier_ref": "scripted-classifier:v1",
            "route": "skip", "target_stage": "implement"})
        rows = self.store.event_rows("flow_transition_decided")
        self.assertNotIn("untrusted issue text", rows[-1]["detail"])
        self.assertNotIn(QUESTION, rows[-1]["detail"])

    def test_no_takes_the_full_path(self):
        work_key = self._accept(42)
        drv = self._router_driver(ScriptedClassifier("no"))
        out = drv.route(work_key, "triage", subject="s")
        self.assertEqual((out["outcome"], out["route"], out["target"]),
                         ("routed", "full", "plan"))
        [event] = self._decisions(work_key)
        self.assertEqual((event["answer"], event["route"],
                          event["target_stage"]),
                         ("no", "full", "plan"))


class ClassifierFailures(RouterWorld):
    """AC8 — error, timeout or unparseable → the non-skipping path."""

    CASES = [
        ("error", RuntimeError("model unavailable"),
         "classifier-error"),
        ("timeout", TimeoutError("deadline"), "classifier-timeout"),
        ("sentence", "Yes, it looks small to me", "classifier-unparseable"),
        ("hedge", "probably", "classifier-unparseable"),
        ("non-string", {"answer": "yes"}, "classifier-unparseable"),
        ("empty", "", "classifier-unparseable"),
    ]

    def test_each_failure_takes_the_full_path(self):
        for issue, (label, outcome, cause) in enumerate(self.CASES,
                                                        start=50):
            with self.subTest(case=label):
                work_key = self._accept(issue)
                drv = self._router_driver(ScriptedClassifier(outcome))
                out = drv.route(work_key, "triage", subject="s")
                self.assertEqual(out["outcome"], "routed")
                self.assertEqual(out["route"], "full")
                self.assertEqual(out["target"], "plan")
                [event] = self._decisions(work_key)
                self.assertEqual(event["answer"], "unknown")
                self.assertEqual(event["cause"], cause)
                self.assertEqual(event["route"], "full")

    def test_no_classifier_takes_the_full_path(self):
        work_key = self._accept(42)
        out = self._router_driver(None).route(work_key, "triage")
        self.assertEqual((out["route"], out["target"]), ("full", "plan"))
        [event] = self._decisions(work_key)
        self.assertEqual(event["cause"], "classifier-unavailable")


class TargetPreconditions(RouterWorld):
    """AC7 — a routed-to stage refuses on failed preconditions: the
    work parks with a named reason and no attempt starts."""

    def _not_authorized(self, work_key, drv):
        drv.effective["authorization"]["execution_opt_in"] = False
        return {}

    def _needs_human(self, work_key, drv):
        return {"triage_verdict": "needs-human"}

    def _fenced(self, work_key, drv):
        work = self.store.get_work(work_key)
        self.store.fence_work(work_key, "operator-cancel",
                              work["generation"])
        return {}

    def _missing_evidence(self, work_key, drv):
        with self.store.transact() as tx:
            tx._q("UPDATE work SET authorization_evidence=NULL "
                  "WHERE work_key=?", (work_key,))
        return {}

    def _superseded(self, work_key, drv):
        reg = self.registrations.get(self.repo_id)
        reg["active_generation"] = reg["active_generation"] + 1
        drv.registrations = type("Regs", (), {
            "get": staticmethod(lambda repo_id: reg)})()
        return {}

    CASES = [
        ("not authorized", "_not_authorized",
         "flow-refused:implement:not-authorized"),
        ("no authorization evidence", "_missing_evidence",
         "flow-refused:implement:not-authorized"),
        ("triage needs-human", "_needs_human",
         "flow-refused:implement:triage-needs-human"),
        ("fenced generation", "_fenced",
         "flow-refused:implement:generation-fenced"),
        ("superseded generation", "_superseded",
         "flow-refused:implement:generation-superseded"),
    ]

    def test_each_failed_precondition_parks_without_an_attempt(self):
        for issue, (label, setup, reason) in enumerate(self.CASES,
                                                       start=60):
            with self.subTest(case=label):
                work_key = self._accept(issue)
                drv = self._router_driver(ScriptedClassifier("yes"))
                kwargs = getattr(self, setup)(work_key, drv)
                calls_before = self.worker.calls
                out = drv.route(work_key, "triage", subject="s",
                                **kwargs)
                self.assertEqual(out["outcome"], "parked")
                self.assertEqual(out["reason"], reason)
                self.assertEqual(out["target"], "implement")
                work = self.store.get_work(work_key)
                self.assertEqual(work["state"], "parked")
                self.assertEqual(work["parked_reason"], reason)
                self.assertEqual(
                    self.store.queue_entry(work_key)["state"], "parked")
                self.assertEqual(self.store.count_attempts(work_key), 0)
                self.assertEqual(self.worker.calls, calls_before)
                # The decision itself is still on record as a routing.
                [event] = self._decisions(work_key)
                self.assertEqual((event["answer"], event["route"]),
                                 ("yes", "skip"))
                # A parked row is never eligible for the lane.
                self.assertNotIn(
                    work_key,
                    [w["work_key"]
                     for w in self.services.lane.eligible_work()])

    def _set_state(self, state):
        def setup(work_key):
            with self.store.transact() as tx:
                tx.set_work_state(work_key, state, reason="prior")
            return work_key
        return setup

    def test_non_live_work_is_refused_without_reparking(self):
        cases = [(s, self._set_state(s), f"work-{s}")
                 for s in ("canceled", "completed", "quarantined",
                           "blocked", "parked")]
        cases.append(("missing", lambda wk: "repo:missing#999",
                      "work-missing"))
        for issue, (label, setup, cause) in enumerate(cases, start=80):
            with self.subTest(case=label):
                work_key = setup(self._accept(issue))
                before = self.store.get_work(work_key)
                queue_before = self.store.queue_rows()
                calls_before = self.worker.calls
                drv = self._router_driver(ScriptedClassifier("yes"))
                out = drv.route(work_key, "triage", subject="s")
                reason = f"flow-refused:implement:{cause}"
                self.assertEqual(out["outcome"], "refused")
                self.assertEqual(out["reason"], reason)
                self.assertEqual(out["target"], "implement")
                self.assertEqual(out["route"], "skip")
                self.assertEqual(out["rule_id"], RULE)
                after = self.store.get_work(work_key)
                if before is None:
                    self.assertIsNone(after)
                else:
                    self.assertEqual(after["state"], before["state"])
                    self.assertEqual(after["parked_reason"],
                                     before["parked_reason"])
                self.assertEqual(self.store.queue_rows(), queue_before)
                self.assertEqual(self.store.count_attempts(work_key), 0)
                self.assertEqual(self.worker.calls, calls_before)

    def test_in_flight_work_still_parks_on_a_needs_human_argument(self):
        # Not a fresh dispatch, so not a triage hold: today's park.
        work_key = self._accept(42)
        self.driver.tick()
        self.assertGreater(self.store.count_attempts(work_key), 0)
        drv = self._router_driver(ScriptedClassifier("yes"))
        out = drv.route(work_key, "triage", subject="s",
                        triage_verdict="needs-human")
        self.assertEqual(out["outcome"], "parked")
        self.assertEqual(out["reason"],
                         "flow-refused:implement:triage-needs-human")
        self.assertEqual(self.store.get_work(work_key)["state"], "parked")

    def test_preconditions_hold_for_a_live_authorized_work(self):
        work_key = self._accept(42)
        drv = self._router_driver(ScriptedClassifier("yes"))
        out = drv.route(work_key, "triage", subject="s",
                        triage_verdict="ready")
        self.assertEqual(out["outcome"], "routed")
        self.assertEqual(self.store.get_work(work_key)["state"],
                         "pending")


class TriageHoldRouting(RouterWorld):
    """#104 — a stored ``needs-human`` holds before dispatch; it is not
    a park. The lane is bound to the router's flow, so its eligibility
    reads the same hold."""

    def _router_driver(self, classifier):
        drv = super()._router_driver(classifier)
        self.services.lane.configs[self.repo_id] = self.flow_eff
        return drv

    def _eligible(self):
        return [w["work_key"] for w in self.services.lane.eligible_work()]

    def _verdict(self, issue, verdict="needs-human", body="b"):
        authority = self.registrations.get(self.repo_id)["authority_key"]
        return self.store.record_triage_verdict(
            authority_key=authority, repo_id=self.repo_id, issue=issue,
            issue_digest=content_digest("t", body),
            answers=TriageAnswers.unknown(), verdict=verdict,
            engine_ref="scripted")

    def _assert_held(self, work_key, out):
        self.assertEqual(out["outcome"], "held")
        self.assertEqual(out["reason"], "triage-needs-human")
        self.assertEqual(out["target"], "implement")
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "pending")
        self.assertIsNone(work["parked_reason"])
        queued = self.store.queue_entry(work_key)
        self.assertEqual((queued["state"], queued["reason"]),
                         ("queued", "triage-needs-human"))
        self.assertEqual(self.store.count_attempts(work_key), 0)
        # The lane reads the same durable hold: it does not dispatch.
        self.assertNotIn(work_key, self._eligible())

    def test_a_needs_human_argument_alone_parks(self):
        # No stored verdict, so no lane pass would hold the work: a hold
        # would let the next tick dispatch it. It parks, as before #104.
        work_key = self._accept(42)
        calls_before = self.worker.calls
        drv = self._router_driver(ScriptedClassifier("yes"))
        out = drv.route(work_key, "triage", subject="s",
                        triage_verdict="needs-human")
        self.assertEqual(out["outcome"], "parked")
        self.assertEqual(out["reason"],
                         "flow-refused:implement:triage-needs-human")
        self.assertEqual(self.store.get_work(work_key)["state"], "parked")
        self.assertEqual(self.store.count_attempts(work_key), 0)
        self.assertEqual(self.worker.calls, calls_before)
        self.assertNotIn(work_key, self._eligible())

    def test_the_stored_verdict_holds_pending_work(self):
        work_key = self._accept(42)
        self._verdict(42)
        calls_before = self.worker.calls
        drv = self._router_driver(ScriptedClassifier("yes"))
        out = drv.route(work_key, "triage", subject="s",
                        triage_verdict="needs-human")
        self._assert_held(work_key, out)
        self.assertEqual(self.worker.calls, calls_before)
        [event] = self._decisions(work_key)
        self.assertEqual((event["answer"], event["route"]),
                         ("yes", "skip"))

    def test_a_hold_returns_an_unclaimed_active_row_to_pending(self):
        # The activation crash window: active with no attempt record.
        work_key = self._accept(42)
        self._verdict(42)
        self.store.set_work_state(work_key, "active")
        self.assertEqual(self.store.count_attempts(work_key), 0)
        drv = self._router_driver(ScriptedClassifier("yes"))
        out = drv.route(work_key, "triage", subject="s")
        self._assert_held(work_key, out)

    def test_the_stored_verdict_holds_without_an_argument(self):
        work_key = self._accept(42)
        self._verdict(42)
        drv = self._router_driver(ScriptedClassifier("no"))
        out = drv.route(work_key, "triage", subject="s")
        self.assertEqual(out["target"], "plan")
        self.assertEqual(out["outcome"], "held")
        self.assertEqual(self.store.get_work(work_key)["state"], "pending")

    def test_an_argument_cannot_clear_a_stored_needs_human(self):
        work_key = self._accept(42)
        self._verdict(42)
        drv = self._router_driver(ScriptedClassifier("yes"))
        out = drv.route(work_key, "triage", subject="s",
                        triage_verdict="agent-ready")
        self._assert_held(work_key, out)

    def _next_seq(self):
        with self.store.transact() as tx:
            return tx.next_seq()

    def test_a_repeated_hold_rewrites_nothing(self):
        work_key = self._accept(42)
        self._verdict(42)
        drv = self._router_driver(ScriptedClassifier("yes", "yes"))
        start = self._next_seq()
        drv.route(work_key, "triage", subject="s")
        first = self._next_seq()
        before = self.store.queue_rows()
        out = drv.route(work_key, "triage", subject="s")
        second = self._next_seq()
        self._assert_held(work_key, out)
        self.assertEqual(self.store.queue_rows(), before)
        # The first hold wrote the queue row; the second wrote only its
        # decision event.
        self.assertEqual(second - first, first - start - 1)

    def test_a_reconfirmed_verdict_routes(self):
        work_key = self._accept(42)
        row = self._verdict(42)
        self.store.record_triage_reconfirmation(
            authority_key=row["authority_key"], repo_id=self.repo_id,
            issue=42, issue_digest=row["issue_digest"],
            actor_ref="github:luongnv89")
        drv = self._router_driver(ScriptedClassifier("yes"))
        out = drv.route(work_key, "triage", subject="s")
        self.assertEqual(out["outcome"], "routed")
        self.assertIn(work_key, self._eligible())

    def test_other_verdicts_route(self):
        for issue, verdict in enumerate(
                ("agent-ready", "needs-info", "duplicate"), start=50):
            with self.subTest(verdict=verdict):
                work_key = self._accept(issue)
                self._verdict(issue, verdict)
                drv = self._router_driver(ScriptedClassifier("yes"))
                out = drv.route(work_key, "triage", subject="s")
                self.assertEqual(out["outcome"], "routed")

    def test_a_disabled_triage_stage_holds_nothing(self):
        work_key = self._accept(42)
        self._verdict(42)
        out = self.driver.route(work_key, "implement")
        self.assertEqual((out["outcome"], out["target"]),
                         ("routed", "review"))


class TriageStageInTheDriver(DriverWorld):
    """#104 — the composed driver with the triage stage enabled: the
    reconcile pass stores the verdict, the tick holds the work, the
    stage view reads it, and a re-confirmation lets the next tick
    dispatch it. The enabled stage starts no worker session."""

    def _effective(self):
        raw = yamlmini.load_file(MANIFEST)
        raw["factory_kit"] = 2
        # The scripted engine with no script answers every question
        # unknown, which routes to needs-human.
        raw["flow"] = {"stages": {"triage": {
            "enabled": True, "role": "review", "engine": "scripted"}}}
        return schema.validate(raw)

    def test_held_through_a_tick_then_dispatched_once_reconfirmed(self):
        work_key = self._accept(42)
        report = self.driver.tick()
        self.assertEqual(report["errors"], [])
        self.assertEqual(
            self.store.triage_verdict(self.repo_id, 42)["verdict"],
            "needs-human")
        self.assertEqual(report["lane"]["held"],
                         [{"work_key": work_key,
                           "reason": "triage-needs-human"}])
        self.assertEqual(report["lane"]["dispatched"], [])
        queued = self.store.queue_entry(work_key)
        self.assertEqual((queued["state"], queued["reason"]),
                         ("queued", "triage-needs-human"))
        self.assertEqual(self.store.get_work(work_key)["state"], "pending")
        self.assertEqual(self.worker.calls, 0)
        view = self.driver.stage_view()
        self.assertIn(work_key, json.dumps(view, default=str))

        out = self.services.triage.reconfirm(
            self.repo_id, 42, login="luongnv89",
            verified_login="luongnv89")
        self.assertEqual(out["outcome"], "reconfirmed")
        report = self.driver.tick()
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["lane"]["dispatched"], [work_key])
        self.assertEqual(
            [r["role"] for r in self.store.attempt_record_rows(work_key)],
            ["implementation", "review"])
        self.assertIn("review", [s["stage"] for s in
                                 report["stages"][work_key]])


if __name__ == "__main__":
    unittest.main()
