#!/usr/bin/env python3
"""Structured review findings and fix dispositions — issue #84.

The closed shapes :mod:`factory_kit.execution.findings` parses
fail-closed (AC1's id/severity/category/location, AC2's disposition
validation): a value outside the shape raises a :class:`FindingsError`
naming the reason and the field, and is never read as "no findings".

Run:  python3 -m unittest tests.execution.test_findings -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.execution import findings  # noqa: E402

SHA = "c" * 40


def finding(**over):
    out = {"id": "F1", "severity": "major", "category": "correctness",
           "path": "src/app.py", "line": 3,
           "evidence": "the check is inverted"}
    out.update(over)
    return out


def fixed(fid="F1", **over):
    out = {"id": fid, "disposition": "fixed", "commit": SHA,
           "test": "tests/test_app.py::test_check"}
    out.update(over)
    return out


def declined(fid="F1", **over):
    out = {"id": fid, "disposition": "declined",
           "reason": "the caller already guards it"}
    out.update(over)
    return out


class TestParseFindings(unittest.TestCase):

    def assertRejects(self, raw, reason, field=None):
        with self.assertRaises(findings.FindingsError) as cm:
            findings.parse_findings(raw)
        self.assertEqual(cm.exception.reason, reason)
        if field is not None:
            self.assertEqual(cm.exception.field, field)

    def test_closed_shape_round_trips(self):
        out = findings.parse_findings([finding(),
                                       finding(id="F2", line=None,
                                               severity="nit",
                                               category="docs")])
        self.assertEqual(out[0], finding())
        self.assertIsNone(out[1]["line"])

    def test_every_severity_and_category_is_accepted(self):
        for severity in ("critical", "major", "minor", "nit"):
            for category in ("correctness", "security", "tests", "scope",
                             "docs"):
                out = findings.parse_findings(
                    [finding(severity=severity, category=category)])
                self.assertEqual(out[0]["severity"], severity)
                self.assertEqual(out[0]["category"], category)

    def test_foreign_vocabulary_is_rejected(self):
        # issue-pr-review's own words are not the closed shape.
        self.assertRejects([finding(severity="high")], "bad-value",
                           "structured_findings[0].severity")
        self.assertRejects([finding(category="code_quality")],
                           "bad-value", "structured_findings[0].category")

    def test_not_a_list_and_oversize(self):
        self.assertRejects("F1: broken", "bad-type")
        self.assertRejects({"id": "F1"}, "bad-type")
        self.assertRejects([finding(id=f"F{i}") for i in range(21)],
                           "oversize")
        self.assertEqual(
            len(findings.parse_findings(
                [finding(id=f"F{i}") for i in range(20)])), 20)

    def test_missing_and_unknown_keys(self):
        raw = finding()
        del raw["evidence"]
        self.assertRejects([raw], "missing-section",
                           "structured_findings[0].evidence")
        self.assertRejects([finding(fix="x")], "unknown-key",
                           "structured_findings[0].fix")
        self.assertRejects(["F1"], "bad-type")

    def test_ids(self):
        self.assertRejects([finding(id="")], "bad-id")
        self.assertRejects([finding(id="F 1")], "bad-id")
        self.assertRejects([finding(id="F" * 33)], "bad-id")
        self.assertRejects([finding(), finding()], "duplicate-id",
                           "structured_findings[1].id")

    def test_line_bounds(self):
        self.assertRejects([finding(line=0)], "bad-value")
        self.assertRejects([finding(line=True)], "bad-value")
        self.assertRejects([finding(line="3")], "bad-value")
        self.assertRejects([finding(line=10_000_001)], "bad-value")
        self.assertEqual(findings.parse_findings(
            [finding(line=10_000_000)])[0]["line"], 10_000_000)

    def test_path_and_evidence_text(self):
        self.assertRejects([finding(path="../etc/passwd")], "bad-path")
        self.assertRejects([finding(path="/abs.py")], "bad-path")
        self.assertRejects([finding(evidence="two\nlines")], "bad-text")
        self.assertRejects([finding(evidence="x" * 301)], "oversize")
        self.assertRejects([finding(evidence="   ")], "bad-text")

    def test_unusual_text_is_kept_exactly(self):
        text = "<b>naïve</b> \"quoted\" — 'ok' ✓"
        out = findings.parse_findings([finding(evidence=text)])
        self.assertEqual(out[0]["evidence"], text)

    def test_errors_never_carry_the_rejected_value(self):
        with self.assertRaises(findings.FindingsError) as cm:
            findings.parse_findings([finding(severity="SECRET-VALUE")])
        self.assertNotIn("SECRET-VALUE", str(cm.exception))


class TestParseReview(unittest.TestCase):

    def test_changes_requested_needs_the_structured_list(self):
        for meta in (None, {}, {"findings": ["legacy text"]}):
            with self.assertRaises(findings.FindingsError) as cm:
                findings.parse_review(meta, "changes-requested")
            self.assertEqual(cm.exception.reason, "missing-section")

    def test_approval_may_omit_it(self):
        out = findings.parse_review(None, "approved")
        self.assertEqual((out["findings"], out["resolved"],
                          out["reviewed_sha"]), ((), (), None))

    def test_a_present_key_is_parsed_for_every_verdict(self):
        for key in ("structured_findings", "resolved_findings"):
            for bad in ("none", "", {}, 0, None):
                with self.subTest(key=key, value=bad), \
                        self.assertRaises(findings.FindingsError) as cm:
                    findings.parse_review({key: bad}, "approved")
                self.assertEqual(cm.exception.reason, "bad-type")

    def test_findings_need_the_head_they_read(self):
        meta = {"structured_findings": [finding()]}
        with self.assertRaises(findings.FindingsError) as cm:
            findings.parse_review(meta, "changes-requested")
        self.assertEqual(cm.exception.reason, "missing-head")
        meta["reviewed_sha"] = "HEAD"
        with self.assertRaises(findings.FindingsError):
            findings.parse_review(meta, "changes-requested")
        meta["reviewed_sha"] = SHA
        out = findings.parse_review(meta, "changes-requested")
        self.assertEqual(out["reviewed_sha"], SHA)
        self.assertEqual(out["findings"], (finding(),))

    def test_resolved_ids(self):
        out = findings.parse_review(
            {"reviewed_sha": SHA, "resolved_findings": ["F1", "F2"]},
            "approved")
        self.assertEqual(out["resolved"], ("F1", "F2"))
        with self.assertRaises(findings.FindingsError) as cm:
            findings.parse_review(
                {"reviewed_sha": SHA, "resolved_findings": ["F1", "F1"]},
                "approved")
        self.assertEqual(cm.exception.reason, "duplicate-id")
        # One id cannot be both reopened and resolved.
        with self.assertRaises(findings.FindingsError) as cm:
            findings.parse_review(
                {"reviewed_sha": SHA, "structured_findings": [finding()],
                 "resolved_findings": ["F1"]}, "changes-requested")
        self.assertEqual(cm.exception.reason, "conflicting-id")


class TestParseFix(unittest.TestCase):
    """AC2/AC6 — disposition validation."""

    def assertRejects(self, meta, reason, open_ids=("F1",)):
        with self.assertRaises(findings.FindingsError) as cm:
            findings.parse_fix(meta, set(open_ids))
        self.assertEqual(cm.exception.reason, reason)

    def test_every_open_finding_answered(self):
        out = findings.parse_fix(
            {"head_sha": SHA, "dispositions": [fixed(), declined("F2")]},
            {"F1", "F2"})
        self.assertEqual(out["head_sha"], SHA)
        self.assertEqual(out["dispositions"]["F1"]["commit"], SHA)
        self.assertEqual(out["dispositions"]["F2"]["reason"],
                         "the caller already guards it")

    def test_no_dispositions_at_all(self):
        self.assertRejects(None, "missing-section")
        self.assertRejects({"head_sha": SHA}, "missing-section")

    def test_a_finding_left_without_a_disposition(self):
        self.assertRejects({"head_sha": SHA, "dispositions": [fixed()]},
                           "missing-disposition", ("F1", "F2"))
        self.assertRejects({"head_sha": SHA, "dispositions": []},
                           "missing-disposition")

    def test_unknown_and_duplicate_ids(self):
        self.assertRejects({"head_sha": SHA,
                            "dispositions": [fixed(), fixed("F9")]},
                           "unknown-finding")
        self.assertRejects({"head_sha": SHA,
                            "dispositions": [fixed(), declined()]},
                           "duplicate-id")

    def test_fixed_needs_commit_and_test(self):
        for key in ("commit", "test"):
            raw = fixed()
            del raw[key]
            self.assertRejects({"head_sha": SHA, "dispositions": [raw]},
                               "missing-section")
        self.assertRejects({"head_sha": SHA, "dispositions": [
            fixed(commit="not-a-sha")]}, "missing-head")
        self.assertRejects({"head_sha": SHA, "dispositions": [
            fixed(test="")]}, "bad-text")

    def test_declined_needs_a_reason(self):
        raw = declined()
        del raw["reason"]
        self.assertRejects({"head_sha": SHA, "dispositions": [raw]},
                           "missing-section")
        self.assertRejects({"head_sha": SHA, "dispositions": [
            declined(reason="a\nb")]}, "bad-text")

    def test_unknown_disposition_and_keys(self):
        self.assertRejects({"head_sha": SHA, "dispositions": [
            fixed(disposition="ignored")]}, "bad-value")
        self.assertRejects({"head_sha": SHA, "dispositions": [
            fixed(note="x")]}, "unknown-key")

    def test_the_fix_head_is_required(self):
        self.assertRejects({"dispositions": [fixed()]}, "missing-head")


class TestSummarize(unittest.TestCase):

    def test_ids_severity_and_location_only(self):
        rows = [{"finding_id": "F1", "severity": "major",
                 "path": "src/app.py", "line": 3,
                 "evidence": "never in a summary"},
                {"finding_id": "F2", "severity": "nit", "path": "README.md",
                 "line": None, "evidence": "x"}]
        self.assertEqual(findings.summarize(rows),
                         "F1 major src/app.py:3, F2 nit README.md")
        self.assertEqual(findings.summarize(rows, limit=1),
                         "F1 major src/app.py:3 (+1 more)")


if __name__ == "__main__":
    unittest.main()
