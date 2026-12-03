#!/usr/bin/env python3
"""The declared flow — manifest schema v2 ``flow:`` group (issue #88).

Maps to the issue's acceptance criteria:

- AC1 — every v1 manifest validates unchanged and its effective config
  carries ``flow == schema.DEFAULT_FLOW``.
- AC2 — schema 2 is supported; ``MIGRATIONS[(1, 2)]`` is pure, migrates
  both shipped manifests to the default flow, and an upgrade plan lists
  the hop in ``migration_steps``.
- AC3 — one table test: each invalid flow fails naming its path.
- AC4 — ``flow`` is factory-owned and inside ``policy_digest``.
- AC6 — the ``flow_transition_decided`` event kind survives
  ``redact_properties`` unchanged.

Run:  python3 -m unittest discover -s tests -v
"""

import copy
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory_kit import SUPPORTED_SCHEMA_VERSIONS  # noqa: E402
from factory_kit.config import (  # noqa: E402
    flow, migrations, precedence, schema, yamlmini)
from factory_kit.events import schema as events  # noqa: E402

REFERENCE = ROOT / "docs" / "examples" / "reference.factory-kit.yml"
OWN = ROOT / ".factory-kit.yml"

_spec = importlib.util.spec_from_file_location(
    "setup_repo_for_flow", ROOT / "tests" / "fixtures" / "setup_repo.py")
fx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fx)


def v2(raw=None, flow_group=None):
    """A v2 manifest map built from the reference example."""
    raw = copy.deepcopy(raw) if raw is not None \
        else yamlmini.load_file(REFERENCE)
    raw["factory_kit"] = 2
    if flow_group is not None:
        raw["flow"] = flow_group
    return raw


def problems_for(flow_group):
    with unittest.TestCase().assertRaises(schema.ConfigError) as ctx:
        schema.validate(v2(flow_group=flow_group))
    return ctx.exception.problems


class V1Compatibility(unittest.TestCase):
    """AC1 — v1 manifests are unchanged and run the default flow."""

    def test_every_v1_manifest_gets_the_default_flow(self):
        sources = {
            "reference": yamlmini.load_file(REFERENCE),
            "own": yamlmini.load_file(OWN),
            "fixture": yamlmini.load(fx.manifest_text()),
        }
        for name, raw in sources.items():
            with self.subTest(manifest=name):
                self.assertEqual(raw["factory_kit"], 1)
                self.assertNotIn("flow", raw)
                eff = schema.validate(raw)
                self.assertEqual(eff["flow"], schema.DEFAULT_FLOW)

    def test_default_flow_is_todays_lane(self):
        self.assertEqual(flow.sequence({"flow": schema.DEFAULT_FLOW}),
                         ("implement", "review", "publish", "verify",
                          "preview", "approve", "merge"))
        # A config built before v2 (no flow key) runs the same flow.
        self.assertEqual(flow.sequence({}),
                         flow.sequence({"flow": schema.DEFAULT_FLOW}))

    def test_default_flow_keeps_existing_digests(self):
        eff = schema.load_manifest_file(REFERENCE)
        legacy = {k: v for k, v in eff.items() if k != "flow"}
        self.assertEqual(schema.effective_digest(eff),
                         schema.effective_digest(legacy))
        self.assertEqual(schema.policy_digest(eff),
                         schema.policy_digest(legacy))

    def test_v1_manifest_cannot_declare_a_flow(self):
        raw = yamlmini.load_file(REFERENCE)
        raw["flow"] = {"order": list(flow.DEFAULT_ORDER)}
        with self.assertRaises(schema.ConfigError) as ctx:
            schema.validate(raw)
        self.assertIn("flow", {p["path"] for p in ctx.exception.problems})

    def test_effective_config_is_not_aliased_to_the_default(self):
        eff = schema.load_manifest_file(REFERENCE)
        eff["flow"]["transitions"]["x"] = {}
        self.assertEqual(schema.DEFAULT_FLOW["transitions"], {})


class Migration(unittest.TestCase):
    """AC2 — schema 2 and the recorded 1 → 2 hop."""

    def test_schema_two_is_supported_with_a_registered_hop(self):
        self.assertIn(2, SUPPORTED_SCHEMA_VERSIONS)
        self.assertIn((1, 2), migrations.MIGRATIONS)
        self.assertEqual(migrations.migration_path(1, 2), [(1, 2)])

    def test_hop_is_pure(self):
        raw = yamlmini.load_file(REFERENCE)
        before = copy.deepcopy(raw)
        out = migrations.MIGRATIONS[(1, 2)](raw)
        self.assertEqual(raw, before)
        self.assertIsNot(out, raw)
        out["identity"]["owner"] = "mutated"
        self.assertEqual(raw, before)

    def test_shipped_manifests_migrate_to_the_default_flow(self):
        for path in (REFERENCE, OWN):
            with self.subTest(manifest=path.name):
                raw = yamlmini.load_file(path)
                v1_flow = schema.validate(raw)["flow"]
                migrated, hops = migrations.migrate_manifest(raw, 2)
                self.assertEqual(hops, [(1, 2)])
                self.assertEqual(migrated["factory_kit"], 2)
                eff = schema.validate(migrated)
                self.assertEqual(eff["flow"], v1_flow)
                self.assertEqual(eff["flow"], schema.DEFAULT_FLOW)

    def test_full_v2_example_validates(self):
        text = REFERENCE.read_text(encoding="utf-8").replace(
            "factory_kit: 1", "factory_kit: 2", 1) + EXAMPLE_FLOW
        eff = schema.load_manifest(text)
        self.assertEqual(eff["factory_kit"], 2)
        self.assertEqual(flow.sequence(eff)[0], "implement")
        self.assertEqual(
            eff["flow"]["transitions"]["skip-plan-when-small"]["to"],
            "implement")
        self.assertEqual(eff["flow"]["stages"]["implement"]["skill"],
                         "issue-resolver")
        self.assertEqual(eff["flow"]["gates"], {})


class UpgradeListsTheHop(unittest.TestCase):
    """AC2 — ``inspect_upgrade`` lists the 1 → 2 hop for review."""

    def test_v1_install_to_v2_candidate(self):
        mod_spec = importlib.util.spec_from_file_location(
            "test_setup_upgrade_for_flow",
            ROOT / "tests" / "test_setup_upgrade.py")
        up_tests = importlib.util.module_from_spec(mod_spec)
        mod_spec.loader.exec_module(up_tests)
        from factory_kit.setup import upgrade as upgrade_mod

        case = up_tests.UpgradeFixture("run")
        case.setUp()
        try:
            case._install()
            candidate = Path(case.tmp.name) / "candidate-schema2.yml"
            candidate.write_text(
                fx.manifest_text().replace("factory_kit: 1",
                                           "factory_kit: 2", 1),
                encoding="utf-8")
            plan = upgrade_mod.inspect_upgrade(
                case.repo, case._store(), manifest_source=candidate,
                registration_store=case._reg())
        finally:
            case.doCleanups()
        self.assertEqual(plan["installed"]["schema_version"], 1)
        self.assertEqual(plan["target"]["schema_version"], 2)
        self.assertEqual([tuple(h) for h in
                          plan["target"]["migration_hops"]], [(1, 2)])
        hops = [s for s in plan["migration_steps"]
                if s["stage"] == "schema-migrated"]
        self.assertEqual(len(hops), 1)
        self.assertEqual(list(hops[0]["hop"]), [1, 2])
        self.assertIn("MIGRATIONS[(1, 2)]", hops[0]["detail"])
        checks = {c["check"]: c["status"] for c in plan["compatibility"]}
        self.assertEqual(checks["schema-path"], "pass")


EXAMPLE_FLOW = """
flow:
  order: [triage, plan, implement, review, publish, verify, preview, approve, merge]
  stages:
    triage:
      enabled: false
      role: triage
      skill: issue-triage
    plan:
      enabled: false
      role: implementation
      skill: issue-analysis
    implement:
      role: implementation
      skill: issue-resolver
    review:
      role: review
      skill: issue-pr-review
  transitions:
    skip-plan-when-small:
      from: triage
      to: implement
      when: "Is the issue small, unambiguous and limited to one module? (yes/no)"
  gates: {}
"""


def _order(*names):
    return list(names)


_FULL = list(flow.DEFAULT_ORDER)


class InvalidFlowTable(unittest.TestCase):
    """AC3 — every invalid flow fails with an error naming its path."""

    CASES = [
        ("unknown flow key", {"colour": "blue"}, "flow.colour"),
        ("unknown stage", {"stages": {"deploy": {}}},
         "flow.stages.deploy"),
        ("unknown stage key",
         {"stages": {"implement": {"model": "x"}}},
         "flow.stages.implement.model"),
        ("role not in runtime.roles",
         {"stages": {"implement": {"role": "triage"}}},
         "flow.stages.implement.role"),
        ("skill not approved",
         {"stages": {"review": {"skill": "unpinned-skill"}}},
         "flow.stages.review.skill"),
        ("duplicate stage in order",
         {"order": _FULL[:3] + ["implement"] + _FULL[3:]},
         "flow.order[3]"),
        ("unknown stage in order",
         {"order": _FULL + ["deploy"]}, f"flow.order[{len(_FULL)}]"),
        ("mandatory stage left out of order",
         {"order": [s for s in _FULL if s != "verify"]}, "flow.order"),
        ("mandatory stage disabled",
         {"stages": {"verify": {"enabled": False}}},
         "flow.stages.verify.enabled"),
        ("review disabled",
         {"stages": {"review": {"enabled": False}}},
         "flow.stages.review.enabled"),
        ("kit stage disabled",
         {"stages": {"preview": {"enabled": False}}},
         "flow.stages.preview.enabled"),
        ("review before implement",
         {"order": _order("triage", "plan", "review", "implement",
                          "publish", "verify", "preview", "approve",
                          "merge")}, "flow.order"),
        ("merge before approve",
         {"order": _order("implement", "review", "publish", "verify",
                          "preview", "merge", "approve")}, "flow.order"),
        ("optional stage after implement",
         {"order": _order("implement", "plan", "review", "publish",
                          "verify", "preview", "approve", "merge")},
         "flow.order"),
        ("transition skips a mandatory stage",
         {"transitions": {"skip-review": {
             "from": "implement", "to": "publish", "when": "Small?"}}},
         "flow.transitions.skip-review.to"),
        ("transition skips to merge",
         {"transitions": {"fast": {
             "from": "triage", "to": "merge", "when": "Small?"}}},
         "flow.transitions.fast.to"),
        ("transition skips nothing",
         {"transitions": {"noop": {
             "from": "triage", "to": "plan", "when": "Small?"}}},
         "flow.transitions.noop.to"),
        ("transition without a question",
         {"transitions": {"t": {"from": "triage", "to": "implement"}}},
         "flow.transitions.t.when"),
        ("transition to unknown stage",
         {"transitions": {"t": {"from": "triage", "to": "deploy",
                                "when": "Small?"}}},
         "flow.transitions.t.to"),
        ("transition unknown key",
         {"transitions": {"t": {"from": "triage", "to": "implement",
                                "when": "Small?", "authorize": True}}},
         "flow.transitions.t.authorize"),
        ("kit stage bound to a role",
         {"stages": {"merge": {"role": "review"}}},
         "flow.stages.merge.role"),
        ("kit stage bound to a skill",
         {"stages": {"publish": {"skill": "issue-resolver"}}},
         "flow.stages.publish.skill"),
        ("triage enabled without its implementation (#81)",
         {"stages": {"triage": {"enabled": True,
                                "role": "implementation"}}},
         "flow.stages.triage.enabled"),
        ("plan enabled without its implementation (#82)",
         {"stages": {"plan": {"enabled": True,
                              "role": "implementation"}}},
         "flow.stages.plan.enabled"),
        ("declared gate before #89",
         {"gates": {"security": {}}}, "flow.gates.security"),
        ("implement rebound to the review role",
         {"stages": {"implement": {"role": "review"}}},
         "flow.stages.implement.role"),
    ]

    def test_each_invalid_flow_names_its_path(self):
        for label, group, path in self.CASES:
            with self.subTest(case=label):
                found = {p["path"] for p in problems_for(group)}
                self.assertIn(path, found, (label, found))

    def test_registered_implementation_makes_plan_enableable(self):
        group = {"stages": {"plan": {"enabled": True,
                                     "role": "implementation",
                                     "skill": "issue-resolver"}}}
        with flow.registered_stage("plan", "test-stub"):
            eff = schema.validate(v2(flow_group=group))
        self.assertEqual(flow.sequence(eff)[:2], ("plan", "implement"))
        self.assertIsNone(flow.stage_implementation("plan"))
        with self.assertRaises(schema.ConfigError):
            schema.validate(v2(flow_group=group))

    def test_enabled_optional_stage_needs_a_declared_role(self):
        # plan has no pinned role, so only the runtime.roles membership
        # rule can reject an undeclared one.
        group = {"stages": {"plan": {"enabled": True,
                                     "role": "undeclared-role"}}}
        with flow.registered_stage("plan", "test-stub"):
            found = {p["path"] for p in problems_for(group)}
        self.assertIn("flow.stages.plan.role", found)

    def test_transition_from_a_disabled_stage_is_valid_but_inert(self):
        eff = schema.validate(v2(flow_group={"transitions": {
            "skip-plan": {"from": "triage", "to": "implement",
                          "when": "Small? (yes/no)"}}}))
        self.assertNotIn("triage", flow.sequence(eff))


class FlowIsPolicy(unittest.TestCase):
    """AC4 — factory-owned, and inside the policy digest."""

    def test_flow_is_factory_owned(self):
        self.assertIn("flow", precedence.FACTORY_OWNED)
        with self.assertRaises(precedence.PrecedenceError):
            precedence.check({}, {"flow": {"order": ["implement"]}})

    def test_changing_only_transitions_rekeys_the_policy(self):
        base = schema.validate(v2(flow_group={}))
        changed = schema.validate(v2(flow_group={"transitions": {
            "skip-plan": {"from": "triage", "to": "implement",
                          "when": "Small? (yes/no)"}}}))
        self.assertEqual({k: v for k, v in base.items() if k != "flow"},
                         {k: v for k, v in changed.items()
                          if k != "flow"})
        self.assertNotEqual(schema.policy_digest(base),
                            schema.policy_digest(changed))
        self.assertNotEqual(schema.effective_digest(base),
                            schema.effective_digest(changed))

    def test_changing_the_question_rekeys_the_policy(self):
        def rule(text):
            return {"transitions": {"skip-plan": {
                "from": "triage", "to": "implement", "when": text}}}
        a = schema.validate(v2(flow_group=rule("Small? (yes/no)")))
        b = schema.validate(v2(flow_group=rule("Tiny? (yes/no)")))
        self.assertNotEqual(schema.policy_digest(a),
                            schema.policy_digest(b))


class TransitionEvent(unittest.TestCase):
    """AC6 — the typed decision event carries closed values only."""

    PROPS = {"stage": "triage", "rule_id": "skip-plan-when-small",
             "answer": "yes", "cause": None,
             "classifier_ref": "scripted:v1", "route": "skip",
             "target_stage": "implement"}

    def test_kind_is_registered_and_validates(self):
        self.assertIn("flow_transition_decided", events.EVENT_SCHEMAS)
        self.assertEqual(
            events.validate_event("flow_transition_decided",
                                  self.PROPS), {"ok": True})
        partial = dict(self.PROPS)
        del partial["classifier_ref"]
        self.assertFalse(events.validate_event(
            "flow_transition_decided", partial)["ok"])

    def test_redaction_keeps_every_property(self):
        self.assertEqual(events.redact_properties(self.PROPS),
                         self.PROPS)


class YamlminiEmptyMap(unittest.TestCase):
    """The one yamlmini extension the flow group needed."""

    def test_empty_inline_map(self):
        self.assertEqual(yamlmini.load("gates: {}\n"), {"gates": {}})

    def test_non_empty_inline_map_still_rejected(self):
        with self.assertRaises(yamlmini.ParseError):
            yamlmini.load("gates: {a: 1}\n")


if __name__ == "__main__":
    unittest.main()
