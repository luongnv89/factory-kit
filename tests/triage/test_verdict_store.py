#!/usr/bin/env python3
"""The durable triage verdict record (issue #102, part 1 of #81).

Maps to the issue's acceptance criteria:

- AC3 — the verdict row is durable and bound to the title/body digest:
  a label change or a revision bump alone does not make it stale, a
  title or body change does, and re-recording updates the one row per
  issue in place.
- AC6 — verdict rows ride ``export_history`` (and the privacy-guarded
  ``history_export``) and are removed by ``delete_repo_history`` for
  their repo only — including a repo that has verdicts but no work.

Run:  python3 -m unittest discover -s tests -v
"""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.durable.store import (  # noqa: E402
    IntakeStore, IntakeStoreError)
from factory_kit.events import schema as events  # noqa: E402
from factory_kit.intake.envelope import context_fingerprint  # noqa: E402
from factory_kit.privacy import export  # noqa: E402
from factory_kit.triage.routing import (  # noqa: E402
    TriageAnswers, content_digest, is_current, route)

READY = {"in_scope": "yes", "clear": "yes", "acceptance_criteria": "yes",
         "duplicate": "no", "size": "S", "injection": "no"}

ISSUE = {"number": 42, "title": "Add a --json flag to status",
         "body": "The status command should print JSON.",
         "labels": ["feature"], "updatedAt": "2026-12-01T10:00:00Z"}


def _record(store, issue=ISSUE, *, repo="R_1", answers=None,
            comment_id=None, engine="hermes-issue-triage"):
    a = TriageAnswers.parse(answers or READY)
    return store.record_triage_verdict(
        authority_key=f"gh:{repo}", repo_id=repo, issue=issue["number"],
        issue_digest=content_digest(issue["title"], issue["body"]),
        answers=a, verdict=route(a), engine_ref=engine,
        comment_id=comment_id)


class VerdictRecord(unittest.TestCase):
    """AC3 — one durable row per issue, bound to title and body."""

    def setUp(self):
        self.store = IntakeStore(":memory:")
        self.addCleanup(self.store.close)

    def test_record_and_read_back(self):
        row = _record(self.store)
        self.assertEqual(row["verdict"], "agent-ready")
        self.assertEqual(row["answers"], READY)
        self.assertEqual(row["issue"], 42)
        self.assertEqual(row["authority_key"], "gh:R_1")
        self.assertEqual(row["engine_ref"], "hermes-issue-triage")
        self.assertIsNone(row["comment_id"])
        self.assertEqual(self.store.triage_verdict("R_1", 42), row)
        self.assertIsNone(self.store.triage_verdict("R_1", 43))
        self.assertIsNone(self.store.triage_verdict("R_2", 42))

    def test_label_change_or_revision_bump_does_not_make_it_stale(self):
        _record(self.store)
        relabeled = dict(ISSUE, labels=["feature", "triage:agent-ready",
                                        "factory-kit"],
                         updatedAt="2026-12-02T08:00:00Z")
        # The intake fingerprint moves on exactly this change …
        self.assertNotEqual(
            context_fingerprint(ISSUE["title"], ISSUE["body"],
                                ISSUE["labels"], ISSUE["updatedAt"]),
            context_fingerprint(relabeled["title"], relabeled["body"],
                                relabeled["labels"],
                                relabeled["updatedAt"]))
        # … the verdict binding does not.
        digest = content_digest(relabeled["title"], relabeled["body"])
        self.assertIsNotNone(
            self.store.current_triage_verdict("R_1", 42, digest))
        self.assertTrue(is_current(self.store.triage_verdict("R_1", 42),
                                   relabeled["title"], relabeled["body"]))

    def test_title_or_body_change_makes_it_stale(self):
        _record(self.store)
        for field in ("title", "body"):
            edited = dict(ISSUE, **{field: ISSUE[field] + " (edited)"})
            digest = content_digest(edited["title"], edited["body"])
            with self.subTest(edited=field):
                self.assertIsNone(
                    self.store.current_triage_verdict("R_1", 42, digest))
                self.assertFalse(is_current(
                    self.store.triage_verdict("R_1", 42),
                    edited["title"], edited["body"]))
        self.assertFalse(is_current(None, ISSUE["title"], ISSUE["body"]))

    def test_re_recording_updates_in_place(self):
        first = _record(self.store, comment_id=9001)
        again = _record(self.store, answers=dict(READY, size="L"))
        self.assertEqual(len(self.store.triage_verdict_rows()), 1)
        self.assertEqual(again["verdict"], "needs-human")
        self.assertEqual(again["created_at"], first["created_at"])
        self.assertGreater(again["seq"], first["seq"])
        # The triage comment is edited in place, so its id survives.
        self.assertEqual(again["comment_id"], "9001")
        # An edit re-records the same row under the new digest.
        edited = dict(ISSUE, body=ISSUE["body"] + " Also YAML.")
        moved = _record(self.store, edited)
        self.assertEqual(len(self.store.triage_verdict_rows()), 1)
        self.assertEqual(moved["issue_digest"],
                         content_digest(edited["title"], edited["body"]))
        self.assertEqual(moved["comment_id"], "9001")

    def test_one_row_per_issue_and_repo(self):
        _record(self.store)
        _record(self.store, dict(ISSUE, number=43))
        _record(self.store, repo="R_2")
        self.assertEqual(len(self.store.triage_verdict_rows()), 3)
        self.assertEqual(len(self.store.triage_verdict_rows("gh:R_1")), 2)

    def test_set_triage_comment(self):
        self.assertFalse(self.store.set_triage_comment("R_1", 42, 5))
        _record(self.store)
        self.assertTrue(self.store.set_triage_comment("R_1", 42, 5))
        self.assertEqual(self.store.triage_verdict("R_1", 42)["comment_id"],
                         "5")
        with self.assertRaises(IntakeStoreError):
            self.store.set_triage_comment("R_1", 42, None)

    def test_only_closed_values_are_stored(self):
        digest = content_digest("t", "b")
        good = dict(authority_key="gh:R_1", repo_id="R_1", issue=42,
                    issue_digest=digest, answers=READY,
                    verdict="agent-ready", engine_ref="scripted")
        bad = [
            ("free-text answer", {"answers": dict(READY,
                                                  clear="Yes, mostly")}),
            ("unknown answer key", {"answers": dict(READY, why="x")}),
            ("unknown verdict", {"verdict": "approve"}),
            ("non-digest", {"issue_digest": "title+body"}),
            ("non-integer issue", {"issue": "42"}),
            ("empty engine", {"engine_ref": ""}),
            ("long engine", {"engine_ref": "e" * 121}),
            ("missing authority", {"authority_key": ""}),
        ]
        for label, change in bad:
            with self.subTest(case=label):
                with self.assertRaises(IntakeStoreError):
                    self.store.record_triage_verdict(**dict(good, **change))
        self.assertEqual(self.store.triage_verdict_rows(), [])
        # A plain closed mapping is parsed through the model and stored.
        row = self.store.record_triage_verdict(**good)
        self.assertEqual(row["answers"], READY)

    def test_columns_survive_the_privacy_boundary(self):
        row = _record(self.store, comment_id=7)
        for key in row:
            self.assertIsNone(events.SENSITIVE_KEY_RE.search(key), key)

    def test_durable_across_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "intake.sqlite3"
            store = IntakeStore(path)
            _record(store, comment_id=11)
            store.close()
            reopened = IntakeStore(path)
            try:
                row = reopened.triage_verdict("R_1", 42)
                self.assertEqual(row["verdict"], "agent-ready")
                self.assertEqual(row["comment_id"], "11")
                self.assertEqual(row["answers"], READY)
            finally:
                reopened.close()


class VerdictHistory(unittest.TestCase):
    """AC6 — verdicts ride the repo's history export and delete."""

    def setUp(self):
        self.store = IntakeStore(":memory:")
        self.addCleanup(self.store.close)
        _record(self.store)                          # R_1, no work row
        _record(self.store, dict(ISSUE, number=43))
        _record(self.store, repo="R_2")

    def test_export_history_includes_the_repos_verdicts_only(self):
        out = self.store.export_history("gh:R_1")
        self.assertEqual(out["work_keys"], [])
        rows = out["tables"]["triage_verdicts"]
        self.assertEqual(sorted(r["issue"] for r in rows), [42, 43])
        self.assertTrue(all(r["repo_id"] == "R_1" for r in rows))

    def test_guarded_export_keeps_every_column(self):
        payload = export.history_export(self.store, "gh:R_1")
        rows = payload["tables"]["triage_verdicts"]
        self.assertEqual(len(rows), 2)
        stored = self.store.export_history("gh:R_1")[
            "tables"]["triage_verdicts"]
        self.assertEqual(set(rows[0]), set(stored[0]))
        self.assertEqual(payload["secret_scan"], "clean")

    def test_delete_removes_the_repos_verdicts_only(self):
        result = self.store.delete_repo_history("gh:R_1")
        self.assertEqual(result["deleted"]["triage_verdicts"], 2)
        self.assertEqual(self.store.triage_verdict_rows("gh:R_1"), [])
        self.assertEqual(len(self.store.triage_verdict_rows("gh:R_2")), 1)
        self.assertEqual(
            self.store.export_history("gh:R_1")["tables"][
                "triage_verdicts"], [])


if __name__ == "__main__":
    unittest.main()
