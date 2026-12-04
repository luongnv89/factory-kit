#!/usr/bin/env python3
"""The shared glob matcher (issue #98, part 1 of #89).

Maps to the issue's acceptance criteria:

- AC3 — :mod:`factory_kit.policy.globs` is a pure function over
  repo-relative POSIX paths. Table tests cover ``*``, ``**`` (zero or
  more directories, leading ``**/``, trailing ``/**``), literal paths
  and case sensitivity; ``lint_glob`` rejects what the matcher does not
  define, and an unreadable path raises instead of not matching.

Run:  python3 -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from factory_kit.policy import globs  # noqa: E402


class MatchTable(unittest.TestCase):
    """AC3 — one row per (pattern, path, expected)."""

    CASES = [
        # * stays inside one segment.
        ("*.py", "setup.py", True),
        ("*.py", "pkg/setup.py", False),
        ("factory_kit/*", "factory_kit/a.py", True),
        ("factory_kit/*", "factory_kit/a/b.py", False),
        ("factory_kit/*.py", "factory_kit/flow.py", True),
        ("a/*/c", "a/b/c", True),
        ("a/*/c", "a/c", False),
        ("a/*/c", "a/b/x/c", False),
        ("*", "README.md", True),
        ("*", "docs/README.md", False),
        # ? is exactly one character, never '/'.
        ("file?.txt", "file1.txt", True),
        ("file?.txt", "file.txt", False),
        ("file?.txt", "file12.txt", False),
        ("a?b", "a/b", False),
        # ** as zero, one or many directories.
        ("a/**/b", "a/b", True),
        ("a/**/b", "a/x/b", True),
        ("a/**/b", "a/x/y/b", True),
        ("a/**/b", "a/x/y/c", False),
        ("a/**/b", "b", False),
        # Leading **/.
        ("**/schema*", "schema.py", True),
        ("**/schema*", "a/b/schema.py", True),
        ("**/schema*", "a/b/myschema.py", False),
        ("**/*.yml", ".github/workflows/ci.yml", True),
        # Trailing /** — everything under, never the directory itself.
        ("migrations/**", "migrations/0001.sql", True),
        ("migrations/**", "migrations/x/y/0002.sql", True),
        ("migrations/**", "migrations", False),
        ("migrations/**", "app/migrations/0001.sql", False),
        ("migrations/**", "migrations.py", False),
        ("**", "a", True),
        ("**", "a/b/c", True),
        # Literal paths.
        ("factory_kit/config/flow.py", "factory_kit/config/flow.py", True),
        ("factory_kit/config/flow.py", "factory_kit/config/flow.pyc",
         False),
        ("factory_kit/config/flow.py", "x/factory_kit/config/flow.py",
         False),
        ("a.b", "axb", False),
        ("a+b(1)$.txt", "a+b(1)$.txt", True),
        # Case-sensitive on every platform.
        ("*.py", "A.PY", False),
        ("Docs/**", "docs/a.md", False),
        ("README.md", "readme.md", False),
        # Dotfiles are ordinary names.
        (".github/**", ".github/workflows/ci.yml", True),
        ("*", ".env", True),
        # Unusual text: non-ASCII, spaces and quotes stay literal.
        ("docs/résumé/*", "docs/résumé/cv.md", True),
        ("docs/résumé/*", "docs/resume/cv.md", False),
        ("notes/*.md", "notes/it's \"quoted\".md", True),
        ("my dir/*", "my dir/a b.txt", True),
    ]

    def test_each_case(self):
        for pattern, path, expected in self.CASES:
            with self.subTest(pattern=pattern, path=path):
                self.assertIs(globs.match(pattern, path), expected)

    def test_match_any(self):
        patterns = ("migrations/**", "**/schema*")
        self.assertTrue(globs.match_any(patterns, "app/schema.sql"))
        self.assertTrue(globs.match_any(patterns, "migrations/1.sql"))
        self.assertFalse(globs.match_any(patterns, "app/models.py"))
        self.assertFalse(globs.match_any((), "app/models.py"))

    def test_a_string_is_not_a_pattern_list(self):
        with self.assertRaises(TypeError):
            globs.match_any("*.py", "a.py")


class MatchedPaths(unittest.TestCase):
    """AC3 — the matched file set is sorted, de-duplicated, and empty
    for an empty diff."""

    def test_sorted_and_deduplicated(self):
        got = globs.matched_paths(
            ["migrations/**", "**/schema*"],
            ["z/schema.py", "app/models.py", "migrations/1.sql",
             "z/schema.py"])
        self.assertEqual(got, ("migrations/1.sql", "z/schema.py"))

    def test_empty_diff_matches_nothing(self):
        self.assertEqual(globs.matched_paths(["**"], []), ())

    def test_no_patterns_match_nothing(self):
        self.assertEqual(globs.matched_paths([], ["a.py"]), ())

    def test_a_string_is_not_a_path_list(self):
        with self.assertRaises(TypeError):
            globs.matched_paths(["*"], "a.py")


class LintGlob(unittest.TestCase):
    """AC3 — syntax the matcher does not define is rejected, not
    guessed at."""

    VALID = ["*.py", "a/**/b", "**/schema*", "migrations/**", "**",
             "file?.txt", ".github/**", "docs/résumé/*"]

    INVALID = [
        ("", "non-empty"),
        (None, "non-empty"),
        (42, "non-empty"),
        ("/etc/passwd", "repo-relative"),
        ("docs/", "must not end with '/'"),
        ("a//b", "empty, '.' or '..' segment"),
        ("./a", "empty, '.' or '..' segment"),
        ("a/../b", "empty, '.' or '..' segment"),
        ("..", "empty, '.' or '..' segment"),
        ("a**b", "whole path segment"),
        ("**.py", "whole path segment"),
        ("a/***/b", "whole path segment"),
        ("[ab].py", "character classes"),
        ("a].py", "character classes"),
        ("{a,b}.py", "brace expansion"),
        ("a\\b", "backslashes"),
    ]

    def test_valid_patterns_lint_clean(self):
        for pattern in self.VALID:
            with self.subTest(pattern=pattern):
                self.assertIsNone(globs.lint_glob(pattern))

    def test_invalid_patterns_name_the_problem(self):
        for pattern, fragment in self.INVALID:
            with self.subTest(pattern=pattern):
                problem = globs.lint_glob(pattern)
                self.assertIsNotNone(problem)
                self.assertIn(fragment, problem)

    def test_match_refuses_an_invalid_pattern(self):
        for pattern, _ in self.INVALID:
            with self.subTest(pattern=pattern):
                with self.assertRaises(ValueError):
                    globs.match(pattern, "a.py")


class PathsAreRepoRelative(unittest.TestCase):
    """An unreadable path raises; it never reads as "no match"."""

    BAD = [None, "", "/abs/path.py", "a//b.py", "./a.py", "a/../b.py",
           "a/", 7]

    def test_bad_paths_raise(self):
        for path in self.BAD:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    globs.match("**", path)
                with self.assertRaises(ValueError):
                    globs.check_path(path)

    def test_check_path_returns_segments(self):
        self.assertEqual(globs.check_path("a/b/c.py"), ("a", "b", "c.py"))


class CouldMatchUnder(unittest.TestCase):
    """#108 — a plan entry may name a directory: a glob applies to it
    when some path under it could match. Rows: (pattern, entry,
    expected)."""

    CASES = [
        ("src/**/*.py", "src", True),
        ("src/*.py", "src", True),
        ("src/**", "src", True),
        ("**/schema.py", "a/b", True),
        ("a/b/c.py", "a", True),
        ("a/b/c.py", "a/b", True),
        ("*/c.py", "x", True),
        # The entry itself is not under itself.
        ("a/b", "a/b", False),
        ("src/*.py", "src/a.py", False),
        # A literal part that differs never matches.
        ("docs/**", "src", False),
        ("src/a.py", "src/b", False),
        ("src/*.py", "lib", False),
        # One segment, nothing left over.
        ("*", "src", False),
        ("*.py", "src", False),
    ]

    def test_table(self):
        for pattern, entry, expected in self.CASES:
            with self.subTest(pattern=pattern, entry=entry):
                self.assertIs(globs.could_match_under(pattern, entry),
                              expected)

    def test_invalid_inputs_raise(self):
        for pattern, entry in (("a/../b", "a"), ("a/**", "/a"),
                               ("a/**", "a//b")):
            with self.subTest(pattern=pattern, entry=entry):
                with self.assertRaises(ValueError):
                    globs.could_match_under(pattern, entry)


if __name__ == "__main__":
    unittest.main()
