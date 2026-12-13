#!/usr/bin/env python3
"""Migration/precedence/conflict fixtures (issue #6, A6 / CFG-C01).

``check`` proves the two files' ownership boundary: factory settings live
in .factory-kit.yml, IDD settings stay in .gitissue.yml, and a key claimed
by either side's namespace fails explaining the owner — never a silent
merge, never a factory write into .gitissue.yml.

Run:  python3 -m unittest discover -s tests -v
  or: python3 tests/test_config_precedence.py
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory_kit.config import precedence, yamlmini  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "config"
MANIFEST = ROOT / "docs" / "examples" / "reference.factory-kit.yml"


class CoexistenceTests(unittest.TestCase):
    """A6 — a valid manifest plus a real .gitissue.yml maps cleanly."""

    def test_valid_pair_maps_without_conflicts(self):
        manifest = yamlmini.load_file(MANIFEST)
        gitissue = yamlmini.load_file(FIXTURES / "valid-gitissue.yml")
        report = precedence.check(manifest, gitissue)
        self.assertIn("identity", report["factory_owned"])
        self.assertIn("resolve", report["idd_owned"])
        self.assertIn("issue", report["idd_owned"])
        self.assertIn("security", report["idd_owned"])

    def test_gitissue_file_is_never_written(self):
        """The check is read-only — .gitissue.yml bytes never change."""
        path = FIXTURES / "valid-gitissue.yml"
        before = path.read_bytes()
        gitissue = yamlmini.load_file(path)
        snapshot = repr(sorted(gitissue.items()))
        precedence.check(yamlmini.load_file(MANIFEST), gitissue)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(repr(sorted(gitissue.items())), snapshot,
                         "the parsed config must not be mutated either")

    def test_mapping_report_documents_shared_concepts(self):
        report = precedence.mapping_report(
            yamlmini.load_file(MANIFEST), {"resolve.auto_test": True})
        self.assertIn("secrets", report["shared_concepts"])
        self.assertIn("factory", report["shared_concepts"]["secrets"])
        self.assertIn(".gitissue.yml", report["rule"])


class ConflictTests(unittest.TestCase):
    """A6 — each conflict class fails and names the owner."""

    def test_factory_key_in_gitissue_fails(self):
        manifest = yamlmini.load_file(MANIFEST)
        gitissue = yamlmini.load_file(FIXTURES / "conflict-gitissue.yml")
        with self.assertRaises(precedence.PrecedenceError) as ctx:
            precedence.check(manifest, gitissue)
        keys = {c["key"] for c in ctx.exception.conflicts}
        self.assertIn("identity.repo_id", keys)
        self.assertIn("endpoint.preview.provider", keys)
        for conflict in ctx.exception.conflicts:
            self.assertEqual(conflict["owner"], "factory")
            self.assertIn(".factory-kit.yml", conflict["message"])

    def test_idd_key_in_manifest_fails(self):
        manifest = yamlmini.load_file(MANIFEST)
        manifest["resolve"] = {"auto_test": False}
        with self.assertRaises(precedence.PrecedenceError) as ctx:
            precedence.check(manifest, {})
        conflict = ctx.exception.conflicts[0]
        self.assertEqual(conflict["key"], "resolve")
        self.assertEqual(conflict["owner"], "idd")
        self.assertIn(".gitissue.yml", conflict["message"])

    def test_security_namespace_cannot_be_claimed_by_manifest(self):
        """security.* is IDD's; a manifest twin would be a policy bypass."""
        manifest = yamlmini.load_file(MANIFEST)
        manifest["security"] = {"allow_pattern": ".*"}
        with self.assertRaises(precedence.PrecedenceError):
            precedence.check(manifest, {})

    def test_conflicting_values_fail_not_merge(self):
        """Two values for one concept is a conflict, never a silent pick."""
        manifest = yamlmini.load_file(MANIFEST)
        gitissue = yamlmini.load_file(FIXTURES / "valid-gitissue.yml")
        gitissue["limits"] = {"active_tasks": 9}
        with self.assertRaises(precedence.PrecedenceError) as ctx:
            precedence.check(manifest, gitissue)
        self.assertIn("limits.active_tasks",
                      {c["key"] for c in ctx.exception.conflicts})

    def test_every_conflict_explains_ownership(self):
        manifest = yamlmini.load_file(MANIFEST)
        gitissue = yamlmini.load_file(FIXTURES / "conflict-gitissue.yml")
        with self.assertRaises(precedence.PrecedenceError) as ctx:
            precedence.check(manifest, gitissue)
        for conflict in ctx.exception.conflicts:
            self.assertIn(conflict["owner"], ("factory", "idd"))
            self.assertIn("owned", conflict["message"])


class ReviewPolicyOwnershipTests(unittest.TestCase):
    """#85 — ``review.path_rules`` and ``review.security_notes`` are
    the factory's inside IDD's ``review`` namespace; every other
    ``review.*`` key stays IDD's."""

    REVIEW = {"path_rules": {"db": {"paths": ["src/db/**"],
                                    "rule": "Parameterize queries."}},
              "security_notes": ["webhooks are internet-facing"]}

    def _manifest(self, review):
        manifest = yamlmini.load_file(MANIFEST)
        manifest["review"] = review
        return manifest

    def _conflicts(self, manifest, gitissue):
        with self.assertRaises(precedence.PrecedenceError) as ctx:
            precedence.check(manifest, gitissue)
        return {(c["key"], c["owner"]) for c in ctx.exception.conflicts}

    def test_manifest_review_policy_beside_idd_review_keys(self):
        report = precedence.check(
            self._manifest(dict(self.REVIEW)),
            {"review": {"confidence_threshold": 80}})
        self.assertIn("review.path_rules", report["factory_owned"])
        self.assertIn("review.security_notes", report["factory_owned"])
        self.assertIn("review", report["idd_owned"])

    def test_gitissue_review_policy_is_factory_owned(self):
        self.assertEqual(
            self._conflicts(yamlmini.load_file(MANIFEST), {"review": {
                "path_rules": {"db": {"paths": ["a/**"], "rule": "r"}},
                "security_notes": ["n"]}}),
            {("review.path_rules.db.paths", "factory"),
             ("review.path_rules.db.rule", "factory"),
             ("review.security_notes", "factory")})

    def test_manifest_other_review_key_is_idd_owned(self):
        review = dict(self.REVIEW, confidence_threshold=80)
        self.assertEqual(
            self._conflicts(self._manifest(review), {}),
            {("review.confidence_threshold", "idd")})

    def test_manifest_review_not_a_mapping_is_idd_owned(self):
        self.assertEqual(self._conflicts(self._manifest("strict"), {}),
                         {("review", "idd")})



class PublicationIsFactoryOwned(unittest.TestCase):
    """#144: the publication identity belongs to the manifest — a
    ``.gitissue.yml`` key under it is a conflict, never a second value."""

    def test_publication_is_factory_owned(self):
        self.assertIn("publication", precedence.FACTORY_OWNED)
        with self.assertRaises(precedence.PrecedenceError):
            precedence.check({}, {"publication": {
                "github_login": "factory-bot"}})


class CliIsFactoryOwned(unittest.TestCase):
    """#175: the factorykit CLI defaults belong to the manifest — a
    ``.gitissue.yml`` key under ``cli`` is a conflict."""

    def test_cli_is_factory_owned(self):
        self.assertIn("cli", precedence.FACTORY_OWNED)
        with self.assertRaises(precedence.PrecedenceError) as ctx:
            precedence.check({}, {"cli": {"format": "json"}})
        self.assertEqual(
            [(c["key"], c["owner"]) for c in ctx.exception.conflicts],
            [("cli.format", "factory")])

    def test_manifest_cli_group_maps_as_factory_owned(self):
        manifest = yamlmini.load_file(MANIFEST)
        manifest["cli"] = {"format": "json"}
        report = precedence.check(manifest, {})
        self.assertIn("cli", report["factory_owned"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
