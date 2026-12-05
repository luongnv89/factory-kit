#!/usr/bin/env python3
"""Out-of-plan files as structured findings — issue #84 (with #109).

The driver's review stage keeps the legacy ``out-of-plan: <path>``
strings (tests/run/test_driver.py pins them) and also records each such
file as a structured finding: category ``scope``, severity ``minor``,
bound to the reviewed head — reported to the operator, never a block.

Run:  python3 -m unittest tests.run.test_driver_findings -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.run.test_driver import OutOfPlanWorld  # noqa: E402


class TestOutOfPlanStructuredFindings(OutOfPlanWorld):

    def test_out_of_plan_file_is_a_minor_scope_finding(self):
        work_key = self._accept(42)
        self.driver.tick()
        head = self._head(work_key)
        [row] = self.store.findings_rows(work_key, 1)
        self.assertEqual((row["category"], row["severity"], row["path"],
                          row["line"], row["status"], row["head_sha"]),
                         ("scope", "minor", "b.py", None, "open", head))
        self.assertTrue(row["finding_id"].startswith("oop-"))
        # Reported, never a hold: the work goes on to publish.
        self.assertTrue(self.store.get_work(work_key)["linked_pr"])
        self.assertEqual(self.store.get_work(work_key)["state"], "active")

    def test_a_replayed_record_writes_nothing_twice(self):
        work_key = self._accept(42)
        self.driver.tick()
        [row] = self.store.findings_rows(work_key, 1)
        out = self.store.record_scope_findings(
            work_key, generation=1, attempt_id=row["attempt_id"],
            head_sha=row["head_sha"],
            findings=[{"id": row["finding_id"], "severity": "minor",
                       "category": "scope", "path": "b.py", "line": None,
                       "evidence": "changed file outside the plan's "
                                   "file list"}])
        self.assertEqual(out["written"], 0)
        self.assertEqual(len(self.store.findings_rows(work_key, 1,
                                                      live=False)), 1)


if __name__ == "__main__":
    unittest.main()
