#!/usr/bin/env python3
"""The test guard's required check is wired end to end (#79, AC5).

- This repository's ``.factory-kit.yml`` and the reference manifest
  require the ``Test guard`` context.
- ``.github/workflows/test-guard.yml`` runs a job of that name on every
  pull request event the override relies on, with the run name and
  ``--workflow`` value the guard reads back.
- ``docs/recipes/test-guard.md`` carries that workflow verbatim.

Branch protection is an operator step outside the repository.

Run:  python3 -m unittest tests.recipes.test_test_guard_recipe -v
"""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.config import schema  # noqa: E402

CONTEXT = "Test guard"
WORKFLOW = ROOT / ".github" / "workflows" / "test-guard.yml"
RECIPE = ROOT / "docs" / "recipes" / "test-guard.md"


def _contexts(path):
    effective = schema.load_manifest_file(path)
    return effective["verification"]["required_checks"]["contexts"]


class TestGuardRecipe(unittest.TestCase):

    def setUp(self):
        self.workflow = WORKFLOW.read_text(encoding="utf-8")

    def test_manifests_require_the_context(self):
        for path in (ROOT / ".factory-kit.yml",
                     ROOT / "docs" / "examples" /
                     "reference.factory-kit.yml"):
            with self.subTest(manifest=path.name):
                self.assertIn(CONTEXT, _contexts(path))

    def test_workflow_job_reports_the_context(self):
        self.assertRegex(self.workflow,
                         rf"(?m)^    name: {re.escape(CONTEXT)}$")

    def test_workflow_runs_on_head_changes_and_labels(self):
        types = re.search(r"types: \[([^\]]*)\]", self.workflow)
        self.assertIsNotNone(types)
        self.assertEqual(
            {t.strip() for t in types.group(1).split(",")},
            {"opened", "synchronize", "reopened", "edited", "labeled",
             "unlabeled"})

    def test_workflow_names_runs_as_the_guard_reads_them(self):
        self.assertIn(
            'run-name: "test-guard ${{ github.event.action }} '
            '#${{ github.event.pull_request.number }}"', self.workflow)
        self.assertIn("--workflow test-guard.yml", self.workflow)
        self.assertIn("fetch-depth: 0", self.workflow)

    def test_recipe_carries_the_workflow_verbatim(self):
        recipe = RECIPE.read_text(encoding="utf-8")
        blocks = re.findall(r"```yaml\n(.*?)```", recipe, re.S)
        self.assertIn(self.workflow, blocks)


if __name__ == "__main__":
    unittest.main()
