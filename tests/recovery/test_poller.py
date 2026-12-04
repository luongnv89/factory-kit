#!/usr/bin/env python3
"""Opt-in label actor read by the issue poller — issue #68.

The reconciliation sender is the actor of the latest ``labeled`` event
for the opt-in label, read from the paginated issue timeline, never the
issue author. ``gh`` is stubbed at the subprocess boundary with the
per-line JSON the ``--paginate --jq … | @json`` read prints, so no test
reaches GitHub.

Run:  python3 -m unittest discover -s tests -v
  or: python3 tests/recovery/test_poller.py
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.recovery.poller import (  # noqa: E402
    GhIssuePoller,
    issue_observation,
    select_label_actor,
)

LABEL = "factory-kit"


def labeled(label, actor, created_at):
    return {"label": label, "actor": actor, "created_at": created_at}


def lines(*events):
    """What the timeline read prints: one JSON object per line, pages
    simply concatenated."""
    return "".join(json.dumps(e) + "\n" for e in events)


def proc(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


ROW = {"number": 7, "title": "t", "body": "b",
       "labels": [{"name": LABEL}], "updatedAt": "2026-10-05",
       "author": {"login": "maintainer"}}


class TestSelectLabelActor(unittest.TestCase):

    def test_latest_matching_event_wins(self):
        events = [labeled(LABEL, "first", "2026-10-01T00:00:00Z"),
                  labeled("bug", "other", "2026-10-02T00:00:00Z"),
                  labeled(LABEL, "relabeler", "2026-10-03T00:00:00Z")]
        self.assertEqual(select_label_actor(events, LABEL), "relabeler")

    def test_other_labels_and_case_variants_ignored(self):
        events = [labeled(LABEL, "maintainer", "a"),
                  labeled("Factory-Kit", "outsider", "b"),
                  labeled("factory-kit:status", "outsider", "c")]
        self.assertEqual(select_label_actor(events, LABEL), "maintainer")
        self.assertIsNone(select_label_actor(
            [labeled("FACTORY-KIT", "maintainer", "a")], LABEL))

    def test_no_event_or_unusable_latest_actor_is_none(self):
        self.assertIsNone(select_label_actor([], LABEL))
        # A ghost (deleted) account is not the earlier labeler.
        for actor in (None, "", 42):
            with self.subTest(actor=actor):
                self.assertIsNone(select_label_actor(
                    [labeled(LABEL, "maintainer", "a"),
                     labeled(LABEL, actor, "b")], LABEL))

    def test_non_ascii_login_returned_exactly(self):
        self.assertEqual(select_label_actor(
            [labeled(LABEL, "jösé-\"q\"", "a")], LABEL), "jösé-\"q\"")


class TestGhIssuePollerLabelActor(unittest.TestCase):

    def setUp(self):
        self.poller = GhIssuePoller("R_1", "owner/repo",
                                    opt_in_label=LABEL)
        self.argvs = []

    def _gh(self, timeline, *, rows=(ROW,)):
        """Stub gh: ``issue list`` returns ``rows``; the timeline read
        returns ``timeline`` (a CompletedProcess or an exception)."""
        def run(argv, **_kw):
            self.argvs.append(argv)
            if argv[1:3] == ["issue", "list"]:
                return proc(json.dumps([dict(r) for r in rows]))
            if argv[1:3] == ["issue", "view"]:
                return proc(json.dumps(dict(rows[0], state="OPEN")))
            if isinstance(timeline, Exception):
                raise timeline
            return timeline
        return mock.patch("factory_kit.recovery.poller.subprocess.run",
                          side_effect=run)

    def test_paginated_timeline_latest_labeler_is_sender(self):
        out = lines(labeled(LABEL, "maintainer", "2026-10-01"),
                    labeled("bug", "triager", "2026-10-02"))
        out += lines(labeled(LABEL, "relabeler", "2026-10-03"))
        with self._gh(proc(out)):
            rows = self.poller.poll_issues()
        obs = issue_observation("R_1", "owner/repo", rows[0],
                                delivery_id="d-1")
        self.assertEqual(obs["sender"], "relabeler")
        self.assertFalse(obs["sender_unavailable"])
        timeline = [a for a in self.argvs if a[1] == "api"]
        self.assertEqual(timeline[0][2],
                         "repos/owner/repo/issues/7/timeline")
        self.assertIn("--paginate", timeline[0])
        # The label is chosen in Python, never interpolated into jq.
        self.assertNotIn(LABEL, " ".join(timeline[0]))

    def test_observe_issue_carries_label_actor(self):
        with self._gh(proc(lines(labeled(LABEL, "maintainer", "a")))):
            row = self.poller.observe_issue(7)
        self.assertEqual(issue_observation(
            "R_1", "owner/repo", row, delivery_id="d")["sender"],
            "maintainer")

    def test_unreadable_timeline_never_falls_back_to_author(self):
        failures = {
            "gh exits non-zero": proc("", 1, "HTTP 502"),
            "gh missing": OSError("gh: not found"),
            "gh times out": subprocess.TimeoutExpired("gh", 60),
            "garbled line": proc("{\"label\": \"factory-kit\"\nnot json\n"),
            "non-object line": proc("[\"factory-kit\"]\n"),
        }
        for name, failure in failures.items():
            with self.subTest(name), self._gh(failure):
                rows = self.poller.poll_issues()
                obs = issue_observation("R_1", "owner/repo", rows[0],
                                        delivery_id="d")
                self.assertEqual(obs["sender"], "")
                self.assertTrue(obs["sender_unavailable"])

    def test_no_labeled_event_gives_no_sender(self):
        with self._gh(proc(lines(labeled("bug", "maintainer", "a")))):
            rows = self.poller.poll_issues()
        obs = issue_observation("R_1", "owner/repo", rows[0],
                                delivery_id="d")
        self.assertEqual(obs["sender"], "")
        self.assertTrue(obs["sender_unavailable"])

    def test_rows_without_opt_in_label_skip_the_timeline_read(self):
        bare = dict(ROW, labels=[{"name": "bug"}])
        with self._gh(proc(""), rows=(bare,)):
            rows = self.poller.poll_issues()
        self.assertEqual([a[1:3] for a in self.argvs],
                         [["issue", "list"]])
        self.assertEqual(issue_observation(
            "R_1", "owner/repo", rows[0], delivery_id="d")["sender"], "")


if __name__ == "__main__":
    unittest.main()
