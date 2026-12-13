#!/usr/bin/env python3
"""Local diagnostic summaries + redacted exports (issue #14 / Task 2.9,
PRD §7.1–§7.2, F07).

Acceptance mapping:

- A1 — the status projection carries task/attempt/generation, an
  explicit outcome or blocker, the current relevant revision, PR/
  check/review references, elapsed active-worker time and remaining
  limits.
- A4 — the diagnostic report counts completed/blocked/failed/canceled
  with rates, installation attempts and baseline/intervention minutes;
  no generated-code-volume proxy, no telemetry service.
- A5 — the default export carries no detail payloads at all; the
  explicit expanded export still redacts a credential canary; Telegram
  summaries link evidence instead of embedding content.
- A6 — aggregate properties hold no bodies/code/usernames/tokens/chat
  text; raw numeric actor IDs stay restricted references; the pilot
  export exists only against recorded participant agreement.
- A7 — exports carry schema version + fixture identity; seeded
  corrections keep their superseded rows truthful.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.diagnostics import report  # noqa: E402
from factory_kit.durable import store as durable  # noqa: E402
from factory_kit.events import schema  # noqa: E402

#: A credential canary — assembled so the *literal* in this file does
#: not match the secret pattern itself (the pre-commit gate scans
#: source), while the runtime value does.
CANARY = "ghp_" + "a1" * 20
BODY = "private issue body text — credentials inside: " + CANARY


class ReportFixture(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = durable.IntakeStore(Path(self.tmp.name) / "i.db")

    def _work(self, issue, generation=1, state="active"):
        key = durable.work_key_for("gh:R_1", issue, generation)
        self.store.insert_work(
            key, "gh:R_1", "R_1", issue, generation, f"task-{issue}",
            "pending", "fp", f"rev-{issue}", "{}", "cfgd", "pold")
        if state != "pending":
            self.store.set_work_state(key, state)
        return key

    def _attempt(self, work_key, attempt_id, role="implementation",
                 session_id="sess", outcome="completed",
                 active_seconds=120.0, usage=None, limits=None):
        self.store.begin_execution_attempt(
            work_key, attempt_id=attempt_id, role=role,
            task_id="task-x", generation=1, session_id=session_id,
            runtime="hermes", model="gpt-6-luna", skills="{}",
            config_digest="cfgd", policy_digest="pold",
            workspace="/tmp/ws",
            limits=json.dumps(
                limits or {"implementation_attempts": 2,
                           "active_worker_seconds": 3600.0,
                           "wall_seconds": 86400.0}),
            now_epoch=1000.0)
        self.store.finish_execution_attempt(
            attempt_id, verdict="completed", outcome=outcome,
            active_seconds=active_seconds, usage=usage,
            duration_s=130.0)


# ---------------------------------------------------------------------------
# A1 — terminal/waiting status projection
# ---------------------------------------------------------------------------

class TestWorkStatus(ReportFixture):

    def test_terminal_status_fields(self):
        key = self._work(42)
        self._attempt(key, "att-impl", role="implementation",
                      session_id="impl-1",
                      usage={"tokens": {"count": 700}})
        self._attempt(key, "att-rev", role="review",
                      session_id="rev-1")
        self.store.record_review(
            "rev-1", work_key=key, attempt_id="att-rev",
            session_id="rev-1", verdict="approved", sha="abc123")
        self.store.link_pr(key, "17")
        with self.store.transact() as tx:
            tx.record_evidence(
                "ev-1", work_key=key, seq=tx.next_seq(),
                pr_number="17", pr_url="https://example.test/pr/17",
                head_sha="abc123", base_name="main", base_sha="def456",
                checks=[{"name": "ci", "id": 9, "conclusion": "success",
                         "details_url": "https://ci/9"}],
                review_id="rev-1", review_session="rev-1",
                contract_digest="cd", status="verified",
                reason="verified")
        self.store.set_work_state(key, "completed")

        st = report.work_status(self.store, key, now=2000.0)
        self.assertEqual(st["status"], "completed")
        self.assertEqual(st["task_id"], "task-42")
        self.assertEqual(st["issue"], 42)
        self.assertEqual(st["generation"], 1)
        self.assertEqual(st["outcome"], "completed")
        self.assertEqual(st["revision"], "abc123")
        self.assertEqual(st["pr"]["number"], "17")
        self.assertEqual(st["checks"][0]["name"], "ci")
        self.assertEqual(st["review"]["verdict"], "approved")
        self.assertEqual(
            st["active_worker_seconds"]["measured"], 240.0)
        self.assertEqual(
            st["limits"]["implementation_attempts"]["used"], 1)
        self.assertEqual(
            st["limits"]["implementation_attempts"]["remaining"], 1)
        self.assertEqual(
            st["limits"]["active_worker_seconds"]["measured"], 240.0)
        self.assertEqual(st["evidence"]["status"], "verified")

    def test_waiting_status_shows_blocker(self):
        key = self._work(43)                    # state: active
        with self.store.transact() as tx:
            tx.enqueue_work(key, tx.next_seq(), state="queued",
                            reason="lane-occupied:gh:R_1#99:g1")
        st = report.work_status(self.store, key, now=2000.0)
        self.assertEqual(st["blocker"], "lane-occupied:gh:R_1#99:g1")
        self.assertEqual(st["outcome"], "active")

    def test_blocked_work_reports_reason(self):
        key = self._work(44, state="pending")
        self.store.park_work(key, "opt-in-revoked")
        st = report.work_status(self.store, key, now=2000.0)
        self.assertEqual(st["blocker"], "opt-in-revoked")
        self.assertEqual(st["status"], "parked")

    def test_unknown_work_is_denied(self):
        st = report.work_status(self.store, "nope")
        self.assertEqual(st["status"], "unknown")
        self.assertEqual(st["reason"], "unknown-work")


# ---------------------------------------------------------------------------
# A4 — the diagnostic report
# ---------------------------------------------------------------------------

class TestDiagnosticReport(ReportFixture):

    def _seed_outcomes(self):
        done = self._work(1, state="active")
        self._attempt(done, "a-done")
        self.store.set_work_state(done, "completed")
        blocked = self._work(2, state="active")
        self._attempt(blocked, "a-blocked", outcome="failed")
        self.store.set_work_state(blocked, "blocked",
                                  reason="attempt-failed")
        failed = self._work(3, state="active")
        self._attempt(failed, "a-failed", outcome="failed")
        canceled = self._work(4, state="active")
        self.store.fence_work(canceled, "cancel", 1)
        self.store.set_work_state(canceled, "canceled",
                                  reason="operator-cancel")
        self._work(5, state="pending")          # in flight

    def test_counts_and_rates(self):
        self._seed_outcomes()
        rep = report.diagnostic_report(self.store)
        self.assertEqual(rep["outcomes"]["completed"], 1)
        self.assertEqual(rep["outcomes"]["blocked"], 1)
        self.assertEqual(rep["outcomes"]["failed"], 1)
        self.assertEqual(rep["outcomes"]["canceled"], 1)
        self.assertEqual(rep["outcomes"]["in_progress"], 1)
        self.assertEqual(rep["work"]["total"], 5)
        self.assertAlmostEqual(rep["rates"]["completion_rate"], 0.2)
        self.assertAlmostEqual(rep["rates"]["terminal_rate"], 0.8)

    def test_effort_minutes_baseline_vs_intervention(self):
        key = self._work(6)
        self.store.record_operator_effort(
            key, actor_ref="telegram:1", active_minutes=30,
            category="baseline")
        self.store.record_operator_effort(
            key, actor_ref="telegram:1", active_minutes=12,
            category="investigation")
        self.store.record_operator_effort(
            key, actor_ref="telegram:1")        # unknown effort
        rep = report.diagnostic_report(self.store)
        self.assertEqual(rep["effort"]["baseline_minutes"], 30.0)
        self.assertEqual(rep["effort"]["intervention_minutes"], 12.0)
        self.assertEqual(rep["effort"]["unknown_records"], 1)
        self.assertEqual(rep["effort"]["records"], 3)

    def test_installation_attempts_and_durations(self):
        key = self._work(7)
        self._attempt(key, "a-1", usage={
            "tokens": {"count": 100},
            "queue_seconds": 5.0,
            "model_execution_seconds": 60.0})
        self._attempt(key, "a-2", usage=None)   # unknown usage
        rep = report.diagnostic_report(self.store)
        self.assertIsNone(rep["installation"]["attempts"])  # no setup
        dur = rep["usage"]["durations"]
        self.assertEqual(dur["queue_seconds"]["measured"], 5.0)
        self.assertEqual(dur["queue_seconds"]["unknown"], 1)
        self.assertEqual(dur["ci_wait_seconds"]["measured"], 0.0)
        self.assertEqual(dur["ci_wait_seconds"]["unknown"], 2)
        self.assertEqual(rep["usage"]["unknown_usage"], 1)

    def test_no_code_volume_metric(self):
        # A4 — the report measures outcomes/effort, never LOC produced.
        rep = report.diagnostic_report(self.store)
        for key in rep:
            self.assertNotIn("code", key.lower())
            self.assertNotIn("lines", key.lower())


# ---------------------------------------------------------------------------
# #159 — attempts, active seconds and tokens per merged PR
# ---------------------------------------------------------------------------

class TestPerMergedPR(ReportFixture):

    def _merged(self, key, request, state="merged", merged=1):
        with self.store.transact() as tx:
            tx.insert_merge_intent(
                f"mi-{request}", work_key=key, request_id=request,
                state=state, merged=merged)

    def _run(self, key, attempt_id, **kw):
        self._attempt(key, attempt_id, session_id=attempt_id, **kw)

    def _figures(self):
        return report.diagnostic_report(self.store)["per_merged_pr"]

    def test_zero_merged_prs_gives_none_not_zero(self):
        key = self._work(70, state="active")
        self._run(key, "z-1", usage={"tokens": 100})
        self.store.set_work_state(key, "completed")   # no merge intent
        pm = self._figures()
        self.assertEqual(pm["merged_prs"], 0)
        att = pm["attempts"]
        self.assertEqual(att["merged_prs"], 0)
        for ratio in ("implementation_per_merged_pr",
                      "review_per_merged_pr", "plan_per_merged_pr"):
            self.assertIsNone(att[ratio])
        for figure in ("active_seconds", "tokens"):
            self.assertIsNone(pm[figure]["measured"])
            self.assertIsNone(pm[figure]["per_merged_pr"])
            self.assertEqual(pm[figure]["merged_prs"], 0)
            self.assertEqual(pm[figure]["merged_prs_unknown"], 0)

    def test_all_measured(self):
        a = self._work(71, state="active")
        self._run(a, "m-a1", active_seconds=120.0,
                  usage={"tokens": [{"count": 1000, "provider": "p"}]})
        self._run(a, "m-a2", role="review", active_seconds=60.0,
                  usage={"tokens": 200})
        self._run(a, "m-a3", role="plan", active_seconds=30.0,
                  usage={"tokens": 50})
        b = self._work(72, state="active")
        self._run(b, "m-b1", active_seconds=300.0,
                  usage={"tokens": 500})
        self._merged(a, "req-a")
        self._merged(b, "req-b")
        pm = self._figures()
        self.assertEqual(pm["merged_prs"], 2)
        att = pm["attempts"]
        self.assertEqual((att["implementation"], att["review"],
                          att["plan"]), (2, 1, 1))
        self.assertEqual(att["implementation_per_merged_pr"], 1.0)
        self.assertEqual(att["review_per_merged_pr"], 0.5)
        self.assertEqual(att["plan_per_merged_pr"], 0.5)
        self.assertEqual(pm["active_seconds"], {
            "measured": 510.0, "merged_prs": 2,
            "merged_prs_unknown": 0, "per_merged_pr": 255.0})
        self.assertEqual(pm["tokens"], {
            "measured": 1750, "merged_prs": 2,
            "merged_prs_unknown": 0, "per_merged_pr": 875.0})

    def test_all_unknown_tokens_is_none_not_zero(self):
        """The live case: Hermes reports no usage, so every merged PR
        has measured seconds but unknown tokens."""
        for issue in (73, 74):
            key = self._work(issue, state="active")
            self._run(key, f"u-{issue}", active_seconds=100.0,
                      usage=None)
            self._merged(key, f"req-{issue}")
        pm = self._figures()
        self.assertEqual(pm["merged_prs"], 2)
        self.assertEqual(pm["tokens"], {
            "measured": None, "merged_prs": 0,
            "merged_prs_unknown": 2, "per_merged_pr": None})
        self.assertEqual(pm["active_seconds"]["per_merged_pr"], 100.0)
        self.assertEqual(pm["active_seconds"]["merged_prs"], 2)

    def test_mixed_divides_by_known_prs_only(self):
        known = self._work(75, state="active")
        self._run(known, "x-k1", active_seconds=200.0,
                  usage={"tokens": 1000})
        partial = self._work(76, state="active")
        self._run(partial, "x-p1", active_seconds=50.0,
                  usage={"tokens": 400})
        self._run(partial, "x-p2", role="review", active_seconds=None,
                  usage=None)
        billed_only = self._work(77, state="active")
        self._run(billed_only, "x-b1", active_seconds=10.0,
                  usage={"billed": {"amount": 0.3, "currency": "USD"}})
        empty = self._work(78, state="active")        # no attempts
        for key, req in ((known, "r75"), (partial, "r76"),
                         (billed_only, "r77"), (empty, "r78")):
            self._merged(key, req)
        pm = self._figures()
        self.assertEqual(pm["merged_prs"], 4)
        self.assertEqual(pm["attempts"]["implementation"], 3)
        self.assertEqual(pm["attempts"]["implementation_per_merged_pr"],
                         0.75)
        # Tokens: only the fully known PR counts — the partial PR's
        # 400 leaves the numerator with it.
        self.assertEqual(pm["tokens"], {
            "measured": 1000, "merged_prs": 1,
            "merged_prs_unknown": 3, "per_merged_pr": 1000.0})
        # Seconds: known for 75 and 77; 76 has an unmeasured review
        # and 78 has no attempt to measure.
        self.assertEqual(pm["active_seconds"], {
            "measured": 210.0, "merged_prs": 2,
            "merged_prs_unknown": 2, "per_merged_pr": 105.0})

    def test_partial_token_count_is_unknown(self):
        key = self._work(84, state="active")
        self._run(key, "p-1", usage={"tokens": [
            {"count": 1200, "provider": "a"}, {"provider": "b"}]})
        self._merged(key, "r84")
        pm = self._figures()
        self.assertEqual(pm["tokens"], {
            "measured": None, "merged_prs": 0,
            "merged_prs_unknown": 1, "per_merged_pr": None})

    def test_measured_zero_tokens_is_known(self):
        key = self._work(85, state="active")
        self._run(key, "zt-1", usage={"tokens": 0})
        self._merged(key, "r85")
        pm = self._figures()
        self.assertEqual(pm["tokens"], {
            "measured": 0, "merged_prs": 1,
            "merged_prs_unknown": 0, "per_merged_pr": 0.0})

    def test_only_remote_confirmed_merges_count(self):
        merged = self._work(79, state="active")
        self._run(merged, "c-1", usage={"tokens": 10})
        self._merged(merged, "r79")
        unconfirmed = self._work(80, state="active")
        self._run(unconfirmed, "c-2", usage={"tokens": 10})
        self._merged(unconfirmed, "r80", merged=0)
        refused = self._work(81, state="active")
        self._run(refused, "c-3", usage={"tokens": 10})
        self._merged(refused, "r81", state="not-merged", merged=0)
        recorded = self._work(82, state="active")
        self._run(recorded, "c-4", usage={"tokens": 10})
        self._merged(recorded, "r82", state="recorded", merged=None)
        pm = self._figures()
        self.assertEqual(pm["merged_prs"], 1)
        self.assertEqual(pm["attempts"]["implementation"], 1)
        self.assertEqual(pm["tokens"]["measured"], 10)

    def test_per_merged_pr_is_aggregate_safe(self):
        key = self._work(83, state="active")
        self._run(key, "s-1", usage={"tokens": 10})
        self._run(key, "s-2", role="review", usage=None)
        self._merged(key, "r83")
        self.store.record_participant_agreement(
            "pilot-export", actor_ref="telegram:123")
        out = report.pilot_export(self.store)
        pm = out["report"]["per_merged_pr"]
        self.assertTrue(schema.is_aggregate_safe(pm))
        self.assertEqual(schema.aggregate_properties(pm), pm)

        def leaves(value):
            if isinstance(value, dict):
                for v in value.values():
                    yield from leaves(v)
            else:
                yield value
        for leaf in leaves(pm):
            self.assertTrue(
                leaf is None or (isinstance(leaf, (int, float))
                                 and not isinstance(leaf, bool)), leaf)


class TestLaneScores(ReportFixture):
    """#160 — per-scorer pass rate with its denominator and the most
    frequent reason codes, over the lanes in a scored state."""

    def _lane(self, issue, *, state, impl=1, reviews=1, reason=None):
        key = self._work(issue, state="active")
        for i in range(max(impl, reviews)):
            if i < impl:
                self._attempt(key, f"impl-{issue}-{i}",
                              session_id=f"impl-{issue}-{i}")
            if i < reviews:
                self._attempt(key, f"rev-{issue}-{i}", role="review",
                              session_id=f"rev-{issue}-{i}")
        self.store.set_work_state(key, state, reason=reason)
        return key

    def test_no_scored_lane_gives_none_not_zero(self):
        self._lane(90, state="active")
        section = report.diagnostic_report(self.store)["scorers"]
        self.assertEqual(list(section),
                         ["efficiency", "scope-discipline", "test-signal"])
        for name, figures in section.items():
            with self.subTest(scorer=name):
                self.assertEqual(figures, {
                    "lanes": 0, "insufficient_evidence": 0,
                    "evaluated": 0, "passed": 0, "failed": 0,
                    "passing_score": 0.7, "pass_rate": None,
                    "top_reason_codes": []})

    def test_pass_rate_denominator_and_top_reason_codes(self):
        self._lane(91, state="completed")                    # efficient
        self._lane(92, state="parked", impl=2, reviews=2,
                   reason="attempts-exhausted")              # heavy
        self._lane(93, state="parked", impl=2, reviews=2,
                   reason="attempts-exhausted")              # heavy
        self._lane(94, state="canceled", impl=0, reviews=0)  # unknown
        self._lane(95, state="active", impl=2, reviews=2)    # not scored
        eff = report.diagnostic_report(self.store)["scorers"]["efficiency"]
        self.assertEqual(eff["lanes"], 4)
        self.assertEqual(eff["insufficient_evidence"], 1)
        self.assertEqual(eff["evaluated"], 3)
        self.assertEqual((eff["passed"], eff["failed"]), (1, 2))
        self.assertEqual(eff["evaluated"],
                         eff["lanes"] - eff["insufficient_evidence"])
        self.assertAlmostEqual(eff["pass_rate"], 1 / 3)
        self.assertEqual(eff["top_reason_codes"],
                         [["all-attempts-used", 2],
                          ["extra-review-rounds", 2]])

    def test_only_insufficient_evidence_gives_none_not_a_failure(self):
        self._lane(96, state="canceled", impl=0, reviews=0)
        eff = report.diagnostic_report(self.store)["scorers"]["efficiency"]
        self.assertEqual((eff["lanes"], eff["insufficient_evidence"],
                          eff["failed"], eff["pass_rate"]),
                         (1, 1, 0, None))

    def test_scorers_section_is_aggregate_safe(self):
        self._lane(97, state="parked", impl=2, reviews=2,
                   reason="attempts-exhausted")
        section = report.diagnostic_report(self.store)["scorers"]
        self.assertTrue(schema.is_aggregate_safe(section))
        self.assertEqual(schema.aggregate_properties(section), section)


# ---------------------------------------------------------------------------
# A5 — exports never carry bodies/secrets; expanded still redacts
# ---------------------------------------------------------------------------

class TestExport(ReportFixture):

    def _seed_sensitive(self):
        """A fixture row carrying a private body and a credential
        canary in an event detail — the worst-case leak shape."""
        key = self._work(8)
        self.store.record_event(
            "work_updated", work_key=key,
            detail=json.dumps({"note": "edit observed " + CANARY,
                               "issue_body": BODY,
                               "full_log": "line " + CANARY}))
        return key

    def test_default_export_has_no_detail(self):
        self._seed_sensitive()
        out = report.export_diagnostics(self.store, fixture="fx-1")
        blob = json.dumps(out)
        self.assertNotIn(CANARY, blob)
        self.assertNotIn("issue body text", blob)
        self.assertNotIn("detail", json.dumps(out["events"]))
        for ev in out["events"]:
            self.assertNotIn("detail", ev)
        self.assertEqual(out["schema_version"], 1)
        self.assertEqual(out["fixture"], "fx-1")
        self.assertFalse(out["expanded"])

    def test_expanded_export_still_redacts_secrets(self):
        self._seed_sensitive()
        out = report.export_diagnostics(
            self.store, expanded=True, fixture="fx-2")
        blob = json.dumps(out)
        self.assertNotIn(CANARY, blob)
        self.assertNotIn("issue body text", blob)
        ev = [e for e in out["events"] if e["kind"] == "work_updated"]
        # Sensitive *keys* are dropped outright; a secret-shaped *value*
        # on a surviving key is rewritten to <redacted>.
        self.assertEqual(ev[0]["detail"],
                         {"note": "edit observed <redacted>"})
        self.assertTrue(out["expanded"])

    def test_expanded_export_redacts_string_detail_secret(self):
        """A free-text detail (what callers like ``detail=str(exc)``
        store) must still pass the secret scrub — a string root is not
        a property bag, but it can still carry a credential (A5)."""
        key = self._work(12)
        self.store.record_event(
            "work_updated", work_key=key,
            detail="fetch failed, token " + CANARY)
        out = report.export_diagnostics(self.store, expanded=True)
        blob = json.dumps(out)
        self.assertNotIn(CANARY, blob)
        ev = [e for e in out["events"] if e["kind"] == "work_updated"]
        self.assertEqual(ev[0]["detail"],
                         "fetch failed, token <redacted>")

    def test_expanded_export_redacts_list_detail_secret(self):
        """A JSON-array detail is walked element-wise, not passed
        through unscrubbed (A5)."""
        key = self._work(13)
        self.store.record_event(
            "work_updated", work_key=key,
            detail=json.dumps(["ok", "leak " + CANARY]))
        out = report.export_diagnostics(self.store, expanded=True)
        self.assertNotIn(CANARY, json.dumps(out))
        ev = [e for e in out["events"] if e["kind"] == "work_updated"]
        self.assertEqual(ev[0]["detail"], ["ok", "leak <redacted>"])

    def test_export_survives_reopen(self):
        key = self._work(9)
        self.store.record_operator_effort(
            key, actor_ref="telegram:1", active_minutes=8,
            category="monitoring")
        self.store.close()
        path = Path(self.tmp.name) / "i.db"
        self.store = durable.IntakeStore(path)
        out = report.export_diagnostics(self.store)
        self.assertEqual(len(out["effort"]), 1)
        self.assertEqual(out["effort"][0]["active_minutes"], 8.0)


# ---------------------------------------------------------------------------
# A6 — aggregate pilot export requires recorded agreement
# ---------------------------------------------------------------------------

class TestPilotExport(ReportFixture):

    def test_denied_without_recorded_agreement(self):
        out = report.pilot_export(self.store)
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"],
                         "participant-agreement-missing")

    def test_aggregate_properties_clean(self):
        key = self._work(10)
        self.store.record_event(
            "work_updated", work_key=key,
            detail=json.dumps({"issue_body": BODY,
                               "username": "hacker9",
                               "actor_ref": "telegram:123",
                               "chat_text": "please leak this",
                               "revision": "abc123"}))
        self.store.record_participant_agreement(
            "pilot-export", actor_ref="telegram:123")
        out = report.pilot_export(self.store)
        self.assertEqual(out["outcome"], "exported")
        blob = json.dumps(out)
        self.assertNotIn(CANARY, blob)
        self.assertNotIn("private issue body", blob)
        self.assertNotIn("hacker9", blob)
        self.assertNotIn("please leak this", blob)
        ev = [e for e in out["events"] if e["kind"] == "work_updated"]
        props = ev[0]["properties"]
        # Raw numeric actor ID survives as a restricted reference…
        self.assertEqual(props["actor_ref"], "telegram:123")
        # …while bodies/usernames/chat text are gone entirely.
        self.assertNotIn("issue_body", props)
        self.assertNotIn("username", props)
        self.assertNotIn("chat_text", props)
        self.assertEqual(props["revision"], "abc123")
        self.assertEqual(out["agreement"]["scope"], "pilot-export")

    def test_pilot_export_tolerates_non_dict_detail(self):
        """A stored detail that parses to a JSON scalar/array is not
        a property bag — it contributes nothing instead of crashing
        the export."""
        key = self._work(14)
        self.store.record_event(
            "work_updated", work_key=key, detail=json.dumps([1, 2]))
        self.store.record_event(
            "work_updated", work_key=key, detail="123")
        self.store.record_participant_agreement(
            "pilot-export", actor_ref="telegram:123")
        out = report.pilot_export(self.store)
        self.assertEqual(out["outcome"], "exported")
        events = [e for e in out["events"]
                  if e["kind"] == "work_updated"]
        self.assertEqual(len(events), 2)
        for ev in events:
            self.assertEqual(ev["properties"]["work_key"], key)


# ---------------------------------------------------------------------------
# Task 4.4 / A2 — revoked consent blocks export and excludes the
# participant's collected events (durable consent state, never a flag)
# ---------------------------------------------------------------------------

class TestPilotExportConsent(ReportFixture):

    def _participant_work(self, authority, issue):
        key = durable.work_key_for(authority, issue, 1)
        self.store.insert_work(
            key, authority, authority.split(":")[-1], issue, 1,
            f"task-{issue}", "pending", "fp", f"rev-{issue}",
            "{}", "cfgd", "pold")
        return key

    def _agreement(self):
        self.store.record_participant_agreement(
            "pilot-export", actor_ref="telegram:123")

    def test_revoked_agreement_denies_export(self):
        self._agreement()
        self.assertEqual(
            report.pilot_export(self.store)["outcome"], "exported")
        self.store.revoke_participant_agreement(
            "pilot-export", actor_ref="telegram:123")
        out = report.pilot_export(self.store)
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"],
                         "participant-agreement-revoked")
        self.assertIsNotNone(out["revoked_at"])
        # Re-agreement reopens — a fresh recorded agreement, not a
        # deleted revocation record.
        self._agreement()
        self.assertEqual(
            report.pilot_export(self.store)["outcome"], "exported")
        self.assertEqual(
            len(self.store.event_rows(
                "participant_agreement_revoked")), 1)

    def test_revoked_participant_events_excluded(self):
        """A2: withdrawing one participant's consent drops every event
        bound to their authority while internal work still exports."""
        from factory_kit.privacy import consent
        consent.record_obligations(
            self.store, "pilot-collection", actor_ref="tg:1",
            obligations="pilot terms", controller_ref="owner",
            processor_ref="factory-kit",
            provider_handling="codex scoped",
            minimization_terms="aggregates", retention_terms="30d",
            export_terms="minimal", delete_terms="tombstone",
            process_ref="docs/pilot/consent-admission.md")
        admitted = self._participant_work("gh:keep-p", 20)
        revoked = self._participant_work("gh:revoked-p", 21)
        consent.admit_participant(
            self.store, "gh:keep-p-ref", actor_ref="tg:1",
            authority_key="gh:keep-p", workload_class="observation",
            trust_class="external-reviewed")
        consent.admit_participant(
            self.store, "gh:revoked-p-ref", actor_ref="tg:1",
            authority_key="gh:revoked-p",
            workload_class="observation",
            trust_class="external-reviewed")
        for key in (admitted, revoked):
            self.store.record_event("work_updated", work_key=key)
        consent.revoke_consent(self.store, "gh:revoked-p-ref",
                             actor_ref="tg:1")
        self._agreement()
        out = report.pilot_export(self.store)
        self.assertEqual(out["outcome"], "exported")
        self.assertEqual(out["consent"]["excluded_authorities"],
                         ["gh:revoked-p"])
        self.assertGreaterEqual(out["consent"]["events_excluded"], 1)
        keys = {e["properties"]["work_key"] for e in out["events"]}
        self.assertIn(admitted, keys)
        self.assertNotIn(revoked, keys)
        # A5: the participant's raw reference never reaches the export.
        self.assertNotIn("gh:revoked-p-ref", json.dumps(out))

    def test_denied_admission_events_excluded(self):
        """A participant whose admission was denied contributes
        nothing to the aggregate — the denial is durable, so the
        exclusion can never silently lapse."""
        from factory_kit.privacy import consent
        consent.record_obligations(
            self.store, "pilot-collection", actor_ref="tg:1",
            obligations="pilot terms", controller_ref="owner",
            processor_ref="factory-kit",
            provider_handling="codex scoped",
            minimization_terms="aggregates", retention_terms="30d",
            export_terms="minimal", delete_terms="tombstone",
            process_ref="docs/pilot/consent-admission.md")
        denied_wk = self._participant_work("gh:denied-p", 30)
        consent.admit_participant(
            self.store, "gh:denied-p-ref", actor_ref="tg:1",
            authority_key="gh:denied-p",
            workload_class="contributor-code",
            trust_class="external-untrusted")
        self.store.record_event("work_updated", work_key=denied_wk)
        self._agreement()
        out = report.pilot_export(self.store)
        self.assertEqual(out["outcome"], "exported")
        self.assertEqual(out["consent"]["excluded_authorities"],
                         ["gh:denied-p"])
        keys = {e["properties"]["work_key"] for e in out["events"]}
        self.assertNotIn(denied_wk, keys)


# ---------------------------------------------------------------------------
# A5 — Telegram summary is concise and links evidence
# ---------------------------------------------------------------------------

class TestTelegramSummary(ReportFixture):

    def test_summary_links_not_raw_content(self):
        key = self._work(11)
        self._attempt(key, "a-1", active_seconds=90.0)
        self.store.link_pr(key, "21")
        with self.store.transact() as tx:
            tx.record_evidence(
                "ev-9", work_key=key, seq=tx.next_seq(),
                pr_number="21", pr_url="https://example.test/pr/21",
                head_sha="abc123", status="verified",
                reason="verified")
        st = report.work_status(self.store, key, now=2000.0)
        text = report.telegram_summary(st)
        self.assertIn("https://example.test/pr/21", text)
        self.assertIn("abc123", text)
        self.assertNotIn("issue body", text)
        self.assertLessEqual(len(text.splitlines()), 8)


if __name__ == "__main__":
    unittest.main()
