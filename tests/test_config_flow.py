#!/usr/bin/env python3
"""The declared flow — manifest schema v2 ``flow:`` group (issue #88).

Maps to the issue's acceptance criteria (#88):

- AC1 — every v1 manifest validates unchanged and its effective config
  carries ``flow == schema.DEFAULT_FLOW``.
- AC2 — schema 2 is supported; ``MIGRATIONS[(1, 2)]`` is pure, migrates
  both shipped manifests to the default flow, and an upgrade plan lists
  the hop in ``migration_steps``.
- AC3 — one table test: each invalid flow fails naming its path.
- AC4 — ``flow`` is factory-owned and inside ``policy_digest``.
- AC6 — the ``flow_transition_decided`` event kind survives
  ``redact_properties`` unchanged.

Declared gates (#98, part 1 of #89):

- AC1 — ``flow.gates`` validates: one table row per rejection, each
  naming its path, and a valid manifest with the five example gates
  from #89. A gate's ``before`` stage always runs: it is in
  ``flow.order``, enabled and skipped by no declared transition, and a
  diff matcher before ``implement`` needs the plan stage enabled and
  unskippable (P10).
- AC2 — declared gates sit in ``effective["flow"]["gates"]`` with
  defaults applied; every gate field is inside ``policy_digest``, and
  a gate-less manifest keeps its digest (P5).
- AC4 — disabling ``approve`` or ``merge``, or skipping them by
  transition, fails validation.
- P12 — ``require`` logins are checked ignoring case, stored in their
  ``authorization.github_actors`` spelling, and an ambiguous login
  fails.

Run:  python3 -m unittest discover -s tests -v
"""

import contextlib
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
from factory_kit.policy import gates as gate_policy  # noqa: E402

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
        ("empty gate",
         {"gates": {"security": {}}}, "flow.gates.security"),
        ("approve disabled",
         {"stages": {"approve": {"enabled": False}}},
         "flow.stages.approve.enabled"),
        ("merge disabled",
         {"stages": {"merge": {"enabled": False}}},
         "flow.stages.merge.enabled"),
        ("transition skips approve",
         {"transitions": {"fast": {
             "from": "preview", "to": "merge", "when": "Small?"}}},
         "flow.transitions.fast.to"),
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


_GOOD_GATE = {"labels": ["security"], "before": "merge",
              "require": ["luongnv89"]}

_PLAN_ON = {"plan": {"enabled": True, "role": "implementation",
                     "skill": "issue-resolver"}}
_TRIAGE_ON = {"triage": {"enabled": True, "role": "implementation"}}
_SKIP_PLAN = {"skip-plan": {"from": "triage", "to": "implement",
                            "when": "Small? (yes/no)"}}

_DROP = object()


def _gate(**changes):
    spec = copy.deepcopy(_GOOD_GATE)
    for key, value in changes.items():
        if value is _DROP:
            spec.pop(key, None)
        else:
            spec[key] = value
    return spec


def _validate_with(flow_group, *, actors=None, plan=False, triage=False):
    """Validate a v2 manifest: (effective, None) or (None, problems).
    ``plan``/``triage`` register a stub implementation for the call."""
    raw = v2(flow_group=flow_group)
    if actors is not None:
        raw["authorization"]["github_actors"] = list(actors)
    with contextlib.ExitStack() as stack:
        if plan:
            stack.enter_context(flow.registered_stage("plan", "test-stub"))
        if triage:
            stack.enter_context(
                flow.registered_stage("triage", "test-stub"))
        try:
            return schema.validate(raw), None
        except schema.ConfigError as exc:
            return None, exc.problems


class GateRejectionTable(unittest.TestCase):
    """#98 AC1 — every invalid gate fails with an error naming its
    path. Rows: (label, flow group, path, options)."""

    CASES = [
        # Shape.
        ("gates not a mapping", {"gates": ["security"]}, "flow.gates", {}),
        ("gate not a mapping", {"gates": {"g": "security"}},
         "flow.gates.g", {}),
        ("gate id with capitals", {"gates": {"Security": _GOOD_GATE}},
         "flow.gates.Security", {}),
        ("gate id with a dot", {"gates": {"a.b": _GOOD_GATE}},
         "flow.gates.a.b", {}),
        ("unknown gate key",
         {"gates": {"g": _gate(approvers=["luongnv89"])}},
         "flow.gates.g.approvers", {}),
        ("no matcher and no when",
         {"gates": {"g": _gate(labels=_DROP)}}, "flow.gates.g", {}),
        # paths.
        ("paths not a list",
         {"gates": {"g": _gate(paths="migrations/**")}},
         "flow.gates.g.paths", {}),
        ("paths empty", {"gates": {"g": _gate(paths=[])}},
         "flow.gates.g.paths", {}),
        ("path not a string", {"gates": {"g": _gate(paths=[7])}},
         "flow.gates.g.paths[0]", {}),
        ("absolute glob", {"gates": {"g": _gate(paths=["/etc/**"])}},
         "flow.gates.g.paths[0]", {}),
        ("glob with ..", {"gates": {"g": _gate(paths=["a/../b"])}},
         "flow.gates.g.paths[0]", {}),
        ("glob with a backslash",
         {"gates": {"g": _gate(paths=["a\\b"])}},
         "flow.gates.g.paths[0]", {}),
        ("** inside a segment",
         {"gates": {"g": _gate(paths=["docs/**", "a**b"])}},
         "flow.gates.g.paths[1]", {}),
        ("character class", {"gates": {"g": _gate(paths=["[ab].py"])}},
         "flow.gates.g.paths[0]", {}),
        # labels.
        ("labels empty", {"gates": {"g": _gate(labels=[])}},
         "flow.gates.g.labels", {}),
        ("labels not a list", {"gates": {"g": _gate(labels="security")}},
         "flow.gates.g.labels", {}),
        ("empty label", {"gates": {"g": _gate(labels=["ok", ""])}},
         "flow.gates.g.labels[1]", {}),
        # Thresholds.
        ("zero lines", {"gates": {"g": _gate(max_changed_lines=0)}},
         "flow.gates.g.max_changed_lines", {}),
        ("negative lines", {"gates": {"g": _gate(max_changed_lines=-5)}},
         "flow.gates.g.max_changed_lines", {}),
        ("bool lines", {"gates": {"g": _gate(max_changed_lines=True)}},
         "flow.gates.g.max_changed_lines", {}),
        ("string lines", {"gates": {"g": _gate(max_changed_lines="400")}},
         "flow.gates.g.max_changed_lines", {}),
        ("zero files", {"gates": {"g": _gate(max_changed_files=0)}},
         "flow.gates.g.max_changed_files", {}),
        ("float files", {"gates": {"g": _gate(max_changed_files=2.5)}},
         "flow.gates.g.max_changed_files", {}),
        # when.
        ("empty when", {"gates": {"g": _gate(when="  ")}},
         "flow.gates.g.when", {}),
        ("when not a string", {"gates": {"g": _gate(when=5)}},
         "flow.gates.g.when", {}),
        ("when too long",
         {"gates": {"g": _gate(when="x" * (flow.WHEN_MAX_CHARS + 1))}},
         "flow.gates.g.when", {}),
        # before.
        ("before missing", {"gates": {"g": _gate(before=_DROP)}},
         "flow.gates.g.before", {}),
        ("before an unknown stage",
         {"gates": {"g": _gate(before="deploy")}},
         "flow.gates.g.before", {}),
        ("before a stage not in order",
         {"order": [s for s in _FULL if s != "triage"],
          "gates": {"g": _gate(before="triage")}},
         "flow.gates.g.before", {}),
        ("before a disabled stage", {"gates": {"g": _gate(before="plan")}},
         "flow.gates.g.before", {}),
        ("before a stage a transition skips (P10)",
         {"stages": _PLAN_ON, "transitions": _SKIP_PLAN,
          "gates": {"g": _gate(before="plan")}},
         "flow.gates.g.before", {"plan": True}),
        # Diff matchers need a changed-file set.
        ("paths before triage",
         {"stages": _TRIAGE_ON,
          "gates": {"g": _gate(paths=["**"], before="triage")}},
         "flow.gates.g.paths", {"triage": True}),
        ("lines before plan",
         {"stages": _PLAN_ON,
          "gates": {"g": _gate(max_changed_lines=10, before="plan")}},
         "flow.gates.g.max_changed_lines", {"plan": True}),
        ("files before plan",
         {"stages": _PLAN_ON,
          "gates": {"g": _gate(max_changed_files=10, before="plan")}},
         "flow.gates.g.max_changed_files", {"plan": True}),
        ("paths before implement, plan disabled",
         {"gates": {"g": _gate(paths=["migrations/**"],
                               before="implement")}},
         "flow.gates.g.paths", {}),
        ("lines before implement, plan disabled",
         {"gates": {"g": _gate(max_changed_lines=10,
                               before="implement")}},
         "flow.gates.g.max_changed_lines", {}),
        ("paths before implement, plan left out of order",
         {"order": [s for s in _FULL if s != "plan"],
          "gates": {"g": _gate(paths=["migrations/**"],
                               before="implement")}},
         "flow.gates.g.paths", {}),
        ("paths before implement, a transition skips plan (P10)",
         {"stages": _PLAN_ON, "transitions": _SKIP_PLAN,
          "gates": {"g": _gate(paths=["migrations/**"],
                               before="implement")}},
         "flow.gates.g.paths", {"plan": True}),
        # require.
        ("require missing", {"gates": {"g": _gate(require=_DROP)}},
         "flow.gates.g.require", {}),
        ("require empty", {"gates": {"g": _gate(require=[])}},
         "flow.gates.g.require", {}),
        ("require not a list",
         {"gates": {"g": _gate(require="luongnv89")}},
         "flow.gates.g.require", {}),
        ("empty login", {"gates": {"g": _gate(require=[""])}},
         "flow.gates.g.require[0]", {}),
        ("login not in github_actors",
         {"gates": {"g": _gate(require=["luongnv89", "octocat"])}},
         "flow.gates.g.require[1]", {}),
        ("login matching two case-variant actors (P12)",
         {"gates": {"g": _gate(require=["luongnv89"])}},
         "flow.gates.g.require[0]",
         {"actors": ["luongnv89", "LuongNV89"]}),
        ("no github_actors at all",
         {"gates": {"g": _GOOD_GATE}}, "flow.gates.g.require[0]",
         {"actors": []}),
    ]

    def test_each_invalid_gate_names_its_path(self):
        for label, group, path, opts in self.CASES:
            with self.subTest(case=label):
                eff, problems = _validate_with(group, **opts)
                self.assertIsNone(eff, label)
                found = {p["path"] for p in problems}
                self.assertIn(path, found, (label, found))

    VALID = [
        ("labels before merge", {"gates": {"g": _GOOD_GATE}}, {}),
        ("labels before implement, plan disabled",
         {"gates": {"g": _gate(before="implement")}}, {}),
        ("labels before an enabled triage",
         {"stages": _TRIAGE_ON, "gates": {"g": _gate(before="triage")}},
         {"triage": True}),
        ("when before an enabled plan",
         {"stages": _PLAN_ON,
          "gates": {"g": _gate(labels=_DROP, when="Big? (yes/no)",
                               before="plan")}}, {"plan": True}),
        ("paths before implement, plan enabled",
         {"stages": _PLAN_ON,
          "gates": {"g": _gate(paths=["migrations/**"],
                               before="implement")}}, {"plan": True}),
        ("paths before merge, a transition skips plan",
         {"transitions": _SKIP_PLAN,
          "gates": {"g": _gate(paths=["migrations/**"])}}, {}),
        ("when at the length limit",
         {"gates": {"g": _gate(when="x" * flow.WHEN_MAX_CHARS)}}, {}),
        ("thresholds of one",
         {"gates": {"g": _gate(max_changed_lines=1,
                               max_changed_files=1)}}, {}),
        ("login in another case",
         {"gates": {"g": _gate(require=["LUONGNV89"])}}, {}),
    ]

    def test_the_nearest_valid_gates_validate(self):
        for label, group, opts in self.VALID:
            with self.subTest(case=label):
                eff, problems = _validate_with(group, **opts)
                self.assertIsNone(problems, label)
                self.assertIn("g", eff["flow"]["gates"])


FIVE_GATES_FLOW = """
flow:
  stages:
    plan:
      enabled: true
      role: implementation
      skill: issue-resolver
  gates:
    schema-changes:
      paths: ["migrations/**", "**/schema*"]
      before: implement
      require: [luongnv89]
    security-areas:
      paths: ["factory_kit/approval/**", "factory_kit/merge/**", "factory_kit/intake/**"]
      before: merge
      require: [luongnv89]
    large-change:
      max_changed_lines: 400
      before: merge
      require: [luongnv89]
    design-needed:
      labels: [needs-design]
      before: plan
      require: [luongnv89]
    risky-by-classifier:
      when: "Does the change alter the 'approve' or 'merge' behaviour? (yes/no)"
      before: merge
      require: [luongnv89]
"""


def _gate_defaults(**declared):
    out = {"paths": [], "labels": [], "max_changed_lines": None,
           "max_changed_files": None, "when": None}
    out.update(declared)
    return out


class DeclaredGates(unittest.TestCase):
    """#98 AC1/AC2 — the five example gates from #89 validate and sit
    in the effective flow with defaults applied."""

    def _text(self):
        return REFERENCE.read_text(encoding="utf-8").replace(
            "factory_kit: 1", "factory_kit: 2", 1) + FIVE_GATES_FLOW

    def _load(self):
        with flow.registered_stage("plan", "test-stub"):
            return schema.load_manifest(self._text())

    def test_five_example_gates_validate_with_defaults(self):
        eff = self._load()
        req = ["luongnv89"]
        self.assertEqual(eff["flow"]["gates"], {
            "schema-changes": _gate_defaults(
                paths=["migrations/**", "**/schema*"],
                before="implement", require=req),
            "security-areas": _gate_defaults(
                paths=["factory_kit/approval/**", "factory_kit/merge/**",
                       "factory_kit/intake/**"],
                before="merge", require=req),
            "large-change": _gate_defaults(
                max_changed_lines=400, before="merge", require=req),
            "design-needed": _gate_defaults(
                labels=["needs-design"], before="plan", require=req),
            "risky-by-classifier": _gate_defaults(
                when="Does the change alter the 'approve' or 'merge' "
                     "behaviour? (yes/no)",
                before="merge", require=req),
        })
        self.assertEqual(flow.sequence(eff)[:2], ("plan", "implement"))

    def test_the_same_gates_fail_without_the_plan_stage(self):
        with self.assertRaises(schema.ConfigError) as ctx:
            schema.load_manifest(self._text())
        self.assertIn("flow.stages.plan.enabled",
                      {p["path"] for p in ctx.exception.problems})

    def test_effective_gates_feed_required_gates(self):
        eff = self._load()
        facts = gate_policy.GateFacts(
            changed_files=("db/schema.sql", "README.md"),
            listing_complete=True, labels=("bug",), changed_lines=12)
        self.assertEqual(
            gate_policy.required_gates(
                eff["flow"]["gates"], facts,
                {"risky-by-classifier": "no"}),
            ("schema-changes",))
        self.assertEqual(
            gate_policy.required_gates(eff["flow"]["gates"], facts, {}),
            ("risky-by-classifier", "schema-changes"))


class GatesArePolicy(unittest.TestCase):
    """#98 AC2 — every gate field is inside ``policy_digest``, and a
    manifest without gates keeps its digest (P5)."""

    ACTORS = ["luongnv89", "octocat"]

    BASE = {"paths": ["migrations/**"], "labels": ["needs-design"],
            "max_changed_lines": 400, "max_changed_files": 20,
            "when": "Risky? (yes/no)", "before": "merge",
            "require": ["luongnv89"]}

    def _digest(self, gates_map):
        eff, problems = _validate_with({"gates": gates_map},
                                       actors=self.ACTORS)
        self.assertIsNone(problems)
        return schema.policy_digest(eff)

    def test_every_gate_field_edit_rekeys_the_policy(self):
        def edited(**changes):
            spec = dict(self.BASE)
            spec.update(changes)
            return {"g": spec}
        variants = {
            "paths": edited(paths=["migrations/**", "**/schema*"]),
            "labels": edited(labels=["security"]),
            "max_changed_lines": edited(max_changed_lines=401),
            "max_changed_files": edited(max_changed_files=21),
            "when": edited(when="Tiny? (yes/no)"),
            "before": edited(before="approve"),
            "require": edited(require=["octocat"]),
            "require added": edited(require=["luongnv89", "octocat"]),
            "gate id": {"h": dict(self.BASE)},
            "gate added": {"g": dict(self.BASE),
                           "h": {"labels": ["x"], "before": "merge",
                                 "require": ["octocat"]}},
            "when removed": {"g": {k: v for k, v in self.BASE.items()
                                   if k != "when"}},
        }
        base = self._digest({"g": dict(self.BASE)})
        seen = {base}
        for label, gates_map in variants.items():
            with self.subTest(edit=label):
                digest = self._digest(gates_map)
                self.assertNotIn(digest, seen)
                seen.add(digest)

    def test_spelling_and_declaration_order_do_not_rekey(self):
        a = {"labels": ["x"], "before": "merge", "require": ["octocat"]}
        b = {"labels": ["y"], "before": "merge", "require": ["luongnv89"]}
        self.assertEqual(self._digest({"a": a, "b": b}),
                         self._digest({"b": b, "a": a}))
        upper = dict(b, require=["LuongNV89"])
        self.assertEqual(self._digest({"b": b}), self._digest({"b": upper}))

    def test_gateless_manifests_keep_their_digest(self):
        no_flow = v2()
        self.assertNotIn("flow", no_flow)
        manifests = {
            "no flow": no_flow,
            "empty flow": v2(flow_group={}),
            "empty gates": v2(flow_group={"gates": {}}),
        }
        legacy = {k: v for k, v in schema.validate(v2()).items()
                  if k != "flow"}
        for label, raw in manifests.items():
            with self.subTest(manifest=label):
                eff = schema.validate(raw)
                self.assertEqual(eff["flow"]["gates"], {})
                self.assertEqual(schema.policy_digest(eff),
                                 schema.policy_digest(legacy))
                self.assertEqual(schema.effective_digest(eff),
                                 schema.effective_digest(legacy))

    def test_transitions_only_keeps_its_digest_with_empty_gates(self):
        without = schema.validate(v2(flow_group={
            "transitions": copy.deepcopy(_SKIP_PLAN)}))
        with_empty = schema.validate(v2(flow_group={
            "transitions": copy.deepcopy(_SKIP_PLAN), "gates": {}}))
        self.assertEqual(schema.policy_digest(without),
                         schema.policy_digest(with_empty))
        self.assertEqual(schema.effective_digest(without),
                         schema.effective_digest(with_empty))


class MalformedAuthorization(unittest.TestCase):
    """A broken authorization group reports gate approvers as problems,
    never a crash."""

    def test_require_is_checked_against_no_actors(self):
        for label, authz in (("not a mapping", ["luongnv89"]),
                             ("actors not a list", {
                                 "execution_opt_in": True,
                                 "github_actors": "luongnv89"})):
            with self.subTest(case=label):
                raw = v2(flow_group={"gates": {"g": _GOOD_GATE}})
                raw["authorization"] = authz
                with self.assertRaises(schema.ConfigError) as ctx:
                    schema.validate(raw)
                self.assertIn("flow.gates.g.require[0]",
                              {p["path"] for p in ctx.exception.problems})


class RequireLogins(unittest.TestCase):
    """P12 — ``require`` is stored in its github_actors spelling, the
    exact value the approval path compares."""

    def _require(self, require, actors):
        eff, problems = _validate_with(
            {"gates": {"g": _gate(require=require)}}, actors=actors)
        self.assertIsNone(problems)
        return eff["flow"]["gates"]["g"]["require"]

    def test_stored_in_the_actor_spelling(self):
        self.assertEqual(self._require(["LUONGNV89"], ["luongnv89"]),
                         ["luongnv89"])
        self.assertEqual(self._require(["luongnv89"], ["LuongNV89"]),
                         ["LuongNV89"])

    def test_case_duplicates_collapse_in_declared_order(self):
        self.assertEqual(
            self._require(["octocat", "LUONGNV89", "luongnv89",
                           "OctoCat"], ["luongnv89", "octocat"]),
            ["octocat", "luongnv89"])

    def test_stored_login_is_what_authorization_accepts(self):
        eff, _ = _validate_with(
            {"gates": {"g": _gate(require=["LUONGNV89"])}},
            actors=["luongnv89"])
        for login in eff["flow"]["gates"]["g"]["require"]:
            self.assertTrue(schema.is_execution_authorized(
                eff, github_actor=login))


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
