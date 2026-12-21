#!/usr/bin/env python3
"""The Python version guard in ``factory_kit/__init__.py`` (issue #268).

- On a Python older than 3.14 each entry point prints one line on stderr
  and exits 2, with no traceback. The old Python is faked: a child
  process sets ``sys.version_info`` before it runs the entry point.
- 3.14.0 itself passes the guard.
- The guard file parses with the Python 3.8 grammar and imports only
  ``sys`` before the check: a newer construct or import there would fail
  on the interpreters the guard is for.
- The minimum equals ``requires-python`` in pyproject.toml.

Run:  PYTHONPATH=tests python3 -m unittest cli.test_python_guard -v
"""

import ast
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import factory_kit  # noqa: E402

GUARD = ROOT / "factory_kit" / "__init__.py"

MODULES = (
    "factory_kit",
    "factory_kit.setup",
    "factory_kit.run",
    "factory_kit.verification.testguard",
    "factory_kit.notifications.telegram_bot",
)

_RUN_MODULE = "runpy.run_module({!r}, run_name='__main__', alter_sys=True)"

#: Entry point -> the code that starts it. The last one is the body of
#: the ``factorykit`` console script pip writes.
ENTRY_POINTS = {name: _RUN_MODULE.format(name) for name in MODULES}
ENTRY_POINTS["factorykit"] = (
    "from factory_kit.cli.main import main; sys.exit(main())")


def _run(code, version):
    """``code`` with ``--help`` in a child that reports ``version``."""
    program = f"import runpy, sys; sys.version_info = {version!r}; {code}"
    with tempfile.TemporaryDirectory() as cwd:
        return subprocess.run(
            [sys.executable, "-c", program, "--help"], cwd=cwd,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            capture_output=True, text=True, timeout=60)


class EntryPoints(unittest.TestCase):
    def test_older_python_gets_one_line_and_exit_2(self):
        for version in ((3, 12, 3), (3, 13, 18)):
            found = ".".join(map(str, version))
            for name, code in ENTRY_POINTS.items():
                with self.subTest(entry=name, version=found):
                    proc = _run(code, version)
                    self.assertEqual(
                        proc.stderr,
                        "factory-kit requires Python 3.14 or later "
                        f"(found {found}); run it with python3.14 or a "
                        "Python 3.14 virtual environment.\n")
                    self.assertEqual(proc.stdout, "")
                    self.assertEqual(proc.returncode, 2)

    def test_the_minimum_itself_runs(self):
        for name, code in ENTRY_POINTS.items():
            with self.subTest(entry=name):
                proc = _run(code, (3, 14, 0))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("usage:", proc.stdout)


class GuardFile(unittest.TestCase):
    def test_parses_with_the_python_3_8_grammar(self):
        ast.parse(GUARD.read_text(encoding="utf-8"), feature_version=(3, 8))

    def test_only_sys_is_imported(self):
        tree = ast.parse(GUARD.read_text(encoding="utf-8"))
        imports = [ast.unparse(node) for node in ast.walk(tree)
                   if isinstance(node, (ast.Import, ast.ImportFrom))]
        self.assertEqual(imports, ["import sys"])

    def test_minimum_matches_requires_python(self):
        with (ROOT / "pyproject.toml").open("rb") as handle:
            requires = tomllib.load(handle)["project"]["requires-python"]
        minimum = ".".join(map(str, factory_kit.PYTHON_MIN_VERSION))
        self.assertEqual(requires, f">={minimum}")


if __name__ == "__main__":
    unittest.main()
