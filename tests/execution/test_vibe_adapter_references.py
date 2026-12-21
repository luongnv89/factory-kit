#!/usr/bin/env python3
"""Regression tests for the Vibe adapter's issue references (#254, #255).

The adapter's comments and docstrings cite the issue that tracks the Vibe
runtime — #248, "Add Mistral Vibe CLI as a supported worker runtime" — never
#251, the debug-statements pre-commit hook bug they were found citing.

Run:  python3 -m unittest discover -s tests -v
  or: python3 tests/execution/test_vibe_adapter_references.py
"""

import ast
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TRACKING_REF = "(#248)"  # the issue that tracks the Vibe runtime adapter
HOOK_REF = "(#251)"  # the debug-statements pre-commit hook bug


def _module_docstring(path):
    """Return the module docstring of ``path`` as written in the source."""
    return ast.get_docstring(ast.parse(path.read_text(encoding="utf-8"))) or ""


def _supported_runtimes_comment(path):
    """Return the ``#:`` comment block attached to ``SUPPORTED_RUNTIMES``."""
    lines = path.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.startswith("SUPPORTED_RUNTIMES"):
            block = []
            j = i - 1
            while j >= 0 and lines[j].lstrip().startswith("#:"):
                block.append(lines[j])
                j -= 1
            return "\n".join(reversed(block))
    return ""


def adapter_reference_sites():
    """The comments and docstrings that describe the Vibe runtime adapter."""
    return {
        "factory_kit/execution/vibe.py module docstring": _module_docstring(
            ROOT / "factory_kit" / "execution" / "vibe.py"
        ),
        "factory_kit/config/schema.py SUPPORTED_RUNTIMES comment": (
            _supported_runtimes_comment(ROOT / "factory_kit" / "config" / "schema.py")
        ),
        "tests/execution/test_vibe_worker.py module docstring": _module_docstring(
            ROOT / "tests" / "execution" / "test_vibe_worker.py"
        ),
    }


class VibeAdapterIssueReferenceTests(unittest.TestCase):
    """Each adapter comment cites the tracking issue, never the hook issue."""

    def test_no_adapter_comment_cites_hook_issue(self):
        """#254 AC1: no comment or docstring cites the hook issue for the adapter."""
        for site, text in adapter_reference_sites().items():
            with self.subTest(site=site):
                self.assertNotIn(HOOK_REF, text)

    def test_adapter_comments_cite_tracking_issue(self):
        """#255 AC1: the adapter's comments reference the issue that tracks it."""
        for site, text in adapter_reference_sites().items():
            with self.subTest(site=site):
                self.assertIn(TRACKING_REF, text)


if __name__ == "__main__":
    unittest.main()
