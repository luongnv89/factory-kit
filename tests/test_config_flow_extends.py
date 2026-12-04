#!/usr/bin/env python3
"""A flow that extends a reviewed base flow — ``flow.extends`` (issue #91).

Maps to the issue's acceptance criteria (#91):

- AC1 — the schema validates ``flow.extends``: ``source`` is required and
  must be owner/repo:path, ``revision`` a full 40-hex SHA (a branch, tag
  or short SHA fails with a named error) and ``digest`` sha256:<64 hex>.
  These problems are reported before the base is read.
- AC2 — resolution is pure (``parse_base`` + ``merge_flow``): override by
  name, an added gate, explicit ``drop``, an attempted implicit removal
  (the base gate stays) and a base containing ``extends`` (rejected).
- AC3 (schema half) — a missing cache entry, a digest mismatch and a
  base that fails flow validation raise ``FlowBaseError`` with a named
  code; readiness and the driver are tested next to their neighbours.
- AC4 — ``policy_digest`` covers the resolved flow and its provenance:
  bumping only the revision, with the same base bytes cached under it,
  changes it.
- AC6 — nothing here touches the network: bases come from an in-memory
  reader or a temp cache directory.
- AC7 — the reference manifest's commented extends example, with real
  pins in place of its placeholders, validates; the reference itself
  stays schema 1 without a flow, so its pinned digests hold.

Run:  python3 -m unittest discover -s tests -v
"""

import copy
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory_kit.config import (  # noqa: E402
    flow_extends, paths, schema, yamlmini)

REFERENCE = ROOT / "docs" / "examples" / "reference.factory-kit.yml"

SOURCE = "luongnv89/factory-flows:flows/idd-default.flow.yml"
REVISION = "1a2b3c4d5e" * 4
BUMPED = "0f1e2d3c4b" * 4

BASE_TEXT = """# a reviewed base flow
flow:
  stages:
    plan:
      enabled: true
      role: implementation
    implement:
      role: implementation
      skill: issue-resolver
  gates:
    security-areas:
      paths: ["src/auth/**"]
      before: merge
      require: [luongnv89]
    large-change:
      max_changed_lines: 400
      before: merge
      require: [luongnv89]
"""
BASE = BASE_TEXT.encode("utf-8")


def pins(data=BASE, revision=REVISION, source=SOURCE):
    return {"source": source, "revision": revision,
            "digest": flow_extends.digest_of(data)}


def v2(flow_group):
    """The reference manifest at schema 2 with ``flow_group``."""
    raw = yamlmini.load_file(REFERENCE)
    raw["factory_kit"] = 2
    raw["flow"] = flow_group
    return raw


class Reader:
    """An in-memory ``flow_base``: ``{(source, revision): bytes}``."""

    def __init__(self, files=None):
        self.files = dict(files or {})
        self.calls = []

    def __call__(self, source, revision):
        self.calls.append((source, revision))
        return self.files.get((source, revision))


def cached(data=BASE, revision=REVISION):
    return Reader({(SOURCE, revision): data})


def problem_paths(exc):
    return [p["path"] for p in exc.problems]


class ProvenanceFormatTable(unittest.TestCase):
    """AC1 — each malformed pin fails with a named path, before any
    base is read."""

    DIGEST = pins()["digest"]
    ROWS = [
        ("missing source", {"revision": REVISION, "digest": DIGEST},
         "flow.extends.source"),
        ("source without a path", {"source": "luongnv89/factory-flows",
                                   "revision": REVISION,
                                   "digest": DIGEST},
         "flow.extends.source"),
        ("source with ..", {"source": "o/r:flows/../secrets.yml",
                            "revision": REVISION, "digest": DIGEST},
         "flow.extends.source"),
        ("source with an absolute path", {"source": "o/r:/etc/flow.yml",
                                          "revision": REVISION,
                                          "digest": DIGEST},
         "flow.extends.source"),
        ("source repo ..", {"source": "o/..:flow.yml",
                            "revision": REVISION, "digest": DIGEST},
         "flow.extends.source"),
        ("overlong source", {"source": "o/r:" + "a" * 300,
                             "revision": REVISION, "digest": DIGEST},
         "flow.extends.source"),
        ("missing revision", {"source": SOURCE, "digest": DIGEST},
         "flow.extends.revision"),
        ("branch revision", {"source": SOURCE, "revision": "main",
                             "digest": DIGEST},
         "flow.extends.revision"),
        ("tag revision", {"source": SOURCE, "revision": "v1.2.0",
                          "digest": DIGEST},
         "flow.extends.revision"),
        ("short SHA revision", {"source": SOURCE,
                                "revision": REVISION[:7],
                                "digest": DIGEST},
         "flow.extends.revision"),
        ("uppercase SHA revision", {"source": SOURCE,
                                    "revision": REVISION.upper(),
                                    "digest": DIGEST},
         "flow.extends.revision"),
        ("missing digest", {"source": SOURCE, "revision": REVISION},
         "flow.extends.digest"),
        ("digest without its algorithm", {"source": SOURCE,
                                          "revision": REVISION,
                                          "digest": DIGEST[7:]},
         "flow.extends.digest"),
        ("short digest", {"source": SOURCE, "revision": REVISION,
                          "digest": DIGEST[:20]},
         "flow.extends.digest"),
        ("other algorithm", {"source": SOURCE, "revision": REVISION,
                             "digest": "md5:" + DIGEST[7:39]},
         "flow.extends.digest"),
        ("unknown key", {**pins(), "ref": "main"}, "flow.extends.ref"),
        ("extends not a mapping", SOURCE, "flow.extends"),
    ]

    def test_each_malformed_pin_names_its_path(self):
        for label, extends, path in self.ROWS:
            with self.subTest(label):
                reader = cached()
                with self.assertRaises(schema.ConfigError) as cm:
                    schema.validate(v2({"extends": extends}),
                                    flow_base=reader)
                self.assertNotIsInstance(cm.exception,
                                         schema.FlowBaseError)
                self.assertIn(path, problem_paths(cm.exception))
                self.assertEqual(reader.calls, [],
                                 "pins are checked before the base "
                                 "is read")

    def test_well_formed_pins_resolve(self):
        reader = cached()
        eff = schema.validate(v2({"extends": pins()}), flow_base=reader)
        self.assertEqual(reader.calls, [(SOURCE, REVISION)])
        self.assertEqual(eff["flow"]["extends"], pins())

    def test_a_problem_elsewhere_is_reported_before_the_base_is_read(self):
        raw = v2({"extends": pins()})
        raw["limits"]["active_tasks"] = 99
        reader = cached()
        with self.assertRaises(schema.ConfigError) as cm:
            schema.validate(raw, flow_base=reader)
        self.assertNotIsInstance(cm.exception, schema.FlowBaseError)
        self.assertIn("limits.active_tasks", problem_paths(cm.exception))
        self.assertEqual(reader.calls, [])

    def test_drop_needs_extends(self):
        with self.assertRaises(schema.ConfigError) as cm:
            schema.validate(v2({"drop": {"gates": ["large-change"]}}),
                            flow_base=cached())
        self.assertIn("flow.drop", problem_paths(cm.exception))

    def test_drop_shape_rows(self):
        rows = [
            ("gates not a list", {"gates": "large-change"},
             "flow.drop.gates"),
            ("empty stages", {"stages": []}, "flow.drop.stages"),
            ("unknown key", {"transitions": ["x"]},
             "flow.drop.transitions"),
            ("listed twice", {"gates": ["large-change", "large-change"]},
             "flow.drop.gates[1]"),
            ("not a mapping", ["large-change"], "flow.drop"),
        ]
        for label, drop, path in rows:
            with self.subTest(label):
                with self.assertRaises(schema.ConfigError) as cm:
                    schema.validate(v2({"extends": pins(), "drop": drop}),
                                    flow_base=cached())
                self.assertIn(path, problem_paths(cm.exception))

    def test_extends_needs_schema_two(self):
        raw = v2({"extends": pins()})
        raw["factory_kit"] = 1
        reader = cached()
        with self.assertRaises(schema.ConfigError) as cm:
            schema.validate(raw, flow_base=reader)
        self.assertIn("flow", problem_paths(cm.exception))
        self.assertEqual(reader.calls, [])


def base():
    problems = []
    parsed = flow_extends.parse_base(problems, BASE)
    assert not problems, problems
    return parsed


def merge(local, drop=None):
    problems = []
    drop = flow_extends.validate_drop(problems, drop)
    merged = flow_extends.merge_flow(problems, base(), local, drop)
    return merged, problems


class MergeTable(unittest.TestCase):
    """AC2 — the pure merge, row by row."""

    def test_override_by_name_replaces_the_base_entry(self):
        local = {"gates": {"security-areas": {
            "paths": ["lib/auth/**"], "before": "merge",
            "require": ["luongnv89"]}}}
        merged, problems = merge(local)
        self.assertEqual(problems, [])
        self.assertEqual(merged["gates"]["security-areas"],
                         {"paths": ["lib/auth/**"], "before": "merge",
                          "require": ["luongnv89"]})
        self.assertIn("large-change", merged["gates"])

    def test_an_added_gate_joins_the_base_gates(self):
        local = {"gates": {"needs-design": {
            "labels": ["needs-design"], "before": "review",
            "require": ["luongnv89"]}}}
        merged, problems = merge(local)
        self.assertEqual(problems, [])
        self.assertEqual(sorted(merged["gates"]),
                         ["large-change", "needs-design",
                          "security-areas"])

    def test_explicit_drop_removes_a_gate_and_disables_a_stage(self):
        merged, problems = merge({}, {"gates": ["large-change"],
                                      "stages": ["plan"]})
        self.assertEqual(problems, [])
        self.assertEqual(sorted(merged["gates"]), ["security-areas"])
        self.assertIs(merged["stages"]["plan"]["enabled"], False)
        self.assertEqual(merged["stages"]["plan"]["role"],
                         "implementation")

    def test_a_dropped_gate_can_be_declared_again(self):
        local = {"gates": {"large-change": {
            "max_changed_lines": 200, "before": "merge",
            "require": ["luongnv89"]}}}
        merged, problems = merge(local, {"gates": ["large-change"]})
        self.assertEqual(problems, [])
        self.assertEqual(merged["gates"]["large-change"]
                         ["max_changed_lines"], 200)

    def test_an_implicit_removal_keeps_the_base_gate(self):
        for label, local in (
                ("empty gates map", {"gates": {}}),
                ("gates left out", {}),
                ("stage settings left out", {"stages": {
                    "implement": {"skill": "issue-resolver"}}})):
            with self.subTest(label):
                merged, problems = merge(local)
                self.assertEqual(problems, [])
                self.assertEqual(sorted(merged["gates"]),
                                 ["large-change", "security-areas"])
                self.assertIs(merged["stages"]["plan"]["enabled"], True)

    def test_an_empty_local_section_keeps_the_base_entries(self):
        # ``gates:`` with nothing under it parses as None: it adds
        # nothing and removes nothing.
        parsed = base()
        parsed["transitions"] = {"skip-plan-when-small": {
            "from": "triage", "to": "implement",
            "when": "Is the issue small? (yes/no)"}}
        for section in ("gates", "stages", "transitions"):
            with self.subTest(section):
                problems = []
                drop = flow_extends.validate_drop(problems, None)
                merged = flow_extends.merge_flow(
                    problems, parsed, {section: None}, drop)
                self.assertEqual(problems, [])
                self.assertEqual(sorted(merged["gates"]),
                                 ["large-change", "security-areas"])
                self.assertEqual(merged["stages"], parsed["stages"])
                self.assertIs(merged["stages"]["plan"]["enabled"], True)
                self.assertEqual(merged["transitions"],
                                 parsed["transitions"])

    def test_an_empty_local_section_still_needs_drop_to_remove(self):
        merged, problems = merge({"gates": None},
                                 {"gates": ["large-change"]})
        self.assertEqual(problems, [])
        self.assertEqual(sorted(merged["gates"]), ["security-areas"])

    def test_disabling_a_base_stage_without_drop_fails(self):
        merged, problems = merge({"stages": {"plan": {"enabled": False}}})
        self.assertEqual([p["path"] for p in problems],
                         ["flow.stages.plan.enabled"])

    def test_disabling_a_base_stage_listed_in_drop_passes(self):
        merged, problems = merge({"stages": {"plan": {"enabled": False}}},
                                 {"stages": ["plan"]})
        self.assertEqual(problems, [])
        self.assertIs(merged["stages"]["plan"]["enabled"], False)

    def test_disabling_a_stage_the_base_leaves_disabled_passes(self):
        merged, problems = merge({"stages": {"triage": {
            "enabled": False}}})
        self.assertEqual(problems, [])
        self.assertIs(merged["stages"]["triage"]["enabled"], False)

    def test_a_default_on_stage_the_base_omits_can_be_dropped(self):
        # The base leaves preview out, so it keeps its default (on):
        # disabling it needs drop, and drop accepts it.
        merged, problems = merge({"stages": {"preview": {
            "enabled": False}}})
        self.assertEqual([p["path"] for p in problems],
                         ["flow.stages.preview.enabled"])
        for local in ({"stages": {"preview": {"enabled": False}}}, {}):
            with self.subTest(local=local):
                merged, problems = merge(local, {"stages": ["preview"]})
                self.assertEqual(problems, [])
                self.assertIs(merged["stages"]["preview"]["enabled"], False)

    def test_drop_alone_disables_a_default_stage_of_a_stageless_base(self):
        problems = []
        drop = flow_extends.validate_drop(problems, {"stages": ["preview"]})
        merged = flow_extends.merge_flow(problems, {"gates": {}}, {}, drop)
        self.assertEqual(problems, [])
        self.assertEqual(merged["stages"], {"preview": {"enabled": False}})

    def test_drop_must_name_a_base_entry(self):
        merged, problems = merge({}, {"gates": ["no-such-gate"],
                                      "stages": ["triage"]})
        self.assertEqual(sorted(p["path"] for p in problems),
                         ["flow.drop.gates[0]", "flow.drop.stages[0]"])

    def test_stages_merge_key_by_key(self):
        merged, _ = merge({"stages": {"implement": {
            "skill": "issue-pr-review"}}})
        self.assertEqual(merged["stages"]["implement"],
                         {"role": "implementation",
                          "skill": "issue-pr-review"})

    def test_a_local_order_replaces_the_base_order(self):
        order = ["plan", "implement", "review", "publish", "verify",
                 "preview", "approve", "merge"]
        merged, _ = merge({"order": order})
        self.assertEqual(merged["order"], order)

    def test_the_merge_mutates_no_input(self):
        parsed = base()
        local = {"stages": {"plan": {"skill": "issue-analysis"}},
                 "gates": {"x": {"labels": ["a"], "before": "merge",
                                 "require": ["luongnv89"]}}}
        before = (copy.deepcopy(parsed), copy.deepcopy(local))
        problems = []
        drop = flow_extends.validate_drop(problems, {"gates":
                                                     ["large-change"]})
        flow_extends.merge_flow(problems, parsed, local, drop)
        self.assertEqual((parsed, local), before)

    def test_base_parser_rows(self):
        rows = [
            ("base containing extends",
             BASE_TEXT + "  extends:\n    source: \"o/r:f.yml\"\n",
             "flow.extends"),
            ("base containing drop",
             BASE_TEXT + "  drop:\n    gates: [large-change]\n",
             "flow.drop"),
            ("base declaring authorization",
             BASE_TEXT + "authorization:\n  github_actors: [someone]\n",
             "authorization"),
            ("base without flow", "gates: {}\n", "flow"),
            ("base flow not a mapping", "flow: [a]\n", "flow"),
            ("base that does not parse", "flow:\n\tstages: {}\n",
             "<root>"),
        ]
        for label, text, path in rows:
            with self.subTest(label):
                problems = []
                parsed = flow_extends.parse_base(problems,
                                                 text.encode("utf-8"))
                self.assertIsNone(parsed)
                self.assertIn(path, [p["path"] for p in problems])

    def test_a_non_utf8_base_is_rejected(self):
        problems = []
        self.assertIsNone(flow_extends.parse_base(problems, b"\xff\xfe"))
        self.assertEqual([p["path"] for p in problems], ["<root>"])


class SchemaResolution(unittest.TestCase):
    """AC3 (schema half) — an unusable base fails closed with a named
    code; a usable one resolves into the effective flow."""

    def test_no_reader_is_a_missing_base(self):
        with self.assertRaises(schema.FlowBaseError) as cm:
            schema.validate(v2({"extends": pins()}))
        self.assertEqual(cm.exception.code, "flow-base-missing")
        self.assertEqual(cm.exception.repo_id, "R_kgDOQncOdA")

    def test_a_cache_miss_is_a_missing_base(self):
        with self.assertRaises(schema.FlowBaseError) as cm:
            schema.validate(v2({"extends": pins()}),
                            flow_base=cached(revision=BUMPED))
        self.assertEqual(cm.exception.code, "flow-base-missing")

    def test_cached_bytes_that_do_not_hash_to_the_digest_fail(self):
        tampered = BASE.replace(b"400", b"4000")
        with self.assertRaises(schema.FlowBaseError) as cm:
            schema.validate(v2({"extends": pins()}),
                            flow_base=cached(tampered))
        self.assertEqual(cm.exception.code, "flow-base-digest-mismatch")
        self.assertEqual(problem_paths(cm.exception),
                         ["flow.extends.digest"])

    def test_a_base_naming_a_role_the_repo_lacks_is_invalid(self):
        text = BASE_TEXT.replace("      role: implementation\n    "
                                 "implement:",
                                 "      role: planning\n    implement:")
        data = text.encode("utf-8")
        with self.assertRaises(schema.FlowBaseError) as cm:
            schema.validate(v2({"extends": pins(data)}),
                            flow_base=cached(data))
        self.assertEqual(cm.exception.code, "flow-base-invalid")
        self.assertIn("flow.stages.plan.role", str(cm.exception))
        self.assertIn("'planning'", str(cm.exception))

    def test_a_base_requiring_an_unknown_login_is_invalid(self):
        data = BASE.replace(b"require: [luongnv89]\n",
                            b"require: [mallory]\n", 1)
        with self.assertRaises(schema.FlowBaseError) as cm:
            schema.validate(v2({"extends": pins(data)}),
                            flow_base=cached(data))
        self.assertEqual(cm.exception.code, "flow-base-invalid")
        self.assertIn("'mallory'", str(cm.exception))

    def test_a_base_that_extends_another_is_invalid(self):
        data = (BASE_TEXT + "  extends:\n    source: \"o/r:f.yml\"\n") \
            .encode("utf-8")
        with self.assertRaises(schema.FlowBaseError) as cm:
            schema.validate(v2({"extends": pins(data)}),
                            flow_base=cached(data))
        self.assertEqual(cm.exception.code, "flow-base-invalid")

    def test_an_unusable_base_is_still_a_config_error(self):
        self.assertTrue(issubclass(schema.FlowBaseError,
                                   schema.ConfigError))

    def test_a_flow_base_error_carries_a_known_code(self):
        for code in schema.FLOW_BASE_CODES:
            self.assertEqual(schema.FlowBaseError(code, [], repo_id="R")
                             .code, code)
        with self.assertRaises(ValueError):
            schema.FlowBaseError("flow-base-unknown", [], repo_id="R")

    def test_the_resolved_flow_is_the_effective_flow(self):
        local = {"extends": pins(),
                 "drop": {"gates": ["large-change"]},
                 "gates": {"needs-design": {
                     "labels": ["needs-design"], "before": "review",
                     "require": ["luongnv89"]}}}
        eff = schema.validate(v2(local), flow_base=cached())
        flow = eff["flow"]
        self.assertEqual(sorted(flow["gates"]),
                         ["needs-design", "security-areas"])
        self.assertEqual(flow["gates"]["security-areas"]["paths"],
                         ["src/auth/**"])
        self.assertIs(flow["stages"]["plan"]["enabled"], True)
        self.assertEqual(flow["stages"]["implement"]["skill"],
                         "issue-resolver")
        self.assertEqual(flow["extends"], pins())

    def test_a_local_mistake_against_the_base_is_a_plain_problem(self):
        with self.assertRaises(schema.ConfigError) as cm:
            schema.validate(v2({"extends": pins(), "stages": {
                "plan": {"enabled": False}}}), flow_base=cached())
        self.assertNotIsInstance(cm.exception, schema.FlowBaseError)
        self.assertEqual(problem_paths(cm.exception),
                         ["flow.stages.plan.enabled"])

    def test_the_merged_flow_is_validated(self):
        local = {"extends": pins(), "gates": {"bad": {
            "labels": ["x"], "before": "nowhere",
            "require": ["luongnv89"]}}}
        with self.assertRaises(schema.ConfigError) as cm:
            schema.validate(v2(local), flow_base=cached())
        self.assertIn("flow.gates.bad.before", problem_paths(cm.exception))

    def test_a_manifest_without_extends_never_reads_a_base(self):
        reader = cached()
        eff = schema.validate(v2({"gates": {}}), flow_base=reader)
        self.assertEqual(reader.calls, [])
        self.assertNotIn("extends", eff["flow"])


class DigestCoverage(unittest.TestCase):
    """AC4 — the resolved flow and its provenance are policy."""

    def test_bumping_only_the_revision_changes_the_digests(self):
        reader = Reader({(SOURCE, REVISION): BASE, (SOURCE, BUMPED): BASE})
        old = schema.validate(v2({"extends": pins()}), flow_base=reader)
        new = schema.validate(v2({"extends": pins(revision=BUMPED)}),
                              flow_base=reader)
        self.assertEqual({k: v for k, v in old["flow"].items()
                          if k != "extends"},
                         {k: v for k, v in new["flow"].items()
                          if k != "extends"},
                         "same base bytes, same resolved stages")
        self.assertNotEqual(schema.policy_digest(old),
                            schema.policy_digest(new))
        self.assertNotEqual(schema.effective_digest(old),
                            schema.effective_digest(new))

    def test_a_changed_base_changes_the_digest(self):
        other = BASE.replace(b"400", b"500")
        old = schema.validate(v2({"extends": pins()}), flow_base=cached())
        new = schema.validate(v2({"extends": pins(other, BUMPED)}),
                              flow_base=cached(other, BUMPED))
        self.assertNotEqual(schema.policy_digest(old),
                            schema.policy_digest(new))

    def test_a_default_equal_base_stays_in_the_digest(self):
        data = b"flow:\n  gates: {}\n"
        raw = v2({"extends": pins(data)})
        eff = schema.validate(raw, flow_base=cached(data))
        plain = copy.deepcopy(raw)
        plain.pop("flow")
        self.assertNotEqual(schema.policy_digest(eff),
                            schema.policy_digest(schema.validate(plain)))


class BaseCache(unittest.TestCase):
    """The setup-time cache the readers read (AC3, AC6)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"

    def test_the_cache_is_keyed_by_source_and_revision(self):
        target = paths.flow_cache_path(self.state, SOURCE, REVISION)
        key = hashlib.sha256(SOURCE.encode("utf-8")).hexdigest()
        self.assertEqual(target,
                         self.state / "flows" / key / f"{REVISION}.yml")

    def test_a_revision_that_is_not_a_sha_never_becomes_a_path(self):
        for revision in ("../../etc/passwd", "main", REVISION[:7], None):
            with self.subTest(revision=revision):
                with self.assertRaises(ValueError):
                    paths.flow_cache_path(self.state, SOURCE, revision)

    def test_only_bytes_matching_the_digest_are_stored(self):
        self.assertFalse(flow_extends.store_base(
            self.state, pins(), BASE + b"# changed\n"))
        self.assertFalse(self.state.exists())
        self.assertTrue(flow_extends.store_base(self.state, pins(), BASE))
        read = flow_extends.cache_reader(self.state)
        self.assertEqual(read(SOURCE, REVISION), BASE)
        self.assertIsNone(read(SOURCE, BUMPED))

    def test_a_cached_base_loads_through_the_reader(self):
        flow_extends.store_base(self.state, pins(), BASE)
        eff = schema.validate(v2({"extends": pins()}),
                              flow_base=flow_extends.cache_reader(
                                  self.state))
        self.assertEqual(eff["flow"]["extends"]["revision"], REVISION)


class PinMasking(unittest.TestCase):
    """The canary scans mask only the validated pin values."""

    def _flagged(self, text):
        return [rx.pattern for rx in schema.SECRET_CANARY_RES
                if rx.search(text)]

    def test_only_the_exact_pins_are_masked(self):
        other = "9" * 8 + "ab" * 16
        text = (f"revision: \"{REVISION}\"\n"
                f"digest: \"{pins()['digest']}\"\n")
        self.assertTrue(self._flagged(text))
        masked = flow_extends.mask_pins(text, pins())
        self.assertEqual(self._flagged(masked), [])
        self.assertIn("<flow.extends.revision>", masked)
        self.assertIn("<flow.extends.digest>", masked)
        self.assertTrue(self._flagged(
            flow_extends.mask_pins(text + f"token: {other}\n", pins())))

    def test_a_longer_hex_run_containing_a_pin_is_not_masked(self):
        text = f"blob: {REVISION}ff\n"
        self.assertEqual(flow_extends.mask_pins(text, pins()), text)


class ReferenceExtendsExample(unittest.TestCase):
    """AC7 — the documented example in the reference manifest."""

    HEADER = "# Extending a reviewed base flow (#91, schema 2 —"
    EXAMPLE_BASE = b"""flow:
  gates:
    large-change:
      max_changed_lines: 400
      before: merge
      require: [luongnv89]
"""

    def _example(self):
        text = REFERENCE.read_text(encoding="utf-8")
        lines = text.splitlines()
        start = lines.index("# flow:", lines.index(self.HEADER))
        block = []
        for line in lines[start:]:
            if not line.startswith("#"):
                break
            block.append(line[2:])
        return text.replace("factory_kit: 1", "factory_kit: 2", 1) + \
            "\n" + "\n".join(block) + "\n"

    def test_documented_example_resolves_with_real_pins(self):
        text = self._example()
        pinned = pins(self.EXAMPLE_BASE)
        self.assertIn('source: "' + SOURCE + '"', text)
        text = text.replace("<40-hex commit sha>", REVISION).replace(
            "sha256:<64-hex sha256 of the base file>", pinned["digest"])
        eff = schema.load_manifest(text,
                                   flow_base=cached(self.EXAMPLE_BASE))
        flow = eff["flow"]
        self.assertEqual(flow["extends"], pinned)
        self.assertEqual(sorted(flow["gates"]), ["security-areas"])
        self.assertIs(flow["stages"]["plan"]["enabled"], True)

    def test_documented_placeholders_fail_as_named_pins(self):
        with self.assertRaises(schema.ConfigError) as cm:
            schema.load_manifest(self._example(), flow_base=cached())
        self.assertEqual(sorted(problem_paths(cm.exception)),
                         ["flow.extends.digest", "flow.extends.revision"])

    def test_the_reference_stays_schema_one_without_a_flow(self):
        raw = yamlmini.load_file(REFERENCE)
        self.assertEqual(raw["factory_kit"], 1)
        self.assertNotIn("flow", raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
