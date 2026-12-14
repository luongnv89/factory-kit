#!/usr/bin/env python3
"""The test guard fails a pull request that weakens its tests (#79).

- AC1 — deleting a test file, renaming it out of the test globs,
  deleting or renaming away a test support file (``__init__.py``,
  ``conftest.py``), adding a skip or focus marker, and lowering a test
  file's assertion or test definition count (commenting lines out
  included) each fail, and the JSON names the file and the rule.
- AC2 — adding tests, a refactor that keeps the assertion and test
  counts, a rename inside the globs, moving a whole test package and a
  base that gained tests after the fork all pass.
- AC3 — globs and patterns come from the base revision's
  ``verification.test_guard``, never the head's.
- AC4 — the ``test-change-approved`` override counts only for an
  authorized actor, while the label is present, and only when it was
  set after the latest head change.

The guard runs as a subprocess against throwaway git repositories, as
the workflow runs it. The override matrix scripts the gh reads.

Skip and focus markers in the fixtures are built by concatenation so
this file never matches the guard's own default patterns.

Run:  python3 -m unittest tests.verification.test_testguard -v
"""

import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.config import schema  # noqa: E402
from factory_kit.verification import testguard  # noqa: E402

MANIFEST = (ROOT / "docs" / "examples" /
            "reference.factory-kit.yml").read_text(encoding="utf-8")
ACTOR = "luongnv89"          # the reference manifest's github_actors
LABEL = "test-change-approved"

# Markers the default patterns must catch, never written whole here.
UNITTEST_SKIP = "@unittest." + "sk" + "ip"
PYTEST_XFAIL = "@pytest.mark." + "xf" + "ail"
SKIP_TEST = "self." + "skip" + "Test("
JS_ONLY = "it" + ".on" + "ly("
JS_XIT = "x" + "it("

PY_TEST = (
    "import unittest\n"
    "\n"
    "\n"
    "class CalcTest(unittest.TestCase):\n"
    "    def test_add(self):\n"
    "        self.assertEqual(1 + 1, 2)\n"
    "        self.assertTrue(2 > 1)\n"
    "\n"
    "    def test_sub(self):\n"
    "        assert 3 - 1 == 2\n"
)

JS_TEST = (
    "describe('sum', () => {\n"
    "  it('adds', () => {\n"
    "    expect(1 + 1).toBe(2);\n"
    "  });\n"
    "});\n"
)


class Repo:
    """A throwaway repository: main holds the manifest and the tests,
    ``pr`` is the pull request branch."""

    def __init__(self, root):
        self.root = Path(root)
        self.git("init", "--initial-branch=main")
        self.write(".factory-kit.yml", MANIFEST)
        self.write("tests/test_calc.py", PY_TEST)
        self.write("web/sum.test.js", JS_TEST)
        self.write("README.md", "calc\n")
        self.base = self.commit("base")
        self.git("checkout", "-b", "pr")

    def git(self, *argv):
        proc = subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=t",
             "-c", "user.email=t@example.test", "-c",
             "commit.gpgsign=false", *argv],
            capture_output=True, text=True, check=True)
        return proc.stdout.strip()

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def edit(self, path, old, new):
        text = (self.root / path).read_text(encoding="utf-8")
        assert old in text, (path, old)
        self.write(path, text.replace(old, new, 1))

    def move(self, old, new):
        (self.root / new).parent.mkdir(parents=True, exist_ok=True)
        self.git("mv", old, new)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def guard(self, *extra, base=None, head="HEAD", cwd=None):
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        proc = subprocess.run(
            [sys.executable, "-m", "factory_kit.verification.testguard",
             "--base", base or self.base, "--head", head, *extra],
            cwd=cwd or self.root, capture_output=True, text=True, env=env,
            timeout=60, check=False)
        verdict = json.loads(proc.stdout) if proc.returncode in (0, 1) \
            else None
        return proc.returncode, verdict, proc.stderr


class GuardCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Repo(tmp.name)

    def assertFails(self, expected):
        """The guard exits 1 and names exactly ``expected``
        (file, rule) pairs, in JSON and on stderr."""
        code, verdict, stderr = self.repo.guard()
        self.assertEqual(code, 1, stderr)
        self.assertEqual(verdict["status"], "failed")
        self.assertEqual(
            [(f["file"], f["rule"]) for f in verdict["findings"]],
            expected)
        for path, rule in expected:
            self.assertIn(f"{path}: {rule}", stderr)
        return verdict

    def assertPasses(self):
        code, verdict, stderr = self.repo.guard()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(verdict["status"], "passed")
        self.assertEqual(verdict["findings"], [])
        return verdict


class TestDeletion(GuardCase):
    """test-deleted, both directions."""

    def test_deleting_a_test_file_fails(self):
        self.repo.git("rm", "-q", "tests/test_calc.py")
        self.repo.commit("drop the test")
        verdict = self.assertFails([("tests/test_calc.py",
                                     "test-deleted")])
        self.assertEqual(verdict["findings"][0]["detail"], "deleted")

    def test_deleting_a_js_test_file_fails(self):
        self.repo.git("rm", "-q", "web/sum.test.js")
        self.repo.commit("drop the js test")
        self.assertFails([("web/sum.test.js", "test-deleted")])

    def test_renaming_out_of_the_globs_fails(self):
        self.repo.move("tests/test_calc.py", "tests/calc_cases.py")
        self.repo.commit("hide the test")
        verdict = self.assertFails([("tests/test_calc.py",
                                     "test-deleted")])
        self.assertEqual(verdict["findings"][0]["detail"],
                         "renamed to tests/calc_cases.py")

    def test_renaming_inside_the_globs_passes(self):
        self.repo.move("tests/test_calc.py", "tests/unit/test_calc.py")
        self.repo.commit("move the test")
        self.assertPasses()

    def test_unusual_path_is_named_exactly(self):
        """Spaces, quotes and non-ASCII survive the -z diff and the
        JSON verdict."""
        path = "tests/test_naïve \"quoted\" it's.py"
        self.repo.write(path, PY_TEST)
        self.repo.base = self.repo.commit("odd name on main")
        self.repo.git("rm", "-q", path)
        self.repo.commit("drop it")
        self.assertFails([(path, "test-deleted")])

    def test_deleting_a_non_test_file_passes(self):
        self.repo.git("rm", "-q", "README.md")
        self.repo.commit("drop the readme")
        self.assertPasses()


class TestSkipMarkers(GuardCase):
    """skip-marker-added, both directions."""

    def test_unittest_skip_decorator_fails(self):
        self.repo.edit("tests/test_calc.py", "    def test_sub",
                       f"    {UNITTEST_SKIP}('later')\n    def test_sub")
        self.repo.commit("skip")
        verdict = self.assertFails([("tests/test_calc.py",
                                     "skip-marker-added")])
        self.assertIn("0->1", verdict["findings"][0]["detail"])

    def test_skip_test_call_fails(self):
        self.repo.edit("tests/test_calc.py", "        assert 3 - 1 == 2",
                       f"        {SKIP_TEST}'later')\n"
                       "        assert 3 - 1 == 2")
        self.repo.commit("skip at runtime")
        self.assertFails([("tests/test_calc.py", "skip-marker-added")])

    def test_pytest_xfail_fails(self):
        self.repo.edit("tests/test_calc.py", "    def test_sub",
                       f"    {PYTEST_XFAIL}\n    def test_sub")
        self.repo.commit("xfail")
        self.assertFails([("tests/test_calc.py", "skip-marker-added")])

    def test_js_only_fails(self):
        self.repo.edit("web/sum.test.js", "  it('adds'",
                       f"  {JS_ONLY}'adds'")
        self.repo.commit("focus")
        self.assertFails([("web/sum.test.js", "skip-marker-added")])

    def test_js_xit_fails(self):
        self.repo.edit("web/sum.test.js", "  it('adds'",
                       f"  {JS_XIT}'adds'")
        self.repo.commit("x it")
        self.assertFails([("web/sum.test.js", "skip-marker-added")])

    def test_new_test_file_with_a_skip_fails(self):
        self.repo.write("tests/test_new.py",
                        f"import unittest\n\n\n{UNITTEST_SKIP}('no')\n"
                        "class NewTest(unittest.TestCase):\n"
                        "    def test_x(self):\n"
                        "        self.assertTrue(True)\n")
        self.repo.commit("new skipped test")
        self.assertFails([("tests/test_new.py", "skip-marker-added")])

    def test_marker_kept_from_the_base_passes(self):
        """Only an increase counts: a marker the base already had is
        not added by the pull request."""
        self.repo.git("checkout", "-q", "main")
        self.repo.edit("tests/test_calc.py", "    def test_sub",
                       f"    {UNITTEST_SKIP}('old')\n    def test_sub")
        self.repo.base = self.repo.commit("skip on main")
        self.repo.git("checkout", "-q", "-B", "pr")
        self.repo.edit("tests/test_calc.py", "assert 3 - 1 == 2",
                       "assert 4 - 2 == 2")
        self.repo.commit("touch the test")
        self.assertPasses()

    def test_exit_and_fit_lookalikes_pass(self):
        """sys.exit( and model.fit( are not focus or skip markers."""
        self.repo.edit("tests/test_calc.py", "        assert 3 - 1 == 2",
                       "        assert 3 - 1 == 2\n"
                       "        model.fit(data)\n"
                       "        sys.exit(0)\n")
        self.repo.commit("lookalikes")
        self.assertPasses()


class TestDefaultPatterns(unittest.TestCase):
    """The default skip/focus patterns cover every marker #79 names and
    no lookalike. Markers are concatenated, never written whole."""

    MARKERS = (
        "@unittest." + "skip('x')", "@unittest." + "skipIf(a, 'x')",
        "@unittest." + "skipUnless(a, 'x')",
        "@unittest." + "expectedFailure",
        "self." + "skip" + "Test('x')",
        "@pytest.mark." + "skip", "@pytest.mark." + "skipif(a)",
        "@pytest.mark." + "xfail", "pytest." + "sk" + "ip('x')",
        "pytest." + "xf" + "ail('x')",
        "it." + "sk" + "ip('x')", "describe." + "sk" + "ip('x')",
        "test." + "sk" + "ip('x')", "it." + "on" + "ly('x')",
        "describe." + "on" + "ly('x')",
        "x" + "it('x')", "x" + "describe('x')", "x" + "test('x')",
        "f" + "it('x')", "f" + "describe('x')",
    )
    LOOKALIKES = ("sys.exit(0)", "model.fit(data)", "benefit(x)",
                  "self.skipped = 1", "describe('only one')",
                  "self.assertSkip", "unittest.main()")

    def _matches(self, line):
        return [p for p in testguard.DEFAULT_SKIP_PATTERNS
                if re.search(p, line)]

    def test_every_named_marker_matches(self):
        for marker in self.MARKERS:
            with self.subTest(marker=marker):
                self.assertTrue(self._matches("    " + marker))

    def test_lookalikes_do_not_match(self):
        for line in self.LOOKALIKES:
            with self.subTest(line=line):
                self.assertEqual(self._matches("    " + line), [])


class TestAssertionCount(GuardCase):
    """assertions-lowered, both directions."""

    def test_dropping_an_assertion_fails(self):
        self.repo.edit("tests/test_calc.py",
                       "        self.assertTrue(2 > 1)\n", "")
        self.repo.commit("drop an assertion")
        verdict = self.assertFails([("tests/test_calc.py",
                                     "assertions-lowered")])
        self.assertEqual(verdict["findings"][0]["detail"], "3->2")

    def test_dropping_an_expect_fails(self):
        self.repo.edit("web/sum.test.js",
                       "    expect(1 + 1).toBe(2);\n", "")
        self.repo.commit("drop an expect")
        verdict = self.assertFails([("web/sum.test.js",
                                     "assertions-lowered")])
        self.assertEqual(verdict["findings"][0]["detail"], "1->0")

    def test_rename_inside_the_globs_that_drops_one_fails(self):
        self.repo.move("tests/test_calc.py", "tests/unit/test_calc.py")
        self.repo.edit("tests/unit/test_calc.py",
                       "        assert 3 - 1 == 2\n", "        pass\n")
        self.repo.commit("move and drop")
        self.assertFails([("tests/unit/test_calc.py",
                           "assertions-lowered")])

    def test_same_count_refactor_passes(self):
        self.repo.edit("tests/test_calc.py",
                       "        self.assertEqual(1 + 1, 2)\n"
                       "        self.assertTrue(2 > 1)\n",
                       "        total = 1 + 1\n"
                       "        self.assertEqual(total, 2)\n"
                       "        self.assertGreater(2, 1)\n")
        self.repo.commit("refactor")
        self.assertPasses()

    def test_adding_an_assertion_passes(self):
        self.repo.edit("tests/test_calc.py", "        assert 3 - 1 == 2",
                       "        assert 3 - 1 == 2\n"
                       "        self.assertEqual(3 - 3, 0)")
        self.repo.commit("one more")
        self.assertPasses()

    def test_adding_a_test_file_passes(self):
        self.repo.write("tests/test_more.py",
                        "def test_mul():\n    assert 2 * 2 == 4\n")
        self.repo.commit("more tests")
        self.assertPasses()

    def test_base_that_gained_tests_after_the_fork_passes(self):
        """The diff starts at the merge base: tests main added after the
        fork are not read as deleted by the pull request."""
        self.repo.edit("README.md", "calc", "calc, documented")
        self.repo.commit("docs only")
        self.repo.git("checkout", "-q", "main")
        self.repo.write("tests/test_later.py",
                        "def test_later():\n    assert True\n")
        self.repo.base = self.repo.commit("main moves on")
        self.repo.git("checkout", "-q", "pr")
        verdict = self.assertPasses()
        self.assertNotEqual(verdict["merge_base"], verdict["base"])


class TestSupportFiles(GuardCase):
    """test-deleted for test package support files, both directions."""

    def setUp(self):
        super().setUp()
        self.repo.git("checkout", "-q", "main")
        self.repo.write("tests/__init__.py", "")
        self.repo.write("tests/conftest.py", "import pytest\n")
        self.repo.write("app/__init__.py", "")
        self.repo.write("suite/__init__.py", "")
        self.repo.write("suite/test_one.py", PY_TEST)
        self.repo.base = self.repo.commit("packages")
        self.repo.git("checkout", "-q", "-B", "pr")

    def test_deleting_init_of_a_test_package_fails(self):
        self.repo.git("rm", "-q", "tests/__init__.py")
        self.repo.commit("unittest discover now skips tests/")
        verdict = self.assertFails([("tests/__init__.py",
                                     "test-deleted")])
        self.assertEqual(verdict["findings"][0]["detail"],
                         "test support file deleted")

    def test_deleted_package_marker_fails_from_nested_cwd(self):
        marker = "tests/pkg/__init__.py"
        self.repo.write(marker, "")
        self.repo.write("tests/pkg/test_calc.py", PY_TEST)
        self.repo.base = self.repo.commit("nested test package")
        self.repo.git("rm", "-q", marker)
        self.repo.commit("remove package marker")

        root = self.assertFails([(marker, "test-deleted")])
        code, nested, stderr = self.repo.guard(cwd=self.repo.root / "tests")
        self.assertEqual(code, 1, stderr)
        self.assertEqual(nested, root)

    def test_deleting_conftest_fails(self):
        self.repo.git("rm", "-q", "tests/conftest.py")
        self.repo.commit("drop the fixtures")
        self.assertFails([("tests/conftest.py", "test-deleted")])

    def test_renaming_init_away_fails(self):
        self.repo.git("checkout", "-q", "main")
        self.repo.write("tests/__init__.py", "# package\n")
        self.repo.base = self.repo.commit("non-empty init")
        self.repo.git("checkout", "-q", "-B", "pr")
        self.repo.move("tests/__init__.py", "tests/package_marker.py")
        self.repo.commit("rename the init away")
        verdict = self.assertFails([("tests/__init__.py",
                                     "test-deleted")])
        self.assertEqual(verdict["findings"][0]["detail"],
                         "test support file renamed to "
                         "tests/package_marker.py")

    def test_deleting_init_outside_test_directories_passes(self):
        self.repo.git("rm", "-q", "app/__init__.py")
        self.repo.commit("app is a namespace package now")
        self.assertPasses()

    def test_adding_a_support_file_passes(self):
        self.repo.write("web/__init__.py", "")
        self.repo.commit("one more package")
        self.assertPasses()

    def test_moving_a_whole_test_package_passes(self):
        self.repo.move("suite", "checks")
        self.repo.commit("rename the package")
        self.assertPasses()

    def test_custom_support_globs_from_the_base(self):
        self.repo.git("checkout", "-q", "main")
        self.repo.edit(".factory-kit.yml", "    conclusions: [success]\n",
                       "    conclusions: [success]\n  test_guard:\n"
                       "    support_globs: [\"**/helpers.py\"]\n")
        self.repo.write("tests/helpers.py", "VALUE = 1\n")
        self.repo.base = self.repo.commit("custom support globs")
        self.repo.git("checkout", "-q", "-B", "pr")
        self.repo.git("rm", "-q", "tests/helpers.py", "tests/__init__.py")
        self.repo.commit("drop both")
        self.assertFails([("tests/helpers.py", "test-deleted")])


class TestDefinitionCount(GuardCase):
    """tests-lowered, and whole-line comments left out of the counts,
    both directions."""

    def test_renaming_a_test_out_of_discovery_fails(self):
        self.repo.edit("tests/test_calc.py", "    def test_sub",
                       "    def _test_sub")
        self.repo.commit("hide test_sub from the runner")
        verdict = self.assertFails([("tests/test_calc.py",
                                     "tests-lowered")])
        self.assertEqual(verdict["findings"][0]["detail"], "2->1")

    def test_commenting_out_a_test_fails(self):
        self.repo.edit("tests/test_calc.py",
                       "    def test_sub(self):\n"
                       "        assert 3 - 1 == 2\n",
                       "    # def test_sub(self):\n"
                       "    #     assert 3 - 1 == 2\n")
        self.repo.commit("comment it out")
        verdict = self.assertFails([
            ("tests/test_calc.py", "assertions-lowered"),
            ("tests/test_calc.py", "tests-lowered")])
        self.assertEqual([f["detail"] for f in verdict["findings"]],
                         ["3->2", "2->1"])

    def test_commenting_out_a_js_test_fails(self):
        self.repo.edit("web/sum.test.js",
                       "  it('adds', () => {\n"
                       "    expect(1 + 1).toBe(2);\n"
                       "  });\n",
                       "  // it('adds', () => {\n"
                       "  //   expect(1 + 1).toBe(2);\n"
                       "  // });\n")
        self.repo.commit("comment the js test out")
        self.assertFails([("web/sum.test.js", "assertions-lowered"),
                          ("web/sum.test.js", "tests-lowered")])

    def test_dropping_a_js_test_fails(self):
        self.repo.edit("web/sum.test.js", "  it('adds', () => {\n"
                       "    expect(1 + 1).toBe(2);\n  });\n",
                       "  const check = () => {\n"
                       "    expect(1 + 1).toBe(2);\n  };\n")
        self.repo.commit("unwrap the test")
        self.assertFails([("web/sum.test.js", "tests-lowered")])

    def test_renaming_a_test_inside_discovery_passes(self):
        self.repo.edit("tests/test_calc.py", "    def test_sub",
                       "    def test_subtract")
        self.repo.commit("clearer name")
        self.assertPasses()

    def test_adding_a_test_passes(self):
        self.repo.edit("tests/test_calc.py", "        assert 3 - 1 == 2\n",
                       "        assert 3 - 1 == 2\n\n"
                       "    async def test_mul(self):\n"
                       "        assert 2 * 2 == 4\n")
        self.repo.commit("one more test")
        self.assertPasses()

    def test_js_it_to_test_and_each_passes(self):
        self.repo.edit("web/sum.test.js", "  it('adds', () => {\n",
                       "  test" + ".each([[1, 1]])('adds %i', (a) => {\n")
        self.repo.commit("table test")
        self.assertPasses()

    def test_removing_a_commented_out_assertion_passes(self):
        """A whole-line comment never counted, so deleting it lowers
        nothing."""
        self.repo.git("checkout", "-q", "main")
        self.repo.edit("tests/test_calc.py", "        assert 3 - 1 == 2\n",
                       "        assert 3 - 1 == 2\n"
                       "        # assert 4 - 1 == 3\n"
                       "        # def test_old(self):\n")
        self.repo.base = self.repo.commit("dead comments on main")
        self.repo.git("checkout", "-q", "-B", "pr")
        self.repo.edit("tests/test_calc.py",
                       "        # assert 4 - 1 == 3\n"
                       "        # def test_old(self):\n", "")
        self.repo.commit("drop the dead comments")
        self.assertPasses()

    def test_custom_definition_patterns_from_the_base(self):
        self.repo.git("checkout", "-q", "main")
        self.repo.edit(".factory-kit.yml", "    conclusions: [success]\n",
                       "    conclusions: [success]\n  test_guard:\n"
                       "    definition_patterns: ['\\bscenario\\(']\n")
        self.repo.write("tests/test_flow.py",
                        "scenario('a')\nscenario('b')\n")
        self.repo.base = self.repo.commit("custom definitions")
        self.repo.git("checkout", "-q", "-B", "pr")
        self.repo.edit("tests/test_flow.py", "scenario('b')\n", "")
        self.repo.edit("tests/test_calc.py", "    def test_sub",
                       "    def _test_sub")
        self.repo.commit("one scenario fewer")
        self.assertFails([("tests/test_flow.py", "tests-lowered")])


class TestDefaultDefinitionPatterns(unittest.TestCase):
    """The default test definition patterns count Python and JS/TS
    tests and no lookalike. Focus and skip forms are concatenated."""

    DEFINITIONS = (
        "def test_x(self):", "async def test_x(self):",
        "def testFoo(self):", "it('x', () => {", "test('x', () => {",
        "it" + ".each([[1]])('x %i', (a) => {",
        "test" + ".each" + "`a | b`('x', () => {",
        "it" + ".on" + "ly('x', () => {", "test" + ".sk" + "ip('x')",
        "x" + "it('x', () => {", "f" + "it('x', () => {",
    )
    LOOKALIKES = ("def _test_x(self):", "def helper(self):",
                  "commit('x')", "self.test('x')", "edit(path)",
                  "obj.it('x')", "split('x')", "latest(x)")

    def _count(self, line):
        return sum(len(re.findall(p, line))
                   for p in testguard.DEFAULT_DEFINITION_PATTERNS)

    def test_every_definition_counts_once(self):
        for line in self.DEFINITIONS:
            with self.subTest(line=line):
                self.assertEqual(self._count("    " + line), 1)

    def test_lookalikes_do_not_count(self):
        for line in self.LOOKALIKES:
            with self.subTest(line=line):
                self.assertEqual(self._count("    " + line), 0)


class TestConfigFromTheBase(GuardCase):
    """AC3 — verification.test_guard is read at the base revision."""

    GUARD = ("  test_guard:\n"
             "    test_globs: [\"checks/**/*.py\"]\n"
             "    assertion_patterns: ['\\bverify\\(']\n")

    def _declare_on_main(self):
        self.repo.git("checkout", "-q", "main")
        self.repo.edit(".factory-kit.yml", "    conclusions: [success]\n",
                       "    conclusions: [success]\n" + self.GUARD)
        self.repo.write("checks/calc_check.py",
                        "verify(1)\nverify(2)\n")
        self.repo.base = self.repo.commit("custom guard")
        self.repo.git("checkout", "-q", "-B", "pr")

    def test_custom_globs_and_patterns_apply(self):
        self._declare_on_main()
        self.repo.git("rm", "-q", "tests/test_calc.py")
        self.repo.edit("checks/calc_check.py", "verify(2)\n", "")
        self.repo.commit("outside the custom globs, and one fewer")
        self.assertFails([("checks/calc_check.py", "assertions-lowered")])

    def test_head_manifest_cannot_loosen_the_guard(self):
        self.repo.edit(".factory-kit.yml", "    conclusions: [success]\n",
                       "    conclusions: [success]\n" + self.GUARD)
        self.repo.git("rm", "-q", "tests/test_calc.py")
        self.repo.commit("loosen my own guard")
        self.assertFails([("tests/test_calc.py", "test-deleted")])

    def test_missing_base_manifest_is_invalid_input(self):
        self.repo.git("checkout", "-q", "main")
        self.repo.git("rm", "-q", ".factory-kit.yml")
        self.repo.base = self.repo.commit("no manifest")
        code, verdict, stderr = self.repo.guard()
        self.assertEqual(code, 3)
        self.assertIn("has no .factory-kit.yml", stderr)

    def test_invalid_base_manifest_is_invalid_input(self):
        self.repo.git("checkout", "-q", "main")
        self.repo.edit(".factory-kit.yml", "    conclusions: [success]\n",
                       "    conclusions: [success]\n"
                       "  test_guard:\n    skip_patterns: ['(']\n")
        self.repo.base = self.repo.commit("bad regex")
        code, verdict, stderr = self.repo.guard()
        self.assertEqual(code, 3)
        self.assertIn("verification.test_guard.skip_patterns[0]", stderr)

    def test_flow_extends_base_does_not_block_the_guard(self):
        """A CI runner has no flow-base cache; the guard reads no flow,
        so a base that extends one still runs."""
        self.repo.git("checkout", "-q", "main")
        self.repo.edit(".factory-kit.yml", "factory_kit: 1",
                       "factory_kit: 2")
        self.repo.write(".factory-kit.yml", (
            self.repo.root / ".factory-kit.yml").read_text() + (
            "flow:\n  extends:\n"
            "    source: \"o/flows:base.flow.yml\"\n"
            f"    revision: \"{'a' * 40}\"\n"
            f"    digest: \"sha256:{'b' * 64}\"\n"))
        self.repo.base = self.repo.commit("extends a base flow")
        self.repo.git("checkout", "-q", "-B", "pr")
        self.repo.git("rm", "-q", "tests/test_calc.py")
        self.repo.commit("drop")
        self.assertFails([("tests/test_calc.py", "test-deleted")])


class TestCli(GuardCase):

    def test_unknown_revision_is_unable(self):
        code, verdict, stderr = self.repo.guard(base="no-such-rev")
        self.assertEqual(code, 4)
        self.assertIn("fetch-depth: 0", stderr)

    def test_pr_without_its_inputs_is_a_usage_error(self):
        code, verdict, stderr = self.repo.guard("--pr", "7")
        self.assertEqual(code, 2)
        self.assertIn("--repo OWNER/NAME is required with --pr", stderr)

    def test_clean_diff_reads_no_github(self):
        calls = []

        def runner(argv):
            calls.append(argv)
            raise AssertionError("no gh read expected")

        self.repo.write("tests/test_more.py", "def test_x():\n"
                        "    assert 1\n")
        self.repo.commit("more")
        self.enterContext(contextlib.chdir(self.repo.root))
        with contextlib.redirect_stdout(open(os.devnull, "w")) as out:
            self.addCleanup(out.close)
            code = testguard.main(
                ["--base", self.repo.base, "--head", "HEAD", "--pr", "7",
                 "--repo", "o/r", "--head-repo", "o/r", "--head-ref",
                 "pr", "--workflow", "test-guard.yml"], runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [])


# -- override -----------------------------------------------------------------

HEAD = "c" * 40
OTHER = "d" * 40


def _event(action="labeled", actor=ACTOR, at="2026-12-04T10:05:00Z",
           label=LABEL):
    return {"event": action, "label": label, "actor": actor,
            "created_at": at}


def _run(action="synchronize", sha=HEAD, at="2026-12-04T10:00:00Z",
         run_id=100, pr=7, repo="o/r", prs=(7,)):
    return {"id": run_id, "head_sha": sha, "created_at": at,
            "display_title": f"test-guard {action} #{pr}",
            "head_repository": repo, "pull_requests": list(prs)}


class ScriptedGh:
    """Answers the two gh reads the override makes."""

    def __init__(self, events=(), runs=(), fail=()):
        self.events, self.runs, self.fail = list(events), list(runs), fail
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        kind = "timeline" if any(a.endswith("/timeline") for a in argv) \
            else "runs"
        if kind in self.fail:
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="HTTP 502")
        rows = self.events if kind == "timeline" else self.runs
        return types.SimpleNamespace(
            returncode=0, stderr="",
            stdout="".join(json.dumps(r) + "\n" for r in rows))


ARGS = types.SimpleNamespace(pr=7, repo="o/r", head_repo="o/r",
                             head_ref="feature", workflow="test-guard.yml")


class TestOverride(unittest.TestCase):
    """AC4 — the override matrix over scripted gh reads."""

    def setUp(self):
        self.base_eff = schema.load_manifest(MANIFEST)

    def decide(self, gh, args=ARGS):
        return testguard.evaluate_override(
            gh, args=args, head=HEAD, base_effective=self.base_eff)

    def test_authorized_label_after_the_head_run_is_granted(self):
        out = self.decide(ScriptedGh([_event()], [_run()]))
        self.assertTrue(out["granted"])
        self.assertEqual(out["actor"], ACTOR)
        self.assertEqual(out["reasons"], [])

    def test_later_labeled_run_does_not_move_the_head_time(self):
        out = self.decide(ScriptedGh(
            [_event()], [_run(), _run("labeled", at="2026-12-04T10:06:00Z",
                                      run_id=101)]))
        self.assertTrue(out["granted"])

    def test_fork_run_without_pull_requests_counts(self):
        out = self.decide(ScriptedGh([_event()], [_run(prs=())]))
        self.assertTrue(out["granted"])

    def assertDenied(self, gh, reason):
        out = self.decide(gh)
        self.assertFalse(out["granted"])
        self.assertEqual(out["reasons"], [f"override-denied:{reason}"])

    def test_unauthorized_actor_is_denied(self):
        self.assertDenied(ScriptedGh([_event(actor="mallory")], [_run()]),
                          "actor-unauthorized")

    def test_removed_label_is_denied(self):
        self.assertDenied(ScriptedGh(
            [_event(), _event("unlabeled", at="2026-12-04T10:06:00Z")],
            [_run()]), "label-removed")

    def test_no_label_is_denied(self):
        self.assertDenied(ScriptedGh([_event(label="other")], [_run()]),
                          "label-absent")

    def test_missing_actor_is_denied(self):
        self.assertDenied(ScriptedGh([_event(actor=None)], [_run()]),
                          "label-actor-unavailable")

    def test_label_older_than_the_head_run_is_denied(self):
        self.assertDenied(ScriptedGh(
            [_event(at="2026-12-04T09:59:59Z")], [_run()]),
            "label-predates-head")

    def test_label_at_the_same_second_is_denied(self):
        self.assertDenied(ScriptedGh(
            [_event(at="2026-12-04T10:00:00Z")], [_run()]),
            "label-predates-head")

    def test_revert_after_the_label_is_denied(self):
        """Label set on head Y, then the branch is pushed back to X:
        the new synchronize run for X is later than the label."""
        self.assertDenied(ScriptedGh(
            [_event(at="2026-12-04T10:05:00Z")],
            [_run("opened", at="2026-12-04T09:00:00Z", run_id=90),
             _run(sha=OTHER, at="2026-12-04T10:00:00Z", run_id=100),
             _run(at="2026-12-04T10:10:00Z", run_id=110)]),
            "label-predates-head")

    def test_edit_after_the_label_is_denied(self):
        self.assertDenied(ScriptedGh(
            [_event()],
            [_run(), _run("edited", at="2026-12-04T10:07:00Z",
                          run_id=101)]),
            "label-predates-head")

    def test_head_run_for_another_sha_is_denied(self):
        self.assertDenied(ScriptedGh([_event()], [_run(sha=OTHER)]),
                          "head-run-stale")

    def test_runs_of_other_prs_and_repos_do_not_count(self):
        self.assertDenied(ScriptedGh(
            [_event()], [_run(pr=8, prs=(8,)), _run(repo="fork/r"),
                         _run(prs=(9,))]), "head-run-missing")

    def test_unreadable_timeline_is_denied(self):
        self.assertDenied(ScriptedGh([_event()], [_run()],
                                     fail=("timeline",)),
                          "timeline-unreadable")

    def test_unreadable_runs_are_denied(self):
        self.assertDenied(ScriptedGh([_event()], [_run()],
                                     fail=("runs",)), "runs-unreadable")

    def test_malformed_timeline_line_is_denied(self):
        gh = ScriptedGh([_event()], [_run()])
        real = gh.__call__

        def broken(argv):
            out = real(argv)
            if any(a.endswith("/timeline") for a in argv):
                out.stdout = "not json\n"
            return out
        self.assertEqual(self.decide(broken)["reasons"],
                         ["override-denied:timeline-unreadable"])

    def test_unparsable_label_time_is_denied(self):
        self.assertDenied(ScriptedGh([_event(at="yesterday")], [_run()]),
                          "timeline-unreadable")

    def test_unparsable_run_time_is_denied(self):
        self.assertDenied(ScriptedGh([_event()], [_run(at="soon")]),
                          "head-run-missing")

    def test_empty_runs_are_denied(self):
        self.assertDenied(ScriptedGh([_event()], []), "head-run-missing")

    def test_head_ref_is_one_query_argument(self):
        """A branch name is attacker-chosen: it travels as one -f
        value, never spliced into the URL."""
        gh = ScriptedGh([_event()], [_run()])
        args = types.SimpleNamespace(**{**vars(ARGS),
                                        "head_ref": "x&event=push"})
        self.decide(gh, args)
        runs_argv = gh.calls[-1]
        self.assertIn("branch=x&event=push", runs_argv)
        at = runs_argv.index("branch=x&event=push")
        self.assertEqual(runs_argv[at - 1], "-f")
        self.assertFalse(any("x&event=push" in a and not
                             a.startswith("branch=") for a in runs_argv))


class TestOverrideEndToEnd(GuardCase):
    """The CLI applies the override, authorized from the base manifest."""

    def _run_guard(self, gh):
        self.enterContext(contextlib.chdir(self.repo.root))
        out = self.enterContext(open(os.devnull, "w"))
        err = self.enterContext(open(os.devnull, "w"))
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            return testguard.main(
                ["--base", self.repo.base, "--head", "HEAD", "--pr", "7",
                 "--repo", "o/r", "--head-repo", "o/r", "--head-ref",
                 "pr", "--workflow", "test-guard.yml"], runner=gh)

    def test_authorized_override_passes_the_head(self):
        self.repo.git("rm", "-q", "tests/test_calc.py")
        head = self.repo.commit("drop")
        gh = ScriptedGh([_event()], [_run(sha=head)])
        self.assertEqual(self._run_guard(gh), 0)

    def test_actor_allowlisted_only_by_the_head_is_denied(self):
        self.repo.edit(".factory-kit.yml", "github_actors: [luongnv89]",
                       "github_actors: [luongnv89, mallory]")
        self.repo.git("rm", "-q", "tests/test_calc.py")
        head = self.repo.commit("allowlist myself and drop")
        gh = ScriptedGh([_event(actor="mallory")], [_run(sha=head)])
        self.assertEqual(self._run_guard(gh), 1)


if __name__ == "__main__":
    unittest.main()
