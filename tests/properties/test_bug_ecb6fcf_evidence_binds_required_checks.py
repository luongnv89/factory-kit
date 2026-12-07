#!/usr/bin/env python3
"""Property test for the bug fixed in ecb6fcf (#74).

An approval request binds a digest of the verification evidence. The
digest used to cover every check run on the head in the order GitHub
listed them, so a third-party (non-required) check finishing after the
evidence was captured, or a reordered listing, voided a live request.

Properties (``binding_checks`` docstring and the fix's message):

- the digest does not depend on the order of the check runs;
- a non-required run, whatever it reports, never moves the digest;
- a required run changing its conclusion does move it.

Run:  python3 -m unittest discover -s tests -v
"""

import copy
import json
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.approval.service import _evidence_digest  # noqa: E402

SEED = 74
CASES = 200
_CONCLUSIONS = ("success", "failure", "neutral", "skipped", "cancelled",
                "timed_out", None)
_STATUSES = ("completed", "in_progress", "queued")


def _run(rng, name, run_id, required):
    return {"id": str(run_id), "name": name,
            "status": rng.choice(_STATUSES),
            "conclusion": rng.choice(_CONCLUSIONS),
            "app": rng.choice(("github-actions", "third-party", "bot")),
            "details_url": f"https://ci.test/{run_id}",
            "required": required}


def _evidence(rng):
    """One verification_evidence row: 1-4 required runs with distinct
    names and 0-4 non-required ones, in a random order."""
    required = [_run(rng, f"required-{i}", 100 + i, True)
                for i in range(rng.randint(1, 4))]
    other = [_run(rng, f"extra-{i}", 200 + i, False)
             for i in range(rng.randint(0, 4))]
    checks = required + other
    rng.shuffle(checks)
    return {"status": "verified",
            "head_sha": "%040x" % rng.getrandbits(160),
            "base_name": "main",
            "base_sha": "%040x" % rng.getrandbits(160),
            "checks": json.dumps(checks),
            "review_id": f"rev-{rng.randint(1, 9)}",
            "review_session": f"sess-{rng.randint(1, 9)}",
            "contract_digest": "%064x" % rng.getrandbits(256)}


def _with_checks(evidence, checks):
    return dict(evidence, checks=json.dumps(checks))


class EvidenceDigestBindsRequiredChecksOnly(unittest.TestCase):

    def test_reported_case(self):
        # #74: a third-party run finishes after the evidence was captured.
        required = {"id": "1", "name": "Unit tests", "status": "completed",
                    "conclusion": "success", "app": "github-actions",
                    "details_url": "https://ci.test/1", "required": True}
        slow = {"id": "9", "name": "third-party scan",
                "status": "in_progress", "conclusion": None,
                "app": "third-party", "details_url": "https://ci.test/9",
                "required": False}
        before = {"status": "verified", "head_sha": "a" * 40,
                  "base_name": "main", "base_sha": "b" * 40,
                  "checks": json.dumps([required, slow]),
                  "review_id": "r", "review_session": "s",
                  "contract_digest": "c" * 64}
        done = dict(slow, status="completed", conclusion="failure")
        after = _with_checks(before, [done, required])
        self.assertEqual(_evidence_digest(before), _evidence_digest(after))

    def test_order_of_runs_never_matters(self):
        rng = random.Random(SEED)
        for _ in range(CASES):
            evidence = _evidence(rng)
            checks = json.loads(evidence["checks"])
            shuffled = list(checks)
            rng.shuffle(shuffled)
            with self.subTest(checks=checks, shuffled=shuffled):
                self.assertEqual(
                    _evidence_digest(evidence),
                    _evidence_digest(_with_checks(evidence, shuffled)))

    def test_non_required_runs_never_move_the_digest(self):
        rng = random.Random(SEED + 1)
        for _ in range(CASES):
            evidence = _evidence(rng)
            checks = json.loads(evidence["checks"])
            required = [c for c in checks if c["required"]]
            # Drop, rewrite and add non-required runs at random.
            changed = list(required)
            for c in checks:
                if not c["required"] and rng.random() < 0.6:
                    changed.append(_run(rng, c["name"], c["id"], False))
            for i in range(rng.randint(0, 3)):
                changed.append(_run(rng, f"late-{i}", 300 + i, False))
            rng.shuffle(changed)
            with self.subTest(checks=checks, changed=changed):
                self.assertEqual(
                    _evidence_digest(evidence),
                    _evidence_digest(_with_checks(evidence, changed)))

    def test_required_run_change_moves_the_digest(self):
        rng = random.Random(SEED + 2)
        for _ in range(CASES):
            evidence = _evidence(rng)
            checks = json.loads(evidence["checks"])
            changed = copy.deepcopy(checks)
            target = rng.choice([c for c in changed if c["required"]])
            target["conclusion"] = rng.choice(
                [c for c in _CONCLUSIONS if c != target["conclusion"]])
            with self.subTest(checks=checks, changed=changed):
                self.assertNotEqual(
                    _evidence_digest(evidence),
                    _evidence_digest(_with_checks(evidence, changed)))


if __name__ == "__main__":
    unittest.main()
