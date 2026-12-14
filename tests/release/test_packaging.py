#!/usr/bin/env python3
"""Packaging metadata for the ``factorykit`` distribution (issue #185).

``pyproject.toml`` is read with the standard library's ``tomllib``, so
these tests need neither setuptools nor network access. They lock what a
build, an install and the publish workflow (#187) rely on:

- AC1 — ``python -m build`` and ``twine check`` pass: the setuptools
  backend is pinned to a release that accepts the PEP 639 ``license``
  expression, no ``License ::`` classifier sits next to it (setuptools
  rejects the pair), the version is dynamic from ``factory_kit.VERSION``
  and is a PEP 440 version, and discovery ships ``factory_kit`` only.
- AC2 — the installed ``factorykit --version`` prints the version: the
  console script names ``factory_kit.cli.main:main``, which resolves to a
  callable whose ``--version`` line is ``factorykit <VERSION>``.
- The runtime stays standard-library only: no install requirement.

The real build, ``twine check`` and scratch-venv install are recorded in
the pull request, because an isolated build downloads setuptools.

Run:  PYTHONPATH=tests python3 -m unittest release.test_packaging -v
"""

from __future__ import annotations

import contextlib
import importlib
import io
import re
import sys
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import factory_kit  # noqa: E402

PYPROJECT = ROOT / "pyproject.toml"

#: PEP 440 public version, canonical form (packaging's VERSION_PATTERN,
#: without local versions, which an index refuses).
PEP440 = re.compile(
    r"^([1-9][0-9]*!)?(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))*"
    r"((a|b|rc)(0|[1-9][0-9]*))?(\.post(0|[1-9][0-9]*))?"
    r"(\.dev(0|[1-9][0-9]*))?$")


def _load() -> dict:
    with PYPROJECT.open("rb") as handle:
        return tomllib.load(handle)


class BuildSystem(unittest.TestCase):
    def test_setuptools_backend_is_build_time_only(self):
        build = _load()["build-system"]
        self.assertEqual(build["build-backend"], "setuptools.build_meta")
        self.assertEqual(build["requires"], ["setuptools>=77"])


class ProjectMetadata(unittest.TestCase):
    def setUp(self):
        self.project = _load()["project"]

    def test_distribution_name(self):
        self.assertEqual(self.project["name"], "factorykit")

    def test_python_floor(self):
        self.assertEqual(self.project["requires-python"], ">=3.14")

    def test_mit_license_expression_and_file(self):
        self.assertEqual(self.project["license"], "MIT")
        self.assertEqual(self.project["license-files"], ["LICENSE"])
        self.assertIn("MIT License", (ROOT / "LICENSE").read_text())

    def test_no_license_classifier_beside_the_expression(self):
        classifiers = self.project.get("classifiers", [])
        self.assertEqual(
            [c for c in classifiers if c.startswith("License ::")], [])

    def test_python_classifier_matches_the_floor(self):
        self.assertIn("Programming Language :: Python :: 3.14",
                      self.project.get("classifiers", []))

    def test_runtime_is_standard_library_only(self):
        self.assertEqual(self.project["dependencies"], [])
        self.assertNotIn("optional-dependencies", self.project)

    def test_readme_exists(self):
        self.assertEqual(self.project["readme"], "README.md")
        self.assertTrue((ROOT / "README.md").is_file())


class Version(unittest.TestCase):
    def test_version_has_one_source(self):
        data = _load()
        self.assertEqual(data["project"]["dynamic"], ["version"])
        self.assertNotIn("version", data["project"])
        self.assertEqual(data["tool"]["setuptools"]["dynamic"]["version"],
                         {"attr": "factory_kit.VERSION"})

    def test_version_is_pep440(self):
        self.assertIsInstance(factory_kit.VERSION, str)
        self.assertRegex(factory_kit.VERSION, PEP440)

    def test_pep440_pattern_rejects_non_versions(self):
        for bad in ("", "v0.2.0", "0.2.0-beta", "0.2.0+local", "01.2"):
            with self.subTest(bad=bad):
                self.assertNotRegex(bad, PEP440)


class ConsoleScript(unittest.TestCase):
    def test_factorykit_is_the_only_script(self):
        self.assertEqual(_load()["project"]["scripts"],
                         {"factorykit": "factory_kit.cli.main:main"})

    def test_script_target_resolves_and_prints_the_version(self):
        module_name, _, attr = (
            _load()["project"]["scripts"]["factorykit"].partition(":"))
        target = getattr(importlib.import_module(module_name), attr)
        self.assertTrue(callable(target))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                self.assertRaises(SystemExit) as caught:
            target(["--version"])
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(out.getvalue(), f"factorykit {factory_kit.VERSION}\n")


class PackageDiscovery(unittest.TestCase):
    def test_only_factory_kit_is_packaged(self):
        find = _load()["tool"]["setuptools"]["packages"]["find"]
        self.assertEqual(find["include"], ["factory_kit", "factory_kit.*"])
        self.assertIs(find["namespaces"], False)

    def test_every_module_directory_is_a_regular_package(self):
        # namespaces = false drops a directory without __init__.py from the
        # wheel, so every directory holding modules must have one.
        missing = sorted(
            str(path.parent.relative_to(ROOT))
            for path in (ROOT / "factory_kit").rglob("*.py")
            if "__pycache__" not in path.parts
            and not (path.parent / "__init__.py").is_file())
        self.assertEqual(missing, [])

    def test_manifest_keeps_build_leftovers_out(self):
        manifest = (ROOT / "MANIFEST.in").read_text()
        self.assertIn("global-exclude *.py[cod] .DS_Store", manifest)
        # setuptools adds tests/test*.py to an sdist unless it is pruned.
        self.assertRegex(manifest, r"(?m)^prune tests$")
        self.assertNotRegex(manifest, r"(?m)^\s*(graft|recursive-include)\s+tests")


if __name__ == "__main__":
    unittest.main()
