#!/usr/bin/env python3
"""``run retry`` applies the operator rule approve/reject apply (#119).

``cmd_retry`` used to fail open: when the credential's login could not be
read, any ``--actor`` passed, and a readable login was never checked
against ``authorization.github_actors`` or the execution policy. The
retry now goes through ``ExecutionLane.operator_retry``, which applies
:func:`factory_kit.approval.service.operator_permit` before any
generation is minted, and records each refusal as a typed
``retry_denied`` event.

Maps to the issue's acceptance criteria:

- AC2 — ``run retry`` refuses, typed and logged, when the identity
  cannot be verified and when the verified login is not an authorized
  operator, by the same rule as ``operator_permit``.
- AC3 — identity lookup failure, a mismatched ``--actor``, an
  unauthorized login and an authorized login, driven through
  ``run_cli.main`` over a real state dir.

Run:  python3 -m unittest discover -s tests -v
"""

import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.config import registration, schema  # noqa: E402
from factory_kit.durable.store import IntakeStore, work_key_for  # noqa: E402
from factory_kit.execution import ExecutionLane, ScriptedWorker  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402

from tests.execution.test_lane import READINGS, READY, VERSIONS  # noqa: E402
from tests.run.test_gate_cli import gated_none_manifest  # noqa: E402

#: On the manifest's ``authorization.github_actors`` (as is alice).
OPERATOR = "luongnv89"
#: Not on it.
OUTSIDER = "mallory"
ISSUE = 42


class RetryWorld(unittest.TestCase):
    """A registered repo with one parked work row for issue 42, so an
    authorized retry can mint generation 2."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        gated_none_manifest(self.repo / ".factory-kit.yml")
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.eff = schema.load_manifest_file(self.repo / ".factory-kit.yml")
        self.repo_id = self.eff["identity"]["repo_id"]
        self.regs = registration.RegistrationStore(
            self.state / "registrations.json")
        self.regs.register(self.eff, readiness=READY,
                           supported_versions=VERSIONS)
        authority = self.regs.get(self.repo_id)["authority_key"]
        self.store = IntakeStore(self.state / "intake.db")
        self.addCleanup(self.store.close)
        self.work_key = work_key_for(authority, ISSUE, 1)
        self.store.insert_work(
            self.work_key, authority, self.repo_id, ISSUE, 1,
            "t-42", "parked", "fp-1", "rev-1", "{}",
            schema.effective_digest(self.eff),
            schema.policy_digest(self.eff))

    def denials(self):
        return [json.loads(r["detail"])
                for r in self.store.event_rows("retry_denied")]

    def assert_nothing_minted(self):
        self.assertEqual([w["work_key"] for w in self.store.work_rows()],
                         [self.work_key])
        self.assertEqual(self.store.event_rows("generation_retried"), [])
        self.assertEqual(
            self.regs.get(self.repo_id)["active_generation"], 1)


class RetryCli(RetryWorld):
    """The real CLI; only the GitHub remote and the preflight readings
    are patched (as in ``test_gate_cli.py``)."""

    def setUp(self):
        super().setUp()
        self.remote = mock.Mock()
        self.remote.repository_identity.return_value = {
            "repo_id": self.repo_id, "full_name": "o/r"}
        self.remote.actor_identity.return_value = {"login": OPERATOR}
        for patch in (
                mock.patch.object(run_cli, "GhCliRemote",
                                  return_value=self.remote),
                mock.patch.object(run_cli, "_preflight_readings",
                                  return_value=READINGS)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_cli(self, *extra, issue=str(ISSUE)):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_cli.main(["--state-dir", str(self.state), "retry",
                                 "--repo", str(self.repo),
                                 "--issue", issue, *extra])
        return code, json.loads(out.getvalue())

    def test_identity_lookup_failure_refuses_any_actor(self):
        self.remote.actor_identity.side_effect = \
            run_cli.RemoteError("gh auth status failed")
        for actor in (OPERATOR, OUTSIDER):
            with self.subTest(actor=actor):
                code, out = self.run_cli("--actor", actor)
                self.assertEqual(code, 1)
                self.assertEqual(
                    (out["outcome"], out["reason"]),
                    ("denied", "forged-actor"))
        self.assertEqual(
            [(d["reason"], d["actor_ref"]) for d in self.denials()],
            [("forged-actor", f"github:{OPERATOR}"),
             ("forged-actor", f"github:{OUTSIDER}")])
        self.assert_nothing_minted()

    def test_identity_lookup_failure_without_actor_is_no_actor(self):
        self.remote.actor_identity.side_effect = \
            run_cli.RemoteError("gh auth status failed")
        code, out = self.run_cli()
        self.assertEqual((code, out["reason"]), (1, "no-actor"))
        [denial] = self.denials()
        self.assertEqual((denial["reason"], denial["actor_ref"]),
                         ("no-actor", None))
        self.assert_nothing_minted()

    def test_a_mismatched_actor_is_forged(self):
        code, out = self.run_cli("--actor", "alice")
        self.assertEqual((code, out["reason"]), (1, "forged-actor"))
        [denial] = self.denials()
        self.assertEqual(denial["issue"], ISSUE)
        self.assertEqual(denial["actor_ref"], "github:alice")
        self.assert_nothing_minted()

    def test_a_verified_login_off_the_allowlist_is_refused(self):
        """operator_permit's rule: a login off github_actors is
        ``forged-actor``, even when it is the verified one."""
        self.remote.actor_identity.return_value = {"login": OUTSIDER}
        code, out = self.run_cli()
        self.assertEqual((code, out["reason"]), (1, "forged-actor"))
        self.assertEqual([d["reason"] for d in self.denials()],
                         ["forged-actor"])
        self.assert_nothing_minted()

    def test_the_denial_is_scoped_to_the_repo_history(self):
        self.run_cli("--actor", "alice")
        [row] = self.store.event_rows("retry_denied")
        self.assertEqual(row["work_key"], self.work_key)
        authority = self.regs.get(self.repo_id)["authority_key"]
        exported = self.store.export_history(authority)["tables"]["events"]
        self.assertIn(row["seq"], [r["seq"] for r in exported])

    def test_an_authorized_login_retries(self):
        code, out = self.run_cli()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["outcome"], "retry-authorized")
        self.assertEqual(out["generation"], 2)
        self.assertEqual(out["authorized_by"], OPERATOR)
        [event] = self.store.event_rows("generation_retried")
        self.assertIn(f"authorized_by={OPERATOR}", event["detail"])
        self.assertEqual(self.denials(), [])
        # The same retry again is already queued, not a third generation.
        code, out = self.run_cli("--actor", OPERATOR)
        self.assertEqual((code, out["outcome"]), (0, "already-queued"), out)


class OperatorRetryPolicy(RetryWorld):
    """``not-authorized`` — the CFG02 check: an allowlisted login the
    execution policy does not authorize. And an issue with no work row
    to scope a denial under."""

    def lane(self, eff):
        return ExecutionLane(
            self.store, self.regs, {self.repo_id: eff},
            worker=ScriptedWorker(), workspace_root=self.tmp / "ws",
            readings=READINGS)

    def test_execution_not_opted_in_is_not_authorized(self):
        eff = copy.deepcopy(self.eff)
        eff["authorization"]["execution_opt_in"] = False
        out = self.lane(eff).operator_retry(
            self.repo_id, ISSUE, login=OPERATOR, verified_login=OPERATOR)
        self.assertEqual((out["outcome"], out["reason"]),
                         ("denied", "not-authorized"))
        self.assertEqual([d["reason"] for d in self.denials()],
                         ["not-authorized"])
        self.assert_nothing_minted()

    def test_an_allowlist_spelling_in_another_case_retries(self):
        """#125: the allowlist matches ignoring case, so the CFG02 check
        is asked about the allowlisted spelling — never the presented
        one, which would need an exact-case match."""
        eff = copy.deepcopy(self.eff)
        spelling = OPERATOR.upper()
        eff["authorization"]["github_actors"] = [
            spelling if a == OPERATOR else a
            for a in eff["authorization"]["github_actors"]]
        self.assertIn(spelling, eff["authorization"]["github_actors"])
        out = self.lane(eff).operator_retry(
            self.repo_id, ISSUE, login=OPERATOR, verified_login=OPERATOR)
        self.assertEqual(out["outcome"], "retry-authorized", out)
        self.assertEqual(out["authorized_by"], spelling)
        self.assertEqual(self.denials(), [])

    def test_no_work_row_refuses_without_an_unscoped_event(self):
        out = self.lane(self.eff).operator_retry(
            self.repo_id, 999, login=OUTSIDER, verified_login=OUTSIDER)
        self.assertEqual((out["outcome"], out["reason"]),
                         ("denied", "forged-actor"))
        self.assertEqual(self.denials(), [])
        self.assert_nothing_minted()


if __name__ == "__main__":
    unittest.main()
