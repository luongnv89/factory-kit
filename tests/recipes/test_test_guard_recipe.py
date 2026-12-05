#!/usr/bin/env python3
"""The test guard's required check is wired end to end (#79, AC5).

- This repository's ``.factory-kit.yml`` and the reference manifest
  require the ``Test guard`` context.
- ``.github/workflows/test-guard.yml`` runs a job of that name on every
  pull request event the override relies on, with the run name and
  ``--workflow`` value the guard reads back.
- The guard's code comes from a checkout of the base revision
  (``python3 -P`` with ``PYTHONPATH`` on it), with the head's code only
  as the logged bootstrap fallback.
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

    def test_workflow_runs_the_guard_code_from_the_base(self):
        """A pull request cannot edit the guard that judges it: the
        base revision is checked out beside the PR, -P keeps the PR
        working tree off sys.path, and only the bootstrap PR falls back
        to the head's code, saying so."""
        self.assertIn(
            "ref: ${{ github.event.pull_request.base.sha }}\n"
            "          path: guard-base\n"
            "          persist-credentials: false\n", self.workflow)
        self.assertIn(
            "if [ -d guard-base/factory_kit/verification/testguard ]; then"
            "\n            echo", self.workflow)
        self.assertIn('export PYTHONPATH="$GITHUB_WORKSPACE/guard-base"\n'
                      "          else\n", self.workflow)
        self.assertIn("falling back to the head checkout's guard code",
                      self.workflow)
        self.assertIn("python3 -P -m factory_kit.verification.testguard",
                      self.workflow)
        self.assertNotIn("python3 -m factory_kit", self.workflow)
        script = self.workflow.split("        run: |\n", 1)[1]
        self.assertNotIn("${{", script)   # event values only via env:
        self.assertIn("contents: read", self.workflow)
        self.assertNotRegex(self.workflow, r":\s*write\b")

    def test_recipe_carries_the_workflow_verbatim(self):
        recipe = RECIPE.read_text(encoding="utf-8")
        blocks = re.findall(r"```yaml\n(.*?)```", recipe, re.S)
        self.assertIn(self.workflow, blocks)


if __name__ == "__main__":
    unittest.main()
