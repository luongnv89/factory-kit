#!/usr/bin/env python3
"""The security-scan gate fails what it must and nothing else (#80).

tools/security/scan_gate.py is the part of the recipe workflow that the
scanners leave open: Semgrep's "at or above" severity threshold and its
accepted-findings baseline, and OSV-Scanner's CVSS threshold. These
tests run offline on captured report shapes — the seeded findings below
are the ones the documented manual run in docs/recipes/
security-scanning.md produces with the real scanners.

Run:  python3 -m unittest tests.security.test_scan_gate -v
"""

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "tools" / "security" / "scan_gate.py"

_spec = importlib.util.spec_from_file_location("scan_gate", GATE)
scan_gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scan_gate)

# The seeded Semgrep pattern: user input reaching a shell.
SEEDED_APP = (
    "import subprocess\n"
    "import flask\n"
    "app = flask.Flask(__name__)\n"
    "\n"
    "@app.route('/run')\n"
    "def run():\n"
    "    cmd = flask.request.args.get('cmd')\n"
    "    return subprocess.check_output(cmd, shell=True)\n"
    "\n"
    "def other():\n"
    "    return subprocess.check_output(['ls'], shell=True)\n"
)
SHELL_RULE = ("python.lang.security.audit.subprocess-shell-true."
              "subprocess-shell-true")


def _result(rule, path, line, severity, end=None):
    """One result shaped like semgrep 1.186 OSS --json output, including
    the login-gated fields it fills with "requires login"."""
    return {
        "check_id": rule,
        "path": path,
        "start": {"line": line, "col": 5, "offset": 0},
        "end": {"line": end or line, "col": 50, "offset": 0},
        "extra": {"severity": severity, "message": "seeded finding",
                  "fingerprint": "requires login",
                  "lines": "requires login"},
    }


def _osv(*groups, path="requirements.txt"):
    """An osv-scanner 2.7 --format json report for one package."""
    return {"results": [{
        "source": {"path": path, "type": "lockfile"},
        "packages": [{
            "package": {"name": "django", "version": "2.2.0",
                        "ecosystem": "PyPI"},
            "groups": [{"ids": list(ids), "max_severity": score}
                       for ids, score in groups],
        }],
    }]}


class _Repo(unittest.TestCase):
    """A temporary checkout holding the seeded source file."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        Path(self.root, "app.py").write_text(SEEDED_APP, encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def write_json(self, name, data):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        return path

    def entry(self, line, rule=SHELL_RULE, reason="accepted for a test"):
        digest = scan_gate.lines_digest(self.root, "app.py", line, line)
        self.assertIsNotNone(digest)
        return {"rule": rule, "path": "app.py", "lines_sha256": digest,
                "reason": reason}

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = scan_gate.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class TestSemgrepThreshold(_Repo):
    def test_seeded_pattern_fails_the_check(self):
        report = self.write_json("semgrep.json", {"results": [
            _result(SHELL_RULE, "app.py", 8, "ERROR")]})
        code, out, _ = self.run_main(
            "semgrep", report, "--threshold", "ERROR",
            "--root", self.root,
            "--baseline", os.path.join(self.root, "absent.json"))
        self.assertEqual(code, 1)
        self.assertIn("::error file=app.py,line=8::" + SHELL_RULE, out)

    def test_clean_report_passes(self):
        report = self.write_json("semgrep.json", {"results": []})
        code, _, _ = self.run_main("semgrep", report, "--root", self.root)
        self.assertEqual(code, 0)

    def test_threshold_is_at_or_above(self):
        report = {"results": [
            _result("r.info", "app.py", 1, "INFO"),
            _result("r.warning", "app.py", 2, "WARNING"),
            _result("r.error", "app.py", 3, "ERROR")]}

        def rules(threshold):
            blocking, _, _ = scan_gate.semgrep_gate(
                report, threshold, [], self.root)
            return sorted(f["rule"] for f in blocking)

        self.assertEqual(rules("ERROR"), ["r.error"])
        self.assertEqual(rules("WARNING"), ["r.error", "r.warning"])
        self.assertEqual(rules("info"), ["r.error", "r.info", "r.warning"])

    def test_newer_severity_names_fold_onto_the_levels(self):
        report = {"results": [
            _result("r.low", "app.py", 1, "LOW"),
            _result("r.medium", "app.py", 2, "MEDIUM"),
            _result("r.high", "app.py", 3, "HIGH"),
            _result("r.critical", "app.py", 4, "CRITICAL")]}
        blocking, _, _ = scan_gate.semgrep_gate(
            report, "ERROR", [], self.root)
        self.assertEqual(sorted(f["rule"] for f in blocking),
                         ["r.critical", "r.high"])

    def test_unknown_or_missing_severity_always_fails(self):
        odd = _result("r.odd", "app.py", 1, "EXPERIMENT")
        blank = _result("r.blank", "app.py", 2, "")
        del blank["extra"]["severity"]
        blocking, _, _ = scan_gate.semgrep_gate(
            {"results": [odd, blank]}, "ERROR", [], self.root)
        self.assertEqual(sorted(f["rule"] for f in blocking),
                         ["r.blank", "r.odd"])

    def test_unknown_threshold_is_a_usage_error(self):
        report = self.write_json("semgrep.json", {"results": []})
        code, _, err = self.run_main(
            "semgrep", report, "--threshold", "SEVERE")
        self.assertEqual(code, 2)
        self.assertIn("unknown semgrep threshold", err)

    def test_missing_or_malformed_report_is_a_usage_error(self):
        code, _, err = self.run_main(
            "semgrep", os.path.join(self.root, "nope.json"))
        self.assertEqual((code, "not found" in err), (2, True))
        bad = self.write_json("bad.json", {"errors": []})
        code, _, err = self.run_main("semgrep", bad, "--root", self.root)
        self.assertEqual(code, 2)
        self.assertIn('no "results" list', err)


class TestSemgrepBaseline(_Repo):
    def test_accepted_finding_passes(self):
        report = {"results": [_result(SHELL_RULE, "app.py", 8, "ERROR")]}
        blocking, accepted, stale = scan_gate.semgrep_gate(
            report, "ERROR", [self.entry(8)], self.root)
        self.assertEqual((blocking, stale), ([], []))
        self.assertEqual(accepted[0]["reason"], "accepted for a test")

    def test_new_finding_of_an_accepted_rule_in_the_same_file_fails(self):
        # "requires login" is the same for both findings; only the source
        # lines tell them apart.
        report = {"results": [_result(SHELL_RULE, "app.py", 8, "ERROR"),
                              _result(SHELL_RULE, "app.py", 11, "ERROR")]}
        blocking, accepted, _ = scan_gate.semgrep_gate(
            report, "ERROR", [self.entry(8)], self.root)
        self.assertEqual([f["line"] for f in blocking], [11])
        self.assertEqual([f["line"] for f in accepted], [8])

    def test_a_copy_of_an_accepted_line_still_fails(self):
        # Same rule, same file, identical source text: one entry accepts
        # one finding, so the copy blocks.
        text = SEEDED_APP + "\ndef again():\n" + \
            "    return subprocess.check_output(cmd, shell=True)\n"
        Path(self.root, "app.py").write_text(text, encoding="utf-8")
        entry = self.entry(8)
        copy = len(text.splitlines())
        self.assertEqual(
            scan_gate.lines_digest(self.root, "app.py", copy, copy),
            entry["lines_sha256"])
        report = {"results": [_result(SHELL_RULE, "app.py", 8, "ERROR"),
                              _result(SHELL_RULE, "app.py", copy, "ERROR")]}
        blocking, accepted, stale = scan_gate.semgrep_gate(
            report, "ERROR", [entry], self.root)
        self.assertEqual([f["line"] for f in accepted], [8])
        self.assertEqual([f["line"] for f in blocking], [copy])
        self.assertEqual(stale, [])

    def test_editing_an_accepted_line_fails_and_reports_stale(self):
        entry = self.entry(8)
        text = SEEDED_APP.replace("check_output(cmd, shell=True)",
                                  "check_output(cmd + ' -x', shell=True)")
        Path(self.root, "app.py").write_text(text, encoding="utf-8")
        report = {"results": [_result(SHELL_RULE, "app.py", 8, "ERROR")]}
        blocking, accepted, stale = scan_gate.semgrep_gate(
            report, "ERROR", [entry], self.root)
        self.assertEqual((len(blocking), accepted), (1, []))
        self.assertEqual(stale, [entry])

    def test_reindenting_an_accepted_line_keeps_it_accepted(self):
        entry = self.entry(8)
        text = SEEDED_APP.replace("    return subprocess.check_output(cmd",
                                  "        return subprocess.check_output(cmd")
        Path(self.root, "app.py").write_text(text, encoding="utf-8")
        report = {"results": [_result(SHELL_RULE, "app.py", 8, "ERROR")]}
        blocking, _, _ = scan_gate.semgrep_gate(
            report, "ERROR", [entry], self.root)
        self.assertEqual(blocking, [])

    def test_unreadable_source_never_matches(self):
        entry = self.entry(8)
        for result in (_result(SHELL_RULE, "gone.py", 8, "ERROR"),
                       _result(SHELL_RULE, "app.py", 999, "ERROR")):
            entry_for = dict(entry, path=result["path"])
            blocking, accepted, _ = scan_gate.semgrep_gate(
                {"results": [result]}, "ERROR", [entry_for], self.root)
            self.assertEqual((len(blocking), accepted), (1, []))
            self.assertIsNone(blocking[0]["lines_sha256"])

    def test_baseline_entry_needs_a_reason(self):
        path = self.write_json("baseline.json", {
            "version": 1, "accepted": [self.entry(8, reason=" ")]})
        with self.assertRaises(scan_gate.GateError):
            scan_gate.load_baseline(path)
        report = self.write_json("semgrep.json", {"results": []})
        code, _, err = self.run_main("semgrep", report, "--baseline", path,
                                     "--root", self.root)
        self.assertEqual(code, 2)
        self.assertIn("reason", err)

    def test_baseline_needs_its_version(self):
        path = self.write_json("baseline.json", {"accepted": []})
        with self.assertRaises(scan_gate.GateError):
            scan_gate.load_baseline(path)

    def test_missing_baseline_file_accepts_nothing(self):
        self.assertEqual(
            scan_gate.load_baseline(os.path.join(self.root, "none.json")),
            [])

    def test_suggest_prints_entries_with_empty_reasons(self):
        report = self.write_json("semgrep.json", {"results": [
            _result(SHELL_RULE, "app.py", 8, "ERROR")]})
        code, out, _ = self.run_main("semgrep", report, "--suggest",
                                     "--root", self.root)
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["accepted"],
                         [dict(self.entry(8), reason="")])


class TestOsvThreshold(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._tmp.cleanup()

    def run_osv(self, report, *argv):
        path = os.path.join(self._tmp.name, "osv.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(report, fh)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            code = scan_gate.main(["osv", path, *argv])
        return code, out.getvalue()

    def test_seeded_vulnerable_dependency_fails(self):
        code, out = self.run_osv(_osv(
            (("PYSEC-2019-10", "GHSA-6c7v-2f49-8h26"), "6.9"),
            (("PYSEC-2019-11", "GHSA-c4qh-4vgv-qc6g"), "8.7")))
        self.assertEqual(code, 1)
        self.assertIn("PYSEC-2019-11", out)
        self.assertIn("below threshold", out)

    def test_stdlib_only_repo_passes(self):
        # --allow-no-lockfiles with nothing to scan.
        self.assertEqual(self.run_osv({"results": []})[0], 0)
        self.assertEqual(self.run_osv({"results": None})[0], 0)
        self.assertEqual(self.run_osv({})[0], 0)

    def test_threshold_is_at_or_above(self):
        report = _osv((("A",), "6.9"), (("B",), "7.0"), (("C",), "9.8"))

        def ids(threshold):
            blocking, _ = scan_gate.osv_gate(report, threshold)
            return sorted(i for item in blocking for i in item["ids"])

        self.assertEqual(ids("HIGH"), ["B", "C"])
        self.assertEqual(ids("7"), ["B", "C"])
        self.assertEqual(ids("critical"), ["C"])
        self.assertEqual(ids("MEDIUM"), ["A", "B", "C"])
        self.assertEqual(ids("0"), ["A", "B", "C"])

    def test_vulnerability_without_a_score_fails(self):
        for score in (None, "", "n/a"):
            blocking, _ = scan_gate.osv_gate(_osv((("X",), score)),
                                             "CRITICAL")
            self.assertEqual(len(blocking), 1, score)

    def test_bad_threshold_is_a_usage_error(self):
        self.assertEqual(self.run_osv({"results": []}, "--threshold",
                                      "SEVERE")[0], 2)
        self.assertEqual(self.run_osv({"results": []}, "--threshold",
                                      "11")[0], 2)

    def test_malformed_report_is_a_usage_error(self):
        self.assertEqual(self.run_osv([])[0], 2)
        self.assertEqual(self.run_osv({"results": {}})[0], 2)


class TestRepoBaseline(unittest.TestCase):
    """This repository's own accepted findings stay valid and current."""

    def test_semgrep_baseline_loads_and_every_entry_has_a_reason(self):
        entries = scan_gate.load_baseline(ROOT / ".semgrep-baseline.json")
        self.assertTrue(entries)
        for entry in entries:
            self.assertTrue(entry["reason"].strip())

    def test_every_semgrep_entry_still_matches_its_source(self):
        # An entry whose lines changed would let the finding fail again
        # and leave a stale entry behind; catch that here, offline.
        for entry in scan_gate.load_baseline(
                ROOT / ".semgrep-baseline.json"):
            path = ROOT / entry["path"]
            count = len(path.read_text(encoding="utf-8").splitlines())
            found = any(
                scan_gate.lines_digest(str(ROOT), entry["path"], start,
                                       end) == entry["lines_sha256"]
                for start in range(1, count + 1)
                for end in range(start, min(start + 4, count + 1)))
            self.assertTrue(found, entry)

    def test_gitleaksignore_holds_fingerprints_only(self):
        lines = (ROOT / ".gitleaksignore").read_text(
            encoding="utf-8").splitlines()
        prints = [ln for ln in lines if ln.strip() and
                  not ln.startswith("#")]
        self.assertTrue(prints)
        for line in prints:
            commit, path, rule, number = line.rsplit(":", 3)
            self.assertRegex(commit, r"^[0-9a-f]{40}$")
            self.assertTrue(path and rule)
            self.assertTrue(number.isdigit())


if __name__ == "__main__":
    unittest.main()
