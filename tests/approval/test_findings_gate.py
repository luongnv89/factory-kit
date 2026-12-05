#!/usr/bin/env python3
"""The approval gate and presentation over review findings — issue #84.

- AC3 — an open critical or major finding denies the approval request
  (``open-blocking-findings``) and parks the work in the same commit:
  the request never reaches ``awaiting-approval`` and the next ask does
  not repeat the denial.
- AC4 — the approval request lists every finding with its disposition,
  in the operator text and in the presentation dict.

Run:  python3 -m unittest tests.approval.test_findings_gate -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.execution import findings as parser  # noqa: E402

from tests.approval.test_decisions import ApprovalFixture  # noqa: E402

SHA_A = "a" * 40
FIX = "c" * 40
MAJOR = {"id": "F1", "severity": "major", "category": "correctness",
         "path": "src/app.py", "line": 3,
         "evidence": "the check is inverted"}
NIT = {"id": "F2", "severity": "nit", "category": "docs",
       "path": "README.md", "line": None, "evidence": "<b>naïve</b> wording"}
SCOPE = {"id": "F3", "severity": "minor", "category": "scope",
         "path": "b.py", "line": 7, "evidence": "out of plan"}


class FindingsApprovalFixture(ApprovalFixture):

    def _round(self, work_key, attempt, findings, resolved=(), sha=SHA_A):
        self.store.record_review_round(
            work_key, generation=1, attempt_id=attempt, head_sha=sha,
            findings=parser.parse_findings(findings), resolved=resolved)

    def _dispose(self, work_key, **by_id):
        self.store.dispose_findings(
            work_key, generation=1, attempt_id="fix-1", head_sha=FIX,
            dispositions={fid: dict({"commit": None, "test": None,
                                     "reason": None}, **d)
                          for fid, d in by_id.items()})


class TestBlockingFindingsDenyApproval(FindingsApprovalFixture):

    def test_an_open_major_finding_denies_and_parks(self):
        work_key = self._ready()
        self._round(work_key, "rev-a02", [MAJOR, NIT])
        out = self._request(work_key)
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "open-blocking-findings")
        self.assertIsNone(self.store.live_approval_request(work_key))
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"], "open-blocking-findings")
        queue = self.store.queue_entry(work_key)
        self.assertEqual(queue["state"], "parked")
        self.assertEqual(queue["detail"],
                         "open findings: F1 major src/app.py:3")
        [parked] = self._events("work_parked", work_key)
        self.assertEqual(parked["reason"], "open-blocking-findings")

    def test_a_disposed_but_unconfirmed_major_still_denies(self):
        work_key = self._ready()
        self._round(work_key, "rev-a02", [MAJOR])
        self._dispose(work_key, F1={"disposition": "fixed", "commit": FIX,
                                    "test": "tests/test_app.py::t"})
        self.assertEqual(self._request(work_key)["reason"],
                         "open-blocking-findings")

    def test_a_reopened_critical_denies(self):
        work_key = self._ready()
        critical = dict(MAJOR, severity="critical")
        self._round(work_key, "rev-a02", [critical])
        self._dispose(work_key, F1={"disposition": "declined",
                                    "reason": "not reachable"})
        self._round(work_key, "rev-a04", [critical], sha=FIX)
        self.assertEqual(self._request(work_key)["reason"],
                         "open-blocking-findings")

    def test_open_minor_findings_and_nits_do_not_block(self):
        work_key = self._ready()
        self._round(work_key, "rev-a02", [NIT, SCOPE])
        out = self._request(work_key)
        self.assertEqual(out["outcome"], "requested", out)
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "awaiting-approval")

    def test_a_resolved_major_no_longer_blocks(self):
        work_key = self._ready()
        self._round(work_key, "rev-a02", [MAJOR])
        self._dispose(work_key, F1={"disposition": "fixed", "commit": FIX,
                                    "test": "tests/test_app.py::t"})
        self._round(work_key, "rev-a04", [], resolved=("F1",), sha=FIX)
        self.assertEqual(self._request(work_key)["outcome"], "requested")


class TestPresentationListsFindings(FindingsApprovalFixture):

    def test_every_finding_with_its_disposition(self):
        work_key = self._ready()
        self._round(work_key, "rev-a02", [MAJOR, NIT, SCOPE])
        self._dispose(work_key,
                      F1={"disposition": "fixed", "commit": FIX,
                          "test": "tests/test_app.py::test_check"},
                      F2={"disposition": "declined",
                          "reason": "wording is the product's"},
                      F3={"disposition": "declined",
                          "reason": "the plan missed it"})
        self._round(work_key, "rev-a04", [SCOPE], resolved=("F1",),
                    sha=FIX)
        p = self._request(work_key)["presentation"]
        self.assertIn("Review findings (3):", p["text"])
        self.assertIn("- F1 [major/correctness] src/app.py:3: closed; "
                      f"fixed in {FIX} (test: tests/test_app.py::test_check)",
                      p["text"])
        self.assertIn("- F2 [nit/docs] README.md: closed; declined: "
                      "wording is the product's", p["text"])
        self.assertIn("- F3 [minor/scope] b.py:7: reopened; no "
                      "disposition", p["text"])
        by_id = {f["id"]: f for f in p["findings"]}
        self.assertEqual(sorted(by_id), ["F1", "F2", "F3"])
        self.assertEqual((by_id["F1"]["disposition"], by_id["F1"]["commit"],
                          by_id["F1"]["head_sha"]), ("fixed", FIX, SHA_A))
        self.assertEqual(by_id["F2"]["reason"], "wording is the product's")
        self.assertEqual(by_id["F2"]["evidence"], NIT["evidence"])
        self.assertEqual((by_id["F3"]["status"], by_id["F3"]["head_sha"]),
                         ("reopened", FIX))
        # Reviewer evidence rides the dict, never the operator's line.
        self.assertNotIn("naïve", p["text"])

    def test_no_findings_is_said_plainly(self):
        work_key = self._ready()
        p = self._request(work_key)["presentation"]
        self.assertEqual(p["findings"], [])
        self.assertIn("Review findings: none recorded.", p["text"])


if __name__ == "__main__":
    unittest.main()
