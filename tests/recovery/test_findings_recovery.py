#!/usr/bin/env python3
"""Restart recovery across a findings-driven fix round — issue #84 (AC6).

A restart while the work waits at a stage boundary — between a
changes-requested review and the fix, or between an accepted fix and its
re-review — leaves the round's state in the store only. After
``RecoveryService.recover()`` re-queues the work, a fresh lane and a
fresh worker brief the fix (or the re-review) from the durable findings,
and the round finishes. A crash while the work is active with its
attempts ended has no committed boundary: recovery parks it
``recovery-interrupted`` as before, and the findings stay on record.

Run:  python3 -m unittest tests.recovery.test_findings_recovery -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.execution import ScriptedWorker  # noqa: E402
from factory_kit.recovery.service import RecoveryService  # noqa: E402

from tests.execution.test_lane import (  # noqa: E402
    FINDING, FIX_SHA, LaneFixture, changes_requested, fixing,
    resolving_review)

SHA_A = "a" * 40


class TestFindingsRoundRecovery(LaneFixture):

    def _recover(self):
        lane = self._lane(worker=ScriptedWorker())
        RecoveryService(
            self.store, self.registrations, {self.repo_id: self.eff},
            intake=self.service, lane=lane, now=self._now).recover()

    def _crash_and_recover(self, work_key):
        """The process died while the work waited at the boundary; it
        is resumed, then recovery runs on restart."""
        self.store.set_pause(work_key, "resumed")
        self._recover()
        self.assertEqual(self.store.queue_entry(work_key)["reason"],
                         "restart-recovered")

    def _finish_with_fresh_lane(self):
        fresh = ScriptedWorker(script={"implementation": fixing,
                                       "review": resolving_review()})
        self._lane(worker=fresh).tick()
        return fresh

    def _live(self, work_key):
        return {r["finding_id"]: r
                for r in self.store.findings_rows(work_key, 1)}

    def test_crash_between_the_review_and_the_fix(self):
        work_key = self._accept(84)

        def review(ctx):
            self.store.set_pause(work_key, "requested")
            return changes_requested(sha=SHA_A)

        self._lane(worker=ScriptedWorker(script={
            "implementation": fixing, "review": review})).tick()
        self.assertEqual(self._live(work_key)["F1"]["status"], "open")
        self._crash_and_recover(work_key)
        # The rows survived the restart untouched.
        self.assertEqual(self._live(work_key)["F1"]["head_sha"], SHA_A)
        fresh = self._finish_with_fresh_lane()
        self.assertEqual([c.role for c in fresh.started],
                         ["implementation", "review"])
        fix = fresh.started[0]
        self.assertIsNotNone(fix.findings)
        self.assertEqual([(f["id"], f["evidence"]) for f in fix.findings],
                         [("F1", FINDING["evidence"])])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertEqual(self._live(work_key)["F1"]["status"], "closed")

    def test_crash_between_an_accepted_fix_and_the_re_review(self):
        work_key = self._accept(84)
        calls = []

        def implementation(ctx):
            calls.append(ctx)
            if ctx.findings:
                self.store.set_pause(work_key, "requested")
            return fixing(ctx)

        self._lane(worker=ScriptedWorker(script={
            "implementation": implementation,
            "review": changes_requested(sha=SHA_A)})).tick()
        self.assertEqual(self.store.pause_info(work_key)["paused_stage"],
                         "review")
        self.assertEqual(self._live(work_key)["F1"]["status"], "disposed")
        self._crash_and_recover(work_key)
        fresh = self._finish_with_fresh_lane()
        self.assertEqual([c.role for c in fresh.started], ["review"])
        rereview = fresh.started[0]
        self.assertIsNotNone(rereview.findings)
        self.assertEqual((rereview.findings[0]["disposition"],
                          rereview.findings[0]["commit"]),
                         ("fixed", FIX_SHA))
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")
        self.assertEqual(self._live(work_key)["F1"]["closed_by"],
                         self._attempts(work_key, "review")[-1]
                         ["attempt_id"])


    def test_crash_mid_round_parks_and_keeps_the_findings(self):
        work_key = self._accept(84)

        def review(ctx):
            self.store.set_pause(work_key, "requested")
            return changes_requested(sha=SHA_A)

        self._lane(worker=ScriptedWorker(script={
            "implementation": fixing, "review": review})).tick()
        # The fix's dispatch had re-activated the work when it died.
        self.store.set_pause(work_key, "resumed")
        self.store.set_work_state(work_key, "active")
        self._recover()
        work = self.store.get_work(work_key)
        self.assertEqual((work["state"], work["parked_reason"]),
                         ("parked", "recovery-interrupted"))
        live = self._live(work_key)["F1"]
        self.assertEqual((live["status"], live["severity"],
                          live["head_sha"]), ("open", "major", SHA_A))


if __name__ == "__main__":
    unittest.main()
