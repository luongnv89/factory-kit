#!/usr/bin/env python3
"""The review brief's policy section (issue #85).

Maps to the issue's acceptance criteria:

- AC2 — the brief carries only the path rules whose globs match a
  changed file, plus every security note. The composed text is asserted
  exactly. When the changed files cannot be read (``None``) or one of them
  is not a readable path, every rule is listed with a note (P6), never
  silently dropped.

Run:  python3 -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from factory_kit.execution import findings  # noqa: E402
from factory_kit.policy.review_rules import (  # noqa: E402
    RULE_CATEGORIES, compose_review_policy)

REVIEW = {
    "path_rules": {
        "db-parameterized": {"paths": ["src/db/**"],
                             "rule": "Queries must be parameterized."},
        "no-token-logs": {"paths": ["factory_kit/notifications/**",
                                    "**/log*.py"],
                          "rule": "Never log tokens — « jamais »."},
    },
    "security_notes": ["intake/webhook.py is internet-facing.",
                       'approval/ and merge/ decide who can "merge".'],
}

HEADING = ("\n## Review policy (.factory-kit.yml review — repo-reviewed; "
           "check the change against it)\n")
DB_RULE = "- db-parameterized (paths: src/db/**): Queries must be " \
    "parameterized.\n"
LOG_RULE = ("- no-token-logs (paths: factory_kit/notifications/**, "
            "**/log*.py): Never log tokens — « jamais ».\n")
NOTES = ("Security notes:\n"
         "- intake/webhook.py is internet-facing.\n"
         '- approval/ and merge/ decide who can "merge".\n')
REPORT = ("- Report every violated path rule as a finding: category "
          "security when the rule is about security, otherwise "
          'correctness or scope, with evidence starting "rule <id>: ".\n')
UNMATCHED = ("- The changed files could not be matched against the path "
             "rules, so every rule is listed: apply each one to the "
             "changed files its globs match.\n")
ALL_RULES = (HEADING + UNMATCHED + "Path rules for the changed files:\n"
             + DB_RULE + LOG_RULE + NOTES + REPORT)


class ComposeTests(unittest.TestCase):

    def test_only_matching_rules_and_every_note(self):
        text = compose_review_policy(
            REVIEW, ["src/db/users/query.py", "README.md"])
        self.assertEqual(text, HEADING
                         + "Path rules for the changed files:\n"
                         + DB_RULE + NOTES + REPORT)

    def test_double_star_spans_directories(self):
        text = compose_review_policy(REVIEW, ["a/b/c/logger.py"])
        self.assertEqual(text, HEADING
                         + "Path rules for the changed files:\n"
                         + LOG_RULE + NOTES + REPORT)

    def test_no_matching_rule_keeps_notes(self):
        text = compose_review_policy(REVIEW, ["docs/readme.md"])
        self.assertEqual(text, HEADING + NOTES)

    def test_known_empty_change_matches_nothing(self):
        self.assertEqual(compose_review_policy(REVIEW, []),
                         HEADING + NOTES)

    def test_renamed_out_of_glob_old_path_still_matches(self):
        """A rename is listed as its old and new path (--no-renames), so
        moving a file out of a rule's globs keeps the rule."""
        text = compose_review_policy(
            REVIEW, ["src/db/query.py", "src/storage/query.py"])
        self.assertIn(DB_RULE, text)

    def test_path_with_spaces_and_non_ascii(self):
        text = compose_review_policy(
            REVIEW, ["src/db/rapport à jour.py"])
        self.assertEqual(text, HEADING
                         + "Path rules for the changed files:\n"
                         + DB_RULE + NOTES + REPORT)
        self.assertNotIn("rapport", text)  # file names are not echoed

    def test_unavailable_files_list_every_rule(self):
        """P6: without the changed-file list every rule is listed."""
        self.assertEqual(compose_review_policy(REVIEW, None), ALL_RULES)

    def test_unreadable_path_lists_every_rule(self):
        for bad in ("../outside.py", "/abs/path.py", "a//b.py"):
            with self.subTest(path=bad):
                self.assertEqual(
                    compose_review_policy(REVIEW, ["README.md", bad]),
                    ALL_RULES)

    def test_no_policy_is_empty(self):
        for review in (None, {}, {"path_rules": {},
                                  "security_notes": []}):
            with self.subTest(review=review):
                self.assertEqual(
                    compose_review_policy(review, ["src/db/a.py"]), "")

    def test_no_matching_rule_and_no_notes_is_empty(self):
        review = {"path_rules": REVIEW["path_rules"]}
        self.assertEqual(compose_review_policy(review, ["README.md"]), "")

    def test_rules_without_notes(self):
        review = {"path_rules": REVIEW["path_rules"]}
        self.assertEqual(
            compose_review_policy(review, ["src/db/a.py"]),
            HEADING + "Path rules for the changed files:\n" + DB_RULE
            + REPORT)

    def test_rule_categories_are_finding_categories(self):
        for category in RULE_CATEGORIES:
            self.assertIn(category, findings.CATEGORIES)


if __name__ == "__main__":
    unittest.main(verbosity=2)
