#!/usr/bin/env python3
"""The lane's visible issue claim — issue #83.

Driven on the fault-matrix ``World`` with the claim wired
(``claims=True``): the lane, the publication broker and the recovery
pass over ``ScriptedRemote``, whose label state the issue source reads
too. Each class maps to an acceptance criterion:

- AC1 — the claim label appears at dispatch and is gone after park,
  cancel or merge, including after a driver crash and recovery.
- AC2 — another agent's claim label parks the work ``claimed-elsewhere``
  without dispatching; the kit's own label (an earlier generation's) is
  not another agent's; unreadable labels hold the work instead.
- AC3 — every label write is a publication intent; crash-before-create,
  crash-after-create and a refused write on the add and on the remove
  converge after ``World.reopen()`` and recovery.
- AC4 — the label name is configurable and the status comment can be
  turned off.

Run:  python3 -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.execution.worker import WorkerResult  # noqa: E402
from factory_kit.publication.intents import (  # noqa: E402
    CLAIM_MARKER, OPERATION_CLAIM_ADD, OPERATION_CLAIM_REMOVE)
from factory_kit.publication.remote import ScriptedRemote  # noqa: E402
from factory_kit.recovery.poller import issue_observation  # noqa: E402
from tests.faults.harness import (  # noqa: E402
    ACTOR, BODY, CHAT, OPT_IN, USER, World, audit_world, effective)

LABEL = "agent:working"
ISSUE = 42


class HostCrash(BaseException):
    """The controller process dying mid-effect: no handler catches it,
    so the durable store keeps whatever committed before it."""


class CrashingRemote(ScriptedRemote):
    """``crashes`` maps a remote op to ``crash-before-create`` (the host
    dies before the write lands) or ``crash-after-create`` (it dies
    after the write landed, before the answer was read). Each fires
    once."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.crashes = {}

    def _call(self, op, apply, **kw):
        crash = self.crashes.pop(op, None)
        if crash == "crash-before-create":
            raise HostCrash(op)
        out = super()._call(op, apply, **kw)
        if crash == "crash-after-create":
            raise HostCrash(op)
        return out


class ClaimFixture(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = None

    def world(self, **kw):
        kw.setdefault("claims", True)
        self.w = World(Path(self.tmp.name), **kw)
        self.addCleanup(lambda: self.w.store.close())
        return self.w

    def issue(self, number=ISSUE, labels=(OPT_IN,)):
        """The issue on the source, opted in by an allowlisted actor."""
        self.w.source.issues[number] = {
            "title": "t", "body": BODY, "labels": list(labels),
            "state": "open", "updated_at": "2026-10-05",
            "timeline": [{"label": OPT_IN, "actor": ACTOR,
                          "created_at": "2026-10-04T00:00:00Z"}]}

    def dispatch(self, number=ISSUE):
        """Accept the issue and run one lane pass; the review approves,
        so the work stays active in the reviewed hand-off."""
        self.issue(number)
        work_key = self.w.accept(number, bind=False)
        self.w.worker.script["review"] = WorkerResult(verdict="approved")
        return work_key, self.w.lane.tick()

    def labels(self, number=ISSUE):
        return list(self.w.remote.issue_labels.get(number, []))

    def claim_intents(self, work_key=None, operation=None):
        return [i for i in self.w.store.intent_rows(work_key)
                if i["operation"] in (OPERATION_CLAIM_ADD,
                                      OPERATION_CLAIM_REMOVE)
                and operation in (None, i["operation"])]

    def writes(self, op):
        return [c for c in self.w.remote.calls if c["op"] == op]

    def status_body(self, number=ISSUE):
        own = [c for c in self.w.remote.issue_comments.get(number, [])
               if c["body"].split("\n", 1)[0] == CLAIM_MARKER]
        self.assertEqual(len(own), 1, own)
        return own[0]["body"]


class TestAC1LabelFollowsTheWork(ClaimFixture):

    def test_label_appears_at_dispatch(self):
        self.world()
        work_key, report = self.dispatch()
        self.assertEqual(report["dispatched"], [work_key])
        self.assertIn(LABEL, self.labels())
        [add] = self.claim_intents(work_key)
        self.assertEqual((add["operation"], add["target"], add["state"]),
                         (OPERATION_CLAIM_ADD, LABEL, "linked"))
        body = self.status_body()
        self.assertIn("- Generation: 1", body)
        self.assertIn("- Stage: dispatched", body)

    def test_label_kept_while_the_work_is_live(self):
        self.world()
        work_key, _ = self.dispatch()
        self.w.recovery.reconcile_once()
        self.assertIn(LABEL, self.labels())
        self.assertEqual(self.claim_intents(
            work_key, OPERATION_CLAIM_REMOVE), [])
        # The status comment follows the queue stage, edited in place.
        self.assertIn("- Stage: reviewed", self.status_body())

    def _released(self, work_key):
        self.assertNotIn(LABEL, self.labels())
        [remove] = self.claim_intents(work_key, OPERATION_CLAIM_REMOVE)
        self.assertEqual(remove["state"], "linked")
        self.assertIn("released this issue", self.status_body())

    def test_label_gone_after_park(self):
        self.world()
        work_key, _ = self.dispatch()
        self.w.store.set_work_state(work_key, "parked",
                                    reason="publication-parked")
        self.w.recovery.reconcile_once()
        self._released(work_key)
        self.assertIn("parked: publication-parked", self.status_body())

    def test_label_gone_after_cancel(self):
        self.world()
        work_key, _ = self.dispatch()
        ack = self.w.control.handle({
            "command_id": "c-cancel", "actor": {"user_id": USER},
            "chat": {"chat_id": CHAT}, "action": "cancel",
            "repo_id": self.w.repo_id, "issue": ISSUE, "generation": 1})
        self.assertEqual(ack["outcome"], "accepted", ack)
        # The claim is not an effect the operator has to reconcile.
        self.assertNotIn(LABEL, ack["text"])
        self.assertEqual(self.w.store.get_work(work_key)["state"],
                         "canceled")
        self.w.recovery.reconcile_once()
        self._released(work_key)

    def test_label_gone_after_merge(self):
        self.world()
        work_key, _ = self.dispatch()
        self.w.store.set_work_state(work_key, "completed")
        self.w.recovery.reconcile_once()
        self._released(work_key)

    def test_label_gone_after_crash_and_recovery(self):
        self.world()
        work_key, _ = self.dispatch()
        self.w.store.set_work_state(work_key, "parked", reason="x")
        self.w.reopen()                 # the driver dies before a pass
        self.w.recovery.recover()
        self._released(work_key)

    def test_held_work_keeps_its_label(self):
        """A plan or claim hold returns live work to pending: it still
        holds the issue, so the pass releases nothing."""
        self.world()
        work_key, _ = self.dispatch()
        self.w.store.set_work_state(work_key, "pending")
        self.w.recovery.reconcile_once()
        self.assertIn(LABEL, self.labels())

    def test_claim_rows_are_not_branch_or_pr_rows(self):
        """Claim intents never link a PR, never read as the work's PR
        intent and never trip the matrix audit."""
        self.world()
        work_key, _ = self.dispatch()
        self.w.store.set_work_state(work_key, "completed")
        report = self.w.recovery.reconcile_once()
        self.assertIsNone(self.w.store.get_work(work_key)["linked_pr"])
        self.assertEqual(self.w.store.event_rows("pr_linked"), [])
        self.assertEqual(report["drifted"], [])
        self.assertEqual(report["intents"], [])
        audit = audit_world(self.w)
        self.assertEqual(audit["violations"], [])
        self.assertEqual(sum(audit["counters"].values()), 0)


class TestAC2ForeignClaim(ClaimFixture):

    def test_foreign_label_parks_without_dispatching(self):
        self.world()
        self.w.remote.issue_labels[ISSUE] = [OPT_IN, LABEL]
        work_key, report = self.dispatch()
        work = self.w.store.get_work(work_key)
        self.assertEqual((work["state"], work["parked_reason"]),
                         ("parked", "claimed-elsewhere"))
        self.assertEqual(report["dispatched"], [])
        self.assertEqual(report["parked"][0]["reason"],
                         "claimed-elsewhere")
        self.assertEqual(self.w.worker.started, [])
        self.assertEqual(self.w.store.count_attempts(work_key), 0)
        self.assertIsNone(self.w.store.lane())   # never acquired
        self.assertEqual(self.w.store.queue_entry(work_key)["reason"],
                         "claimed-elsewhere")
        # The kit never removes a label it did not set.
        self.w.recovery.reconcile_once()
        self.assertIn(LABEL, self.labels())
        self.assertEqual(self.claim_intents(), [])

    def test_foreign_label_matches_case_insensitively(self):
        self.world()
        self.w.remote.issue_labels[ISSUE] = [OPT_IN, "Agent:Working"]
        work_key, _ = self.dispatch()
        self.assertEqual(self.w.store.get_work(work_key)["parked_reason"],
                         "claimed-elsewhere")

    def test_other_labels_do_not_claim(self):
        self.world()
        self.w.remote.issue_labels[ISSUE] = [OPT_IN, "agent:review"]
        work_key, report = self.dispatch()
        self.assertEqual(report["dispatched"], [work_key])

    def test_retry_reads_its_own_unreleased_label_as_owned(self):
        """Ownership is per issue: generation 2's new work key does not
        read generation 1's label as another agent's."""
        self.world()
        first, _ = self.dispatch()
        self.w.store.set_work_state(first, "parked", reason="x")
        retry = self.w.lane.request_retry(self.w.repo_id, ISSUE,
                                          authorized_by=ACTOR)
        second = retry["work_key"]
        self.assertNotEqual(second, first)
        self.assertIn(LABEL, self.labels())     # not released yet
        report = self.w.lane.tick()
        self.assertEqual(report["dispatched"], [second])
        self.assertEqual(self.w.store.get_work(second)["state"], "active")
        # Generation 2 holds the issue: generation 1's claim stays.
        self.w.recovery.reconcile_once()
        self.assertIn(LABEL, self.labels())
        self.w.store.set_work_state(second, "completed")
        self.w.recovery.reconcile_once()
        self.assertNotIn(LABEL, self.labels())
        self.assertEqual(
            sorted(i["state"] for i in
                   self.claim_intents(operation=OPERATION_CLAIM_REMOVE)),
            ["linked", "linked"])

    def test_label_set_after_a_failed_add_is_never_adopted(self):
        """Another agent's label that appears after the kit's add failed
        is not taken for the kit's: the re-add fails, and the release
        leaves the label alone."""
        self.world()
        self.w.remote.faults[OPERATION_CLAIM_ADD] = "raise"
        work_key, _ = self.dispatch()
        del self.w.remote.faults[OPERATION_CLAIM_ADD]
        self.w.remote.issue_labels[ISSUE] = [LABEL]     # another agent
        self.w.recovery.reconcile_once()
        [add] = self.claim_intents(work_key, OPERATION_CLAIM_ADD)
        self.assertEqual((add["state"], add["reason"]),
                         ("failed", "claimed-elsewhere"))
        self.w.recovery.reconcile_once()       # no re-open while it stays
        self.assertEqual(len(self.w.store.event_rows(
            "publication_intent_reopened")), 1)
        self.w.store.set_work_state(work_key, "parked", reason="x")
        self.w.recovery.reconcile_once()
        self.assertIn(LABEL, self.labels())
        self.assertEqual(self.writes(OPERATION_CLAIM_REMOVE), [])

    def test_crash_window_add_counts_as_owned(self):
        """An add the crash left applied, with the label on the issue,
        is the kit's own claim."""
        remote = CrashingRemote(effective()["identity"]["repo_id"],
                                "luongnv89/factory-kit")
        self.world(remote=remote)
        remote.crashes["claim-label-add"] = "crash-after-create"
        with self.assertRaises(HostCrash):
            self.dispatch()
        [add] = self.claim_intents()
        self.assertEqual(add["state"], "applied")
        work = self.w.store.get_work(add["work_key"])
        self.assertEqual(self.w.broker.claim_check(work), "owned")

    def test_unreadable_labels_hold_without_dispatch_or_park(self):
        self.world()
        self.w.remote.faults["label-read"] = "raise"
        work_key, report = self.dispatch()
        work = self.w.store.get_work(work_key)
        self.assertEqual(work["state"], "pending")
        self.assertIsNone(work["parked_reason"])
        self.assertEqual([(h["work_key"], h["reason"])
                          for h in report["held"]],
                         [(work_key, "claim-unknown")])
        self.assertEqual(self.w.store.queue_entry(work_key)["reason"],
                         "claim-unknown")
        self.assertEqual(self.w.worker.started, [])
        del self.w.remote.faults["label-read"]
        report = self.w.lane.tick()
        self.assertEqual(report["dispatched"], [work_key])
        self.assertIn(LABEL, self.labels())


class TestAC3FaultsConverge(ClaimFixture):
    """Every label write is a broker intent, and each fault on the add
    or the remove converges once the controller restarts."""

    FAULTS = ("crash-before-create", "crash-after-create", "raise")

    def _fresh(self, crashing=False):
        self.tmp.cleanup()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        remote = CrashingRemote(effective()["identity"]["repo_id"],
                                "luongnv89/factory-kit") \
            if crashing else None
        return self.world(remote=remote)

    def _converged_add(self, work_key):
        self.assertIn(LABEL, self.labels())
        [add] = self.claim_intents(work_key, OPERATION_CLAIM_ADD)
        self.assertEqual(add["state"], "linked")
        self.assertEqual(self.w.store.get_work(work_key)["state"],
                         "active")

    def _converged_remove(self, work_key):
        self.assertNotIn(LABEL, self.labels())
        [remove] = self.claim_intents(work_key, OPERATION_CLAIM_REMOVE)
        self.assertEqual(remove["state"], "linked")
        self.assertEqual(self.w.store.get_work(work_key)["parked_reason"],
                         "x")

    def _no_work_alarm(self):
        """A claim fault never parks work or pages high."""
        self.assertEqual([a for a in self.w.alerts
                          if a["severity"] == "high"], [])

    def test_remote_faults_on_add_converge_after_restart(self):
        for fault in self.FAULTS:
            with self.subTest(fault=fault):
                self._fresh()
                self.w.remote.faults[OPERATION_CLAIM_ADD] = fault
                work_key, report = self.dispatch()
                # The attempt ran whatever the label write did.
                self.assertEqual(report["dispatched"], [work_key])
                [add] = self.claim_intents(work_key)
                self.assertEqual(add["state"],
                                 "linked" if fault == "crash-after-create"
                                 else "failed")
                self.w.reopen()
                self.w.remote.faults.clear()
                self.w.recovery.recover()
                self._converged_add(work_key)
                self._no_work_alarm()

    def test_remote_faults_on_remove_converge_after_restart(self):
        for fault in self.FAULTS:
            with self.subTest(fault=fault):
                self._fresh()
                work_key, _ = self.dispatch()
                self.w.store.set_work_state(work_key, "parked", reason="x")
                self.w.remote.faults[OPERATION_CLAIM_REMOVE] = fault
                self.w.recovery.reconcile_once()
                [remove] = self.claim_intents(work_key,
                                              OPERATION_CLAIM_REMOVE)
                self.assertEqual(remove["state"],
                                 "linked" if fault == "crash-after-create"
                                 else "failed")
                self.w.reopen()
                self.w.remote.faults.clear()
                self.w.recovery.reconcile_once()
                self._converged_remove(work_key)
                self._no_work_alarm()

    def test_host_crash_on_add_converges_on_recovery(self):
        for fault in self.FAULTS[:2]:
            with self.subTest(fault=fault):
                self._fresh(crashing=True)
                self.w.remote.crashes[OPERATION_CLAIM_ADD] = fault
                with self.assertRaises(HostCrash):
                    self.dispatch()
                [add] = self.claim_intents()
                self.assertEqual(add["state"], "applied")
                self.w.reopen()
                self.w.recovery.recover()
                self._converged_add(add["work_key"])
                # One write landed: after a crash-after-create recovery
                # read the label back instead of writing it again, and
                # nothing failed.
                self.assertEqual(len(self.writes(OPERATION_CLAIM_ADD)), 1)
                if fault == "crash-after-create":
                    self.assertEqual([a for a in self.w.alerts
                                      if a["kind"] == "claim-label"], [])
                self._no_work_alarm()

    def test_host_crash_on_remove_converges_on_recovery(self):
        for fault in self.FAULTS[:2]:
            with self.subTest(fault=fault):
                self._fresh(crashing=True)
                work_key, _ = self.dispatch()
                self.w.store.set_work_state(work_key, "parked", reason="x")
                self.w.remote.crashes[OPERATION_CLAIM_REMOVE] = fault
                with self.assertRaises(HostCrash):
                    self.w.recovery.reconcile_once()
                [remove] = self.claim_intents(work_key,
                                              OPERATION_CLAIM_REMOVE)
                self.assertEqual(remove["state"], "applied")
                self.w.reopen()
                self.w.recovery.recover()
                self._converged_remove(work_key)
                self.assertEqual(len(self.writes(OPERATION_CLAIM_REMOVE)),
                                 1)
                if fault == "crash-after-create":
                    self.assertEqual([a for a in self.w.alerts
                                      if a["kind"] == "claim-label"], [])
                self._no_work_alarm()


class TestAC4Configuration(ClaimFixture):

    def test_configured_label_name(self):
        self.world(eff_overrides={"endpoint": {
            "claim": {"label": "factory:busy", "status_comment": True}}})
        work_key, _ = self.dispatch()
        self.assertIn("factory:busy", self.labels())
        self.assertNotIn(LABEL, self.labels())
        self.w.store.set_work_state(work_key, "completed")
        self.w.recovery.reconcile_once()
        self.assertNotIn("factory:busy", self.labels())

    def test_status_comment_off(self):
        self.world(eff_overrides={"endpoint": {
            "claim": {"label": LABEL, "status_comment": False}}})
        work_key, _ = self.dispatch()
        self.assertIn(LABEL, self.labels())
        self.w.store.set_work_state(work_key, "completed")
        self.w.recovery.reconcile_once()
        self.assertNotIn(LABEL, self.labels())
        self.assertEqual(self.w.remote.issue_comments, {})

    def test_composition_wires_the_claim(self):
        """The live driver's composition claims through its broker and
        counts the configured claim label among the kit labels."""
        from factory_kit.run.driver import compose
        w = self.world(eff_overrides={"endpoint": {
            "claim": {"label": "factory:busy", "status_comment": True}}})
        services = compose(
            store=w.store, registrations=w.registrations, effective=w.eff,
            worker=w.worker, remote=w.remote, preview_port=w.provider,
            issue_source=w.source,
            workspace_root=Path(self.tmp.name) / "compose-ws")
        self.assertIs(services.lane.claims, services.broker)
        self.assertIn("factory:busy", services.intake.kit_labels)

    def test_claim_label_does_not_retire_the_plan(self):
        """The claim label is a kit label: adding it at dispatch leaves
        the plan's binding — and the live plan — as they were."""
        self.world()
        self.issue()
        work_key = self.w.accept(ISSUE, bind=False)
        observed = issue_observation(
            self.w.repo_id, self.w.full_name,
            self.w.source.observe_issue(ISSUE), delivery_id="plan-1")
        self.w.store.record_plan(
            "plan-1", work_key=work_key, generation=1,
            binding_fingerprint=self.w.intake.plan_binding(observed),
            plan_digest="d1" * 32, files=["a.py"])
        self.w.worker.script["review"] = WorkerResult(verdict="approved")
        self.w.lane.tick()
        self.assertIn(LABEL, self.labels())
        self.w.recovery.reconcile_once()
        self.assertIsNotNone(self.w.store.live_plan(work_key))


if __name__ == "__main__":
    unittest.main()
