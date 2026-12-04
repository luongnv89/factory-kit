#!/usr/bin/env python3
"""Severity and baseline gate for the security-scan recipe (#80).

The recipe workflow (.github/workflows/security.yml) runs three free
scanners on every PR head. Gitleaks and OSV-Scanner decide most of the
outcome themselves; this script is the part they leave open:

- semgrep  — keep findings at or above a severity threshold, then drop
  the ones an accepted-findings baseline names. Semgrep's own --severity
  flag matches one level exactly, so "at or above" is decided here.
- osv      — fail on any vulnerability group whose CVSS max_severity is
  at or above a threshold. Accepted vulnerabilities are removed earlier,
  by OSV-Scanner itself, through osv-scanner.toml.

Fail closed: a severity the gate does not know, an unreadable source line
or a vulnerability without a score counts as a finding, never as a pass.
A report that is missing or malformed is a usage error (exit 2), which
also fails the check.

Stdlib only, so the recipe can copy it into any repository.

Usage:
  python3 tools/security/scan_gate.py semgrep semgrep.json \
      --threshold ERROR --baseline .semgrep-baseline.json
  python3 tools/security/scan_gate.py semgrep semgrep.json --suggest
  python3 tools/security/scan_gate.py osv osv.json --threshold HIGH

Exit codes: 0 pass, 1 blocking findings, 2 usage error or bad input.
"""

import argparse
import hashlib
import json
import os
import sys

#: Semgrep rule severities, lowest first. The newer LOW/MEDIUM/HIGH/
#: CRITICAL names fold onto the same three levels. Anything else is
#: unknown and always blocks.
SEMGREP_LEVELS = {"INFO": 0, "WARNING": 1, "ERROR": 2,
                  "LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 2}

#: CVSS v3 qualitative bands (lower bound of each band).
CVSS_BANDS = {"LOW": 0.1, "MEDIUM": 4.0, "HIGH": 7.0, "CRITICAL": 9.0}

BASELINE_VERSION = 1


class GateError(Exception):
    """Bad input: a missing or malformed report, baseline or threshold."""


def _load_json(path, what):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise GateError(f"{what} not found: {path}") from None
    except (OSError, ValueError) as exc:
        raise GateError(f"{what} unreadable: {path}: {exc}") from None


# -- semgrep -----------------------------------------------------------------

def semgrep_threshold(name):
    level = SEMGREP_LEVELS.get(str(name).strip().upper())
    if level is None:
        raise GateError(f"unknown semgrep threshold {name!r} — use one of "
                        "INFO, WARNING, ERROR")
    return level


def lines_digest(root, path, start, end):
    """sha256 of the matched source lines, read from the checked-out tree.

    Semgrep OSS without a login writes "requires login" in both
    extra.lines and extra.fingerprint, so neither can key a baseline.
    Each line is stripped so re-indenting does not change the key.
    Returns None when the lines cannot be read: such a finding can never
    match a baseline entry, so it keeps blocking.
    """
    if (not isinstance(path, str) or not isinstance(start, int)
            or not isinstance(end, int) or start < 1 or end < start):
        return None
    full = os.path.join(root, path)
    try:
        with open(full, encoding="utf-8", errors="strict") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if end > len(lines):
        return None
    text = "\n".join(line.strip() for line in lines[start - 1:end])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_baseline(path):
    """Accepted findings: {"version": 1, "accepted": [entry, ...]}.

    Each entry needs rule, path, lines_sha256 and a non-empty reason —
    the reason is what the reviewing PR approves. A missing file is an
    empty baseline."""
    if not path or not os.path.exists(path):
        return []
    data = _load_json(path, "baseline")
    if not isinstance(data, dict) or data.get("version") != BASELINE_VERSION:
        raise GateError(f"baseline {path}: expected an object with "
                        f'"version": {BASELINE_VERSION}')
    entries = data.get("accepted")
    if not isinstance(entries, list):
        raise GateError(f'baseline {path}: "accepted" must be a list')
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise GateError(f"baseline {path}: accepted[{i}] is not an "
                            "object")
        for key in ("rule", "path", "lines_sha256", "reason"):
            value = entry.get(key)
            if not isinstance(value, str) or not value.strip():
                raise GateError(f"baseline {path}: accepted[{i}].{key} "
                                "must be a non-empty string")
    return entries


def _finding(result, root):
    extra = result.get("extra") or {}
    start = (result.get("start") or {}).get("line")
    end = (result.get("end") or {}).get("line")
    severity = str(extra.get("severity") or "").strip().upper()
    return {
        "rule": result.get("check_id"),
        "path": result.get("path"),
        "line": start,
        "severity": severity or "UNKNOWN",
        "level": SEMGREP_LEVELS.get(severity),
        "message": " ".join(str(extra.get("message") or "").split()),
        "lines_sha256": lines_digest(root, result.get("path"), start, end),
    }


def semgrep_gate(report, threshold, baseline, root="."):
    """Return (blocking, accepted, stale) finding lists."""
    if not isinstance(report, dict) or not isinstance(
            report.get("results"), list):
        raise GateError('semgrep report has no "results" list')
    level = semgrep_threshold(threshold)
    # Each entry accepts one finding: a copy of an accepted line in the
    # same file is a new finding and still blocks.
    entries = {}
    for entry in baseline:
        key = (entry["rule"], entry["path"], entry["lines_sha256"])
        entries.setdefault(key, []).append(entry)
    unused = {key: list(group) for key, group in entries.items()}
    blocking, accepted = [], []
    for result in report["results"]:
        if not isinstance(result, dict):
            raise GateError("semgrep report has a non-object result")
        finding = _finding(result, root)
        # Unknown severity always blocks; a known one blocks at or
        # above the threshold.
        if finding["level"] is not None and finding["level"] < level:
            continue
        key = (finding["rule"], finding["path"], finding["lines_sha256"])
        if finding["lines_sha256"] is not None and unused.get(key):
            entry = unused[key].pop(0)
            accepted.append(dict(finding, reason=entry["reason"]))
            continue
        blocking.append(finding)
    stale = [entry for group in unused.values() for entry in group]
    return blocking, accepted, stale


def suggest_entries(findings):
    """Baseline entries for findings, reason left for the author."""
    return [{"rule": f["rule"], "path": f["path"],
             "lines_sha256": f["lines_sha256"], "reason": ""}
            for f in findings if f["lines_sha256"]]


# -- osv ---------------------------------------------------------------------

def osv_threshold(value):
    text = str(value).strip().upper()
    if text in CVSS_BANDS:
        return CVSS_BANDS[text]
    try:
        score = float(text)
    except ValueError:
        raise GateError(f"unknown OSV threshold {value!r} — use LOW, "
                        "MEDIUM, HIGH, CRITICAL or a CVSS score") from None
    if not 0.0 <= score <= 10.0:
        raise GateError(f"OSV threshold {value!r} is outside 0-10")
    return score


def osv_gate(report, threshold):
    """Return (blocking, below) vulnerability-group lists."""
    if not isinstance(report, dict):
        raise GateError("OSV report is not an object")
    results = report.get("results")
    if results is None:
        results = []
    if not isinstance(results, list):
        raise GateError('OSV report "results" is not a list')
    limit = osv_threshold(threshold)
    blocking, below = [], []
    for result in results:
        source = ((result or {}).get("source") or {}).get("path")
        for package in (result or {}).get("packages") or []:
            info = (package or {}).get("package") or {}
            for group in (package or {}).get("groups") or []:
                raw = (group or {}).get("max_severity")
                try:
                    score = float(raw)
                except (TypeError, ValueError):
                    score = None
                item = {
                    "source": source,
                    "package": info.get("name"),
                    "version": info.get("version"),
                    "ecosystem": info.get("ecosystem"),
                    "ids": list((group or {}).get("ids") or []),
                    "max_severity": raw if raw not in (None, "") else None,
                }
                if score is None or score >= limit:
                    blocking.append(item)
                else:
                    below.append(item)
    return blocking, below


# -- CLI ---------------------------------------------------------------------

def _annotate(finding):
    """A GitHub Actions error annotation, plain text elsewhere."""
    where = f"file={finding['path']},line={finding['line']}"
    return (f"::error {where}::{finding['rule']} "
            f"[{finding['severity']}] {finding['message']}")


def _run_semgrep(args):
    report = _load_json(args.report, "semgrep report")
    baseline = [] if args.suggest else load_baseline(args.baseline)
    blocking, accepted, stale = semgrep_gate(
        report, args.threshold, baseline, args.root)
    if args.suggest:
        print(json.dumps({"version": BASELINE_VERSION,
                          "accepted": suggest_entries(blocking)},
                         indent=2))
        return 0
    for finding in accepted:
        print(f"accepted  {finding['rule']}  {finding['path']}:"
              f"{finding['line']}  ({finding['reason']})")
    for entry in stale:
        print(f"stale baseline entry (matches no finding): "
              f"{entry['rule']}  {entry['path']}")
    for finding in blocking:
        note = "" if finding["lines_sha256"] else " (source unreadable)"
        if finding["level"] is None:
            note += " (unknown severity)"
        print(_annotate(finding) + note)
    print(f"semgrep gate: {len(blocking)} blocking, {len(accepted)} "
          f"accepted, {len(stale)} stale — threshold "
          f"{args.threshold.upper()}")
    return 1 if blocking else 0


def _run_osv(args):
    report = _load_json(args.report, "OSV report")
    blocking, below = osv_gate(report, args.threshold)
    for item in below:
        print(f"below threshold  {item['package']} {item['version']}  "
              f"{','.join(item['ids'])}  (CVSS {item['max_severity']})")
    for item in blocking:
        score = item["max_severity"] or "unknown"
        print(f"::error file={item['source']}::{item['ecosystem']} "
              f"{item['package']} {item['version']}: "
              f"{','.join(item['ids'])} (CVSS {score})")
    print(f"osv gate: {len(blocking)} blocking, {len(below)} below "
          f"threshold {args.threshold}")
    return 1 if blocking else 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="scan_gate.py",
        description="Severity and baseline gate for the security-scan "
                    "recipe.")
    sub = parser.add_subparsers(dest="scanner", required=True)
    sg = sub.add_parser("semgrep", help="gate a semgrep --json report")
    sg.add_argument("report")
    sg.add_argument("--threshold", default="ERROR",
                    help="INFO, WARNING or ERROR (default ERROR)")
    sg.add_argument("--baseline", default=".semgrep-baseline.json")
    sg.add_argument("--root", default=".",
                    help="checkout the report's paths are relative to")
    sg.add_argument("--suggest", action="store_true",
                    help="print baseline entries for the current "
                         "findings instead of gating")
    osv = sub.add_parser("osv", help="gate an osv-scanner --format json "
                                     "report")
    osv.add_argument("report")
    osv.add_argument("--threshold", default="HIGH",
                     help="LOW, MEDIUM, HIGH, CRITICAL or a CVSS score "
                          "(default HIGH = 7.0)")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.scanner == "semgrep":
            return _run_semgrep(args)
        return _run_osv(args)
    except GateError as exc:
        print(f"scan_gate: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
