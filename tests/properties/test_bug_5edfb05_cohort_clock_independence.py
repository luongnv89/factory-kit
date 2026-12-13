#!/usr/bin/env python3
"""Property test for the bug fixed in 5edfb05 (#93).

The scripted dogfood cohort's ``human_approved_merged_30d`` verdict
depended on the date the suite ran: ``merged_at`` came from event rows
the durable store stamps with the real wall clock, and the evaluation
compared it with the fixture's declared 30-day window.

Property (the fix's message): the cohort's target verdicts and measured
values are the same whatever the wall clock reads — the simulated clock
starts at the declared window start, and every merge lands inside the
window.

Run:  python3 -m unittest discover -s tests -v
"""

import contextlib
import json
import random
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools" / "probes"))

import dogfood_cohort as dc  # noqa: E402
from factory_kit.durable import store as _store  # noqa: E402

SEED = 93
CASES = 6
#: Days between the declared window start and the simulated "today".
MAX_DAYS = 3650


def _run_at(wall_epoch):
    """Run the cohort with the wall clock reading ``wall_epoch``, moved
    at its sources (``time.time`` and every importer of the store's
    ``_utcnow``), never through a seam the probe consumes."""
    real_time = time.time
    offset = wall_epoch - real_time()

    def fake_time():
        return real_time() + offset

    def fake_utcnow():
        return datetime.fromtimestamp(fake_time(), timezone.utc).isoformat(
            timespec="milliseconds")

    stamped = [name for name, mod in list(sys.modules.items())
               if name.startswith("factory_kit")
               and getattr(mod, "_utcnow", None) is _store._utcnow]
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch("time.time", fake_time))
        for name in stamped:
            stack.enter_context(mock.patch(f"{name}._utcnow", fake_utcnow))
        return dc.run()


def _verdicts(report):
    return {r["id"]: (r["verdict"], r["measured"])
            for r in report["targets"]["results"]}


class CohortVerdictsIgnoreTheWallClock(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cohort = json.loads((dc.FIXTURES / "cohort.json").read_text())
        declared = cohort["protocol"]["observation_window"]["declared_start"]
        cls.start = dc._iso_to_epoch(declared)
        cls.window_end = cls.start + dc.WINDOW_DAYS * 86400
        cls.in_window = _run_at(cls.start + 86400)

    def _check(self, wall_epoch):
        report = _run_at(wall_epoch)
        self.assertEqual(_verdicts(report), _verdicts(self.in_window))
        merged = [r for r in report["issues"] if r["stages"]["merged"]]
        self.assertTrue(merged)
        for rec in merged:
            self.assertLessEqual(dc._iso_to_epoch(rec["merged_at"]),
                                 self.window_end)

    def test_reported_case(self):
        # #93: the suite runs a year after the declared window opened.
        self.assertEqual(
            _verdicts(self.in_window)["human_approved_merged_30d"][0],
            "pass")
        self._check(self.start + 365 * 86400)

    def test_verdicts_are_the_same_on_any_date(self):
        rng = random.Random(SEED)
        for _ in range(CASES):
            days = rng.uniform(-MAX_DAYS, MAX_DAYS)
            with self.subTest(days_from_window_start=round(days, 2)):
                self._check(self.start + days * 86400)


if __name__ == "__main__":
    unittest.main()
