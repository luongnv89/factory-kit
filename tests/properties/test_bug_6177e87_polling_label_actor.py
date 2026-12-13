#!/usr/bin/env python3
"""Property test for the bug fixed in 6177e87 (#68).

The reconciliation (polling) channel set an observation's ``sender`` to
the issue author, so intake authorized whoever wrote the issue instead
of whoever applied the opt-in label.

Properties (``factory_kit.recovery.poller`` module docstring):

- an observation's sender is the opt-in label's actor and never the
  issue author; with no readable label actor the sender is empty and
  ``sender_unavailable`` is set;
- ``select_label_actor`` returns the actor of the latest ``labeled``
  event for exactly that label, or ``None`` when that event has no
  usable actor (checked against a slow reference written here).

Run:  python3 -m unittest discover -s tests -v
"""

import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.recovery import poller  # noqa: E402

SEED = 68
CASES = 300
OPT_IN = "factory-kit"
_LOGINS = ("alice", "bob", "carol", "mallory", "luongnv89")
_LABELS = (OPT_IN, "bug", "Factory-Kit", "factory-kit ", "help wanted")


def _issue(rng, author, label_actor):
    row = {"number": rng.randint(1, 9999), "title": "t", "body": "b",
           "state": rng.choice(("open", "OPEN", "closed")),
           "updatedAt": "2026-10-05T00:00:00Z",
           "author": {"login": author},
           "labels": [{"name": OPT_IN}, {"name": "bug"}]}
    if label_actor is not _ABSENT:
        row["label_actor"] = label_actor
    return row


_ABSENT = object()


def _reference_actor(events, label):
    """The last event for exactly ``label`` decides, alone."""
    matching = [e for e in events
                if isinstance(e, dict) and e.get("label") == label]
    if not matching:
        return None
    actor = matching[-1].get("actor")
    return actor if isinstance(actor, str) and actor != "" else None


def _events(rng):
    events = []
    for _ in range(rng.randint(0, 8)):
        kind = rng.random()
        if kind < 0.1:
            events.append(rng.choice((None, "labeled", 7, [])))
        else:
            event = {"label": rng.choice(_LABELS)}
            if kind < 0.85:
                event["actor"] = rng.choice(_LOGINS)
            elif kind < 0.95:
                event["actor"] = rng.choice((None, "", 0, {"login": "bob"}))
            events.append(event)
    return events


class PollingSenderIsTheLabelActor(unittest.TestCase):

    def _observe(self, issue):
        return poller.issue_observation("R_1", "o/r", issue,
                                        delivery_id="d-1")

    def test_reported_case(self):
        # #68: mallory writes the issue, an allowlisted maintainer labels it.
        obs = self._observe(_issue(random.Random(0), "mallory", "luongnv89"))
        self.assertEqual(obs["sender"], "luongnv89")
        self.assertFalse(obs["sender_unavailable"])

    def test_sender_is_the_label_actor_never_the_author(self):
        rng = random.Random(SEED)
        for _ in range(CASES):
            author = rng.choice(_LOGINS)
            actor = rng.choice(_LOGINS + (None, "", _ABSENT))
            obs = self._observe(_issue(rng, author, actor))
            usable = actor if isinstance(actor, str) else ""
            with self.subTest(author=author, actor=actor):
                self.assertEqual(obs["sender"], usable)
                self.assertEqual(obs["sender_unavailable"], usable == "")
                if author != usable:
                    self.assertNotEqual(obs["sender"], author)

    def test_select_label_actor_matches_the_reference(self):
        rng = random.Random(SEED + 1)
        for _ in range(CASES):
            events = _events(rng)
            label = rng.choice(_LABELS)
            with self.subTest(events=events, label=label):
                self.assertEqual(
                    poller.select_label_actor(events, label),
                    _reference_actor(events, label))


if __name__ == "__main__":
    unittest.main()
