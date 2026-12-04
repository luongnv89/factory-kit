#!/usr/bin/env python3
"""The findings-driven fix loop in the lane — issue #84.

Maps to the issue's acceptance criteria:

- AC1 — every review round's findings are stored with id, severity,
  category, location and the head that round read.
- AC2 — a fix attempt that leaves a finding without a valid disposition
  is rejected durably (``disposition_rejected``), spends its attempt and
  is never reviewed.
- AC3 — the re-review must read the fix head, can reopen findings, and
  an open critical or major finding never hands off.
- AC5 — an exhausted ``limits.implementation_attempts`` parks with the
  open findings listed, and is never extended.
- AC6 — recovery: a fix dispatched after a pause, by a fresh lane and a
  fresh worker, is briefed from the durable store.

(Approval gating and presentation: tests/approval/test_findings_gate.py;
the parsers: tests/execution/test_findings.py.)

Run:  python3 -m unittest tests.execution.test_lane_findings -v
"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.durable.store import IntakeStoreError  # noqa: E402
from factory_kit.execution import ScriptedWorker, WorkerResult  # noqa: E402

from tests.execution.test_lane import (  # noqa: E402
    FINDING, FIX_SHA, LaneFixture, changes_requested, effective, fixing,
    resolving_review)

SHA_A = "a" * 40
SHA_B = "b" * 40
MINOR = {"id": "F2", "severity": "minor", "category": "docs",
         "path": "README.md", "line": None, "evidence": "typo in usage"}
CRITICAL = dict(FINDING, id="F3", severity="critical",
                category="security", evidence="token logged")


def answering(head, **by_id):
    """An implementation that answers the open findings of its brief:
    ``by_id`` maps a finding id to its disposition (default: fixed at
    ``head``). No metadata when the brief has no findings."""
    def run(ctx):
        if not ctx.findings:
            return WorkerResult(verdict="completed")
        disps = []
        for f in ctx.findings:
            disps.append(by_id.get(f["id"]) or
                         {"id": f["id"], "disposition": "fixed",
                          "commit": head, "test": "tests/test_app.py::t"})
        return WorkerResult(verdict="completed", metadata={
            "head_sha": head, "dispositions": disps})
    return run


class FindingsLane(LaneFixture):

    def _run(self, implementation, reviews, attempts=None):
        eff = effective(limits={"implementation_attempts": attempts}) \
            if attempts else None
        self.worker = ScriptedWorker(script={
            "implementation": implementation, "review": reviews})
        work_key = self._accept(84)
        self._lane(worker=self.worker, eff=eff).tick()
        return work_key

    def _roles(self, work_key):
        return [r["role"] for r in self._attempts(work_key)]

    def _rows(self, work_key, live=False):
        return self.store.findings_rows(work_key, 1, live=live)

    def _status(self, work_key):
        return {r["finding_id"]: r["status"]
                for r in self._rows(work_key, live=True)}

    def _events(self, kind, work_key):
        return [e for e in self.store.event_rows(kind)
                if e["work_key"] == work_key]


class TestFindingsStoredPerRound(FindingsLane):
    """AC1 — each round's findings, bound to the head it read."""

    def test_three_rounds_are_on_record(self):
        fixes = iter([answering(FIX_SHA, F2={
            "id": "F2", "disposition": "declined",
            "reason": "the README is generated"}), answering(SHA_B)])
        first = answering(FIX_SHA)

        def implementation(ctx):
            return (next(fixes) if ctx.findings else first)(ctx)

        work_key = self._run(implementation, [
            changes_requested(FINDING, MINOR, sha=SHA_A),
            changes_requested(FINDING, sha=FIX_SHA),
            resolving_review("F1", sha=SHA_B)], attempts=3)
        self.assertEqual(self._roles(work_key),
                         ["implementation", "review"] * 3)
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        a02, a04, a06 = (f"fk-task-000001-a{n:02d}" for n in (2, 4, 6))
        rows = [(r["attempt_id"], r["finding_id"], r["head_sha"],
                 r["severity"], r["category"], r["path"], r["line"],
                 r["status"]) for r in self._rows(work_key)]
        self.assertEqual(rows, [
            (a02, "F1", SHA_A, "major", "correctness", "src/app.py", 3,
             "superseded"),
            (a02, "F2", SHA_A, "minor", "docs", "README.md", None,
             "closed"),
            (a04, "F1", FIX_SHA, "major", "correctness", "src/app.py", 3,
             "closed")])
        live = {r["finding_id"]: r for r in self._rows(work_key, True)}
        self.assertEqual(live["F2"]["disposition"], "declined")
        self.assertEqual(live["F2"]["closed_by"], a04)
        self.assertEqual(live["F1"]["fix_sha"], SHA_B)
        self.assertEqual(live["F1"]["closed_by"], a06)
        self.assertEqual(len(self._events("finding_recorded", work_key)), 2)
        self.assertEqual(len(self._events("finding_reopened", work_key)), 1)
        self.assertEqual(len(self._events("finding_disposed", work_key)), 3)
        self.assertEqual(len(self._events("finding_closed", work_key)), 2)

    def test_an_approving_first_review_keeps_its_minor_findings(self):
        work_key = self._run(fixing, WorkerResult(
            verdict="approved", metadata={
                "reviewed_sha": SHA_A, "structured_findings": [MINOR]}))
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertEqual(self._status(work_key), {"F2": "open"})


class TestDispositionValidation(FindingsLane):
    """AC2 — an unanswered finding rejects the fix attempt."""

    def _rejected(self, disposition_for_f2):
        work_key = self._run(
            answering(FIX_SHA, F2=disposition_for_f2),
            changes_requested(FINDING, MINOR, sha=SHA_A))
        return work_key, self._events("disposition_rejected", work_key)

    def test_a_missing_disposition_is_rejected_durably(self):
        def implementation(ctx):
            if not ctx.findings:
                return WorkerResult(verdict="completed")
            return WorkerResult(verdict="completed", metadata={
                "head_sha": FIX_SHA, "dispositions": [
                    {"id": "F1", "disposition": "fixed", "commit": FIX_SHA,
                     "test": "tests/test_app.py::t"}]})

        work_key = self._run(implementation,
                             changes_requested(FINDING, MINOR, sha=SHA_A))
        events = self._events("disposition_rejected", work_key)
        self.assertEqual(len(events), 1)
        [event] = events
        self.assertEqual(event["reason"], "missing-disposition")
        self.assertIn("fk-task-000001-a03", event["detail"])
        # The attempt is spent and never reviewed; nothing was disposed.
        self.assertEqual(self._roles(work_key),
                         ["implementation", "review", "implementation"])
        self.assertEqual(self._status(work_key),
                         {"F1": "open", "F2": "open"})
        self.assertEqual(self._events("finding_disposed", work_key), [])
        work = self.store.get_work(work_key)
        self.assertEqual(work["parked_reason"], "attempts-exhausted")

    def test_an_unknown_id_is_rejected(self):
        _, [event] = self._rejected({"id": "F9", "disposition": "fixed",
                                     "commit": FIX_SHA, "test": "t"})
        self.assertEqual(event["reason"], "unknown-finding")

    def test_fixed_without_a_test_is_rejected(self):
        _, [event] = self._rejected({"id": "F2", "disposition": "fixed",
                                     "commit": FIX_SHA})
        self.assertEqual(event["reason"], "missing-section")

    def test_declined_without_a_reason_is_rejected(self):
        _, [event] = self._rejected({"id": "F2",
                                     "disposition": "declined"})
        self.assertEqual(event["reason"], "missing-section")

    def test_no_dispositions_at_all_is_rejected(self):
        work_key = self._run(lambda ctx: WorkerResult(verdict="completed"),
                             changes_requested(sha=SHA_A))
        [event] = self._events("disposition_rejected", work_key)
        self.assertEqual(event["reason"], "missing-section")

    def test_a_rejected_fix_spends_one_attempt_and_the_next_round_runs(self):
        calls = []

        def implementation(ctx):
            calls.append(ctx)
            if len(calls) == 2:     # the first fix answers nothing
                return WorkerResult(verdict="completed",
                                    metadata={"head_sha": FIX_SHA})
            return fixing(ctx)

        work_key = self._run(implementation,
                             [changes_requested(sha=SHA_A),
                              resolving_review()], attempts=3)
        self.assertEqual(self._roles(work_key),
                         ["implementation", "review", "implementation",
                          "implementation", "review"])
        self.assertEqual(len(self._events("disposition_rejected",
                                          work_key)), 1)
        # The retried fix is briefed with the same open finding.
        self.assertEqual([f["id"] for f in calls[2].findings], ["F1"])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")


class TestReReviewAndGate(FindingsLane):
    """AC3 — the re-review reads the fix head, can reopen, and open
    critical/major findings never hand off."""

    def test_a_reopened_finding_parks_instead_of_handing_off(self):
        work_key = self._run(fixing, [changes_requested(sha=SHA_A),
                                      changes_requested(sha=FIX_SHA)])
        self.assertEqual(self._status(work_key), {"F1": "reopened"})
        self.assertEqual(self.store.get_work(work_key)["state"], "parked")
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "parked")

    def test_the_re_review_must_read_the_fix_head(self):
        work_key = self._run(fixing, [changes_requested(sha=SHA_A),
                                      resolving_review(sha=SHA_A)])
        work = self.store.get_work(work_key)
        self.assertEqual(work["parked_reason"], "review-head-mismatch")
        self.assertIn(FIX_SHA, self.store.queue_entry(work_key)["detail"])
        self.assertEqual(self._status(work_key), {"F1": "disposed"})

    def test_an_approval_that_does_not_resolve_a_major_finding_parks(self):
        work_key = self._run(fixing, [
            changes_requested(sha=SHA_A),
            WorkerResult(verdict="approved",
                         metadata={"reviewed_sha": FIX_SHA})])
        work = self.store.get_work(work_key)
        self.assertEqual(work["parked_reason"], "open-blocking-findings")
        self.assertEqual(self.store.queue_entry(work_key)["detail"],
                         "open findings: F1 major src/app.py:3")
        self.assertEqual(self._status(work_key), {"F1": "disposed"})

    def test_a_re_review_cannot_downgrade_a_blocking_finding(self):
        # The re-review reuses F1 for a nit and resolves nothing: the
        # critical stays critical and still blocks.
        work_key = self._run(fixing, [
            changes_requested(CRITICAL, sha=SHA_A),
            WorkerResult(verdict="approved", metadata={
                "reviewed_sha": FIX_SHA,
                "structured_findings": [dict(CRITICAL, severity="nit")]})])
        self.assertEqual(self.store.get_work(work_key)["parked_reason"],
                         "open-blocking-findings")
        [live] = self._rows(work_key, live=True)
        self.assertEqual((live["status"], live["severity"]),
                         ("reopened", "critical"))

    def test_a_disposed_minor_finding_closes_on_the_fix_head(self):
        work_key = self._run(fixing, [
            changes_requested(MINOR, sha=SHA_A),
            WorkerResult(verdict="approved",
                         metadata={"reviewed_sha": FIX_SHA})])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertEqual(self._status(work_key), {"F2": "closed"})

    def test_an_approving_first_review_with_a_critical_finding_parks(self):
        work_key = self._run(fixing, WorkerResult(
            verdict="approved", metadata={
                "reviewed_sha": SHA_A, "structured_findings": [CRITICAL]}))
        self.assertEqual(self.store.get_work(work_key)["parked_reason"],
                         "open-blocking-findings")

    def test_changes_requested_without_structured_findings_parks(self):
        for metadata, reason in (
                (None, "missing-section"),
                ({"reviewed_sha": SHA_A, "structured_findings": []},
                 "empty-section"),
                ({"reviewed_sha": SHA_A,
                  "structured_findings": [dict(FINDING, severity="high")]},
                 "bad-value")):
            with self.subTest(reason=reason):
                self.setUp()
                work_key = self._run(fixing, WorkerResult(
                    verdict="changes-requested", metadata=metadata))
                self.assertEqual(
                    self.store.get_work(work_key)["parked_reason"],
                    f"review-findings-invalid:{reason}")
                # Never read as "no findings": no hand-off, no fix.
                self.assertEqual(self._roles(work_key),
                                 ["implementation", "review"])

    def test_a_failed_or_blocked_re_review_parks_with_its_verdict(self):
        for verdict in ("failed", "blocked"):
            for metadata in (None, {"reviewed_sha": SHA_A,
                                    "structured_findings": "garbage"}):
                with self.subTest(verdict=verdict, metadata=metadata):
                    self.setUp()
                    work_key = self._run(fixing, [
                        changes_requested(sha=SHA_A),
                        WorkerResult(verdict=verdict, metadata=metadata)])
                    self.assertEqual(
                        self.store.get_work(work_key)["parked_reason"],
                        f"review-{verdict}")
                    self.assertEqual(self._status(work_key),
                                     {"F1": "disposed"})

    def test_resolving_an_unknown_id_parks(self):
        work_key = self._run(fixing, [changes_requested(sha=SHA_A),
                                      resolving_review("F7")])
        self.assertEqual(self.store.get_work(work_key)["parked_reason"],
                         "review-findings-invalid:unknown-finding")


class TestExhaustionExplains(FindingsLane):
    """AC5 — the attempts-exhausted park lists the open findings."""

    def test_park_detail_lists_open_findings(self):
        work_key = self._run(fixing, [
            changes_requested(FINDING, MINOR, sha=SHA_A),
            changes_requested(FINDING, sha=FIX_SHA)])
        work = self.store.get_work(work_key)
        self.assertEqual(work["parked_reason"], "attempts-exhausted")
        # The default limit holds: the initial attempt plus one fix.
        self.assertEqual(len(self._attempts(work_key, "implementation")),
                         2)
        detail = "open findings: F1 major src/app.py:3"
        self.assertEqual(self.store.queue_entry(work_key)["detail"], detail)
        [finished] = self._events("lane_finished", work_key)
        self.assertEqual(finished["reason"], "attempts-exhausted")
        self.assertEqual(finished["detail"], f"state=parked; {detail}")

    def test_the_configured_limit_bounds_the_rounds(self):
        work_key = self._run(fixing, changes_requested(sha=FIX_SHA),
                             attempts=3)
        self.assertEqual(len(self._attempts(work_key, "implementation")),
                         3)
        self.assertEqual(self.store.get_work(work_key)["parked_reason"],
                         "attempts-exhausted")


class TestFixBriefSurvivesRestart(FindingsLane):
    """AC6 recovery — the fix brief comes from the store, not from the
    worker that saw the review."""

    def test_a_fresh_lane_and_worker_brief_the_open_findings(self):
        work_key = self._accept(84)

        def review(ctx):
            # The pause lands at the fix's implementation boundary.
            self.store.set_pause(work_key, "requested")
            return changes_requested(sha=SHA_A)

        self._lane(worker=ScriptedWorker(script={
            "implementation": fixing, "review": review})).tick()
        self.assertEqual(self.store.pause_info(work_key)["paused_stage"],
                         "implementation")
        self.store.set_pause(work_key, "resumed")
        fresh = ScriptedWorker(script={"implementation": fixing,
                                       "review": resolving_review()})
        self._lane(worker=fresh).tick()
        fix = fresh.started[0]
        self.assertEqual(fix.role, "implementation")
        self.assertIsNotNone(fix.findings)
        self.assertEqual([f["id"] for f in fix.findings], ["F1"])
        rereview = fresh.started[1]
        self.assertEqual(fix.findings[0]["evidence"], FINDING["evidence"])
        self.assertEqual(fix.findings[0]["status"], "open")
        # The re-review is briefed with the disposition to check.
        self.assertEqual(rereview.findings[0]["disposition"], "fixed")
        self.assertEqual(rereview.findings[0]["commit"], FIX_SHA)
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertEqual(self._status(work_key), {"F1": "closed"})


class TestFindingsStore(FindingsLane):
    """The store enforces what the lane relies on."""

    def _round(self, work_key, attempt, findings, resolved=(), sha=SHA_A):
        from factory_kit.execution import findings as parser
        return self.store.record_review_round(
            work_key, generation=1, attempt_id=attempt, head_sha=sha,
            findings=parser.parse_findings(findings), resolved=resolved)

    def test_a_replayed_round_writes_nothing_twice(self):
        work_key = self._accept(84)
        self._round(work_key, "r1", [FINDING])
        self._round(work_key, "r1", [FINDING])
        self.assertEqual(len(self._rows(work_key)), 1)
        self.assertEqual(len(self._events("finding_recorded", work_key)),
                         1)

    def test_resolving_an_unknown_id_is_refused(self):
        work_key = self._accept(84)
        with self.assertRaises(IntakeStoreError):
            self._round(work_key, "r1", [], resolved=("F1",))

    def test_dispositions_must_cover_the_open_set(self):
        work_key = self._accept(84)
        self._round(work_key, "r1", [FINDING, MINOR])
        with self.assertRaises(IntakeStoreError):
            self.store.dispose_findings(
                work_key, generation=1, attempt_id="a1", head_sha=FIX_SHA,
                dispositions={"F1": {"disposition": "fixed",
                                     "commit": FIX_SHA, "test": "t",
                                     "reason": None}})
        self.assertEqual(self._status(work_key),
                         {"F1": "open", "F2": "open"})

    def test_a_stale_generation_is_refused(self):
        work_key = self._accept(84)
        with self.assertRaises(IntakeStoreError):
            self.store.record_review_round(
                work_key, generation=2, attempt_id="r1", head_sha=SHA_A,
                findings=())

    def test_rows_ride_the_repo_history_export(self):
        work_key = self._accept(84)
        self._round(work_key, "r1", [FINDING])
        authority = self.store.get_work(work_key)["authority_key"]
        tables = self.store.export_history(authority)["tables"]
        self.assertEqual([r["finding_id"]
                          for r in tables["review_findings"]], ["F1"])

    def test_default_export_drops_the_free_text_columns(self):
        from factory_kit.privacy import export as privacy_export
        work_key = self._accept(84)
        self._round(work_key, "r1", [FINDING])
        self.store.dispose_findings(
            work_key, generation=1, attempt_id="a1", head_sha=FIX_SHA,
            dispositions={"F1": {"disposition": "declined", "commit": None,
                                 "test": None,
                                 "reason": "out of scope for this issue"}})
        authority = self.store.get_work(work_key)["authority_key"]
        out = privacy_export.history_export(self.store, authority)
        [row] = out["tables"]["review_findings"]
        for col in ("path", "evidence", "disposition_test",
                    "disposition_reason"):
            self.assertNotIn(col, row)
        for col in ("finding_id", "severity", "category", "line",
                    "head_sha", "status", "disposition"):
            self.assertIn(col, row)
        text = json.dumps(out)
        self.assertNotIn(FINDING["evidence"], text)
        self.assertNotIn("out of scope for this issue", text)
        self.assertEqual(out["secret_scan"], "clean")
        expanded = privacy_export.history_export(self.store, authority,
                                                 expanded=True)
        [row] = expanded["tables"]["review_findings"]
        self.assertEqual(row["path"], FINDING["path"])
        self.assertEqual(row["evidence"], FINDING["evidence"])
        self.assertEqual(row["disposition_reason"],
                         "out of scope for this issue")


if __name__ == "__main__":
    unittest.main()
