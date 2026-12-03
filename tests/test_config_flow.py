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

Issue #102 (triage, part 1 of #81) adds:

- AC4 — ``flow.stages.triage.questions``/``.labels``/``.engine`` fail with
  named-path errors; ``effective_flow`` applies their defaults; changing
  any of them changes ``policy_digest``.
- AC5 — a manifest that declares none of them keeps its digests (pinned
  values from before the keys existed).
- AC6 — the optional ``runtime.roles.triage`` role.

Run:  python3 -m unittest discover -s tests -v
"""

import copy
import importlib.util
import inspect
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory_kit import SUPPORTED_SCHEMA_VERSIONS  # noqa: E402
from factory_kit.config import (  # noqa: E402
    flow, migrations, precedence, schema, yamlmini)
from factory_kit.events import schema as events  # noqa: E402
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
            "a3808f62b97d652152c437a250e8ef5f71159c3de1d4ee4244e23922395ba410",
            "471800e23c5595c818afde9d59d627dc6800fba44ca6444430d072303433a372"),
        "own v1": (
            "4329bf4ca8b4d65831de7ef4f6810ca554ad9683a96ec79f557ebb7a03a60131",
            "168b1c93ecdd18be214819981a7acf4a0dff907cb1060d2368aad13de6cf761e"),
        "reference v2, empty flow": (
            "410d24e7b19386526014b5af8fa20c2dbc157cb14c75ab5358c53d8cef9562b6",
            "9138d527f27d025c2449dd67175916fafdb20fd3d812ed5c8cb1c3854a39c090"),
        "reference v2, one transition": (
            "dc036ee3eb7a4ce5dda84e7367bdd219b2f38b868eb186ca4a21765e1fdbb1d4",
            "bc29f5f242bd47284a709da73e6a203c99948b0e8eba1bb5036a4ebcfa6bde20"),
    }

    def _manifests(self):
        return {
            "reference v1": yamlmini.load_file(REFERENCE),
            "own v1": yamlmini.load_file(OWN),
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
        text = REFERENCE.read_text(encoding="utf-8")
        lines = text.splitlines()
        start = lines.index("# factory_kit: 2")
        block = []
        for line in lines[start + 1:]:
            if not line.startswith("#"):
                break
            block.append(line[2:])
        self.assertTrue(any("questions:" in b for b in block))
        eff = schema.load_manifest(
            text.replace("factory_kit: 1", "factory_kit: 2", 1)
            + "\n" + "\n".join(block) + "\n")
        t = eff["flow"]["stages"]["triage"]
        self.assertEqual(t["questions"], triage_q.DEFAULT_QUESTIONS)
        self.assertEqual(t["labels"], triage_q.DEFAULT_LABELS)
        self.assertEqual(t["engine"], triage_q.DEFAULT_ENGINE)


class YamlminiEmptyMap(unittest.TestCase):
    """The one yamlmini extension the flow group needed."""

    def test_empty_inline_map(self):
        self.assertEqual(yamlmini.load("gates: {}\n"), {"gates": {}})

    def test_non_empty_inline_map_still_rejected(self):
        with self.assertRaises(yamlmini.ParseError):
            yamlmini.load("gates: {a: 1}\n")


if __name__ == "__main__":
    unittest.main()
