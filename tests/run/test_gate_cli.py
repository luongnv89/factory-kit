#!/usr/bin/env python3
"""``run approve``/``reject --request`` routing — issue #99 AC4.

The real CLI over a temp ``--state-dir`` with a registered, gated
``provider: none`` manifest; only the GitHub remote and the preflight
readings are patched (the seams ``tests/run/test_status_cli.py`` uses).
The verified login is what ``remote.actor_identity()`` returns.

- A gate request id goes to ``GateService``: the decision lands in
  ``gate_decisions`` and ``approval_decisions`` stays empty.
- A merge request id (and an unknown id) still goes to
  ``ApprovalService``, unchanged: ``gate_decisions`` stays empty.
- ``--actor`` that differs from the verified login is ``forged-actor``;
  a login outside the gate's ``require`` is ``not-required-approver``.
"""

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.approval import GateService  # noqa: E402
from factory_kit.config import registration, schema  # noqa: E402
from factory_kit.durable.store import IntakeStore, work_key_for  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402

from tests.approval.test_gates import (  # noqa: E402
    APPROVAL_FILE, CONTEXT_GATE, HEAD_A, HEAD_GATE, REJECT_TEXT,
    VERSIONS, gated_manifest_text)
from tests.run.test_driver import READINGS, READY  # noqa: E402
from tests.run.test_no_preview import NONE_PREVIEW  # noqa: E402


def gated_none_manifest(dest):
    text, n = re.subn(r"  preview:\n(?:    .*\n)+", NONE_PREVIEW,
                      gated_manifest_text(), count=1)
    assert n == 1, "reference manifest lost its endpoint.preview block"
    dest.write_text(text, encoding="utf-8")
    return dest


class GateDecisionCli(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        gated_none_manifest(self.repo / ".factory-kit.yml")
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        self.eff = schema.load_manifest_file(
            self.repo / ".factory-kit.yml")
        self.repo_id = self.eff["identity"]["repo_id"]
        regs = registration.RegistrationStore(
            self.state / "registrations.json")
        regs.register(self.eff, readiness=READY,
                      supported_versions=VERSIONS)
        self.store = IntakeStore(self.state / "intake.db")
        self.addCleanup(self.store.close)
        self.gates = GateService(self.store, regs,
                                 {self.repo_id: self.eff})
        self.work_key = work_key_for(f"gh:{self.repo_id}", 42, 1)
        self.store.insert_work(
            self.work_key, f"gh:{self.repo_id}", self.repo_id, 42, 1,
            "t-42", "active", "fp-1", "rev-1", "{}",
            schema.effective_digest(self.eff),
            schema.policy_digest(self.eff))
        self.remote = mock.Mock()
        self.remote.repository_identity.return_value = {
            "repo_id": self.repo_id, "full_name": "o/r"}
        self.remote.actor_identity.return_value = {"login": "luongnv89"}
        for patch in (
                mock.patch.object(run_cli, "GhCliRemote",
                                  return_value=self.remote),
                mock.patch.object(run_cli, "_preflight_readings",
                                  return_value=READINGS)):
            patch.start()
            self.addCleanup(patch.stop)

    def _gate(self, gate_id=HEAD_GATE):
        kw = {}
        if gate_id == HEAD_GATE:
            kw = {"head_sha": HEAD_A, "changed_files": [APPROVAL_FILE],
                  "listing_complete": True}
        out = self.gates.request_gate(self.work_key, gate_id, **kw)
        self.assertEqual(out["outcome"], "requested", out)
        return out["request_id"]

    def _merge_request(self):
        with self.store.transact() as tx:
            tx.insert_approval_request(
                "apr-cli1", work_key=self.work_key, seq=tx.next_seq(),
                generation=1, repo_id=self.repo_id, action="merge",
                target="o/r#1", head_sha=HEAD_A, state="awaiting",
                issued_at="t", expires_epoch=4_000_000_000.0)
        return "apr-cli1"

    def run_cli(self, command, request_id, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_cli.main(["--state-dir", str(self.state), command,
                                 "--repo", str(self.repo), "--request",
                                 request_id, *extra])
        return code, json.loads(out.getvalue())

    def test_approve_with_a_gate_id_goes_to_the_gate_service(self):
        rid = self._gate()
        code, out = self.run_cli("approve", rid)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["outcome"], "approved")
        self.assertEqual(out["gate_id"], HEAD_GATE)
        self.assertEqual(self.store.get_gate_request(rid)["state"],
                         "approved")
        [dec] = self.store.gate_decision_rows()
        self.assertEqual(dec["actor_ref"], "github:luongnv89")
        self.assertEqual(self.store.approval_decision_rows(), [])
        self.assertEqual(self.store.approval_request_rows(), [])

    def test_reject_with_a_gate_id_keeps_the_reason_on_the_row(self):
        rid = self._gate(CONTEXT_GATE)
        code, out = self.run_cli("reject", rid, "--reason", REJECT_TEXT)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["outcome"], "rejected")
        [dec] = self.store.gate_decision_rows()
        self.assertEqual(dec["detail"], REJECT_TEXT)
        self.assertNotIn(REJECT_TEXT,
                         json.dumps(self.store.event_rows()))
        self.assertEqual(self.store.approval_decision_rows(), [])

    def test_an_actor_other_than_the_verified_login_is_forged(self):
        rid = self._gate()
        code, out = self.run_cli("approve", rid, "--actor", "alice")
        self.assertEqual(code, 1)
        self.assertEqual(out["reason"], "forged-actor")
        self.assertEqual(self.store.get_gate_request(rid)["state"],
                         "awaiting")

    def test_a_verified_login_outside_require_is_denied(self):
        self.remote.actor_identity.return_value = {"login": "alice"}
        rid = self._gate()
        code, out = self.run_cli("approve", rid)
        self.assertEqual(code, 1)
        self.assertEqual(out["reason"], "not-required-approver")

    def test_a_merge_id_still_goes_to_the_approval_service(self):
        rid = self._merge_request()
        with mock.patch.object(GateService, "decide_operator") as gate:
            code, out = self.run_cli("approve", rid)
        gate.assert_not_called()
        # The reference manifest enables only the telegram channel, so
        # the merge track denies it exactly as before #99.
        self.assertEqual(code, 1)
        self.assertEqual(out["reason"], "channel-not-enabled")
        [dec] = self.store.approval_decision_rows()
        self.assertEqual(dec["request_id"], rid)
        self.assertEqual(self.store.gate_decision_rows(), [])

    def test_an_unknown_id_still_goes_to_the_approval_service(self):
        code, out = self.run_cli("reject", "nope-123")
        self.assertEqual(code, 1)
        self.assertEqual(out["reason"], "unknown-request")
        [dec] = self.store.approval_decision_rows()
        self.assertEqual(dec["request_id"], "nope-123")
        self.assertEqual(self.store.gate_decision_rows(), [])


if __name__ == "__main__":
    unittest.main()
