#!/usr/bin/env python3
"""Triage only recommends; the operator re-confirms (issue #104, part 3
of #81).

Maps to the issue's acceptance criteria:

- AC1 (parent AC3) — over every verdict and triage config, no label
  write from triage carries the opt-in label, and triage (its pass and
  a re-confirmation, even one made before any opt-in) creates no work
  row and records no authorization evidence.
- AC2 (parent AC3) — an opted-in issue whose stored verdict is
  ``needs-human`` stays ``pending`` with queue reason
  ``triage-needs-human`` and starts no worker session; a valid
  ``triage-confirm`` by a verified, authorized login lets the next tick
  dispatch it; a forged ``--actor`` or an unauthorized login is denied
  with a typed event; an edit that yields a new ``needs-human`` verdict
  holds it again until re-confirmed. The CLI is driven through
  ``run_cli.main``.
- AC3 — ``agent-ready``, ``needs-info`` and ``duplicate`` verdicts, no
  verdict, and any verdict while triage is disabled dispatch exactly as
  before: only a stored ``needs-human`` blocks, and only while the stage
  is enabled.
- AC4 — ``flow.stages.triage.enabled: true`` validates with no stub
  registered, the enabled stage starts no worker session of its own,
  and a hold and a re-confirmation both survive a restart (store
  reopened, recovery run, a fresh lane).

Run:  python3 -m unittest discover -s tests -v
"""

import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.config import flow, registration, schema  # noqa: E402
from factory_kit.durable.store import (  # noqa: E402
    IntakeStore, IntakeStoreError)
from factory_kit.execution import ExecutionLane, ScriptedWorker  # noqa: E402
from factory_kit.intake import service as intake_service  # noqa: E402
from factory_kit.publication.remote import ScriptedRemote  # noqa: E402
from factory_kit.recovery import RecoveryService  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402
from factory_kit.run import flow as run_flow  # noqa: E402
from factory_kit.triage.engine import ScriptedEngine  # noqa: E402
from factory_kit.triage.questions import (  # noqa: E402
    DEFAULT_LABELS, OPT_IN_LABEL, VERDICTS)
from factory_kit.triage.routing import content_digest  # noqa: E402
from factory_kit.triage.service import TriageService  # noqa: E402

from tests.execution.test_lane import BODY, READINGS, READY, VERSIONS  # noqa: E402,E501
from tests.run.test_gate_cli import gated_none_manifest  # noqa: E402
from tests.triage.test_service import ANSWERS, UNCLEAR, triage_raw  # noqa: E402,E501

#: Engine answers that route to each verdict.
SCRIPTS = {
    "agent-ready": ANSWERS,
    "needs-info": UNCLEAR,
    "needs-human": dict(ANSWERS, injection="yes"),
    "duplicate": dict(ANSWERS, duplicate="yes", duplicate_candidate=3),
}

#: The pre-dispatch gate's host facts, plus the triage stage's skill.
TRIAGE_READINGS = {**READINGS,
                   "skills": {**READINGS["skills"],
                              "issue-triage": "0.19.0"}}

OPERATOR = "luongnv89"
TITLE = "t"


def polled(number, *, body=BODY):
    """The open issue as the reconcile poll sees it."""
    return {"number": number, "title": TITLE, "body": body,
            "labels": [{"name": OPT_IN_LABEL}], "state": "open",
            "updated_at": "2026-12-01T10:00:00Z"}


class TriageLaneWorld(unittest.TestCase):
    """A registered repo with the triage stage configured, its intake,
    triage pass and lane over one store on disk."""

    ENABLED = True
    GATES = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        raw = triage_raw(enabled=self.ENABLED)
        if self.GATES is not None:
            raw["flow"]["gates"] = self.GATES
        self.eff = schema.validate(raw)
        self.repo_id = self.eff["identity"]["repo_id"]
        self.full_name = (f"{self.eff['identity']['owner']}/"
                          f"{self.eff['identity']['name']}")
        self.clock = [time.time()]
        self.registrations = registration.RegistrationStore(
            Path(self.tmp.name) / "registration.json")
        self.registrations.register(self.eff, readiness=READY,
                                    supported_versions=VERSIONS)
        self.authority = self.registrations.get(self.repo_id)[
            "authority_key"]
        self.store_path = Path(self.tmp.name) / "in.db"
        self.remote = ScriptedRemote(self.repo_id, self.full_name)
        self.engine = ScriptedEngine(SCRIPTS["needs-human"])
        self.worker = ScriptedWorker()
        self.store = None
        self._open()

    def _open(self):
        """(Re)open the durable store and build every service fresh —
        a restart drops all in-memory state."""
        if self.store is not None:
            self.store.close()
        self.store = IntakeStore(self.store_path)
        self.addCleanup(self.store.close)
        cfgs = {self.repo_id: self.eff}
        self.intake = intake_service.IntakeService(
            self.store, self.registrations, cfgs, signing_secret="s",
            opt_in_label=OPT_IN_LABEL)
        self.triage = TriageService(
            self.store, self.registrations, cfgs, remote=self.remote,
            engine=self.engine)
        self.lane = ExecutionLane(
            self.store, self.registrations, cfgs, worker=self.worker,
            workspace_root=Path(self.tmp.name) / "ws",
            readings=TRIAGE_READINGS, now=lambda: self.clock[0])

    def accept(self, issue):
        env = {"delivery_id": f"d-{issue}", "channel": "reconciliation",
               "repo_id": self.repo_id, "repository": self.full_name,
               "issue": issue, "action": "reconcile", "sender": OPERATOR,
               "labels": [OPT_IN_LABEL], "issue_title": TITLE,
               "issue_body": BODY, "issue_revision": "2026-10-05"}
        ack = self.intake.deliver(env)
        self.assertEqual(ack["outcome"], "accepted", ack)
        return ack["work_key"]

    def triage_as(self, verdict, issue, *, body=BODY):
        self.engine.script = SCRIPTS[verdict]
        report = self.triage.run_pass(self.repo_id,
                                      [polled(issue, body=body)])
        if report is not None:
            self.assertEqual(report["errors"], [])
        return report

    def confirm(self, issue, login=OPERATOR, verified=OPERATOR):
        return self.triage.reconfirm(self.repo_id, issue, login=login,
                                     verified_login=verified)

    def attempts(self, work_key):
        return self.store.attempt_record_rows(work_key)

    def assert_held(self, work_key):
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "pending")
        queued = self.store.queue_entry(work_key)
        self.assertEqual((queued["state"], queued["reason"]),
                         ("queued", "triage-needs-human"))
        self.assertEqual(self.attempts(work_key), [])
        self.assertNotIn(work_key,
                         [w["work_key"] for w in self.lane.eligible_work()])

    def assert_dispatched(self, work_key, report):
        self.assertEqual(report["dispatched"], [work_key])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertEqual([a["role"] for a in self.attempts(work_key)],
                         ["implementation", "review"])


# ---------------------------------------------------------------------------
# AC2 — the hold, the re-confirmation and a later edit
# ---------------------------------------------------------------------------

class NeedsHumanHold(TriageLaneWorld):

    def test_held_until_reconfirmed_then_dispatched(self):
        work_key = self.accept(42)
        self.triage_as("needs-human", 42)
        report = self.lane.tick()
        self.assertEqual(report["held"],
                         [{"work_key": work_key,
                           "reason": "triage-needs-human"}])
        self.assertEqual(report["dispatched"], [])
        self.assertEqual(report["outcome"], "idle")
        self.assert_held(work_key)
        self.assertEqual(self.worker.started, [])
        self.assertEqual(self.lane.idle_audit()["eligible_work"], [])

        out = self.confirm(42)
        self.assertEqual(out["outcome"], "reconfirmed")
        self.assertEqual(out["actor_ref"], f"github:{OPERATOR}")
        report = self.lane.tick()
        self.assertEqual(report["held"], [])
        self.assert_dispatched(work_key, report)

    def next_seq(self):
        with self.store.transact() as tx:
            return tx.next_seq()

    def test_a_repeated_hold_rewrites_nothing(self):
        work_key = self.accept(42)
        self.triage_as("needs-human", 42)
        self.lane.tick()
        before = self.store.queue_rows()
        events = len(self.store.event_rows())
        seq = self.next_seq()
        self.lane.tick()
        # No durable write at all: the sequence moved only for the probe.
        self.assertEqual(self.next_seq(), seq + 1)
        self.assertEqual(self.store.queue_rows(), before)
        self.assertEqual(len(self.store.event_rows()), events)
        self.assert_held(work_key)

    def test_a_held_row_does_not_block_other_work(self):
        held = self.accept(41)
        ready = self.accept(43)
        self.triage_as("needs-human", 41)
        self.triage_as("agent-ready", 43)
        report = self.lane.tick()
        self.assertEqual([h["work_key"] for h in report["held"]], [held])
        self.assert_dispatched(ready, report)
        self.assert_held(held)

    def test_the_held_row_keeps_its_reason_while_the_lane_is_occupied(self):
        held = self.accept(41)
        other = self.accept(43)
        self.triage_as("needs-human", 41)
        self.store.acquire_lane(other, "fk-task-000002")
        report = self.lane.tick()
        self.assertEqual(report["outcome"], "occupied")
        self.assertEqual([q["work_key"] for q in report["queued"]],
                         [other])
        self.assert_held(held)

    def test_the_activation_crash_window_is_held_and_reverted(self):
        work_key = self.accept(42)
        self.triage_as("needs-human", 42)
        self.store.activate_work(work_key)
        self.assertEqual(self.store.get_work(work_key)["state"], "active")
        report = self.lane.tick()
        self.assertEqual([h["work_key"] for h in report["held"]],
                         [work_key])
        self.assert_held(work_key)

    def test_requeued_work_with_attempts_is_held_too(self):
        # Decision: a pending row is about to be dispatched whatever it
        # ran before (a resumed pause or a steer re-queues it pending),
        # so the hold applies to it.
        work_key = self.accept(42)
        self.triage_as("agent-ready", 42)
        self.lane.tick()
        ran = len(self.attempts(work_key))
        self.store.set_work_state(work_key, "pending")
        self.triage_as("needs-human", 42, body=BODY + "\nEdited.")
        report = self.lane.tick()
        self.assertEqual([h["work_key"] for h in report["held"]],
                         [work_key])
        self.assertEqual(len(self.attempts(work_key)), ran)

    def test_in_flight_work_is_never_held(self):
        work_key = self.accept(42)
        self.triage_as("agent-ready", 42)
        self.lane.tick()
        self.triage_as("needs-human", 42, body=BODY + "\nEdited.")
        report = self.lane.tick()
        self.assertEqual(report["held"], [])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertIsNone(run_flow.triage_hold(
            self.store, self.eff, self.store.get_work(work_key)))

    def test_an_edit_with_a_new_needs_human_verdict_holds_again(self):
        work_key = self.accept(42)
        self.triage_as("needs-human", 42)
        first = self.store.triage_verdict(self.repo_id, 42)
        self.assertEqual(self.confirm(42)["outcome"], "reconfirmed")
        self.triage_as("needs-human", 42, body=BODY + "\nEdited.")
        second = self.store.triage_verdict(self.repo_id, 42)
        self.assertNotEqual(first["issue_digest"], second["issue_digest"])
        report = self.lane.tick()
        self.assertEqual([h["work_key"] for h in report["held"]],
                         [work_key])
        self.assert_held(work_key)
        out = self.confirm(42)
        self.assertEqual((out["outcome"], out["issue_digest"]),
                         ("reconfirmed", second["issue_digest"]))
        self.assert_dispatched(work_key, self.lane.tick())

    def test_the_dispatch_rechecks_the_hold(self):
        # A verdict recorded after the eligibility read still holds the
        # work: no activation, no lane, no attempt.
        work_key = self.accept(42)
        self.triage_as("needs-human", 42)
        out = self.lane._dispatch(self.store.get_work(work_key))
        self.assertEqual(out, {"outcome": "held",
                               "reason": "triage-needs-human",
                               "final": "held"})
        self.assertEqual(self.store.get_work(work_key)["state"], "pending")
        self.assertIsNone((self.store.lane() or {}).get("occupied_work"))
        self.assertEqual(self.attempts(work_key), [])


class HoldBeforeGates(TriageLaneWorld):
    """A held row is checked before any gate: it mints no gate request."""

    GATES = {"design-needed": {"labels": ["needs-design"],
                               "before": "implement",
                               "require": [OPERATOR]}}

    def test_no_gate_request_is_minted_while_held(self):
        work_key = self.accept(42)
        self.triage_as("needs-human", 42)
        report = self.lane.tick()
        self.assertEqual(report["gated"], [])
        self.assertEqual(self.store.live_gate_requests(work_key), [])
        self.assert_held(work_key)
        self.confirm(42)
        report = self.lane.tick()
        self.assertEqual([g["work_key"] for g in report["gated"]],
                         [work_key])
        self.assertEqual(len(self.store.live_gate_requests(work_key)), 1)


# ---------------------------------------------------------------------------
# AC2 — re-confirmation denials, each a typed event
# ---------------------------------------------------------------------------

class Reconfirmation(TriageLaneWorld):

    def denials(self):
        return [json.loads(r["detail"]) for r in
                self.store.event_rows("triage_reconfirm_denied")]

    def test_a_forged_actor_is_denied_with_a_typed_event(self):
        work_key = self.accept(42)
        self.triage_as("needs-human", 42)
        out = self.confirm(42, login="alice")
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "forged-actor")
        [event] = self.store.event_rows("triage_reconfirm_denied")
        self.assertEqual(event["delivery_id"],
                         self.store.triage_delivery_id(self.authority, 42))
        row = self.store.triage_verdict(self.repo_id, 42)
        self.assertEqual(json.loads(event["detail"]), {
            "issue": 42, "reason": "forged-actor",
            "actor_ref": "github:alice", "verdict": "needs-human",
            "issue_digest": row["issue_digest"]})
        self.assertIsNone(self.store.triage_reconfirmation(
            self.repo_id, 42, row["issue_digest"]))
        self.assertEqual(self.lane.tick()["dispatched"], [])
        self.assert_held(work_key)

    def test_an_unauthorized_verified_login_is_denied(self):
        self.triage_as("needs-human", 42)
        out = self.confirm(42, login="mallory", verified="mallory")
        self.assertEqual(out["reason"], "not-authorized")
        self.assertEqual([d["reason"] for d in self.denials()],
                         ["not-authorized"])

    def test_an_allowlisted_login_without_execution_opt_in_is_denied(self):
        self.triage_as("needs-human", 42)
        self.eff["authorization"]["execution_opt_in"] = False
        self.assertEqual(self.confirm(42)["reason"], "not-authorized")

    def test_the_login_is_matched_ignoring_case(self):
        self.triage_as("needs-human", 42)
        out = self.confirm(42, login="LuongNV89", verified="luongnv89")
        self.assertEqual(out["outcome"], "reconfirmed")
        # Recorded in its allowlisted spelling.
        self.assertEqual(out["actor_ref"], f"github:{OPERATOR}")

    def test_each_denial_is_typed(self):
        self.triage_as("needs-human", 42)
        self.triage_as("agent-ready", 43)
        cases = [
            ("empty login", 42, "", None, "no-actor"),
            ("malformed login", 42, "a b; rm -rf", OPERATOR, "no-actor"),
            ("no verified login", 42, OPERATOR, None, "forged-actor"),
            ("unknown issue", 44, OPERATOR, OPERATOR, "no-verdict"),
            ("not needs-human", 43, OPERATOR, OPERATOR, "not-needs-human"),
        ]
        for label, issue, login, verified, reason in cases:
            with self.subTest(case=label):
                out = self.confirm(issue, login=login, verified=verified)
                self.assertEqual(out, {"outcome": "denied",
                                       "reason": reason, "issue": issue})
                self.assertEqual(self.denials()[-1]["reason"], reason)
        self.assertEqual(self.store.event_rows("triage_reconfirmed"), [])

    def test_an_inactive_registration_is_denied_without_an_event(self):
        self.triage_as("needs-human", 42)
        out = self.triage.reconfirm("no-such-repo", 42, login=OPERATOR,
                                    verified_login=OPERATOR)
        self.assertEqual(out["reason"], "registration-inactive")
        self.assertEqual(self.denials(), [])

    def test_a_second_confirm_of_the_same_verdict_records_nothing(self):
        self.triage_as("needs-human", 42)
        self.assertEqual(self.confirm(42)["outcome"], "reconfirmed")
        out = self.confirm(42)
        self.assertEqual(out["outcome"], "already-reconfirmed")
        [event] = self.store.event_rows("triage_reconfirmed")
        self.assertEqual(json.loads(event["detail"])["actor_ref"],
                         f"github:{OPERATOR}")

    def test_an_issue_number_must_be_positive(self):
        for bad in (0, -1, "42", True):
            with self.subTest(issue=bad):
                with self.assertRaises(ValueError):
                    self.confirm(bad)


class ReconfirmationRecord(TriageLaneWorld):
    """The durable record: validated, idempotent per digest, and in the
    repo's history export and delete."""

    def record(self, **kw):
        args = {"authority_key": self.authority, "repo_id": self.repo_id,
                "issue": 42, "issue_digest": content_digest(TITLE, BODY),
                "actor_ref": f"github:{OPERATOR}"}
        args.update(kw)
        return self.store.record_triage_reconfirmation(**args)

    def test_malformed_values_are_refused(self):
        for label, kw in (("issue zero", {"issue": 0}),
                          ("issue text", {"issue": "42"}),
                          ("short digest", {"issue_digest": "abc"}),
                          ("upper-case digest",
                           {"issue_digest": "A" * 64}),
                          ("no actor", {"actor_ref": ""}),
                          ("no authority", {"authority_key": ""})):
            with self.subTest(case=label):
                with self.assertRaises(IntakeStoreError):
                    self.record(**kw)

    def test_one_row_per_digest(self):
        first = self.record()
        self.assertTrue(first["created"])
        again = self.record(actor_ref="github:alice")
        self.assertFalse(again["created"])
        self.assertEqual(again["actor_ref"], f"github:{OPERATOR}")
        other = self.record(issue_digest=content_digest(TITLE, "edited"))
        self.assertTrue(other["created"])

    def test_export_and_delete_scope_it_by_authority(self):
        self.triage_as("needs-human", 42)
        self.confirm(42)
        self.confirm(43)                    # no-verdict: a denial event
        out = self.store.export_history(self.authority)
        [row] = out["tables"]["triage_reconfirmations"]
        self.assertEqual(row["issue"], 42)
        kinds = {e["kind"] for e in out["tables"]["events"]}
        self.assertLessEqual({"triage_reconfirmed",
                              "triage_reconfirm_denied"}, kinds)
        deleted = self.store.delete_repo_history(self.authority)
        self.assertEqual(deleted["deleted"]["triage_reconfirmations"], 1)
        after = self.store.export_history(self.authority)
        self.assertEqual(after["tables"]["triage_reconfirmations"], [])
        self.assertEqual(self.store.event_rows("triage_reconfirmed"), [])
        self.assertEqual(self.store.event_rows("triage_reconfirm_denied"),
                         [])


# ---------------------------------------------------------------------------
# AC3 — every other verdict, and a disabled stage, change nothing
# ---------------------------------------------------------------------------

class OtherVerdictsDispatch(TriageLaneWorld):

    def test_each_other_verdict_dispatches_as_before(self):
        for issue, verdict in enumerate(
                ("agent-ready", "needs-info", "duplicate"), start=50):
            with self.subTest(verdict=verdict):
                work_key = self.accept(issue)
                self.triage_as(verdict, issue)
                report = self.lane.tick()
                self.assertEqual(report["held"], [])
                self.assert_dispatched(work_key, report)

    def test_no_verdict_yet_dispatches(self):
        work_key = self.accept(42)
        self.assert_dispatched(work_key, self.lane.tick())


class TriageDisabled(TriageLaneWorld):

    ENABLED = False

    def test_no_verdict_dispatches(self):
        work_key = self.accept(42)
        self.assertIsNone(self.triage_as("needs-human", 42))
        self.assert_dispatched(work_key, self.lane.tick())

    def test_a_stored_needs_human_does_not_hold(self):
        # Decision: the hold is the triage stage's; with the stage
        # disabled a verdict left from an earlier enablement is inert.
        work_key = self.accept(42)
        self.store.record_triage_verdict(
            authority_key=self.authority, repo_id=self.repo_id, issue=42,
            issue_digest=content_digest(TITLE, BODY),
            answers=SCRIPTS["needs-human"], verdict="needs-human",
            engine_ref="scripted")
        report = self.lane.tick()
        self.assertEqual(report["held"], [])
        self.assert_dispatched(work_key, report)


# ---------------------------------------------------------------------------
# AC4 — the stage is enableable and both rows survive a restart
# ---------------------------------------------------------------------------

class EnabledStage(TriageLaneWorld):

    def test_enabled_triage_validates_without_a_stub(self):
        self.assertIsNotNone(flow.stage_implementation("triage"))
        self.assertEqual(flow.sequence(self.eff)[0], "triage")

    def test_the_enabled_stage_starts_no_worker_session(self):
        work_key = self.accept(42)
        self.triage_as("agent-ready", 42)
        self.assert_dispatched(work_key, self.lane.tick())
        self.assertEqual([c.role for c in self.worker.started],
                         ["implementation", "review"])


class CrashAndRestart(TriageLaneWorld):

    def restart(self):
        self._open()
        report = RecoveryService(
            self.store, self.registrations, {self.repo_id: self.eff},
            lane=self.lane, now=lambda: self.clock[0]).recover()
        self.assertEqual(report["errors"], [])

    def test_hold_and_reconfirmation_survive_restart(self):
        work_key = self.accept(42)
        self.triage_as("needs-human", 42)
        self.lane.tick()
        self.restart()
        report = self.lane.tick()
        self.assertEqual([h["work_key"] for h in report["held"]],
                         [work_key])
        self.assertEqual(report["dispatched"], [])
        self.assert_held(work_key)
        self.assertEqual(self.worker.started, [])

        self.assertEqual(self.confirm(42)["outcome"], "reconfirmed")
        self.restart()
        self.assert_dispatched(work_key, self.lane.tick())


# ---------------------------------------------------------------------------
# AC1 — triage never opts in, creates no work and grants nothing
# ---------------------------------------------------------------------------

class TriageNeverOptsIn(unittest.TestCase):
    """Every verdict × config: the pass and a re-confirmation made before
    any opt-in."""

    CONFIGS = {
        "enabled, default labels": {"enabled": True},
        "enabled, custom labels": {
            "enabled": True,
            "labels": {"agent-ready": "ready-for-bot",
                       "needs-human": "Human Please",
                       "needs-info": "needs info",
                       "duplicate": "dupe"}},
        "disabled": {"enabled": False},
    }

    def world(self, config):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        eff = schema.validate(triage_raw(**config))
        repo_id = eff["identity"]["repo_id"]
        regs = registration.RegistrationStore(
            Path(tmp.name) / "registration.json")
        regs.register(eff, readiness=READY, supported_versions=VERSIONS)
        store = IntakeStore(Path(tmp.name) / "in.db")
        self.addCleanup(store.close)
        remote = ScriptedRemote(repo_id, "o/r")
        engine = ScriptedEngine(ANSWERS)
        svc = TriageService(store, regs, {repo_id: eff}, remote=remote,
                            engine=engine)
        return svc, store, remote, engine, repo_id, \
            regs.get(repo_id)["authority_key"]

    def test_no_label_write_opts_in_and_nothing_is_authorized(self):
        for name, config in self.CONFIGS.items():
            for verdict in VERDICTS:
                with self.subTest(config=name, verdict=verdict):
                    self._check(config, verdict)

    def _check(self, config, verdict):
        svc, store, remote, engine, repo_id, authority = \
            self.world(config)
        engine.script = SCRIPTS[verdict]
        # The issue already carries the opt-in label: triage must
        # neither add nor remove it.
        remote.issue_labels[7] = [OPT_IN_LABEL]
        report = svc.run_pass(repo_id, [polled(7)])
        out = svc.reconfirm(repo_id, 7, login=OPERATOR,
                            verified_login=OPERATOR)
        if config["enabled"]:
            self.assertEqual(report["errors"], [])
            label = {**DEFAULT_LABELS,
                     **config.get("labels", {})}[verdict]
            self.assertEqual(remote.issue_labels[7],
                             [OPT_IN_LABEL, label])
            self.assertEqual(out["outcome"], "reconfirmed"
                             if verdict == "needs-human"
                             else "denied")
        else:
            self.assertIsNone(report)
            self.assertEqual(remote.calls, [])
            self.assertEqual(out["reason"], "no-verdict")
        for call in remote.calls:
            self.assertIn(call["op"], ("comment-list", "comment-create",
                                       "comment-edit", "label-write"),
                          call)
            if call["op"] == "label-write":
                for side in ("add", "remove"):
                    self.assertNotIn(
                        OPT_IN_LABEL.casefold(),
                        [lbl.casefold() for lbl in call[side]])
        self.assertEqual(store.work_rows(), [])
        tables = store.export_history(authority)["tables"]
        self.assertEqual(tables["work"], [])
        for table, rows in tables.items():
            for row in rows:
                self.assertIsNone(row.get("authorization_evidence"),
                                  table)


# ---------------------------------------------------------------------------
# AC2 — ``triage-confirm`` through the real CLI
# ---------------------------------------------------------------------------

class TriageConfirmCli(unittest.TestCase):
    """The real CLI over a temp state dir; only the GitHub remote and
    the preflight readings are patched (as in ``test_gate_cli.py``). The
    manifest allowlists luongnv89 and alice; mallory is not on it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        gated_none_manifest(self.repo / ".factory-kit.yml")
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        eff = schema.load_manifest_file(self.repo / ".factory-kit.yml")
        self.repo_id = eff["identity"]["repo_id"]
        regs = registration.RegistrationStore(
            self.state / "registrations.json")
        regs.register(eff, readiness=READY, supported_versions=VERSIONS)
        self.authority = regs.get(self.repo_id)["authority_key"]
        self.store = IntakeStore(self.state / "intake.db")
        self.addCleanup(self.store.close)
        self.store.record_triage_verdict(
            authority_key=self.authority, repo_id=self.repo_id, issue=42,
            issue_digest=content_digest(TITLE, BODY),
            answers=SCRIPTS["needs-human"], verdict="needs-human",
            engine_ref="scripted")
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

    def run_cli(self, *extra, issue="42"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_cli.main(["--state-dir", str(self.state),
                                 "triage-confirm", "--repo",
                                 str(self.repo), "--issue", issue,
                                 *extra])
        return code, json.loads(out.getvalue())

    def denials(self):
        return [json.loads(r["detail"])["reason"] for r in
                self.store.event_rows("triage_reconfirm_denied")]

    def test_a_forged_actor_is_denied(self):
        code, out = self.run_cli("--actor", "alice")
        self.assertEqual(code, 1)
        self.assertEqual(out["reason"], "forged-actor")
        self.assertEqual(self.denials(), ["forged-actor"])

    def test_an_unauthorized_verified_login_is_denied(self):
        self.remote.actor_identity.return_value = {"login": "mallory"}
        code, out = self.run_cli()
        self.assertEqual(code, 1)
        self.assertEqual(out["reason"], "not-authorized")
        self.assertEqual(self.denials(), ["not-authorized"])

    def test_an_unreadable_identity_is_denied_as_forged(self):
        self.remote.actor_identity.side_effect = \
            run_cli.RemoteError("gh auth status failed")
        code, out = self.run_cli("--actor", OPERATOR)
        self.assertEqual(code, 1)
        self.assertEqual(out["reason"], "forged-actor")

    def test_the_verified_login_reconfirms(self):
        code, out = self.run_cli()
        self.assertEqual(code, 0, out)
        self.assertEqual(out["outcome"], "reconfirmed")
        self.assertIsNotNone(self.store.triage_reconfirmation(
            self.repo_id, 42, content_digest(TITLE, BODY)))
        [event] = self.store.event_rows("triage_reconfirmed")
        self.assertEqual(json.loads(event["detail"])["actor_ref"],
                         f"github:{OPERATOR}")
        code, out = self.run_cli("--actor", OPERATOR)
        self.assertEqual((code, out["outcome"]),
                         (0, "already-reconfirmed"))

    def test_an_issue_that_is_not_a_positive_number_is_a_usage_error(self):
        for bad in ("0", "-3", "abc"):
            with self.subTest(issue=bad):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), \
                        self.assertRaises(SystemExit) as ctx:
                    run_cli.main(["--state-dir", str(self.state),
                                  "triage-confirm", "--repo",
                                  str(self.repo), "--issue", bad])
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("positive integer", err.getvalue())


if __name__ == "__main__":
    unittest.main()
