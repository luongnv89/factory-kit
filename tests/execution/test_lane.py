#!/usr/bin/env python3
"""Bounded sequential execution lane — deterministic boundary tests
(issue #9 / Task 2.4, F03).

Each test class maps to an acceptance criterion:

- A1 — one ready task takes the isolated lane + full §6.4 dispatch
  context; a second ready task stays durably queued with a visible
  ``lane-occupied:<work>`` reason.
- A2 — implementation and review are distinct sequential sessions on
  the supported runtime; no merge verb, no role fan-out, no model
  fallback exists in the dispatch path.
- A3 — missing tool/model/capability/skill blocks before dispatch; the
  worker port carries no state-transition authority.
- A4 — two implementation attempts total; 60 active worker minutes;
  24-hour wall; one warn at 80%; park at 100%; unknown usage stays
  unknown.
- A5 — operator retry needs fresh ``authorized_by``; a new audited
  generation mints only after the old is fenced with termination
  confirmed/quarantine resolved; prior attempts stay visible.
- A6 — a 60-second heartbeat gap fences + quarantines before any
  replacement; late heartbeat/result output is durably rejected.
- A7 — a 30-minute idle window records zero model calls;
  ``attempt_started``/``attempt_finished`` events carry the §7.1 fields;
  alerts deduplicate per (kind, identity, severity).
"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.config import registration, schema  # noqa: E402
from factory_kit.durable import store as durable  # noqa: E402
from factory_kit.execution import (  # noqa: E402
    ExecutionLane, HermesKanbanWorker, ScriptedWorker, WorkerError,
    WorkerResult)
from factory_kit.intake import service  # noqa: E402

MANIFEST = ROOT / "docs" / "examples" / "reference.factory-kit.yml"
READY = {"verdict": "ready", "dispatch": "allowed", "blockers": [],
         "checked_at": "2026-10-05T00:00:00Z"}
VERSIONS = ["factory-kit/0.1.0", "manifest/1", "hermes/0.21.5"]
BODY = "Intent.\n\n## Acceptance Criteria\n\n- [ ] A1. it works\n"

#: Host facts that satisfy the pre-dispatch gate.
READINGS = {
    "tools": {"git": "/usr/bin/git", "gh": "/x/gh", "hermes": "/x/hermes"},
    "models": {"openai-codex": {"authenticated": True,
                                "available": ["gpt-6-luna"]}},
    "skills": {"issue-resolver": "0.19.0", "issue-pr-review": "0.19.0"},
}


def effective(**overrides):
    eff = schema.load_manifest_file(MANIFEST)
    for group, patch in overrides.items():
        eff[group].update(patch)
    return eff


#: The structured review contract (#84) the fix-loop fixtures speak: a
#: changes-requested review names its findings, a fix answers each one
#: and the approving re-review on the fix head resolves them.
FIX_SHA = "c" * 40
FINDING = {"id": "F1", "severity": "major", "category": "correctness",
           "path": "src/app.py", "line": 3,
           "evidence": "the check is inverted"}


def changes_requested(*findings, sha=FIX_SHA, **result):
    return WorkerResult(
        verdict="changes-requested", **result,
        metadata={"reviewed_sha": sha,
                  "structured_findings": list(findings or (FINDING,))})


def resolving_review(*ids, sha=FIX_SHA, verdict="completed"):
    return WorkerResult(
        verdict=verdict,
        metadata={"reviewed_sha": sha,
                  "resolved_findings": list(ids or ("F1",))})


def fixing(ctx, **result):
    """An implementation result that answers every open finding of the
    brief as fixed at :data:`FIX_SHA` (no metadata on a first run)."""
    meta = None
    if ctx.findings:
        meta = {"head_sha": FIX_SHA,
                "dispositions": [
                    {"id": f["id"], "disposition": "fixed",
                     "commit": FIX_SHA,
                     "test": "tests/test_app.py::test_check"}
                    for f in ctx.findings]}
    return WorkerResult(verdict="completed", metadata=meta, **result)


class LaneFixture(unittest.TestCase):
    """Ready registration + intake service + lane on a fake clock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.eff = effective()
        self.repo_id = self.eff["identity"]["repo_id"]
        self.clock = [time.time()]
        self.registrations = registration.RegistrationStore(
            Path(self.tmp.name) / "registration.json")
        self.registrations.register(self.eff, readiness=READY,
                                    supported_versions=VERSIONS)
        self.store = durable.IntakeStore(Path(self.tmp.name) / "in.db")
        self.service = service.IntakeService(
            self.store, self.registrations, {self.repo_id: self.eff},
            signing_secret="s", opt_in_label="factory-kit")
        self.worker = ScriptedWorker()

    def _now(self):
        return self.clock[0]

    def _lane(self, worker=None, eff=None, readings=READINGS, **kw):
        configs = {self.repo_id: eff or self.eff}
        return ExecutionLane(
            self.store, self.registrations, configs,
            worker=worker or self.worker,
            workspace_root=Path(self.tmp.name) / "ws",
            readings=readings, now=self._now, **kw)

    def _accept(self, issue, delivery=None, sender="luongnv89"):
        env = {"delivery_id": delivery or f"d-{issue}",
               "channel": "reconciliation", "repo_id": self.repo_id,
               "repository": "luongnv89/money-mind", "issue": issue,
               "action": "reconcile", "sender": sender,
               "labels": ["factory-kit"], "issue_title": "t",
               "issue_body": BODY, "issue_revision": "2026-10-05"}
        ack = self.service.deliver(env)
        assert ack["outcome"] == "accepted", ack
        return ack["work_key"]

    def _attempts(self, work_key=None, role=None):
        rows = self.store.attempt_record_rows(work_key)
        if role is not None:
            rows = [r for r in rows if r["role"] == role]
        return rows


# ---------------------------------------------------------------------------
# A1 — isolated workspace + full dispatch identity + visible queue
# ---------------------------------------------------------------------------

class TestA1DispatchAndQueue(LaneFixture):

    def test_dispatch_binds_identity_digests_skills_workspace(self):
        work_key = self._accept(42)
        lane = self._lane()
        lane.tick()
        rec = self._attempts(work_key, "implementation")[0]
        self.assertEqual(rec["task_id"], "fk-task-000001")
        self.assertEqual(rec["generation"], 1)
        self.assertEqual(rec["model"], "openai-codex/gpt-6-luna")
        self.assertEqual(rec["runtime"], "hermes-kanban")
        self.assertEqual(rec["config_digest"],
                         self.store.get_work(work_key)["config_digest"])
        self.assertEqual(rec["policy_digest"],
                         self.store.get_work(work_key)["policy_digest"])
        self.assertIn("issue-resolver", rec["skills"])
        self.assertTrue(rec["workspace"].endswith(
            work_key.replace(":", "-").replace("#", "-")))
        self.assertTrue(
            (Path(rec["workspace"])).is_dir())
        # monotonic: first attempt of the first task
        self.assertTrue(rec["attempt_id"].endswith("-a01"))

    def test_second_ready_task_queued_with_visible_reason(self):
        first = self._accept(1)
        second = self._accept(2)
        # Simulate the lane mid-flight: first occupies durably.
        self.store.acquire_lane(first, "fk-task-000001")
        lane = self._lane()
        report = lane.tick()
        self.assertEqual(report["outcome"], "occupied")
        queued = self.store.queue_entry(second)
        self.assertEqual(queued["state"], "queued")
        self.assertEqual(queued["reason"], f"lane-occupied:{first}")
        self.assertEqual(self._attempts(second), [])
        # And once released the queued work drains — FIFO order.
        self.store.release_lane(expected_work=first)
        lane.tick()
        # The lane hands off at the ``reviewed`` boundary — the work
        # stays active until the driver merges it.
        self.assertEqual(self.store.get_work(second)["state"],
                         "active")
        self.assertEqual(self.store.queue_entry(second)["state"],
                         "reviewed")
        self.assertEqual(
            [a["task_id"] for a in self._attempts(second)][0],
            "fk-task-000002")

    def test_tick_max_dispatch_limits_one_dispatch(self):
        """The driver's ``max_dispatch=1`` bound: one work drains per
        pass; the rest stay eligible — ``limited``, never consumed."""
        first = self._accept(1)
        second = self._accept(2)
        lane = self._lane()
        report = lane.tick(max_dispatch=1)
        self.assertEqual(report["outcome"], "limited")
        self.assertEqual(report["dispatched"], [first])
        # Second row untouched: still pending + eligible next pass.
        self.assertEqual(self._attempts(second), [])
        report = lane.tick(max_dispatch=1)
        self.assertEqual(report["dispatched"], [second])
        self.assertEqual(self.store.queue_entry(second)["state"],
                         "reviewed")
        report = lane.tick(max_dispatch=1)
        self.assertEqual(report["outcome"], "idle")
        self.assertEqual(report["dispatched"], [])

    def test_acquire_lane_is_atomic_and_release_is_guarded(self):
        self.store.acquire_lane("w1", "t1")
        occupied = self.store.acquire_lane("w2", "t2")
        self.assertEqual(occupied["outcome"], "occupied")
        self.assertEqual(occupied["occupied_by"], "w1")
        denied = self.store.release_lane(expected_work="w2")
        self.assertEqual(denied["outcome"], "denied")
        self.assertEqual(self.store.lane()["occupied_work"], "w1")
        self.store.release_lane(expected_work="w1")
        self.assertIsNone(self.store.lane()["occupied_work"])

    def test_workspace_is_per_work_isolated_dir(self):
        self._accept(9)
        self._accept(10)
        self._lane().tick()
        ws = {r["work_key"]: Path(r["workspace"])
              for r in self.store.attempt_record_rows()}
        paths = set(ws.values())
        self.assertEqual(len(paths), len(ws))
        for p in paths:
            self.assertTrue(p.is_dir())
            self.assertTrue(str(p).startswith(self.tmp.name))


# ---------------------------------------------------------------------------
# A2 — sequential distinct sessions, bounded fix, no merge/fallback
# ---------------------------------------------------------------------------

class TestA2SequentialSessions(LaneFixture):

    def test_implementation_then_review_distinct_sessions(self):
        work_key = self._accept(3)
        self._lane().tick()
        recs = self._attempts(work_key)
        self.assertEqual([r["role"] for r in recs],
                         ["implementation", "review"])
        self.assertNotEqual(recs[0]["session_id"], recs[1]["session_id"])
        # review strictly after implementation closed
        self.assertIsNotNone(recs[0]["ended"])
        # Approved review is a stage boundary — ``active`` at queue
        # state ``reviewed``, not ``completed`` (the merge owns that).
        self.assertEqual(self.store.get_work(work_key)["state"],
                         "active")
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")

    def test_one_fix_attempt_then_park(self):
        work_key = self._accept(4)
        worker = ScriptedWorker(script={
            "implementation": fixing,
            "review": changes_requested()})
        self._lane(worker=worker).tick()
        impl = self._attempts(work_key, "implementation")
        self.assertEqual(len(impl), 2)          # initial + one fix, never more
        review = self._attempts(work_key, "review")
        self.assertEqual(len(review), 2)
        self.assertEqual(self.store.get_work(work_key)["state"], "parked")
        self.assertEqual(self.store.get_work(work_key)["parked_reason"],
                         "attempts-exhausted")

    def test_changes_requested_with_fix_then_approve(self):
        work_key = self._accept(5)
        reviews = [changes_requested(), resolving_review()]
        worker = ScriptedWorker(script={"implementation": fixing,
                                        "review": reviews})
        self._lane(worker=worker).tick()
        self.assertEqual(self.store.get_work(work_key)["state"],
                         "active")
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertEqual(len(self._attempts(work_key, "implementation")),
                         2)

    def test_no_merge_verb_and_no_unsupported_role(self):
        worker = HermesKanbanWorker("/tmp", "o/r", {})
        # The port exposes no merge verb — the merge owner is a
        # separate service the worker never reaches.
        self.assertFalse(hasattr(worker, "merge"))
        ctx_attempt = {"work_key": "w", "task_id": "t", "issue": 1,
                       "generation": 1, "attempt_id": "a",
                       "role": "merge", "session_id": "s",
                       "runtime": "hermes-kanban", "model": "m",
                       "skills": {}, "config_digest": "c",
                       "policy_digest": "p", "workspace": "/w",
                       "limits": {}, "acceptance_ref": "r"}
        from factory_kit.execution.worker import DispatchContext
        with self.assertRaises(WorkerError):
            worker.start(DispatchContext(**ctx_attempt))


# ---------------------------------------------------------------------------
# A3 — pre-dispatch gate blocks; workers cannot commit transitions
# ---------------------------------------------------------------------------

class TestA3PreDispatchBlocks(LaneFixture):

    def _blocked(self, **readings_patch):
        self._accept(6)
        readings = json.loads(json.dumps(READINGS))
        readings.update(readings_patch)
        lane = self._lane(readings=readings)
        lane.tick()
        return self.store.work_rows()[0]

    def test_missing_tool_blocks_before_dispatch(self):
        work = self._blocked(
            tools={"git": "/usr/bin/git", "gh": None, "hermes": "/x/h"})
        self.assertEqual(work["state"], "blocked")
        self.assertIn("dispatch-blocked", work["parked_reason"])
        self.assertIn("missing-tool", work["parked_reason"])
        self.assertEqual(self._attempts(), [])       # nothing dispatched
        self.assertEqual(self.worker.model_calls, 0)

    def test_unavailable_model_blocks(self):
        work = self._blocked(
            models={"openai-codex": {"authenticated": True,
                                     "available": ["other-model"]}})
        self.assertEqual(work["state"], "blocked")
        self.assertIn("model-unavailable", work["parked_reason"])

    def test_unauthenticated_provider_blocks(self):
        work = self._blocked(
            models={"openai-codex": {"authenticated": False,
                                     "available": ["gpt-6-luna"]}})
        self.assertEqual(work["state"], "blocked")
        self.assertIn("model-auth-failed", work["parked_reason"])

    def test_unprobed_provider_fails_closed(self):
        work = self._blocked(models={})
        self.assertEqual(work["state"], "blocked")
        self.assertIn("model-unverified", work["parked_reason"])

    def test_unsatisfied_skill_pin_blocks(self):
        work = self._blocked(
            skills={"issue-resolver": "0.19.0",
                    "issue-pr-review": "9.9.9"})
        self.assertEqual(work["state"], "blocked")
        self.assertIn("skill-not-approved", work["parked_reason"])

    def test_no_workspace_capability_blocks(self):
        eff = effective()
        eff["runtime"]["capabilities"] = {
            "allow": ["workspace.dir-ambient"],
            "deny": []}
        # An ambient-directory capability can never be the lane
        # workspace — both the isolated-capability and ambient checks
        # fire.
        self._accept(6)
        self._lane(eff=eff).tick()
        work = self.store.work_rows()[0]
        self.assertEqual(work["state"], "blocked")
        self.assertIn("unsupported-capability", work["parked_reason"])

    def test_worker_result_is_request_only(self):
        """accept_result is the *only* path worker output can take, and
        it commits nothing by itself — unknown/fenced attempts are
        denied and no ledger state changes."""
        out = self.store.accept_result("r-x", "attempt-that-never-was")
        self.assertEqual(out["accepted"], 0)
        self.assertEqual(self.store.event_rows("result_rejected")[-1]
                         ["reason"], "unknown-attempt")
        # The worker port itself carries no store handle / mutation API.
        self.assertFalse(hasattr(self.worker, "transact"))
        self.assertFalse(hasattr(self.worker, "set_work_state"))


# ---------------------------------------------------------------------------
# A4 — deterministic budgets: attempts, active minutes, wall, warn/stop
# ---------------------------------------------------------------------------

class TestA4Budgets(LaneFixture):

    def _eff_with(self, **limits):
        eff = effective()
        eff["limits"].update(limits)
        return eff

    def test_active_worker_minutes_exhaustion_parks(self):
        work_key = self._accept(7)
        # 50 active minutes on the first session is >80% (warn) and the
        # second session pushes past 60 (exhausted at next checkpoint).
        def usage(ctx):
            return fixing(ctx, active_seconds=3000, usage={"tokens": 10})
        worker = ScriptedWorker(script={
            "implementation": usage,
            "review": changes_requested()})
        # review verdict changes-requested → fix attempt; fix also 50m →
        # cumulative 100m > 60m cap → next checkpoint exhausts.
        self._lane(worker=worker).tick()
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertIn("budget-exhausted", work["parked_reason"])
        alerts = self.store.alert_rows("budget")
        self.assertTrue(any(a["severity"] == "high" for a in alerts))
        self.assertTrue(any(a["severity"] == "medium" for a in alerts))

    def test_warn_fires_once_per_budget(self):
        work_key = self._accept(8)
        # Exactly at the 80% warn line on the first attempt, then park
        # the work manually so the loop can't re-warn on later passes.
        worker = ScriptedWorker(script={
            "implementation": WorkerResult(verdict="completed",
                                           active_seconds=2880)})
        lane = self._lane(worker=worker, eff=self._eff_with(
            active_worker_minutes=60))
        # Exhaust wall clock inside review's checkpoint so the run stops
        # after exactly one loop pass beyond the warning state.
        orig_collect = worker.collect

        def collect_then_age(handle):
            out = orig_collect(handle)
            if handle.role == "implementation":
                self.clock[0] += 25 * 3600   # past wall bound
            return out

        worker.collect = collect_then_age
        lane.tick()
        warns = [a for a in self.store.alert_rows("budget")
                 if a["severity"] == "medium"]
        # one warn identity per (work, budget) — exactly one row here
        self.assertEqual(len(warns), 1)
        emit = self.store.emit_alert("budget", warns[0]["identity"],
                                     "medium")
        self.assertTrue(emit["deduplicated"])

    def test_wall_clock_exhaustion(self):
        work_key = self._accept(9)
        worker = ScriptedWorker()

        def collect_age(handle):
            self.clock[0] += 25 * 3600
            return WorkerResult(verdict="completed",
                                active_seconds=60)

        worker.collect = collect_age
        self._lane(worker=worker).tick()
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertIn("wall_seconds", work["parked_reason"])

    def test_unknown_usage_never_zero_filled(self):
        work_key = self._accept(10)
        worker = ScriptedWorker(script={
            "implementation": WorkerResult(verdict="completed",
                                           active_seconds=None,
                                           usage=None),
            "review": WorkerResult(verdict="completed",
                                   active_seconds=10)})
        self._lane(worker=worker).tick()
        rec = self._attempts(work_key, "implementation")[0]
        self.assertEqual(rec["usage_state"], "unknown")
        measured, unknown = self.store.work_active_seconds(work_key)
        self.assertEqual(measured, 10)
        self.assertEqual(unknown, 1)

    def test_no_silent_budget_extension_via_limits_snapshot(self):
        work_key = self._accept(11)
        self._lane().tick()
        rec = self._attempts(work_key)[0]
        limits = json.loads(rec["limits"])
        self.assertEqual(limits["implementation_attempts"], 2)
        self.assertEqual(limits["active_worker_seconds"], 3600)
        self.assertEqual(limits["wall_seconds"], 86400)


# ---------------------------------------------------------------------------
# A5 — explicit operator retry: fresh authorization, new generation
# ---------------------------------------------------------------------------

class TestA5OperatorRetry(LaneFixture):

    def _fenced_work(self, issue=20):
        """Run a work row to a fenced state, return its key."""
        work_key = self._accept(issue)
        work = self.store.get_work(work_key)
        self.store.activate_work(work_key)
        self.store.acquire_lane(work_key, work["task_id"])
        begun = self.store.begin_execution_attempt(
            work_key, attempt_id=f"{work['task_id']}-a01",
            role="implementation", task_id=work["task_id"],
            generation=work["generation"], session_id="s1",
            runtime="hermes-kanban", model="m", skills="{}",
            config_digest=work["config_digest"],
            policy_digest=work["policy_digest"], workspace="/w",
            limits="{}", now_epoch=self._now())
        assert begun["outcome"] == "active", begun
        return work_key, work

    def test_retry_denied_while_prior_generation_active(self):
        self._fenced_work()      # active attempt, not yet fenced
        out = self._lane().request_retry(
            self.repo_id, 20, authorized_by="luongnv89")
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "prior-generation-active")

    def test_retry_denied_while_termination_uncertain(self):
        work_key, work = self._fenced_work()
        self.store.fence_work(work_key, "cancelled", work["generation"])
        self.store.resolve_fence(work_key, "quarantined", "uncertain")
        out = self._lane().request_retry(
            self.repo_id, 20, authorized_by="luongnv89")
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "termination-uncertain")

    def test_retry_denied_without_authorized_by(self):
        work_key, work = self._fenced_work()
        self.store.fence_work(work_key, "cancelled", work["generation"])
        self.store.resolve_fence(work_key, "confirmed")
        with self.assertRaises(registration.RegistrationError):
            self._lane().request_retry(
                self.repo_id, 20, authorized_by="")

    def test_retry_mints_new_generation_preserving_history(self):
        work_key, work = self._fenced_work()
        self.store.fence_work(work_key, "cancelled", work["generation"])
        self.store.resolve_fence(work_key, "confirmed")
        self.store.release_lane(expected_work=work_key)
        self.store.set_work_state(work_key, "parked",
                                  reason="operator-cancelled")
        lane = self._lane()
        out = lane.request_retry(self.repo_id, 20,
                                 authorized_by="luongnv89")
        self.assertEqual(out["outcome"], "retry-authorized")
        self.assertEqual(out["generation"], 2)
        new_key = out["work_key"]
        self.assertNotEqual(new_key, work_key)
        new = self.store.get_work(new_key)
        self.assertEqual(new["generation"], 2)
        self.assertEqual(new["task_state"], "bound")
        # prior generation's attempts/usage still visible
        self.assertEqual(len(self._attempts(work_key)), 1)
        # the new generation is dispatchable
        lane.tick()
        self.assertEqual(self.store.get_work(new_key)["state"],
                         "active")
        self.assertEqual(self.store.queue_entry(new_key)["state"],
                         "reviewed")
        reg = self.registrations.get(self.repo_id)
        self.assertEqual(reg["active_generation"], 2)
        gens = [g["generation"] for g in reg["generations"]]
        self.assertEqual(gens, [1, 2])
        ev = self.store.event_rows("generation_retried")
        self.assertEqual(len(ev), 1)
        self.assertIn("authorized_by=luongnv89", ev[0]["detail"])

    def test_retry_denied_when_issue_never_authorized(self):
        """No prior intake-authorized work row → retrying would mint
        execution authority that never passed the intake gates."""
        out = self._lane().request_retry(
            self.repo_id, 999, authorized_by="luongnv89")
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "unknown-work")
        self.assertEqual(self.store.work_rows(), [])

    def test_retry_parked_budget_exhausted_needs_no_fence(self):
        """A parked row has no live worker — the boundary that must
        precede replacement is termination certainty, and there is
        nothing left to terminate. The retry mints a fresh generation
        with a fresh budget under the new work key."""
        work_key = self._accept(21)
        self.store.set_work_state(work_key, "parked",
                                  reason="budget-exhausted")
        lane = self._lane()
        out = lane.request_retry(self.repo_id, 21,
                                 authorized_by="luongnv89")
        self.assertEqual(out["outcome"], "retry-authorized")
        lane.tick()
        self.assertEqual(
            self.store.get_work(out["work_key"])["state"], "active")
        self.assertEqual(
            self.store.queue_entry(out["work_key"])["state"],
            "reviewed")
        # prior parked row + its records stay visible
        self.assertEqual(self.store.get_work(work_key)["state"],
                         "parked")

    def test_quarantine_resolved_then_retry(self):
        work_key, work = self._fenced_work()
        self.store.fence_work(work_key, "cancelled", work["generation"])
        self.store.resolve_fence(work_key, "quarantined", "uncertain")
        self.store.resolve_fence(work_key, "resolved", "operator ok")
        self.store.release_lane(expected_work=work_key)
        self.store.set_work_state(work_key, "parked", reason="cancelled")
        out = self._lane().request_retry(
            self.repo_id, 20, authorized_by="luongnv89")
        self.assertEqual(out["outcome"], "retry-authorized")


# ---------------------------------------------------------------------------
# A6 — heartbeat timeout fences before replacement; late output rejected
# ---------------------------------------------------------------------------

class TestA6HeartbeatFence(LaneFixture):

    def _live_attempt(self, issue=30):
        work_key = self._accept(issue)
        work = self.store.get_work(work_key)
        self.store.activate_work(work_key)
        self.store.acquire_lane(work_key, work["task_id"])
        attempt_id = f"{work['task_id']}-a01"
        self.store.begin_execution_attempt(
            work_key, attempt_id=attempt_id, role="implementation",
            task_id=work["task_id"], generation=work["generation"],
            session_id="s1", runtime="hermes-kanban", model="m",
            skills="{}", config_digest=work["config_digest"],
            policy_digest=work["policy_digest"], workspace="/w",
            limits="{}", now_epoch=self._now())
        return work_key, attempt_id

    def test_heartbeat_accepted_then_stale_sweep_fences(self):
        work_key, attempt_id = self._live_attempt()
        lane = self._lane()
        beat = lane.record_heartbeat(attempt_id)
        self.assertEqual(beat["outcome"], "beat")
        self.clock[0] += 61                       # past the 60s window
        out = lane.sweep()
        self.assertEqual(len(out["fenced"]), 1)
        fence = self.store.fence_state(work_key)
        self.assertTrue(fence["fenced"])
        self.assertEqual(fence["fence_reason"], "heartbeat-lost")
        # worker not tracked → termination uncertain → quarantined
        self.assertEqual(fence["termination"], "quarantined")
        self.assertEqual(self.store.get_work(work_key)["state"],
                         "quarantined")
        self.assertIsNone(self.store.lane()["occupied_work"])

    def test_late_heartbeat_and_result_rejected(self):
        work_key, attempt_id = self._live_attempt()
        lane = self._lane()
        self.clock[0] += 61
        lane.sweep()
        late = lane.record_heartbeat(attempt_id)
        self.assertEqual(late["outcome"], "denied")
        result = lane.accept_result("r-late", attempt_id)
        self.assertEqual(result["accepted"], 0)
        self.assertEqual(result["reason"], "generation-fenced")
        rows = self.store.result_rows(attempt_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["accepted"], 0)
        alerts = self.store.alert_rows("fenced-result")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["severity"], "high")

    def test_confirmed_termination_makes_replacement_eligible(self):
        work_key, attempt_id = self._live_attempt()
        lane = self._lane()
        # Register a tracked handle so terminate() reports confirmed.
        handle = self.worker.handles.get(attempt_id)
        if handle is None:
            from factory_kit.execution.worker import SessionHandle
            handle = SessionHandle("s", attempt_id, "implementation", 0)
            lane._handles[attempt_id] = handle
        self.clock[0] += 61
        lane.sweep()
        fence = self.store.fence_state(work_key)
        self.assertEqual(fence["termination"], "confirmed")
        self.assertTrue(self.store.replacement_eligible(work_key))
        self.assertEqual(self.store.get_work(work_key)["state"],
                         "parked")

    def test_uncertain_termination_blocks_replacement(self):
        work_key, attempt_id = self._live_attempt()
        lane = self._lane()
        self.clock[0] += 61
        lane.sweep()
        self.assertFalse(self.store.replacement_eligible(work_key))
        out = lane.request_retry(self.repo_id, 30,
                                 authorized_by="luongnv89")
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "termination-uncertain")
        # operator resolves the quarantine → retry may proceed
        self.store.resolve_fence(work_key, "resolved", "verified dead")
        out = lane.request_retry(self.repo_id, 30,
                                 authorized_by="luongnv89")
        self.assertEqual(out["outcome"], "retry-authorized")


# ---------------------------------------------------------------------------
# A7 — idle audit, event evidence, alert dedup
# ---------------------------------------------------------------------------

class TestA7AuditEvidence(LaneFixture):

    def test_idle_audit_records_zero_model_calls(self):
        lane = self._lane()
        self.assertEqual(lane.tick()["outcome"], "idle")
        self.clock[0] += 30 * 60 + 1
        audit = lane.idle_audit(now_epoch=time.time())
        self.assertTrue(audit["idle"])
        self.assertEqual(audit["model_calls"], 0)
        self.assertEqual(self.worker.model_calls, 0)
        ev = self.store.event_rows("idle_audit")
        self.assertEqual(len(ev), 1)
        self.assertIn('"model_calls": 0', ev[0]["detail"])

    def test_attempt_events_carry_required_fields(self):
        self._accept(50)
        self._lane().tick()
        started = self.store.event_rows("attempt_started")
        finished = self.store.event_rows("attempt_finished")
        self.assertEqual(len(started), 2)
        self.assertEqual(len(finished), 2)
        s = json.loads(started[0]["detail"])
        for key in ("task_id", "attempt_id", "generation", "role",
                    "runtime", "model", "session_id", "workspace"):
            self.assertIn(key, s)
        f = json.loads(finished[0]["detail"])
        for key in ("task_id", "attempt_id", "generation", "role",
                    "duration_s", "verdict", "outcome", "usage"):
            self.assertIn(key, f)

    def test_alerts_deduplicate_per_identity_severity(self):
        self.store.emit_alert("heartbeat", "w1", "high", detail="a")
        dup = self.store.emit_alert("heartbeat", "w1", "high",
                                    detail="b")
        self.assertTrue(dup["deduplicated"])
        self.store.emit_alert("heartbeat", "w1", "medium")
        self.store.emit_alert("budget", "w1", "high")
        rows = self.store.alert_rows()
        self.assertEqual(len(rows), 3)
        # dedup keeps the first detail — no silent overwrite
        first = [r for r in rows
                 if r["kind"] == "heartbeat" and r["severity"] == "high"]
        self.assertEqual(first[0]["detail"], "a")


# ---------------------------------------------------------------------------
# #100 — declared gates before the lane's stages
# ---------------------------------------------------------------------------

def gated_effective(gates_yaml):
    """The reference manifest at schema 2 with ``gates_yaml`` under
    ``flow.gates``."""
    text = MANIFEST.read_text(encoding="utf-8")
    text = text.replace("factory_kit: 1", "factory_kit: 2", 1)
    return schema.load_manifest(text + "\nflow:\n  gates:\n" + gates_yaml)


#: A labels gate before implement (context-bound: no plan stage needed).
IMPLEMENT_GATE = """\
    design-needed:
      labels: [needs-design]
      before: implement
      require: [luongnv89]
"""

#: A labels gate before the review session (head-bound).
REVIEW_GATE = """\
    second-look:
      labels: [factory-kit]
      before: review
      require: [luongnv89]
"""

HEAD = "c0ffee" * 6 + "c0ff"


class GatedLaneFixture(LaneFixture):
    """The lane fixture over a gated schema-2 manifest."""

    GATES = IMPLEMENT_GATE

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.eff = gated_effective(self.GATES)
        self.repo_id = self.eff["identity"]["repo_id"]
        self.clock = [time.time()]
        self.registrations = registration.RegistrationStore(
            Path(self.tmp.name) / "registration.json")
        self.registrations.register(
            self.eff, readiness=READY,
            supported_versions=VERSIONS + ["manifest/2"])
        self.store = durable.IntakeStore(Path(self.tmp.name) / "in.db")
        self.service = service.IntakeService(
            self.store, self.registrations, {self.repo_id: self.eff},
            signing_secret="s", opt_in_label="factory-kit")
        self.worker = ScriptedWorker()

    def _labels(self, by_issue, head=None):
        """A ``gate_inputs`` seam that knows each issue's labels (and a
        head at the review boundary), as the driver installs."""
        from factory_kit.policy.gates import GateFacts

        def inputs(work, stages, workspace=None):
            out = {"facts": GateFacts(labels=by_issue.get(work["issue"],
                                                          []))}
            if "review" in stages and head is not None:
                out["head_sha"] = head
            return out
        return inputs

    def _gate_rows(self, work_key):
        return self.store.gate_request_rows(work_key)

    def _gate_required(self, work_key):
        return [e for e in self.store.event_rows("gate_required")
                if e["work_key"] == work_key]

    def _decide(self, lane, request_id, verdict="approve"):
        return lane.gates.decide_operator(
            request_id=request_id, github_login="luongnv89",
            verified_login="luongnv89", verdict=verdict, host="t")


class TestGateBeforeImplement(GatedLaneFixture):
    """Parent AC3, lane side: a gate before implement holds the work
    before the lane is acquired; no worker session starts."""

    def test_unknown_labels_hold_the_dispatch(self):
        # No seam: the labels are unknown, so the labels gate applies.
        work_key = self._accept(42)
        lane = self._lane()
        report = lane.tick()
        self.assertEqual(report["dispatched"], [])
        self.assertEqual([g["work_key"] for g in report["gated"]],
                         [work_key])
        self.assertEqual(self.worker.started, [])
        self.assertEqual(self._attempts(work_key), [])
        self.assertIsNone((self.store.lane("main") or {})
                          .get("occupied_work"))
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "pending")
        queued = self.store.queue_entry(work_key)
        self.assertEqual(queued["state"], "awaiting-gate")
        self.assertEqual(queued["reason"], "gate:lane:implement")
        [gate] = self._gate_rows(work_key)
        self.assertEqual(gate["binding"], "context")
        self.assertEqual(gate["before_stage"], "implement")
        self.assertEqual(gate["state"], "awaiting")
        self.assertNotIn(work_key,
                         [w["work_key"] for w in lane.eligible_work()])

        # A second pass mints nothing and starts nothing.
        lane.tick()
        self.assertEqual(self.worker.started, [])
        self.assertEqual(len(self._gate_required(work_key)), 1)

        # Approved: re-admitted, the grant is spent, the lane runs.
        self._decide(lane, gate["request_id"])
        self.assertIn(work_key,
                      [w["work_key"] for w in lane.eligible_work()])
        report = lane.tick()
        self.assertEqual(report["dispatched"], [work_key])
        self.assertEqual(
            self.store.get_gate_request(gate["request_id"])["state"],
            "consumed")
        self.assertEqual([c.role for c in self.worker.started],
                         ["implementation", "review"])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertEqual(len(self._gate_required(work_key)), 1)

    def test_labels_that_do_not_match_dispatch_normally(self):
        work_key = self._accept(42)
        lane = self._lane()
        lane.gate_inputs = self._labels({42: ["factory-kit"]})
        report = lane.tick()
        self.assertEqual(report["dispatched"], [work_key])
        self.assertEqual(self._gate_rows(work_key), [])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")

    def test_a_held_work_does_not_block_the_next(self):
        held = self._accept(42)
        free = self._accept(43)
        lane = self._lane()
        lane.gate_inputs = self._labels({42: ["needs-design"],
                                         43: ["factory-kit"]})
        report = lane.tick()
        self.assertEqual(report["dispatched"], [free])
        self.assertEqual([g["work_key"] for g in report["gated"]],
                         [held])
        self.assertEqual(self._attempts(held), [])
        self.assertEqual(self.store.queue_entry(held)["state"],
                         "awaiting-gate")

    def test_a_rejected_gate_parks_without_an_attempt(self):
        work_key = self._accept(42)
        lane = self._lane()
        lane.tick()
        [gate] = self._gate_rows(work_key)
        self._decide(lane, gate["request_id"], "reject")
        report = lane.tick()
        self.assertEqual([p["work_key"] for p in report["parked"]],
                         [work_key])
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"],
                         "gate-rejected:design-needed")
        self.assertEqual(self.worker.started, [])
        self.assertEqual(self._attempts(work_key), [])

    def test_the_occupied_lane_rewrite_keeps_the_hold(self):
        work_key = self._accept(42)
        lane = self._lane()
        lane.tick()
        [gate] = self._gate_rows(work_key)
        self._decide(lane, gate["request_id"])
        other = self._accept(43)
        self.store.acquire_lane(other,
                                self.store.get_work(other)["task_id"])
        report = lane.tick()
        self.assertEqual(report["outcome"], "occupied")
        # Re-admitted but the lane is busy: the hold row is kept for
        # the next pass, never rewritten to a plain queue entry.
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "awaiting-gate")
        self.assertEqual(self.store.queue_entry(other)["state"], "queued")


class TestGateBeforeReviewSession(GatedLaneFixture):
    """A gate before review holds at the session boundary: the
    implementation ran, the review session does not start until the
    gate is decided, and then it resumes at review."""

    GATES = REVIEW_GATE

    def test_review_session_waits_for_the_gate(self):
        work_key = self._accept(42)
        lane = self._lane()
        lane.gate_inputs = self._labels({42: ["factory-kit"]}, head=HEAD)
        report = lane.tick()
        self.assertEqual(report["dispatched"], [work_key])
        self.assertEqual([c.role for c in self.worker.started],
                         ["implementation"])
        queued = self.store.queue_entry(work_key)
        self.assertEqual(queued["state"], "awaiting-gate")
        self.assertEqual(queued["reason"], "gate:lane:review")
        self.assertEqual(self.store.get_work(work_key)["state"], "active")
        self.assertIsNone((self.store.lane("main") or {})
                          .get("occupied_work"))
        [gate] = self._gate_rows(work_key)
        self.assertEqual(gate["binding"], "head")
        self.assertEqual(gate["head_sha"], HEAD)

        lane.tick()
        self.assertEqual([c.role for c in self.worker.started],
                         ["implementation"])

        self._decide(lane, gate["request_id"])
        lane.tick()
        self.assertEqual([c.role for c in self.worker.started],
                         ["implementation", "review"])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertEqual(
            self.store.get_gate_request(gate["request_id"])["state"],
            "consumed")

    def test_without_a_head_the_review_gate_parks(self):
        # Fail closed: a head-bound gate cannot be minted without one.
        work_key = self._accept(42)
        lane = self._lane()
        lane.tick()
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"],
                         "gate-denied:second-look:head-required")
        self.assertEqual([c.role for c in self.worker.started],
                         ["implementation"])


# ---------------------------------------------------------------------------
# #107 — the plan stage: one plan attempt and one plan comment before the
# first implementation attempt
# ---------------------------------------------------------------------------

def plan_effective(stage_yaml="      enabled: true\n      role: implementation\n",
                   limits=None):
    """The reference manifest at schema 2 with the plan stage enabled."""
    text = MANIFEST.read_text(encoding="utf-8")
    text = text.replace("factory_kit: 1", "factory_kit: 2", 1)
    eff = schema.load_manifest(
        text + "\nflow:\n  stages:\n    plan:\n" + stage_yaml)
    if limits:
        eff["limits"].update(limits)
    return eff


def plan_metadata(files=("src/a.py", "tests/test_a.py"), summary="Do A"):
    return {"plan": {
        "files": list(files),
        "tasks": [{"id": "T1", "summary": summary,
                   "criteria": ["A1"]}],
        "tests": ["a unit test for A"],
        "risks": ["none beyond A"]}}


class PlanLaneFixture(LaneFixture):
    """The lane over a plan-enabled manifest, with the production plan
    binding reader over a scripted issue source and a scripted remote."""

    LIMITS = ()          # (key, value) pairs over the manifest's limits

    def setUp(self):
        from factory_kit.publication.remote import ScriptedRemote
        from factory_kit.recovery.poller import ScriptedIssueSource

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.eff = plan_effective(limits=dict(self.LIMITS))
        self.repo_id = self.eff["identity"]["repo_id"]
        self.clock = [time.time()]
        self.registrations = registration.RegistrationStore(
            Path(self.tmp.name) / "registration.json")
        self.registrations.register(
            self.eff, readiness=READY,
            supported_versions=VERSIONS + ["manifest/2"])
        self.store = durable.IntakeStore(Path(self.tmp.name) / "in.db")
        self.service = service.IntakeService(
            self.store, self.registrations, {self.repo_id: self.eff},
            signing_secret="s", opt_in_label="factory-kit")
        self.worker = ScriptedWorker()
        self.issues = ScriptedIssueSource(
            self.repo_id, "luongnv89/money-mind", issues={
                42: {"title": "t", "body": BODY,
                     "labels": ["factory-kit"]}})
        self.remote = ScriptedRemote(self.repo_id, "luongnv89/money-mind")

    def _plan_lane(self, **kw):
        from factory_kit.run.driver import _plan_binding_reader
        lane = self._lane(remote=self.remote, **kw)
        lane.plan_binding = _plan_binding_reader(self.issues, self.service)
        return lane

    def _edit(self, issue, body, delivery):
        """An issue edit observed by intake (the reconcile channel)."""
        self.issues.issues[issue]["body"] = body
        env = {"delivery_id": delivery, "channel": "reconciliation",
               "repo_id": self.repo_id,
               "repository": "luongnv89/money-mind", "issue": issue,
               "action": "reconcile", "sender": "luongnv89",
               "labels": ["factory-kit"], "issue_title": "t",
               "issue_body": body, "issue_revision": delivery}
        return self.service.deliver(env)

    def _comments(self, issue=42):
        return self.remote.issue_comments.get(issue, [])

    def _roles(self):
        return [c.role for c in self.worker.started]


class TestPlanStageOrder(PlanLaneFixture):
    """AC1 — one plan record and one plan comment before the first
    implementation session; a second dispatch re-plans nothing."""

    def test_plan_record_and_comment_precede_first_implementation(self):
        work_key = self._accept(42)
        seen = {}

        def implementation(ctx):
            # The plan record and its comment exist before the first
            # implementation session starts.
            live = self.store.live_plan(work_key)
            seen["live"] = live
            seen["comments"] = [dict(c) for c in self._comments()]
            seen["impl_plan"] = ctx.plan
            return WorkerResult(verdict="completed")

        def review(ctx):
            seen["review_plan"] = ctx.plan
            return WorkerResult(verdict="completed")

        self.worker.script = {
            "plan": WorkerResult(verdict="completed",
                                 metadata=plan_metadata()),
            "implementation": implementation, "review": review}
        report = self._plan_lane().tick()
        self.assertEqual(report["outcome"], "idle")
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review"])
        live = seen["live"]
        self.assertIsNotNone(live)
        self.assertEqual(live["files"], ["src/a.py", "tests/test_a.py"])
        self.assertEqual(len(live["plan_digest"]), 64)
        self.assertEqual(live["binding_fingerprint"],
                         self.service.plan_binding({
                             "issue_title": "t", "issue_body": BODY,
                             "labels": ["factory-kit"]}))
        self.assertEqual(len(seen["comments"]), 1)
        comment = seen["comments"][0]
        self.assertEqual(live["comment_id"], comment["id"])
        self.assertTrue(comment["body"].startswith(
            "<!-- factory-kit:plan v1 -->\n"))
        self.assertIn(live["plan_digest"], comment["body"])
        # Both briefs carry the live plan's typed mapping.
        self.assertEqual(seen["impl_plan"], live["plan"])
        self.assertEqual(seen["review_plan"], live["plan"])
        # Plan attempts have their own ids; implementation numbering is
        # unchanged by them.
        self.assertEqual(
            [r["attempt_id"].rsplit("-", 1)[1]
             for r in self._attempts(work_key)], ["p01", "a01", "a02"])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        upserted = self.store.event_rows("plan_comment_upserted")
        self.assertEqual(len(upserted), 1)
        self.assertEqual(json.loads(upserted[0]["detail"])["outcome"],
                         "created")

    def test_second_dispatch_does_not_replan_or_comment_again(self):
        work_key = self._accept(42)

        def plan(ctx):
            # A pause requested while the plan session runs takes effect
            # at the next stage boundary: the work returns to pending
            # after the plan, so a second dispatch really happens.
            self.store.set_pause(work_key, "requested")
            return WorkerResult(verdict="completed",
                                metadata=plan_metadata())

        self.worker.script = {"plan": plan}
        lane = self._plan_lane()
        report = lane.tick()
        self.assertEqual(report["paused"][0]["work_key"], work_key)
        self.assertEqual(self._roles(), ["plan"])
        plan_id = self.store.live_plan(work_key)["plan_id"]
        # An unchanged observation keeps the plan: the lane recorded it
        # under the binding intake computes.
        self.assertEqual(self._edit(42, BODY, "d-same")["outcome"],
                         "reconciled")
        self.assertEqual(self.store.live_plan(work_key)["plan_id"],
                         plan_id)
        calls = len(self.remote.calls)
        self.store.set_pause(work_key, "resumed")
        lane.tick()
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review"])
        self.assertEqual(len(self._comments()), 1)
        self.assertEqual(len(self.remote.calls), calls)
        self.assertEqual(len(self.store.plan_rows(work_key)), 1)
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")

    def test_issue_edit_replans_and_updates_the_same_comment(self):
        """AC2 — an edit invalidates the plan; the next dispatch plans
        again and edits the one plan comment in place."""
        work_key = self._accept(42)
        plans = [plan_metadata(summary="First plan"),
                 plan_metadata(files=("src/b.py",),
                               summary="Second plan")]

        def plan(ctx):
            if len(self._attempts(work_key, "plan")) == 1:
                self.store.set_pause(work_key, "requested")
            return WorkerResult(verdict="completed",
                                metadata=plans[len([
                                    c for c in self.worker.started
                                    if c.role == "plan"]) - 1])

        self.worker.script = {"plan": plan}
        lane = self._plan_lane()
        lane.tick()
        first = self.store.live_plan(work_key)
        comment_id = first["comment_id"]
        edited = BODY + "\nEdited.\n"
        self._edit(42, edited, "d-edit")
        self.assertIsNone(self.store.live_plan(work_key))
        self.store.set_pause(work_key, "resumed")
        lane.tick()
        second = self.store.live_plan(work_key)
        self.assertNotEqual(second["plan_id"], first["plan_id"])
        self.assertEqual(second["files"], ["src/b.py"])
        self.assertEqual(second["comment_id"], comment_id)
        comments = self._comments()
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0]["id"], comment_id)
        self.assertIn("Second plan", comments[0]["body"])
        self.assertIn(second["plan_digest"], comments[0]["body"])
        self.assertEqual(
            [json.loads(e["detail"])["outcome"] for e in
             self.store.event_rows("plan_comment_upserted")],
            ["created", "updated"])
        self.assertEqual(
            [r["attempt_id"].rsplit("-", 1)[1]
             for r in self._attempts(work_key)],
            ["p01", "p02", "a01", "a02"])


class TestPlanStageCrashWindow(PlanLaneFixture):
    """A finished plan attempt keeps the zero-attempt crash window: work
    activated after its plan but before the implementation claim is
    still eligible, and the re-dispatch does not plan again."""

    def test_crash_after_plan_redispatches_without_replanning(self):
        work_key = self._accept(42)

        def plan(ctx):
            self.store.set_pause(work_key, "requested")
            return WorkerResult(verdict="completed",
                                metadata=plan_metadata())

        self.worker.script = {"plan": plan}
        lane = self._plan_lane()
        lane.tick()
        self.store.set_pause(work_key, "resumed")
        # The crash window: activated, no implementation claim yet.
        self.store.set_work_state(work_key, "active")
        self.assertIn(work_key,
                      [w["work_key"] for w in lane.eligible_work()])
        lane.tick()
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review"])
        self.assertTrue(self._attempts(work_key, "implementation")[0]
                        ["attempt_id"].endswith("-a01"))


class TestPlanStageBudget(PlanLaneFixture):
    """AC4 — a plan attempt spends no implementation attempt."""

    LIMITS = (("implementation_attempts", 1),)

    def test_plan_attempt_does_not_spend_implementation_budget(self):
        work_key = self._accept(42)
        self.worker.script = {"plan": WorkerResult(
            verdict="completed", metadata=plan_metadata())}
        self._plan_lane().tick()
        # One implementation attempt allowed, and it still ran: the plan
        # attempt before it did not count.
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review"])
        self.assertEqual(len(self._attempts(work_key, "implementation")),
                         1)
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")


class TestPlanStageFailures(PlanLaneFixture):
    """AC4 — a planning failure parks with an enumerated reason and no
    implementation starts; remote trouble holds without re-planning."""

    def _assert_parked(self, work_key, reason):
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"], reason)
        self.assertEqual(self._attempts(work_key, "implementation"), [])
        self.assertEqual(self._comments(), [])
        self.assertIsNone(self.store.live_plan(work_key))

    def test_failed_blocked_and_invalid_plans_park(self):
        cases = [
            (WorkerResult(verdict="failed"), "plan-failed"),
            (WorkerResult(verdict="blocked", detail="cannot plan"),
             "plan-blocked"),
            (WorkerResult(verdict="completed", metadata={}),
             "plan-invalid:missing-section"),
            (WorkerResult(verdict="completed", metadata={"plan": {
                "files": ["/etc/passwd"], "tasks": [], "tests": [],
                "risks": []}}), "plan-invalid:bad-path"),
        ]
        for issue, (result, reason) in enumerate(cases, start=1):
            with self.subTest(reason=reason):
                self.issues.issues[issue] = {
                    "title": "t", "body": BODY, "labels": ["factory-kit"]}
                work_key = self._accept(issue)
                self.worker.script = {"plan": result}
                self.worker.started.clear()
                self._plan_lane().tick()
                self._assert_parked(work_key, reason)
                self.assertEqual(self._roles(), ["plan"])

    def test_worker_start_failure_parks_with_enumerated_reason(self):
        work_key = self._accept(42)

        class Refusing(ScriptedWorker):
            def start(self, ctx):
                if ctx.role == "plan":
                    raise WorkerError("profile missing: secret text")
                return super().start(ctx)

        self.worker = Refusing()
        self._plan_lane().tick()
        self._assert_parked(work_key, "plan-failed")

    def test_enabled_without_remote_or_binding_parks_unavailable(self):
        work_key = self._accept(42)
        self._lane().tick()               # no remote, no binding seam
        self._assert_parked(work_key, "plan-unavailable")
        self.assertEqual(self._roles(), [])

    def test_comment_failure_holds_then_posts_without_replanning(self):
        work_key = self._accept(42)
        self.worker.script = {"plan": WorkerResult(
            verdict="completed", metadata=plan_metadata())}
        self.remote.faults["comment-create"] = "raise"
        lane = self._plan_lane()
        report = lane.tick()
        self.assertEqual(report["held"],
                         [{"work_key": work_key,
                           "reason": "plan-comment-pending"}])
        self.assertEqual(self._roles(), ["plan"])
        self.assertEqual(self.store.get_work(work_key)["state"],
                         "pending")
        self.assertEqual(self.store.queue_entry(work_key)["reason"],
                         "plan-comment-pending")
        self.assertIsNone(self.store.live_plan(work_key)["comment_id"])
        del self.remote.faults["comment-create"]
        lane.tick()
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review"])
        self.assertEqual(len(self._comments()), 1)
        self.assertEqual(self.store.live_plan(work_key)["comment_id"],
                         self._comments()[0]["id"])

    def test_unreadable_issue_holds_before_any_attempt(self):
        work_key = self._accept(42)
        self.issues.faults["observe"] = "down"
        report = self._plan_lane().tick()
        self.assertEqual(report["held"][0]["reason"],
                         "plan-binding-pending")
        self.assertEqual(self._roles(), [])
        self.assertEqual(self.store.get_work(work_key)["state"],
                         "pending")


class TestPlanStageDisabled(LaneFixture):
    """AC5 — the default flow runs no plan attempt and touches neither
    the remote nor the binding seam."""

    def test_default_flow_has_no_plan_attempt_or_comment(self):
        from factory_kit.publication.remote import ScriptedRemote

        work_key = self._accept(42)
        remote = ScriptedRemote(self.repo_id, "luongnv89/money-mind")
        lane = self._lane(remote=remote)

        def binding(work):
            raise AssertionError("binding read with the stage off")

        lane.plan_binding = binding
        lane.tick()
        self.assertEqual([c.role for c in self.worker.started],
                         ["implementation", "review"])
        self.assertEqual(remote.calls, [])
        self.assertEqual(self.store.plan_rows(work_key), [])
        self.assertTrue(self._attempts(work_key)[0]["attempt_id"]
                        .endswith("-a01"))


class TestPlanStageStatus(PlanLaneFixture):
    """``run status`` places work whose plan attempt is open under the
    ``plan`` stage."""

    def test_open_plan_attempt_shows_under_plan(self):
        from factory_kit.diagnostics import views

        work_key = self._accept(42)
        seen = {}

        def plan(ctx):
            view = views.stage_view(self.store, self.eff, now=self._now())
            groups = {g["stage"]: g["items"] for g in view["stages"]}
            seen["plan"] = [i["work_key"] for i in groups.get("plan", [])]
            return WorkerResult(verdict="completed",
                                metadata=plan_metadata())

        self.worker.script = {"plan": plan}
        self._plan_lane().tick()
        self.assertEqual(seen["plan"], [work_key])


class TestPlanStageResumes(PlanLaneFixture):
    """The plan stage across stage boundaries: a steer re-plans before
    the replacement implements, a review resume still briefs the live
    plan, and a stage turned off mid-pause is not run."""

    def test_steer_after_the_plan_replans_before_implementation(self):
        from factory_kit.control import steering

        work_key = self._accept(42)
        seen = {}

        def plan(ctx):
            if len(self._attempts(work_key, "plan")) == 1:
                work = self.store.get_work(work_key)
                with self.store.transact() as tx:
                    self.store.record_steer(
                        "steer-plan-1", command_id="c-plan-1",
                        work_key=work_key,
                        authority_key=work["authority_key"],
                        repo_id=self.repo_id, issue=42, generation=1,
                        revision=1, criteria="- [ ] A1. it works better",
                        criteria_fingerprint=steering.criteria_fingerprint(
                            "- [ ] A1. it works better"),
                        actor_ref="telegram:1", seq=tx.next_seq(),
                        received_at="2026-10-05T00:00:00Z")
            return WorkerResult(verdict="completed",
                                metadata=plan_metadata())

        def implementation(ctx):
            seen["plan"] = ctx.plan
            seen["live"] = self.store.live_plan(work_key)
            return WorkerResult(verdict="completed")

        self.worker.script = {"plan": plan,
                              "implementation": implementation}
        self._plan_lane().tick()
        self.assertEqual(self.store.get_steer("steer-plan-1")["state"],
                         "applied")
        self.assertEqual(self._roles(),
                         ["plan", "plan", "implementation", "review"])
        rows = self.store.plan_rows(work_key)
        self.assertEqual([r["state"] for r in rows],
                         ["invalidated", "recorded"])
        self.assertEqual(rows[0]["reason"], "steered")
        self.assertEqual(seen["live"]["plan_id"], rows[1]["plan_id"])
        self.assertEqual(seen["plan"], rows[1]["plan"])
        # One comment, kept in place; the replacement's attempt ids.
        self.assertEqual(len(self._comments()), 1)
        self.assertEqual(rows[1]["comment_id"], rows[0]["comment_id"])
        self.assertEqual(
            [r["attempt_id"].rsplit("-", 1)[1]
             for r in self._attempts(work_key)],
            ["p01", "p02", "a01", "a02"])

    def test_review_resume_still_briefs_the_live_plan(self):
        work_key = self._accept(42)
        seen = {}

        def implementation(ctx):
            # Paused after implementation: the next dispatch resumes at
            # the review stage, past the plan stage.
            self.store.set_pause(work_key, "requested")
            return WorkerResult(verdict="completed")

        def review(ctx):
            seen["plan"] = ctx.plan
            return WorkerResult(verdict="completed")

        self.worker.script = {
            "plan": WorkerResult(verdict="completed",
                                 metadata=plan_metadata()),
            "implementation": implementation, "review": review}
        lane = self._plan_lane()
        lane.tick()
        self.assertEqual(self.store.pause_info(work_key)["paused_stage"],
                         "review")
        self.store.set_pause(work_key, "resumed")
        lane.tick()
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review"])
        self.assertEqual(seen["plan"],
                         self.store.live_plan(work_key)["plan"])

    def test_pause_at_plan_resumes_at_implementation_once_disabled(self):
        work_key = self._accept(42)
        self.store.set_pause(work_key, "resumed", stage="plan")
        default = effective()
        lane = self._lane(remote=self.remote,
                          eff=dict(self.eff, flow=default.get("flow")))
        lane.tick()
        self.assertEqual(self._roles(), ["implementation", "review"])
        self.assertEqual(self.store.plan_rows(work_key), [])
        self.assertEqual(self.remote.calls, [])

    def test_comment_upsert_without_an_id_holds(self):
        work_key = self._accept(42)
        self.worker.script = {"plan": WorkerResult(
            verdict="completed", metadata=plan_metadata())}
        self.remote.upsert_issue_comment = \
            lambda *a, **k: {"outcome": "created"}
        report = self._plan_lane().tick()
        self.assertEqual(report["held"][0]["reason"],
                         "plan-comment-pending")
        self.assertEqual(self._roles(), ["plan"])
        self.assertIsNone(self.store.live_plan(work_key)["comment_id"])


class TestPlanStageRestart(PlanLaneFixture):
    """A restart between a finished plan attempt and the implementation
    claim re-queues the work (the zero-attempt window), and the next
    dispatch plans nothing again."""

    def test_restart_after_plan_requeues_and_does_not_replan(self):
        from factory_kit.recovery.service import RecoveryService

        work_key = self._accept(42)

        def plan(ctx):
            self.store.set_pause(work_key, "requested")
            return WorkerResult(verdict="completed",
                                metadata=plan_metadata())

        self.worker.script = {"plan": plan}
        lane = self._plan_lane()
        lane.tick()
        self.store.set_pause(work_key, "resumed")
        # The crash: activated for the implementation, never claimed.
        self.store.set_work_state(work_key, "active")
        recovery = RecoveryService(
            self.store, self.registrations, {self.repo_id: self.eff},
            intake=self.service, lane=lane, now=self._now)
        recovery.recover()
        self.assertEqual(self.store.get_work(work_key)["state"],
                         "active")
        self.assertEqual(self.store.queue_entry(work_key)["reason"],
                         "restart-recovered")
        lane.tick()
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review"])
        self.assertEqual(len(self.store.plan_rows(work_key)), 1)


class TestPlanStagePreflight(unittest.TestCase):
    """The pre-dispatch gate checks the model of the role the plan stage
    binds (#107), as it does the required roles'."""

    def test_planning_role_model_is_checked(self):
        from factory_kit.execution.preflight import dispatch_gate

        eff = plan_effective()
        eff["flow"]["stages"]["plan"]["role"] = "planning"
        eff["runtime"]["roles"]["planning"] = {
            "model": "other-provider/plan-model"}
        gate = dispatch_gate(eff, readings=READINGS)
        self.assertFalse(gate["dispatchable"])
        self.assertIn("role planning", " ".join(
            b["detail"] for b in gate["blockers"]))
        eff["runtime"]["roles"]["planning"] = {
            "model": "openai-codex/gpt-6-luna"}
        gate = dispatch_gate(eff, readings=READINGS)
        self.assertTrue(gate["dispatchable"], gate["blockers"])


if __name__ == "__main__":
    unittest.main()
