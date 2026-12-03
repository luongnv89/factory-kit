#!/usr/bin/env python3
"""Gate approvals never become merge authority — issue #99 AC3.

``ApprovalService.consume_tx``, ``MergeService.merge``,
``evaluate_merge_guard`` and the driver's approve stage read every live
``approval_requests`` row as merge authority. A gate request lives in
``gate_requests`` only, so:

- a gate request id handed to ``ApprovalService.consume_tx``,
  ``ApprovalService.decide_operator`` and ``MergeService.merge`` is not
  found, and the merge guard, given what the merge owner resolves for
  that id, refuses with ``no-approved-request``;
- approving (and spending) a gate leaves ``approval_requests`` untouched:
  no merge approval exists, none is consumable, no merge intent is
  minted and the remote is never asked to merge;
- a live gate request and a live merge request coexist on one work —
  neither track's live-slot index sees the other.
"""

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.approval import ApprovalService, GateService  # noqa: E402
from factory_kit.config import schema  # noqa: E402
from factory_kit.merge import MergeService  # noqa: E402
from factory_kit.merge.guard import evaluate_merge_guard  # noqa: E402
from factory_kit.run.driver import compose  # noqa: E402

from tests.approval.test_gates import (  # noqa: E402
    APPROVAL_FILE, HEAD_A, HEAD_GATE, GateFixture)


class GateIsolation(GateFixture):

    def setUp(self):
        super().setUp()
        cfgs = {self.repo_id: self.eff}
        self.approval = ApprovalService(
            self.store, self.registrations, cfgs, now=self._now)
        self.remote = mock.Mock()
        self.merge = MergeService(self.store, self.remote, self.approval,
                                  self.registrations, cfgs, now=self._now)
        self.work_key = self._work()
        self.rid = self._head_request(self.work_key)

    def _approved_gate(self):
        self._approve(self.rid)
        self.assertEqual(self.store.get_gate_request(self.rid)["state"],
                         "approved")

    def _assert_no_merge_authority(self):
        self.assertEqual(self.store.approval_request_rows(), [])
        self.assertIsNone(self.store.live_approval_request(self.work_key))
        self.assertIsNone(self.store.get_approval_request(self.rid))
        status = self.approval.status(self.work_key)
        self.assertFalse(status["consumable"])
        self.assertEqual(status["state"], "none")
        self.assertEqual(self.store.merge_intent_rows(), [])

    def test_approval_consume_tx_does_not_find_a_gate_id(self):
        self._approved_gate()
        with self.store.transact() as tx:
            out = self.approval.consume_tx(tx, self.rid)
        self.assertEqual(out, {"outcome": "denied",
                               "reason": "unknown-request"})
        self.assertEqual(self.store.get_gate_request(self.rid)["state"],
                         "approved")
        self._assert_no_merge_authority()

    def test_approval_decide_operator_does_not_find_a_gate_id(self):
        out = self.approval.decide_operator(
            request_id=self.rid, github_login="luongnv89",
            verified_login="luongnv89", verdict="approve", host="ops")
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "unknown-request")
        # The denial is the merge track's own record; the gate is
        # untouched and its track recorded nothing.
        [dec] = self.store.approval_decision_rows()
        self.assertEqual(dec["request_id"], self.rid)
        self.assertEqual(self.store.gate_decision_rows(), [])
        self.assertEqual(self.store.get_gate_request(self.rid)["state"],
                         "awaiting")
        self._assert_no_merge_authority()

    def test_merge_does_not_find_a_gate_id(self):
        self._approved_gate()
        out = self.merge.merge(self.work_key, request_id=self.rid)
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "no-approved-request")
        self.assertEqual(self.store.get_gate_request(self.rid)["state"],
                         "approved")
        self.assertFalse(any("merge" in call[0]
                             for call in self.remote.method_calls))
        self._assert_no_merge_authority()

    def test_merge_without_an_id_finds_no_approved_request(self):
        self._approved_gate()
        out = self.merge.merge(self.work_key)
        self.assertEqual(out["reason"], "no-approved-request")
        self._assert_no_merge_authority()

    def test_the_merge_guard_refuses_what_a_gate_id_resolves_to(self):
        self._approved_gate()
        request = self.store.get_approval_request(self.rid)
        self.assertIsNone(request)
        out = evaluate_merge_guard(
            request=request, work=self.store.get_work(self.work_key),
            effective=self.eff, fence=None, pause=None,
            evidence={"status": "verified", "review_id": "rv-1",
                      "head_sha": HEAD_A},
            preview=None, pr=None, base_sha=None, runs=[],
            protection=None, capabilities=None, actor_login=None,
            now=time.time(), max_smoke_age_s=600)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no-approved-request")
        self.assertEqual(out["blockers"], ["no-approved-request"])

    def test_approving_and_spending_a_gate_mints_no_merge_approval(self):
        self._approved_gate()
        self._assert_no_merge_authority()
        out = self.gates.consume(self.rid, head_sha=HEAD_A,
                                 changed_files=[APPROVAL_FILE],
                                 listing_complete=True)
        self.assertEqual(out["outcome"], "consumed")
        self._assert_no_merge_authority()
        self.assertFalse(self.gates.status(self.work_key)
                         ["merge_authorized"])
        self.assertEqual(self.store.event_rows("approval_decided"), [])

    def test_gate_and_merge_requests_coexist_on_one_work(self):
        with self.store.transact() as tx:
            tx.insert_approval_request(
                "apr-merge1", work_key=self.work_key, seq=tx.next_seq(),
                generation=self.generation, repo_id=self.repo_id,
                action="merge", target="o/r#1", head_sha=HEAD_A,
                state="awaiting", issued_at="t",
                expires_epoch=self.clock[0] + 600)
        self.assertEqual(
            self.store.live_approval_request(self.work_key)["request_id"],
            "apr-merge1")
        self.assertEqual(
            self.store.live_gate_request(self.work_key,
                                         HEAD_GATE)["request_id"],
            self.rid)
        # A gate decision never touches the merge request, and the gate
        # service cannot resolve a merge id.
        self._approve(self.rid)
        self.assertEqual(
            self.store.get_approval_request("apr-merge1")["state"],
            "awaiting")
        out = self._decide("apr-merge1")
        self.assertEqual(out["reason"], "unknown-request")
        with self.store.transact() as tx:
            self.assertEqual(self.gates.consume_tx(tx, "apr-merge1"),
                             {"outcome": "denied",
                              "reason": "unknown-request"})
        self.assertEqual(
            self.store.get_approval_request("apr-merge1")["state"],
            "awaiting")

    def test_compose_wires_a_gate_service_on_the_same_store(self):
        services = compose(
            store=self.store, registrations=self.registrations,
            effective=self.eff, worker=mock.Mock(), remote=mock.Mock(),
            preview_port=mock.Mock(), issue_source=mock.Mock(),
            workspace_root=self.tmp.name, now=self._now)
        self.assertIsInstance(services.gates, GateService)
        self.assertIs(services.gates.store, self.store)
        self.assertIsNot(services.gates, services.approval)
        self.assertEqual(schema.policy_digest(
            services.gates.configs[self.repo_id]),
            schema.policy_digest(self.eff))


if __name__ == "__main__":
    unittest.main()
