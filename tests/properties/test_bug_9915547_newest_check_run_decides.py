#!/usr/bin/env python3
"""Property test for the bug fixed inside 9915547 (#79), sub-commit
"fix(verification): judge a context by its newest check run".

``evaluate_checks`` kept the *last listed* run per required context, so
when a context ran more than once on one head (the test guard re-runs
when a label changes) a stale run listed last decided the verdict.

Property (``_newest_per_context`` docstring): GitHub check-run ids only
grow, so when every id is decimal the run with the highest id decides
its context — the verdict does not depend on the listing order and
equals the verdict over only the newest run of each context.

Run:  python3 -m unittest discover -s tests -v
"""

import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.verification.contract import (  # noqa: E402
    VerificationContract, evaluate_checks)

SEED = 79
CASES = 300
_CONTEXTS = ("Unit tests", "Test guard", "Security Scan")
_OUTCOMES = (("completed", "success"), ("completed", "failure"),
             ("completed", "skipped"), ("in_progress", None),
             ("queued", None))


def _contract(rng):
    contexts = rng.sample(_CONTEXTS, rng.randint(1, len(_CONTEXTS)))
    return VerificationContract(provider="github", contexts=contexts,
                                conclusions=("success",),
                                acceptance_commands=[])


def _runs(rng):
    """1-3 runs per context plus an unrelated one; ids are distinct
    decimals, as strings or ints, in a random listing order."""
    runs = []
    ids = rng.sample(range(1, 10_000), 12)
    for name in _CONTEXTS + ("third-party",):
        for _ in range(rng.randint(0, 3)):
            status, conclusion = rng.choice(_OUTCOMES)
            run_id = ids.pop()
            runs.append({"id": rng.choice((run_id, str(run_id))),
                         "name": name, "status": status,
                         "conclusion": conclusion, "app": "github-actions",
                         "details_url": f"https://ci.test/{run_id}"})
    rng.shuffle(runs)
    return runs


def _verdict(result):
    return result["status"], sorted(result["reasons"])


def _newest_only(runs):
    newest = {}
    for run in runs:
        best = newest.get(run["name"])
        if best is None or int(run["id"]) > int(best["id"]):
            newest[run["name"]] = run
    return list(newest.values())


class NewestCheckRunDecides(unittest.TestCase):

    def test_reported_case(self):
        # The guard re-ran green (id 20) after a red run (id 10); GitHub
        # lists the stale red run last.
        contract = VerificationContract(
            provider="github", contexts=["Test guard"],
            conclusions=("success",), acceptance_commands=[])
        green = {"id": "20", "name": "Test guard", "status": "completed",
                 "conclusion": "success"}
        red = {"id": "10", "name": "Test guard", "status": "completed",
               "conclusion": "failure"}
        self.assertEqual(
            evaluate_checks([green, red], contract)["status"], "passed")
        self.assertEqual(
            evaluate_checks([red, green], contract)["status"], "passed")

    def test_listing_order_never_changes_the_verdict(self):
        rng = random.Random(SEED)
        for _ in range(CASES):
            contract = _contract(rng)
            runs = _runs(rng)
            shuffled = list(runs)
            rng.shuffle(shuffled)
            with self.subTest(contexts=contract.contexts, runs=runs,
                              shuffled=shuffled):
                self.assertEqual(
                    _verdict(evaluate_checks(shuffled, contract)),
                    _verdict(evaluate_checks(runs, contract)))

    def test_verdict_is_the_newest_runs_verdict(self):
        rng = random.Random(SEED + 1)
        for _ in range(CASES):
            contract = _contract(rng)
            runs = _runs(rng)
            with self.subTest(contexts=contract.contexts, runs=runs):
                self.assertEqual(
                    _verdict(evaluate_checks(runs, contract)),
                    _verdict(evaluate_checks(_newest_only(runs), contract)))


if __name__ == "__main__":
    unittest.main()
