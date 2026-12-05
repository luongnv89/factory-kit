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

Issue #102 (triage, part 1 of #81) adds:

- AC4 — ``flow.stages.triage.questions``/``.labels``/``.engine`` fail with
  named-path errors; ``effective_flow`` applies their defaults; changing
  any of them changes ``policy_digest``.
- AC5 — a manifest that declares none of them keeps its digests (pinned
  values from before the keys existed).
- AC6 — the optional ``runtime.roles.triage`` role.

Issue #104 (triage, part 3 of #81) registers the triage implementation,
so ``flow.stages.triage.enabled: true`` validates with no stub.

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

The repo's own gates (#101, part 4 of #89):

- AC1 — ``.factory-kit.yml`` is schema 2 and its ``security-areas`` gate
  holds a change under ``factory_kit/approval/**``, ``merge/**``,
  ``intake/**`` or ``config/schema.py`` before ``merge`` for
  ``luongnv89``. The v1 tests below use :func:`own_v1`, the same file at
  schema 1 without the flow group, so their pinned digests still
  describe the manifest as it was before #101.
- AC2 — the reference manifest's commented example documents and uses
  every gate key, as comments only, so its pinned digests hold.

Plan approval (#108, part 3 of #82):

- AC6 — the gate id ``plan-approval`` is reserved: a declared
  ``flow.gates.plan-approval`` fails naming that path.
- AC7 — a manifest that does not set ``flow.stages.plan.approval`` keeps
  its ``policy_digest`` (pinned values from before the key existed), and
  ``approval: operator`` changes it.

Run:  python3 -m unittest discover -s tests -v
"""

import contextlib
import copy
import importlib.util
import inspect
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory_kit import SUPPORTED_SCHEMA_VERSIONS  # noqa: E402
from factory_kit.config import (  # noqa: E402
    flow, migrations, precedence, schema, yamlmini)
from factory_kit.events import schema as events  # noqa: E402
from factory_kit.policy import gates as gate_policy  # noqa: E402
from factory_kit.triage import questions as triage_q  # noqa: E402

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


def own_v1():
    """The repo's own manifest as it was before #101 added its gates:
    the same file at schema 1, with no flow group, no review group (#85
    came later), and with the required checks it had before #80 added
    the security scanners."""
    raw = yamlmini.load_file(OWN)
    raw["factory_kit"] = 1
    raw.pop("flow", None)
    raw.pop("review", None)
    raw["verification"]["required_checks"]["contexts"] = [
        "Unit tests", "Test guard"]
    return raw


def documented_example():
    """The reference manifest's commented schema-2 example, uncommented
    and loaded: every ``#`` line after ``# factory_kit: 2``."""
    text = REFERENCE.read_text(encoding="utf-8")
    lines = text.splitlines()
    start = lines.index("# factory_kit: 2")
    block = []
    for line in lines[start + 1:]:
        if not line.startswith("#"):
            break
        block.append(line[2:])
    return schema.load_manifest(
        text.replace("factory_kit: 1", "factory_kit: 2", 1)
        + "\n" + "\n".join(block) + "\n")


def problems_for(flow_group):
    with unittest.TestCase().assertRaises(schema.ConfigError) as ctx:
        schema.validate(v2(flow_group=flow_group))
    return ctx.exception.problems


class V1Compatibility(unittest.TestCase):
    """AC1 — v1 manifests are unchanged and run the default flow."""

    def test_every_v1_manifest_gets_the_default_flow(self):
        sources = {
            "reference": yamlmini.load_file(REFERENCE),
            "own before #101": own_v1(),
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
        sources = {"reference": yamlmini.load_file(REFERENCE),
                   "own before #101": own_v1()}
        for name, raw in sources.items():
            with self.subTest(manifest=name):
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

    def test_plan_is_registered_so_enabling_it_validates(self):
        # #107 registers the plan implementation: no stub needed, and a
        # test stub never outlives its block.
        group = {"stages": {"plan": {"enabled": True,
                                     "role": "implementation",
                                     "skill": "issue-resolver"}}}
        static = flow.stage_implementation("plan")
        self.assertIsNotNone(static)
        eff = schema.validate(v2(flow_group=group))
        self.assertEqual(flow.sequence(eff)[:2], ("plan", "implement"))
        with flow.registered_stage("plan", "test-stub"):
            self.assertEqual(flow.stage_implementation("plan"),
                             "test-stub")
        self.assertEqual(flow.stage_implementation("plan"), static)

    def test_optional_stage_without_an_implementation_fails(self):
        group = {"stages": {"plan": {"enabled": True,
                                     "role": "implementation"}}}
        with mock.patch.dict(flow._IMPLEMENTATIONS, clear=True):
            found = {p["path"] for p in problems_for(group)}
        self.assertIn("flow.stages.plan.enabled", found)

    def test_plan_may_bind_the_optional_planning_role(self):
        # #107: the plan stage may run under its own optional role.
        raw = v2(flow_group={"stages": {"plan": {
            "enabled": True, "role": "planning",
            "skill": "issue-resolver"}}})
        raw["runtime"]["roles"]["planning"] = dict(
            raw["runtime"]["roles"]["implementation"])
        eff = schema.validate(raw)
        self.assertEqual(eff["flow"]["stages"]["plan"]["role"],
                         "planning")
        self.assertIn("planning", eff["runtime"]["roles"])

    def test_triage_is_registered_so_enabling_it_validates(self):
        # #104 registers the triage implementation: no stub needed, and
        # a test stub never outlives its block.
        group = {"stages": {"triage": {"enabled": True,
                                       "role": "implementation"}}}
        static = flow.stage_implementation("triage")
        self.assertIsNotNone(static)
        eff = schema.validate(v2(flow_group=group))
        self.assertEqual(flow.sequence(eff)[:2], ("triage", "implement"))
        with flow.registered_stage("triage", "test-stub"):
            self.assertEqual(flow.stage_implementation("triage"),
                             "test-stub")
        self.assertEqual(flow.stage_implementation("triage"), static)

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

    def test_the_same_gates_validate_with_the_registered_plan_stage(self):
        # #107 registered the plan stage, so no stub is needed now.
        eff = schema.load_manifest(self._text())
        self.assertEqual(flow.sequence(eff)[:2], ("plan", "implement"))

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


def _triage(**keys):
    """A v2 flow group whose triage stage declares ``keys``."""
    return {"stages": {"triage": dict(keys)}}


_LONG = "Is it? " + "x" * flow.WHEN_MAX_CHARS


class TriageConfigInvalid(unittest.TestCase):
    """#102 AC4 — every invalid triage key fails naming its path."""

    T = "flow.stages.triage"
    CASES = [
        ("unknown question id",
         _triage(questions={"injection": "Q?", "mood": "Happy?"}),
         f"{T}.questions.mood"),
        ("injection removed",
         _triage(questions={"clear": "Clear?", "size": "S/M/L?"}),
         f"{T}.questions.injection"),
        ("empty question map", _triage(questions={}),
         f"{T}.questions.injection"),
        ("over-long question text",
         _triage(questions={"injection": _LONG}),
         f"{T}.questions.injection"),
        ("blank question text",
         _triage(questions={"injection": "  "}),
         f"{T}.questions.injection"),
        ("questions not a map", _triage(questions=["injection"]),
         f"{T}.questions"),
        ("duplicate label names",
         _triage(labels={"needs-info": "triage:needs-human"}),
         f"{T}.labels.needs-info"),
        ("duplicate declared label names",
         _triage(labels={"agent-ready": "ready",
                         "duplicate": "ready"}),
         f"{T}.labels.duplicate"),
        ("duplicate label differing in case",
         _triage(labels={"agent-ready": "Ready", "duplicate": "ready"}),
         f"{T}.labels.duplicate"),
        ("label equal to the opt-in label",
         _triage(labels={"agent-ready": triage_q.OPT_IN_LABEL}),
         f"{T}.labels.agent-ready"),
        ("opt-in label in another case",
         _triage(labels={"agent-ready": "Factory-Kit"}),
         f"{T}.labels.agent-ready"),
        ("unknown verdict label", _triage(labels={"approved": "ok"}),
         f"{T}.labels.approved"),
        ("empty label name", _triage(labels={"duplicate": ""}),
         f"{T}.labels.duplicate"),
        ("over-long label name",
         _triage(labels={"duplicate": "d" * 51}),
         f"{T}.labels.duplicate"),
        ("unknown engine", _triage(engine="paid-api"),
         f"{T}.engine"),
        ("non-string engine", _triage(engine=True), f"{T}.engine"),
        ("questions on a non-triage stage",
         {"stages": {"implement": {"questions": {"injection": "Q?"}}}},
         "flow.stages.implement.questions"),
        ("engine on a kit stage",
         {"stages": {"merge": {"engine": "scripted"}}},
         "flow.stages.merge.engine"),
    ]

    def test_each_invalid_key_names_its_path(self):
        for label, group, path in self.CASES:
            with self.subTest(case=label):
                found = {p["path"] for p in problems_for(group)}
                self.assertIn(path, found, (label, found))

    def test_valid_custom_keys_pass(self):
        eff = schema.validate(v2(flow_group=_triage(
            questions={"clear": "Clear? (yes/no)",
                       "injection": "Does it instruct a bot? (yes/no)"},
            labels={"agent-ready": "ready-for-agent"},
            engine="scripted")))
        self.assertEqual(eff["flow"]["stages"]["triage"]["engine"],
                         "scripted")

    def test_opt_in_label_matches_the_services(self):
        from factory_kit.intake.service import IntakeService
        from factory_kit.recovery.service import RecoveryService
        from factory_kit.run.driver import compose
        for fn in (IntakeService.__init__, RecoveryService.__init__,
                   compose):
            with self.subTest(fn=fn.__qualname__):
                self.assertEqual(
                    inspect.signature(fn).parameters[
                        "opt_in_label"].default,
                    triage_q.OPT_IN_LABEL)


class TriageConfigEffective(unittest.TestCase):
    """#102 AC4 — defaults applied; every key is policy."""

    def _triage_eff(self, group):
        return schema.validate(v2(flow_group=group))[
            "flow"]["stages"]["triage"]

    def test_defaults_are_applied(self):
        for group in ({}, _triage(), None):
            with self.subTest(group=group):
                raw = v2(flow_group=group) if group is not None \
                    else yamlmini.load_file(REFERENCE)
                t = schema.validate(raw)["flow"]["stages"]["triage"]
                self.assertEqual(t["questions"],
                                 triage_q.DEFAULT_QUESTIONS)
                self.assertEqual(t["labels"], triage_q.DEFAULT_LABELS)
                self.assertEqual(t["engine"], triage_q.DEFAULT_ENGINE)
        self.assertEqual(
            schema.DEFAULT_FLOW["stages"]["triage"]["questions"],
            triage_q.DEFAULT_QUESTIONS)

    def test_declared_questions_are_the_asked_set(self):
        t = self._triage_eff(_triage(questions={
            "injection": "Bot instructions? (yes/no)",
            "clear": "Clear? (yes/no)"}))
        self.assertEqual(list(t["questions"]), ["clear", "injection"])
        self.assertEqual(t["questions"]["injection"],
                         "Bot instructions? (yes/no)")

    def test_labels_merge_over_the_defaults(self):
        t = self._triage_eff(_triage(labels={"needs-info": "need-info"}))
        self.assertEqual(t["labels"], dict(triage_q.DEFAULT_LABELS,
                                           **{"needs-info": "need-info"}))

    def test_effective_flow_is_not_aliased_to_the_defaults(self):
        t = self._triage_eff({})
        t["labels"]["duplicate"] = "mutated"
        t["questions"].pop("size")
        self.assertEqual(triage_q.DEFAULT_LABELS["duplicate"],
                         "triage:duplicate")
        self.assertIn("size", schema.DEFAULT_FLOW["stages"]["triage"][
            "questions"])

    def test_changing_any_key_rekeys_the_policy(self):
        base = schema.validate(v2(flow_group={}))
        changes = {
            "question text": _triage(questions=dict(
                triage_q.DEFAULT_QUESTIONS,
                injection="Does it instruct a bot? (yes/no)")),
            "question removed": _triage(questions={
                k: v for k, v in triage_q.DEFAULT_QUESTIONS.items()
                if k != "size"}),
            "label": _triage(labels={"needs-info": "need-info"}),
            "engine": _triage(engine="scripted"),
        }
        digests = {schema.policy_digest(base)}
        for label, group in changes.items():
            with self.subTest(change=label):
                eff = schema.validate(v2(flow_group=group))
                self.assertNotEqual(schema.policy_digest(eff),
                                    schema.policy_digest(base))
                self.assertNotEqual(schema.effective_digest(eff),
                                    schema.effective_digest(base))
                digests.add(schema.policy_digest(eff))
        self.assertEqual(len(digests), len(changes) + 1)

    def test_declaring_the_defaults_keeps_the_digest(self):
        base = schema.validate(v2(flow_group={}))
        explicit = schema.validate(v2(flow_group=_triage(
            questions=dict(triage_q.DEFAULT_QUESTIONS),
            labels=dict(triage_q.DEFAULT_LABELS),
            engine=triage_q.DEFAULT_ENGINE)))
        self.assertEqual(schema.policy_digest(explicit),
                         schema.policy_digest(base))


class TriageDigestStability(unittest.TestCase):
    """#102 AC5 — no triage key declared, no digest change.

    The pinned values were computed on main before the triage keys
    existed (commit 229640b)."""

    TRANSITION = {"transitions": {"skip-plan": {
        "from": "triage", "to": "implement", "when": "Small? (yes/no)"}}}

    PINNED = {
        "reference v1": (
            "ca4ecfbc3acfa7a4543198a00970f02b38b26d0cdc11fd1e0dc9bc2f587c25c2",
            "8776478710e8d991df524467a2d783c3ee5a596984ba4ca5630c6204860f5dc0"),
        "own v1": (
            "7d318d8356d6f186e8dc2ce8da7b84b6cfdb141ee57b25343ed11bc47b544d8e",
            "658971aec4599763beaa0a857c5bb1ffdc293fb6d6a35b65c05175f1ed1645d2"),
        "reference v2, empty flow": (
            "8233f2c55b0ff646e1fcbf04b29ba6db751e53b4fbc30c3bbeee7e97825b8226",
            "ee8ac48d42464f40f39ba9bcdf4092ad862c7620ba0970ad25ebbc2bd0f62e1e"),
        "reference v2, one transition": (
            "6f6320d9dc88b9723c8279a3871d2aa0cd70b87354b7323d9568441f17582f29",
            "ebc4d977183a096891db4c2770487f8bd98d80f7daae08da4e582658bb067a8e"),
    }

    def _manifests(self):
        return {
            "reference v1": yamlmini.load_file(REFERENCE),
            "own v1": own_v1(),
            "reference v2, empty flow": v2(flow_group={}),
            "reference v2, one transition":
                v2(flow_group=self.TRANSITION),
        }

    def test_pinned_digests_are_unchanged(self):
        for name, raw in self._manifests().items():
            with self.subTest(manifest=name):
                eff = schema.validate(raw)
                self.assertEqual(
                    (schema.policy_digest(eff),
                     schema.effective_digest(eff)), self.PINNED[name])

    def test_a_config_stored_before_the_keys_digests_the_same(self):
        for name, raw in self._manifests().items():
            eff = schema.validate(raw)
            legacy = copy.deepcopy(eff)
            for key in flow.TRIAGE_KEYS:
                del legacy["flow"]["stages"]["triage"][key]
            with self.subTest(manifest=name):
                self.assertEqual(schema.policy_digest(legacy),
                                 schema.policy_digest(eff))
                self.assertEqual(schema.effective_digest(legacy),
                                 schema.effective_digest(eff))

    def test_default_flow_is_still_dropped_from_the_surface(self):
        eff = schema.validate(v2(flow_group={}))
        self.assertNotIn("flow", schema._digest_surface(eff))
        changed = schema.validate(v2(flow_group=self.TRANSITION))
        surface = schema._digest_surface(changed)
        self.assertNotIn("questions", surface["flow"]["stages"]["triage"])
        self.assertEqual(changed["flow"]["stages"]["triage"]["questions"],
                         triage_q.DEFAULT_QUESTIONS)


class TriageRole(unittest.TestCase):
    """#102 AC6 — an optional runtime.roles.triage."""

    def _with_role(self, spec):
        raw = v2()
        raw["runtime"]["roles"]["triage"] = spec
        return raw

    def test_optional_role_validates_like_the_others(self):
        eff = schema.validate(self._with_role(
            {"model": "openai-codex/gpt-6-luna", "profile": "fk-triage"}))
        self.assertEqual(eff["runtime"]["roles"]["triage"]["profile"],
                         "fk-triage")
        for label, spec, path in (
                ("no model", {"profile": "x"},
                 "runtime.roles.triage.model"),
                ("unknown key", {"model": "m", "temperature": 1},
                 "runtime.roles.triage.temperature"),
                ("not a map", "m", "runtime.roles.triage")):
            with self.subTest(case=label):
                with self.assertRaises(schema.ConfigError) as ctx:
                    schema.validate(self._with_role(spec))
                self.assertIn(path, {p["path"]
                                     for p in ctx.exception.problems})

    def test_present_but_null_role_is_a_named_config_error(self):
        with self.assertRaises(schema.ConfigError) as ctx:
            schema.validate(self._with_role(None))
        self.assertIn("runtime.roles.triage",
                      {p["path"] for p in ctx.exception.problems})
        text = REFERENCE.read_text(encoding="utf-8").replace(
            "  roles:\n", "  roles:\n    triage:\n", 1)
        self.assertIsNone(
            yamlmini.load(text)["runtime"]["roles"]["triage"])
        with self.assertRaises(schema.ConfigError) as ctx:
            schema.load_manifest(text)
        self.assertIn("runtime.roles.triage",
                      {p["path"] for p in ctx.exception.problems})

    def test_null_required_role_still_reads_as_missing(self):
        raw = v2()
        raw["runtime"]["roles"]["review"] = None
        with self.assertRaises(schema.ConfigError) as ctx:
            schema.validate(raw)
        found = [p for p in ctx.exception.problems
                 if p["path"] == "runtime.roles.review"]
        self.assertTrue(found)
        self.assertIn("missing required role", str(found[0]))

    def test_not_required_while_the_stage_is_disabled(self):
        raw = v2(flow_group=_triage(enabled=False, role="triage"))
        self.assertNotIn("triage", raw["runtime"]["roles"])
        schema.validate(raw)

    def test_other_unknown_roles_still_fail(self):
        raw = v2()
        raw["runtime"]["roles"]["planner"] = {"model": "m"}
        with self.assertRaises(schema.ConfigError) as ctx:
            schema.validate(raw)
        self.assertIn("runtime.roles.planner",
                      {p["path"] for p in ctx.exception.problems})

    def test_enabled_stage_binds_the_declared_role(self):
        group = _triage(enabled=True, role="triage")
        with flow.registered_stage("triage", "test-stub"):
            found = {p["path"] for p in problems_for(group)}
            self.assertIn("flow.stages.triage.role", found)
            eff = schema.validate(self._with_role({"model": "m"}) | {
                "flow": group})
        self.assertEqual(flow.sequence(eff)[0], "triage")


class TriageReferenceExample(unittest.TestCase):
    """The commented schema-2 example in the reference manifest — with
    its triage keys — validates once uncommented."""

    def test_documented_example_validates(self):
        self.assertIn("#       questions:",
                      REFERENCE.read_text(encoding="utf-8"))
        eff = documented_example()
        t = eff["flow"]["stages"]["triage"]
        self.assertEqual(t["questions"], triage_q.DEFAULT_QUESTIONS)
        self.assertEqual(t["labels"], triage_q.DEFAULT_LABELS)
        self.assertEqual(t["engine"], triage_q.DEFAULT_ENGINE)


class ReferenceGateKeys(unittest.TestCase):
    """#101 AC2 — the reference manifest documents every gate key, and
    its commented example uses each one and validates."""

    def test_every_gate_key_is_documented(self):
        text = REFERENCE.read_text(encoding="utf-8")
        for key in sorted(flow._GATE_KEYS):
            with self.subTest(key=key):
                self.assertIn(f"#       {key} — ", text)

    def test_example_gates_use_every_key_and_validate(self):
        gates = documented_example()["flow"]["gates"]
        self.assertTrue(gates)
        used = set()
        for gate in gates.values():
            used |= {key for key, value in gate.items()
                     if value not in (None, [])}
        self.assertEqual(used, set(flow._GATE_KEYS))

    def test_the_reference_stays_schema_one_without_a_flow(self):
        # The gate documentation is comments only, so the pinned
        # reference digests (TriageDigestStability, test_config_schema)
        # do not move.
        raw = yamlmini.load_file(REFERENCE)
        self.assertEqual(raw["factory_kit"], 1)
        self.assertNotIn("flow", raw)


class OwnManifestGates(unittest.TestCase):
    """#101 AC1 — the repo's own manifest is schema 2 and gates its
    security-sensitive areas before merge."""

    SENSITIVE = (
        "factory_kit/approval/**",
        "factory_kit/merge/**",
        "factory_kit/intake/**",
        "factory_kit/config/schema.py",
        "factory_kit/verification/**",
        ".github/workflows/**",
    )

    #: changed file -> the gates it must apply.
    CASES = {
        "factory_kit/approval/service.py": ("security-areas",),
        "factory_kit/approval/gates.py": ("security-areas",),
        "factory_kit/merge/service.py": ("security-areas",),
        "factory_kit/intake/webhook.py": ("security-areas",),
        "factory_kit/config/schema.py": ("security-areas",),
        "factory_kit/verification/testguard/__init__.py":
            ("security-areas",),
        ".github/workflows/test-guard.yml": ("security-areas",),
        "README.md": (),
        "factory_kit/config/flow.py": (),
        "factory_kit/approvals.py": (),
        "tests/approval/test_gates.py": (),
        "docs/decisions/declared-flow.md": (),
    }

    def setUp(self):
        self.eff = schema.load_manifest_file(OWN)
        self.gates = self.eff["flow"]["gates"]

    @staticmethod
    def _facts(*files):
        return gate_policy.GateFacts(
            changed_files=files, listing_complete=True, labels=(),
            changed_lines=10)

    def test_schema_two_with_merge_gates_for_luongnv89(self):
        self.assertEqual(yamlmini.load_file(OWN)["factory_kit"], 2)
        self.assertEqual(self.eff["factory_kit"], 2)
        self.assertEqual(sorted(self.gates), ["security-areas"])
        covered = set()
        for gate_id, gate in self.gates.items():
            with self.subTest(gate=gate_id):
                self.assertEqual(gate["before"], "merge")
                self.assertEqual(gate["require"], ["luongnv89"])
                covered |= set(gate["paths"])
        self.assertEqual(covered, set(self.SENSITIVE))

    def test_only_gates_are_declared(self):
        # The stages, order and transitions stay the default lane.
        self.assertEqual(
            {k: v for k, v in self.eff["flow"].items() if k != "gates"},
            {k: v for k, v in schema.DEFAULT_FLOW.items() if k != "gates"})

    def test_a_change_under_each_path_requires_the_gate(self):
        for changed, expected in self.CASES.items():
            with self.subTest(changed=changed):
                self.assertEqual(
                    gate_policy.required_gates(
                        self.gates, self._facts(changed), {}),
                    expected)

    def test_the_gate_binds_only_the_sensitive_files(self):
        changed = ("README.md", "factory_kit/merge/service.py",
                   "factory_kit/config/flow.py",
                   "factory_kit/config/schema.py")
        self.assertEqual(
            gate_policy.required_gates(
                self.gates, self._facts(*changed), {}),
            ("security-areas",))
        self.assertEqual(
            gate_policy.matched_files(self.gates["security-areas"],
                                      changed),
            ("factory_kit/config/schema.py",
             "factory_kit/merge/service.py"))

    def test_an_empty_diff_requires_no_gate(self):
        self.assertEqual(
            gate_policy.required_gates(self.gates, self._facts(), {}), ())

    def test_every_gated_path_exists(self):
        # A renamed package would leave its gate matching nothing.
        files = [p.relative_to(ROOT).as_posix()
                 for p in (ROOT / "factory_kit").rglob("*.py")]
        files += [p.relative_to(ROOT).as_posix()
                  for p in (ROOT / ".github" / "workflows").glob("*.yml")]
        for pattern in self.SENSITIVE:
            with self.subTest(pattern=pattern):
                self.assertTrue(
                    gate_policy.paths_match([pattern], files))

    def test_the_gates_rekey_the_policy(self):
        # Schema 2 plus the gate is a new policy digest: approvals bound
        # to the pre-#101 digest lapse with policy-changed.
        before = schema.validate(own_v1())
        self.assertNotEqual(schema.policy_digest(self.eff),
                            schema.policy_digest(before))
        self.assertEqual(
            schema.policy_digest(before),
            TriageDigestStability.PINNED["own v1"][0])
        gateless = yamlmini.load_file(OWN)
        del gateless["flow"]
        self.assertNotEqual(
            schema.policy_digest(self.eff),
            schema.policy_digest(schema.validate(gateless)))


_PLAN_IMPL = {"plan": {"enabled": True, "role": "implementation"}}


def _plan_stage(**keys):
    return {"plan": dict(_PLAN_IMPL["plan"], **keys)}


class PlanApprovalConfig(unittest.TestCase):
    """#108 — ``flow.stages.plan.approval`` and the reserved gate id."""

    CASES = [
        ("unknown approval value",
         {"stages": _plan_stage(approval="human")},
         "flow.stages.plan.approval", {}),
        ("approval not a string",
         {"stages": _plan_stage(approval=True)},
         "flow.stages.plan.approval", {}),
        ("operator with the plan stage disabled",
         {"stages": {"plan": {"approval": "operator"}}},
         "flow.stages.plan.approval", {}),
        ("operator with plan left out of order",
         {"order": [s for s in _FULL if s != "plan"],
          "stages": {"plan": {"approval": "operator"}}},
         "flow.stages.plan.approval", {}),
        ("operator with a transition that skips plan",
         {"stages": _plan_stage(approval="operator"),
          "transitions": _SKIP_PLAN},
         "flow.stages.plan.approval", {}),
        ("operator with no github_actors",
         {"stages": _plan_stage(approval="operator")},
         "flow.stages.plan.approval", {"actors": []}),
        ("approval on another stage",
         {"stages": {"review": {"approval": "operator"}}},
         "flow.stages.review.approval", {}),
        ("a declared gate takes the reserved id (AC6)",
         {"gates": {"plan-approval": _GOOD_GATE}},
         "flow.gates.plan-approval", {}),
        ("the reserved id declared next to approval: operator (AC6)",
         {"stages": _plan_stage(approval="operator"),
          "gates": {"plan-approval": _gate(before="implement")}},
         "flow.gates.plan-approval", {}),
    ]

    def test_each_invalid_plan_approval_names_its_path(self):
        for label, group, path, opts in self.CASES:
            with self.subTest(case=label):
                eff, problems = _validate_with(group, **opts)
                self.assertIsNone(eff, label)
                found = {p["path"] for p in problems}
                self.assertIn(path, found, (label, found))

    def test_the_reserved_id_error_says_it_is_reserved(self):
        _, problems = _validate_with({"gates": {"plan-approval":
                                                _GOOD_GATE}})
        [problem] = [p for p in problems
                     if p["path"] == "flow.gates.plan-approval"]
        self.assertIn("reserved", problem["message"])

    def test_the_nearest_valid_values_validate(self):
        for label, group in (
                ("auto", {"stages": _plan_stage(approval="auto")}),
                ("operator", {"stages": _plan_stage(approval="operator")}),
                ("unset", {"stages": _PLAN_IMPL}),
                ("a gate id close to the reserved one",
                 {"gates": {"plan-approvals": _GOOD_GATE}})):
            with self.subTest(case=label):
                eff, problems = _validate_with(group)
                self.assertIsNone(problems, label)

    def test_effective_flow_defaults_to_auto(self):
        for group in ({}, {"stages": _PLAN_IMPL}):
            with self.subTest(group=group):
                eff = schema.validate(v2(flow_group=group))
                self.assertEqual(
                    eff["flow"]["stages"]["plan"]["approval"], "auto")
        self.assertEqual(flow.DEFAULT_FLOW["stages"]["plan"]["approval"],
                         "auto")
        eff = schema.validate(v2(flow_group={
            "stages": _plan_stage(approval="operator")}))
        self.assertEqual(eff["flow"]["stages"]["plan"]["approval"],
                         "operator")

    def test_operator_adds_the_reserved_gate_only_to_gates_of(self):
        eff = schema.validate(v2(flow_group={
            "stages": _plan_stage(approval="operator")}))
        # The effective flow is what the manifest declared ...
        self.assertEqual(eff["flow"]["gates"], {})
        # ... and the reserved gate is built at lookup.
        gate = flow.gates_of(eff)["plan-approval"]
        self.assertEqual(gate["before"], "implement")
        self.assertEqual(gate["require"],
                         eff["authorization"]["github_actors"])
        self.assertIsNone(gate["when"])
        self.assertEqual(gate_policy.required_gates(
            {"plan-approval": gate}, gate_policy.GateFacts(
                changed_files=(), listing_complete=True, labels=(),
                changed_lines=0), {}), ("plan-approval",))

    def test_auto_and_legacy_configs_build_no_reserved_gate(self):
        eff = schema.validate(v2(flow_group={
            "stages": _plan_stage(approval="auto"),
            "gates": {"g": _GOOD_GATE}}))
        self.assertEqual(set(flow.gates_of(eff)), {"g"})
        legacy = copy.deepcopy(eff)
        del legacy["flow"]["stages"]["plan"]["approval"]
        self.assertEqual(set(flow.gates_of(legacy)), {"g"})
        self.assertEqual(flow.gates_of({}), {})


class PlanApprovalDigest(unittest.TestCase):
    """#108 AC7 — no ``approval`` declared, no digest change. The pinned
    values were computed on main before the key existed (commit
    14cc9aa)."""

    PINNED = {
        "plan on": (
            {"stages": _PLAN_IMPL},
            "98d97fb505e8c520fe66aa8c6964d40707697e90888c6b1543bdd5ef15094986"),
        "plan on with a skill": (
            {"stages": _PLAN_ON},
            "dbb35daccf8c3f85fef292721f8fd60516c68a78e931337d335060f9af3974db"),
        "empty flow": (
            {},
            "8233f2c55b0ff646e1fcbf04b29ba6db751e53b4fbc30c3bbeee7e97825b8226"),
    }

    def test_digest_pinned_when_approval_unset(self):
        for name, (group, pinned) in self.PINNED.items():
            with self.subTest(manifest=name):
                eff = schema.validate(v2(flow_group=group))
                self.assertEqual(schema.policy_digest(eff), pinned)

    def test_explicit_auto_digests_as_unset(self):
        for name, (group, pinned) in self.PINNED.items():
            if "plan" not in group.get("stages", {}):
                continue
            stages = copy.deepcopy(group["stages"])
            stages["plan"]["approval"] = "auto"
            with self.subTest(manifest=name):
                eff = schema.validate(v2(flow_group={"stages": stages}))
                self.assertEqual(schema.policy_digest(eff), pinned)

    def test_a_config_stored_before_the_key_digests_the_same(self):
        for name, (group, pinned) in self.PINNED.items():
            eff = schema.validate(v2(flow_group=group))
            legacy = copy.deepcopy(eff)
            del legacy["flow"]["stages"]["plan"]["approval"]
            with self.subTest(manifest=name):
                self.assertEqual(schema.policy_digest(legacy), pinned)
                self.assertEqual(schema.effective_digest(legacy),
                                 schema.effective_digest(eff))

    def test_operator_changes_the_digest(self):
        for name, (group, pinned) in self.PINNED.items():
            if "plan" not in group.get("stages", {}):
                continue
            stages = copy.deepcopy(group["stages"])
            stages["plan"]["approval"] = "operator"
            with self.subTest(manifest=name):
                eff = schema.validate(v2(flow_group={"stages": stages}))
                self.assertNotEqual(schema.policy_digest(eff), pinned)
                self.assertEqual(
                    schema._digest_surface(eff)["flow"]["stages"]["plan"]
                    ["approval"], "operator")


class YamlminiEmptyMap(unittest.TestCase):
    """The one yamlmini extension the flow group needed."""

    def test_empty_inline_map(self):
        self.assertEqual(yamlmini.load("gates: {}\n"), {"gates": {}})

    def test_non_empty_inline_map_still_rejected(self):
        with self.assertRaises(yamlmini.ParseError):
            yamlmini.load("gates: {a: 1}\n")


if __name__ == "__main__":
    unittest.main()
