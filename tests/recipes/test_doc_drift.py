#!/usr/bin/env python3
"""The operator docs name only things the code and the suite still have.

Each check reads a fact the docs state and the place in the code or the
suite that owns it, so a rename or a new schema version fails here
instead of leaving the docs stale:

- every cited test file, test directory and test name exists;
- every cited ``module.CONSTANT`` resolves;
- the support matrix names the supported schema versions and the
  registered migrations;
- the operations recipe lists every readiness blocker code;
- the persistence row names the kit's real store files;
- the kit version and the Hermes minimum match the code;
- the fenced YAML examples are valid manifest fragments.

Run:  python3 -m unittest tests.recipes.test_doc_drift -v
"""

import copy
import importlib
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import factory_kit  # noqa: E402
from factory_kit.config import migrations, schema, yamlmini  # noqa: E402
from factory_kit.setup import readiness  # noqa: E402

DOCS = sorted(
    list((ROOT / "docs" / "recipes").glob("*.md"))
    + list((ROOT / "docs" / "adapters").glob("*.md"))
    + [ROOT / "docs" / "beta-testing.md"])
TESTS = ROOT / "tests"
PACKAGE = ROOT / "factory_kit"
MATRIX = ROOT / "docs" / "recipes" / "support-matrix.md"
OPERATIONS = ROOT / "docs" / "recipes" / "operations.md"
TEMPLATE = ROOT / "docs" / "examples" / "template.factory-kit.yml"

_SPAN = re.compile(r"`([^`\n]+)`")
_TEST_PATH = re.compile(r"\btests/[\w/.-]+\.py\b")
_TEST_DIR = re.compile(r"\btests/(?:[\w.-]+/)+")
_TEST_FILE = re.compile(r"^test_\w+\.py$")
_TEST_NAME = re.compile(r"^test_[a-z0-9_]+$")
_CONSTANT = re.compile(r"^([a-z_][\w.]*)\.([A-Z][A-Z0-9_]+)$")


def _spans(path):
    return [(path.name, span) for span in
            _SPAN.findall(path.read_text(encoding="utf-8"))]


def _all_spans():
    return [item for doc in DOCS for item in _spans(doc)]


def _row(path, label):
    """The cells of the Markdown table row whose first cell is ``label``."""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith(f"| {label} |"):
            return [cell.strip() for cell in line.strip("|").split("|")]
    raise AssertionError(f"{path.name}: no table row '{label}'")


def _source(root):
    return "\n".join(p.read_text(encoding="utf-8")
                     for p in sorted(root.rglob("*.py")))


def _deep_merge(base, extra):
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


class CitedTestsExist(unittest.TestCase):
    def test_cited_test_files_exist(self):
        missing = []
        for doc, span in _all_spans():
            for rel in _TEST_PATH.findall(span):
                if not (ROOT / rel).is_file():
                    missing.append(f"{doc}: {rel}")
            for rel in _TEST_DIR.findall(span):
                if not (ROOT / rel).is_dir():
                    missing.append(f"{doc}: {rel}")
            if _TEST_FILE.match(span) and not list(TESTS.rglob(span)):
                missing.append(f"{doc}: {span}")
        self.assertEqual(missing, [], "docs cite test files that do not exist")

    def test_cited_test_names_exist(self):
        tests_src = _source(TESTS)
        schema_src = (PACKAGE / "config" / "schema.py").read_text(
            encoding="utf-8")
        missing = []
        for doc, span in _all_spans():
            if not _TEST_NAME.match(span):
                continue
            defined = re.search(rf"\bdef {span}\(", tests_src)
            module = list(TESTS.rglob(f"{span}.py"))
            config_key = f'"{span}"' in schema_src
            if not (defined or module or config_key):
                missing.append(f"{doc}: {span}")
        self.assertEqual(missing, [], "docs cite tests that do not exist")


class CitedConstantsResolve(unittest.TestCase):
    def _module(self, dotted):
        if dotted == "factory_kit" or dotted.startswith("factory_kit."):
            return importlib.import_module(dotted)
        tail = dotted.replace(".", "/")
        hits = [p for p in PACKAGE.rglob("*.py")
                if p.with_suffix("").as_posix().endswith("/" + tail)]
        if len(hits) != 1:
            return None
        rel = hits[0].relative_to(ROOT).with_suffix("")
        return importlib.import_module(".".join(rel.parts))

    def test_cited_constants_resolve(self):
        missing = []
        for doc, span in _all_spans():
            match = _CONSTANT.match(span)
            if not match:
                continue
            module = self._module(match.group(1))
            # A span whose head names no factory_kit module is not a
            # citation of the kit (``import.meta.env.BASE_URL``).
            if module is not None and not hasattr(module, match.group(2)):
                missing.append(f"{doc}: {span}")
        self.assertEqual(missing, [], "docs cite constants the code lacks")


class SchemaRows(unittest.TestCase):
    def test_matrix_names_the_supported_schema_versions(self):
        cell = _row(MATRIX, "Manifest schema")[1]
        named = {int(n) for n in re.findall(r"`factory_kit: (\d+)`", cell)}
        self.assertEqual(named, set(factory_kit.SUPPORTED_SCHEMA_VERSIONS))

    def test_matrix_names_the_registered_migrations(self):
        cell = _row(MATRIX, "Schema migrations")[1]
        named = {int(n) for n in re.findall(r"`factory_kit: (\d+)`", cell)}
        self.assertEqual(named, set(factory_kit.SUPPORTED_SCHEMA_VERSIONS))
        pairs = {(int(a), int(b))
                 for a, b in re.findall(r"`(\d+) → (\d+)`", cell)}
        self.assertEqual(pairs, set(migrations.MIGRATIONS))


class BlockerRow(unittest.TestCase):
    def test_operations_lists_every_readiness_blocker(self):
        cell = _row(OPERATIONS, "Readiness blockers")[1]
        self.assertEqual(set(_SPAN.findall(cell)),
                         set(readiness.BLOCKER_REMEDIATION))


class PersistenceRow(unittest.TestCase):
    def test_store_files_are_the_kits_own(self):
        # The cell up to the first ';' describes the kit's own stores; the
        # rest names Hermes-owned files.
        cell = _row(MATRIX, "Persistence")[1].split(";")[0]
        names = [s for s in _SPAN.findall(cell)
                 if re.fullmatch(r"[\w.-]+\.(db|json)", s)]
        self.assertTrue(names, "the persistence row names no store file")
        src = _source(PACKAGE)
        missing = [n for n in names
                   if f'"{n}"' not in src and f"'{n}'" not in src]
        self.assertEqual(missing, [], "the matrix names files the kit "
                                      "never writes")


class Versions(unittest.TestCase):
    def test_kit_version(self):
        beta = (ROOT / "docs" / "beta-testing.md").read_text(
            encoding="utf-8")
        title = re.search(r"^# Beta testing factory-kit (\S+)$", beta, re.M)
        self.assertEqual(title.group(1), factory_kit.VERSION)
        cell = _row(MATRIX, "Kit version")[1]
        self.assertEqual(cell, f"`factory-kit {factory_kit.VERSION}`")

    def test_hermes_minimum(self):
        want = ".".join(map(str, readiness.HERMES_MIN_VERSION))
        pattern = re.compile(
            r"Hermes(?: \|)?\s*\**(?:≥|>=)\s*([\d.]+\d)\**"
            r"|Hermes ([\d.]+\d) or later")
        found = []
        for doc in DOCS:
            for a, b in pattern.findall(doc.read_text(encoding="utf-8")):
                found.append((doc.name, a or b))
        self.assertTrue(found, "no doc states the Hermes minimum")
        self.assertEqual([f for f in found if f[1] != want], [])


class YamlExamples(unittest.TestCase):
    #: (recipe, a key every example in it starts with)
    EXAMPLES = (("test-guard.md", "verification"),
                ("security-scanning.md", "verification"),
                ("github-pages-preview.md", "endpoint"))

    def test_examples_are_valid_manifest_fragments(self):
        base = yamlmini.load_file(TEMPLATE)
        checked = 0
        for name, top in self.EXAMPLES:
            text = (ROOT / "docs" / "recipes" / name).read_text(
                encoding="utf-8")
            for block in re.findall(r"```yaml\n(.*?)```", text, re.S):
                # Other YAML blocks are GitHub workflows, not manifests.
                if not block.startswith(f"{top}:\n"):
                    continue
                fragment = yamlmini.load(block)
                with self.subTest(recipe=name, key=top):
                    schema.validate(_deep_merge(base, fragment))
                checked += 1
        self.assertGreaterEqual(checked, len(self.EXAMPLES))


if __name__ == "__main__":
    unittest.main()
