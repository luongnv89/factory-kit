#!/usr/bin/env python3
"""Executable schema fixtures for .factory-kit.yml (issue #6, A1–A5).

Covers PRD §6.3 CFG01–CFG09: immutable identity + deny-by-default
authorization (A1), runtime/role/skill pins + actionable failures (A2),
nonempty verification contract + bounded defaults (A3), endpoint policy +
disabled capabilities (A4), retention/tombstones + secret references (A5).

Run:  python3 -m unittest discover -s tests -v
  or: python3 tests/test_config_schema.py
"""

import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from factory_kit.config import schema, yamlmini  # noqa: E402
from factory_kit.execution.preflight import dispatch_gate  # noqa: E402
from factory_kit.verification import testguard  # noqa: E402

MANIFEST = ROOT / "docs" / "examples" / "reference.factory-kit.yml"


def load_valid():
    return yamlmini.load_file(MANIFEST)


def problems_of(mutator):
    """Apply ``mutator`` to a fresh copy of the valid manifest, then return
    the flattened problem paths validation raises."""
    raw = load_valid()
    mutator(raw)
    with unittest.TestCase().assertRaises(schema.ConfigError) as ctx:
        schema.validate(raw)
    return ctx.exception.problems


def paths(problems):
    return {p["path"] for p in problems}


class ShippedManifestTests(unittest.TestCase):
    """docs/examples/reference.factory-kit.yml is the canonical schema fixture."""

    def test_shipped_manifest_validates(self):
        effective = schema.load_manifest_file(MANIFEST)
        self.assertEqual(effective["factory_kit"], 1)

    def test_digest_is_stable_and_sensitive(self):
        effective = schema.load_manifest_file(MANIFEST)
        again = schema.load_manifest_file(MANIFEST)
        self.assertEqual(schema.effective_digest(effective),
                         schema.effective_digest(again))
        mutated = copy.deepcopy(effective)
        mutated["limits"]["active_tasks"] = 2
        self.assertNotEqual(schema.effective_digest(effective),
                            schema.effective_digest(mutated))

    def test_shipped_manifest_digests_match_main(self):
        """New optional keys must not shift existing digests — the
        shipped manifest predates ``approval_channels`` and its
        effective/policy digests are pinned to the values main
        computed for the identical file. #79 added the "Test guard"
        context to the file, which rekeyed both."""
        effective = schema.load_manifest_file(MANIFEST)
        self.assertEqual(
            schema.effective_digest(effective),
            "8776478710e8d991df524467a2d783c3ee5a596984ba4ca5630c6204"
            "860f5dc0")
        self.assertEqual(
            schema.policy_digest(effective),
            "ca4ecfbc3acfa7a4543198a00970f02b38b26d0cdc11fd1e0dc9bc2f"
            "587c25c2")


class IdentityAuthorizationTests(unittest.TestCase):
    """A1 — CFG01/CFG02."""

    def test_repo_id_required(self):
        def mutate(raw):
            raw["identity"]["repo_id"] = ""
        self.assertIn("identity.repo_id", paths(problems_of(mutate)))

    def test_display_rename_keeps_authority(self):
        effective = schema.load_manifest_file(MANIFEST)
        renamed = copy.deepcopy(effective)
        renamed["identity"]["owner"] = "someone-else"
        renamed["identity"]["name"] = "renamed-repo"
        self.assertEqual(schema.authority_key(effective["identity"]),
                         schema.authority_key(renamed["identity"]))
        self.assertEqual(schema.policy_digest(effective),
                         schema.policy_digest(renamed),
                         "a display rename must not be a policy change")

    def test_different_repo_id_changes_authority(self):
        effective = schema.load_manifest_file(MANIFEST)
        other = copy.deepcopy(effective)
        other["identity"]["repo_id"] = "R_kgDOdifferent"
        self.assertNotEqual(schema.authority_key(effective["identity"]),
                            schema.authority_key(other["identity"]))

    def test_one_registration_owner_required(self):
        def mutate(raw):
            del raw["registration"]["owner"]
        self.assertIn("registration.owner", paths(problems_of(mutate)))

    def test_deny_by_default_when_opt_in_absent(self):
        raw = load_valid()
        del raw["authorization"]["execution_opt_in"]
        effective = schema.validate(raw)
        self.assertFalse(
            schema.is_execution_authorized(
                effective, github_actor="luongnv89"),
            "absent opt-in must deny even an allowlisted actor")

    def test_deny_by_default_for_unlisted_principals(self):
        effective = schema.load_manifest_file(MANIFEST)
        self.assertFalse(schema.is_execution_authorized(
            effective, github_actor="unlisted-user"))
        self.assertFalse(schema.is_execution_authorized(
            effective, telegram_user=999))
        self.assertFalse(schema.is_execution_authorized(
            effective, telegram_chat=-42))

    def test_opted_in_allowlisted_principal_authorizes(self):
        effective = schema.load_manifest_file(MANIFEST)
        self.assertTrue(schema.is_execution_authorized(
            effective, github_actor="luongnv89"))
        self.assertTrue(schema.is_execution_authorized(
            effective, telegram_user=123456789))
        self.assertTrue(schema.is_execution_authorized(
            effective, telegram_chat=-1001234567890))

    def test_opt_in_without_principal_denies(self):
        effective = schema.load_manifest_file(MANIFEST)
        self.assertFalse(schema.is_execution_authorized(effective),
                         "the opt-in flag alone authorizes no one")

    def test_actor_and_role_categories_never_cross(self):
        effective = schema.load_manifest_file(MANIFEST)
        self.assertFalse(schema.is_execution_authorized(
            effective, github_actor="maintainer"),
            "an actor named like a role must not inherit role authority")
        self.assertTrue(schema.is_execution_authorized(
            effective, github_role="maintainer"))
        self.assertFalse(schema.is_execution_authorized(
            effective, github_role="luongnv89"),
            "a role named like an actor must not inherit actor authority")

    def test_telegram_allowlists_are_numeric_only(self):
        def mutate(raw):
            raw["authorization"]["telegram_users"] = ["@alice"]
        problems = problems_of(mutate)
        self.assertIn("authorization.telegram_users[0]", paths(problems))

    def test_telegram_bool_is_not_numeric_id(self):
        def mutate(raw):
            raw["authorization"]["telegram_chats"] = [True]
        self.assertIn("authorization.telegram_chats[0]",
                      paths(problems_of(mutate)))


class RuntimeRoleSkillTests(unittest.TestCase):
    """A2 — CFG03/CFG04."""

    def test_unsupported_runtime_fails(self):
        def mutate(raw):
            raw["runtime"]["name"] = "claude-cli"
        problems = problems_of(mutate)
        self.assertIn("runtime.name", paths(problems))
        self.assertTrue(any("hermes-kanban" in p["message"]
                            for p in problems),
                        "error must name the supported runtime")

    def test_missing_review_role_fails(self):
        def mutate(raw):
            del raw["runtime"]["roles"]["review"]
        self.assertIn("runtime.roles.review", paths(problems_of(mutate)))

    def test_missing_model_fails(self):
        def mutate(raw):
            raw["runtime"]["roles"]["implementation"]["model"] = ""
        self.assertIn("runtime.roles.implementation.model",
                      paths(problems_of(mutate)))

    def test_missing_tool_policy_fails(self):
        def mutate(raw):
            del raw["runtime"]["tools"]
        self.assertIn("runtime.tools", paths(problems_of(mutate)))

    def test_unpinned_skill_revision_fails(self):
        for bad in ("latest", "*", "", ">=1.0", "main"):
            def mutate(raw, value=bad):
                raw["skills"]["approved"]["issue-resolver"] = value
            self.assertIn("skills.approved.issue-resolver",
                          paths(problems_of(mutate)), bad)

    def test_pinned_revisions_accepted(self):
        raw = load_valid()
        raw["skills"]["approved"]["custom"] = "a" * 40
        raw["skills"]["approved"]["other"] = "v1.2.3-rc.1"
        self.assertIsInstance(schema.validate(raw), dict)

    def test_newly_discovered_skill_execution_rejected(self):
        def mutate(raw):
            raw["skills"]["auto_discover"] = True
        self.assertIn("skills.auto_discover", paths(problems_of(mutate)))

    def test_unknown_field_fails_with_actionable_error(self):
        def mutate(raw):
            raw["nonsense"] = True
        problems = problems_of(mutate)
        self.assertIn("nonsense", paths(problems))
        self.assertTrue(any("remove it" in p["message"] for p in problems))

    def test_unknown_nested_field_fails(self):
        def mutate(raw):
            raw["limits"]["surprise"] = 3
        self.assertIn("limits.surprise", paths(problems_of(mutate)))

    def test_incompatible_schema_version_fails(self):
        def mutate(raw):
            raw["factory_kit"] = 99
        problems = problems_of(mutate)
        self.assertIn("factory_kit", paths(problems))
        self.assertTrue(any("incompatible" in p["message"]
                            for p in problems))

    def test_missing_schema_version_fails(self):
        def mutate(raw):
            del raw["factory_kit"]
        self.assertIn("factory_kit", paths(problems_of(mutate)))


    def test_valid_role_harness_override_is_persisted(self):
        raw = load_valid()
        raw["runtime"]["roles"]["implementation"]["harness"] = \
            "hermes-kanban"
        effective = schema.validate(raw)
        self.assertEqual(
            effective["runtime"]["roles"]["implementation"]["harness"],
            "hermes-kanban")
        self.assertNotIn("harness",
                         effective["runtime"]["roles"]["review"],
                         "an absent override gains no effective default")

    def test_unsupported_role_harness_override_fails(self):
        def mutate(raw):
            raw["runtime"]["roles"]["implementation"]["harness"] = \
                "codex-cli"
        problems = problems_of(mutate)
        self.assertIn("runtime.roles.implementation.harness",
                      paths(problems))
        self.assertTrue(any("supported" in p["message"]
                            for p in problems))

    def test_null_role_harness_override_fails(self):
        def mutate(raw):
            raw["runtime"]["roles"]["review"]["harness"] = None
        self.assertIn("runtime.roles.review.harness",
                      paths(problems_of(mutate)))

    def test_preflight_rejects_unvalidated_optional_role_harness(self):
        effective = schema.load_manifest_file(MANIFEST)
        effective["runtime"]["roles"]["triage"] = {
            "model": "openai-codex/gpt-6-luna",
            "harness": "codex-cli",
        }
        readings = {
            "tools": {"git": "/git", "hermes": "/hermes"},
            "models": {"openai-codex": {"authenticated": True,
                                        "available": None}},
            "skills": {"issue-resolver": "0.19.0",
                       "issue-pr-review": "0.19.0"},
        }
        gate = dispatch_gate(effective, readings=readings)
        self.assertFalse(gate["dispatchable"])
        self.assertIn("unsupported-role-harness",
                      {blocker["code"] for blocker in gate["blockers"]})


class VerificationLimitTests(unittest.TestCase):
    """A3 — CFG05/CFG06."""

    def test_empty_acceptance_commands_rejected(self):
        def mutate(raw):
            raw["verification"]["acceptance_commands"] = []
        self.assertIn("verification.acceptance_commands",
                      paths(problems_of(mutate)))

    def test_missing_required_checks_rejected(self):
        """The empty contract fails even with no protected checks."""
        def mutate(raw):
            del raw["verification"]["required_checks"]
        problems = problems_of(mutate)
        self.assertIn("verification.required_checks", paths(problems))
        self.assertTrue(any("empty verification contract" in p["message"]
                            for p in problems))

    def test_empty_check_contexts_rejected(self):
        def mutate(raw):
            raw["verification"]["required_checks"]["contexts"] = []
        self.assertIn("verification.required_checks.contexts",
                      paths(problems_of(mutate)))

    def test_limit_defaults_applied(self):
        raw = load_valid()
        del raw["limits"]
        effective = schema.validate(raw)
        self.assertEqual(effective["limits"], {
            "active_tasks": 1,
            "implementation_attempts": 2,
            "active_worker_minutes": 60,
            "wall_hours": 24,
        })

    def test_limit_out_of_bounds_fails(self):
        def mutate(raw):
            raw["limits"]["active_worker_minutes"] = 99999
        problems = problems_of(mutate)
        self.assertIn("limits.active_worker_minutes", paths(problems))
        self.assertTrue(any("between" in p["message"] for p in problems))

    def test_zero_active_tasks_fails(self):
        def mutate(raw):
            raw["limits"]["active_tasks"] = 0
        self.assertIn("limits.active_tasks", paths(problems_of(mutate)))


class EndpointPolicyTests(unittest.TestCase):
    """A4 — CFG09."""

    def test_one_supported_preview_provider(self):
        def mutate(raw):
            raw["endpoint"]["preview"]["provider"] = "netlify"
        self.assertIn("endpoint.preview.provider",
                      paths(problems_of(mutate)))

    def test_one_supported_merge_method(self):
        def mutate(raw):
            raw["endpoint"]["merge"]["method"] = "rebase"
        self.assertIn("endpoint.merge.method",
                      paths(problems_of(mutate)))

    def test_approval_expiry_default_and_bound(self):
        raw = load_valid()
        del raw["endpoint"]["merge"]["approval_expiry_minutes"]
        effective = schema.validate(raw)
        self.assertEqual(
            effective["endpoint"]["merge"]["approval_expiry_minutes"], 60)

        def mutate(r):
            r["endpoint"]["merge"]["approval_expiry_minutes"] = 5
        self.assertIn("endpoint.merge.approval_expiry_minutes",
                      paths(problems_of(mutate)))

    def test_smoke_age_default_and_bound(self):
        effective = schema.load_manifest_file(MANIFEST)
        self.assertEqual(
            effective["endpoint"]["merge"]["max_smoke_age_minutes"], 10)

        def mutate(r):
            r["endpoint"]["merge"]["max_smoke_age_minutes"] = 45
        self.assertIn("endpoint.merge.max_smoke_age_minutes",
                      paths(problems_of(mutate)))

    def test_required_capabilities_stay_disabled(self):
        effective = schema.load_manifest_file(MANIFEST)
        for cap in schema.REQUIRED_DISABLED:
            self.assertIn(cap, effective["endpoint"]["disabled"])

    def test_dropping_a_disabled_capability_fails(self):
        def mutate(raw):
            raw["endpoint"]["disabled"] = ["production_deploy"]
        problems = problems_of(mutate)
        self.assertIn("endpoint.disabled", paths(problems))
        self.assertTrue(any("cannot be" in p["message"] or
                            "must keep" in p["message"]
                            for p in problems))

    def test_worker_cannot_enable_production(self):
        """Worker-input escape hatches are unknown fields — hard fail."""
        for key in ("production_deploy", "allow_production",
                    "autonomous_merge", "enable_autonomous_merge"):
            def mutate(raw, k=key):
                raw["endpoint"][k] = True
            self.assertIn(f"endpoint.{key}",
                          paths(problems_of(mutate)), key)

    def test_production_preview_environment_rejected(self):
        def mutate(raw):
            raw["endpoint"]["preview"]["environment"] = "production"
        self.assertIn("endpoint.preview.environment",
                      paths(problems_of(mutate)))

    def test_approval_channels_absent_unless_manifest_sets_it(self):
        """The key is carried only when the manifest names it — every
        reader defaults to ["telegram"], and an unset key keeps the
        effective/policy digests of pre-channel manifests stable."""
        effective = schema.load_manifest_file(MANIFEST)
        self.assertNotIn("approval_channels",
                         effective["endpoint"]["merge"])

    def test_approval_channels_operator_cli(self):
        raw = load_valid()
        raw["endpoint"]["merge"]["approval_channels"] = [
            "operator-cli"]
        effective = schema.validate(raw)
        self.assertEqual(
            effective["endpoint"]["merge"]["approval_channels"],
            ["operator-cli"])

    def test_approval_channels_unknown_member_rejected(self):
        def mutate(raw):
            raw["endpoint"]["merge"]["approval_channels"] = [
                "telegram", "sms"]
        self.assertIn("endpoint.merge.approval_channels[1]",
                      paths(problems_of(mutate)))

    def test_approval_channels_empty_rejected(self):
        def mutate(raw):
            raw["endpoint"]["merge"]["approval_channels"] = []
        problems = problems_of(mutate)
        self.assertTrue(any(
            p["path"].startswith("endpoint.merge.approval_channels")
            for p in problems))


class PreviewBuildTests(unittest.TestCase):
    """``endpoint.preview.build`` — required for github-pages, allowed
    for any provider, digest-absent when unset."""

    @staticmethod
    def _build(commands=None, output_dir="dist", base_env="SITE_BASE"):
        return {"commands": commands if commands is not None else
                ["npm ci", "npm run build"],
                "output_dir": output_dir, "base_env": base_env}

    def test_github_pages_provider_with_build(self):
        raw = load_valid()
        preview = raw["endpoint"]["preview"]
        preview["provider"] = "github-pages"
        preview["visibility"] = "public"
        preview["build"] = self._build()
        effective = schema.validate(raw)
        self.assertEqual(
            effective["endpoint"]["preview"]["build"],
            {"commands": ["npm ci", "npm run build"],
             "output_dir": "dist", "base_env": "SITE_BASE"})

    def test_github_pages_requires_build(self):
        def mutate(raw):
            raw["endpoint"]["preview"]["provider"] = "github-pages"
        self.assertIn("endpoint.preview.build",
                      paths(problems_of(mutate)))

    def test_build_allowed_for_other_providers(self):
        raw = load_valid()
        raw["endpoint"]["preview"]["build"] = self._build()
        effective = schema.validate(raw)
        self.assertEqual(
            effective["endpoint"]["preview"]["provider"], "vercel")
        self.assertIn("build", effective["endpoint"]["preview"])

    def test_build_absent_from_effective_when_unset(self):
        """Same digest-stability rule as approval_channels — the key
        rides the effective config only when the manifest names it."""
        effective = schema.load_manifest_file(MANIFEST)
        self.assertNotIn("build", effective["endpoint"]["preview"])

    def test_build_unknown_key_rejected(self):
        def mutate(raw):
            raw["endpoint"]["preview"]["build"] = {
                **self._build(), "shell": True}
        self.assertIn("endpoint.preview.build.shell",
                      paths(problems_of(mutate)))

    def test_build_commands_empty_rejected(self):
        def mutate(raw):
            raw["endpoint"]["preview"]["build"] = self._build(
                commands=[])
        problems = problems_of(mutate)
        self.assertTrue(any(
            p["path"].startswith("endpoint.preview.build.commands")
            for p in problems))

    def test_build_command_items_nonempty(self):
        def mutate(raw):
            raw["endpoint"]["preview"]["build"] = self._build(
                commands=["npm ci", " "])
        self.assertIn("endpoint.preview.build.commands[1]",
                      paths(problems_of(mutate)))

    def test_build_output_dir_escape_rejected(self):
        for bad in ("../dist", "/abs/dist", "a/../b"):
            def mutate(raw, bad=bad):
                raw["endpoint"]["preview"]["build"] = self._build(
                    output_dir=bad)
            self.assertIn("endpoint.preview.build.output_dir",
                          paths(problems_of(mutate)), bad)

    def test_build_base_env_shape_rejected(self):
        for bad in ("site_base", "1SITE", "SITE-BASE"):
            def mutate(raw, bad=bad):
                raw["endpoint"]["preview"]["build"] = self._build(
                    base_env=bad)
            self.assertIn("endpoint.preview.build.base_env",
                          paths(problems_of(mutate)), bad)

    def test_yaml_nested_map_inline_list(self):
        """The restricted parser carries the nested ``build`` map and
        its inline ``commands`` list end to end."""
        text = MANIFEST.read_text().replace(
            "provider: vercel", "provider: github-pages").replace(
            "    smoke:",
            "    build:\n"
            "      commands: [\"npm ci\", \"npm run build\"]\n"
            "      output_dir: dist\n"
            "      base_env: SITE_BASE\n"
            "    smoke:", 1)
        effective = schema.load_manifest(text)
        build = effective["endpoint"]["preview"]["build"]
        self.assertEqual(build["commands"],
                         ["npm ci", "npm run build"])
        self.assertEqual(build["base_env"], "SITE_BASE")


class RetentionSecretTests(unittest.TestCase):
    """A5 — CFG07/CFG08."""

    def test_retention_defaults(self):
        raw = load_valid()
        del raw["evidence"]["worker_log_retention_days"]
        del raw["evidence"]["audit_retention_days"]
        effective = schema.validate(raw)
        self.assertEqual(
            effective["evidence"]["worker_log_retention_days"], 7)
        self.assertEqual(effective["evidence"]["audit_retention_days"], 30)

    def test_retention_floors_cannot_weaken(self):
        """7-day worker logs / 30-day audit are floors, not suggestions."""
        def mutate(raw):
            raw["evidence"]["worker_log_retention_days"] = 3
            raw["evidence"]["audit_retention_days"] = 14
        problems = problems_of(mutate)
        self.assertIn("evidence.worker_log_retention_days",
                      paths(problems))
        self.assertIn("evidence.audit_retention_days", paths(problems))

    def test_tombstones_must_survive_until_removal(self):
        def mutate(raw):
            raw["evidence"]["tombstones"][
                "retain_until_registration_removal"] = False
        self.assertIn(
            "evidence.tombstones.retain_until_registration_removal",
            paths(problems_of(mutate)))

    def test_required_redactions_cannot_shrink(self):
        def mutate(raw):
            raw["evidence"]["export"]["redact"] = ["tokens"]
        self.assertIn("evidence.export.redact",
                      paths(problems_of(mutate)))

    def test_approved_secret_references_accepted(self):
        raw = load_valid()
        for ref in ("env:SOME_VAR", "hermes-secrets:kit/token",
                    "bw:item-id-1", "op:vault/item/field",
                    "vault:secret/data/key"):
            raw["secrets"]["k_" + ref.split(":")[0]] = ref
        self.assertIsInstance(schema.validate(raw), dict)

    def test_literal_secret_canaries_fail(self):
        """Built programmatically — no real-looking token is committed."""
        canaries = [
            "ghp_" + "a" * 36,
            "sk-" + "b" * 24,
            "AKIA" + "C" * 16,
            "-----BEGIN" + " RSA PRIVATE KEY-----",
            "f" * 64,                       # raw hex blob
            "QUJD" * 16 + "==",             # long base64 blob
        ]
        for canary in canaries:
            def mutate(raw, value=canary):
                raw["secrets"]["leaked"] = value
            problems = problems_of(mutate)
            self.assertIn("secrets.leaked", paths(problems), canary[:12])
            self.assertTrue(
                any("literal secret" in p["message"] for p in problems),
                f"canary {canary[:16]}… must be named a literal secret")

    def test_non_reference_secret_fails(self):
        def mutate(raw):
            raw["secrets"]["token"] = "not-a-secret-ref"
        problems = problems_of(mutate)
        self.assertIn("secrets.token", paths(problems))
        self.assertTrue(any("approved secret-storage" in p["message"]
                            for p in problems))


class ParserContractTests(unittest.TestCase):
    """The restricted-YAML subset itself is part of the contract."""

    def test_unsupported_syntax_raises_not_misparses(self):
        for bad in ("a: &anchor 1\nb: *anchor\n",
                    "a: |\n  multiline\n  scalar\n",
                    "a: {b: 1}\n",
                    "- key: value\n"):
            with self.assertRaises(yamlmini.ParseError, msg=bad):
                yamlmini.load(bad)

    def test_comments_and_inline_lists(self):
        data = yamlmini.load(
            "# comment\na: 1 # trailing\nb: [x, y]\nc: 'it''s'\n")
        self.assertEqual(data, {"a": 1, "b": ["x", "y"], "c": "it's"})


class TestGuardConfigTests(unittest.TestCase):
    """#79 — the optional verification.test_guard group."""

    def _declare(self, guard):
        raw = load_valid()
        raw["verification"]["test_guard"] = guard
        return raw

    def test_declared_keys_are_carried_into_the_effective_config(self):
        guard = {"test_globs": ["checks/**/*.py"],
                 "support_globs": ["checks/**/fixtures.py"],
                 "skip_patterns": [r"\bpending\("],
                 "assertion_patterns": [r"\bverify\("],
                 "definition_patterns": [r"\bscenario\("]}
        effective = schema.validate(self._declare(guard))
        self.assertEqual(effective["verification"]["test_guard"], guard)

    def test_every_key_is_optional(self):
        effective = schema.validate(self._declare(
            {"test_globs": ["checks/**/*.py"]}))
        self.assertEqual(effective["verification"]["test_guard"],
                         {"test_globs": ["checks/**/*.py"]})

    def test_unknown_sub_key_rejected(self):
        def mutate(raw):
            raw["verification"]["test_guard"] = {"globs": ["a/**"]}
        self.assertIn("verification.test_guard.globs",
                      paths(problems_of(mutate)))

    def test_bad_regex_rejected(self):
        def mutate(raw):
            raw["verification"]["test_guard"] = {
                "skip_patterns": ["(" + "unclosed"]}
        problems = problems_of(mutate)
        self.assertIn("verification.test_guard.skip_patterns[0]",
                      paths(problems))
        self.assertTrue(any("regular expression" in p["message"]
                            for p in problems))

    def test_bad_glob_rejected(self):
        def mutate(raw):
            raw["verification"]["test_guard"] = {
                "test_globs": ["tests/[ab].py"]}
        self.assertIn("verification.test_guard.test_globs[0]",
                      paths(problems_of(mutate)))

    def test_support_globs_are_linted_as_globs(self):
        """support_globs takes the glob syntax, not regexes: a glob is
        accepted and a character class rejected."""
        effective = schema.validate(self._declare(
            {"support_globs": ["**/__init__.py"]}))
        self.assertEqual(effective["verification"]["test_guard"],
                         {"support_globs": ["**/__init__.py"]})

        def mutate(raw):
            raw["verification"]["test_guard"] = {
                "support_globs": ["tests/[ab].py"]}
        problems = problems_of(mutate)
        self.assertIn("verification.test_guard.support_globs[0]",
                      paths(problems))
        self.assertFalse(any("regular expression" in p["message"]
                             for p in problems))

    def test_bad_definition_regex_rejected(self):
        def mutate(raw):
            raw["verification"]["test_guard"] = {
                "definition_patterns": ["(" + "unclosed"]}
        self.assertIn("verification.test_guard.definition_patterns[0]",
                      paths(problems_of(mutate)))

    def test_empty_list_rejected(self):
        def mutate(raw):
            raw["verification"]["test_guard"] = {"assertion_patterns": []}
        self.assertIn("verification.test_guard.assertion_patterns",
                      paths(problems_of(mutate)))

    def test_non_string_item_rejected(self):
        def mutate(raw):
            raw["verification"]["test_guard"] = {"test_globs": [3]}
        self.assertIn("verification.test_guard.test_globs[0]",
                      paths(problems_of(mutate)))

    def test_non_mapping_rejected(self):
        def mutate(raw):
            raw["verification"]["test_guard"] = ["tests/**"]
        self.assertIn("verification.test_guard",
                      paths(problems_of(mutate)))

    def test_omitting_it_keeps_the_digests(self):
        """A manifest without test_guard digests exactly as before #79:
        these are main's values for the reference manifest, whose only
        #79 change is the added "Test guard" context."""
        raw = load_valid()
        raw["verification"]["required_checks"]["contexts"] = [
            "Code Quality & Build", "Security Scan"]
        effective = schema.validate(raw)
        self.assertNotIn("test_guard", effective["verification"])
        self.assertEqual(
            schema.effective_digest(effective),
            "471800e23c5595c818afde9d59d627dc6800fba44ca6444430d072303"
            "433a372")
        self.assertEqual(
            schema.policy_digest(effective),
            "a3808f62b97d652152c437a250e8ef5f71159c3de1d4ee4244e23922"
            "395ba410")

    def test_declaring_it_changes_the_policy_digest(self):
        plain = schema.load_manifest_file(MANIFEST)
        guarded = schema.validate(self._declare(
            {"test_globs": ["tests/**"]}))
        self.assertNotEqual(schema.policy_digest(plain),
                            schema.policy_digest(guarded))

    def test_reference_example_validates_and_matches_the_defaults(self):
        """The commented example in the reference manifest is valid and
        names the guard's built-in patterns."""
        lines = MANIFEST.read_text(encoding="utf-8").splitlines()
        start = lines.index("#   test_guard:")
        block = [line[len("#   "):] for line in lines[start:start + 6]]
        guard = yamlmini.load("\n".join(block) + "\n")["test_guard"]
        effective = schema.validate(self._declare(guard))
        declared = effective["verification"]["test_guard"]
        self.assertEqual(tuple(declared["skip_patterns"]),
                         testguard.DEFAULT_SKIP_PATTERNS)
        self.assertEqual(tuple(declared["assertion_patterns"]),
                         testguard.DEFAULT_ASSERTION_PATTERNS)
        self.assertEqual(tuple(declared["definition_patterns"]),
                         testguard.DEFAULT_DEFINITION_PATTERNS)
        self.assertEqual(tuple(declared["support_globs"]),
                         testguard.DEFAULT_SUPPORT_GLOBS)
        self.assertLessEqual(set(declared["test_globs"]),
                             set(testguard.DEFAULT_TEST_GLOBS))


class ClaimConfigTests(unittest.TestCase):
    """``endpoint.claim`` (#83) — the claim label name and the status
    comment switch; digest-absent when unset."""

    def test_claim_absent_from_effective_when_unset(self):
        effective = schema.load_manifest_file(MANIFEST)
        self.assertNotIn("claim", effective["endpoint"])
        self.assertEqual(schema.claim_settings(effective),
                         {"label": "agent:working", "status_comment": True})

    def test_claim_declared(self):
        raw = load_valid()
        raw["endpoint"]["claim"] = {"label": "factory:busy",
                                    "status_comment": False}
        effective = schema.validate(raw)
        self.assertEqual(effective["endpoint"]["claim"],
                         {"label": "factory:busy", "status_comment": False})
        self.assertEqual(schema.claim_settings(effective)["label"],
                         "factory:busy")
        self.assertNotEqual(
            schema.effective_digest(effective),
            schema.effective_digest(schema.load_manifest_file(MANIFEST)))

    def test_claim_defaults_fill_a_partial_group(self):
        raw = load_valid()
        raw["endpoint"]["claim"] = {"status_comment": False}
        effective = schema.validate(raw)
        self.assertEqual(effective["endpoint"]["claim"],
                         {"label": "agent:working", "status_comment": False})

    def test_claim_label_shape(self):
        for label in ("", " agent", "agent ", "-agent", "a" * 51,
                      "agent;rm", 7):
            with self.subTest(label=label):
                def mutate(raw, label=label):
                    raw["endpoint"]["claim"] = {"label": label}
                self.assertIn("endpoint.claim.label",
                              paths(problems_of(mutate)))

    def test_status_comment_must_be_bool(self):
        def mutate(raw):
            raw["endpoint"]["claim"] = {"status_comment": "no"}
        self.assertIn("endpoint.claim.status_comment",
                      paths(problems_of(mutate)))

    def test_claim_unknown_key_rejected(self):
        def mutate(raw):
            raw["endpoint"]["claim"] = {"label": "agent:working",
                                        "color": "red"}
        self.assertIn("endpoint.claim.color", paths(problems_of(mutate)))

    def test_claim_label_not_the_opt_in_label(self):
        def mutate(raw):
            raw["endpoint"]["claim"] = {"label": "Factory-Kit"}
        self.assertIn("endpoint.claim.label", paths(problems_of(mutate)))

    def test_claim_label_not_a_triage_label(self):
        def mutate(raw):
            raw["endpoint"]["claim"] = {"label": "Triage:Needs-Human"}
        self.assertIn("endpoint.claim.label", paths(problems_of(mutate)))

    def test_triage_label_not_the_default_claim_label(self):
        def mutate(raw):
            raw["factory_kit"] = 2
            raw["flow"] = {"stages": {"triage": {
                "labels": {"needs-human": "agent:working"}}}}
        self.assertIn("endpoint.claim.label", paths(problems_of(mutate)))


OWN = ROOT / ".factory-kit.yml"

REVIEW = {
    "path_rules": {
        "db-parameterized": {"paths": ["src/db/**"],
                             "rule": "Queries must be parameterized."},
    },
    "security_notes": ["src/app/api/webhooks/ is internet-facing."],
}


def with_review(review):
    def mutate(raw):
        raw["review"] = review
    return mutate


def review_example_text():
    """The commented ``review:`` block of the reference manifest,
    uncommented."""
    lines = MANIFEST.read_text(encoding="utf-8").splitlines()
    start = lines.index("# review:")
    block = []
    for line in lines[start:]:
        if line != "# review:" and not line.startswith("#   "):
            break
        block.append(line[2:])
    return "\n".join(block) + "\n"


class ReviewPolicyTests(unittest.TestCase):
    """#85 — the optional ``review`` group: path rules and security
    notes, schema-validated with dotted-path errors."""

    def test_valid_review_lands_in_effective(self):
        raw = load_valid()
        raw["review"] = copy.deepcopy(REVIEW)
        effective = schema.validate(raw)
        self.assertEqual(effective["review"], REVIEW)

    def test_review_absent_keeps_digests(self):
        """P5: a manifest without ``review`` digests as before — the
        effective map carries no ``review`` key at all."""
        effective = schema.load_manifest_file(MANIFEST)
        self.assertNotIn("review", effective)
        raw = load_valid()
        raw["review"] = {}
        self.assertEqual(
            schema.policy_digest(schema.validate(raw)),
            schema.policy_digest(effective))

    def test_review_present_changes_policy_digest(self):
        base = schema.load_manifest_file(MANIFEST)
        raw = load_valid()
        raw["review"] = copy.deepcopy(REVIEW)
        declared = schema.validate(raw)
        self.assertNotEqual(schema.policy_digest(declared),
                            schema.policy_digest(base))
        raw["review"]["path_rules"]["db-parameterized"]["rule"] = "Other."
        self.assertNotEqual(schema.policy_digest(schema.validate(raw)),
                            schema.policy_digest(declared))

    def test_empty_rules_and_notes_are_valid(self):
        effective = schema.validate(
            {**load_valid(), "review": {"path_rules": {},
                                        "security_notes": []}})
        self.assertEqual(effective["review"],
                         {"path_rules": {}, "security_notes": []})

    def test_invalid_glob_named(self):
        review = copy.deepcopy(REVIEW)
        review["path_rules"]["db-parameterized"]["paths"] = [
            "src/db/**", "src/[ab]/*.py"]
        problems = problems_of(with_review(review))
        self.assertEqual(
            [p for p in problems
             if p["path"] == "review.path_rules.db-parameterized.paths[1]"],
            [{"path": "review.path_rules.db-parameterized.paths[1]",
              "message": "invalid glob 'src/[ab]/*.py': '[' is not "
                         "supported (character classes): a glob takes "
                         "*, ? and **"}])

    def test_empty_and_missing_paths_rejected(self):
        for spec in ({"paths": [], "rule": "r"}, {"rule": "r"}):
            with self.subTest(spec=spec):
                problems = problems_of(with_review(
                    {"path_rules": {"db": spec}}))
                self.assertEqual(paths(problems),
                                 {"review.path_rules.db.paths"})

    def test_empty_and_missing_rule_rejected(self):
        for spec in ({"paths": ["a/**"], "rule": "  "},
                     {"paths": ["a/**"]}):
            with self.subTest(spec=spec):
                problems = problems_of(with_review(
                    {"path_rules": {"db": spec}}))
                self.assertEqual(paths(problems),
                                 {"review.path_rules.db.rule"})

    def test_unknown_key_under_rule_rejected(self):
        problems = problems_of(with_review({"path_rules": {"db": {
            "paths": ["a/**"], "rule": "r", "severity": "major"}}}))
        self.assertEqual(paths(problems),
                         {"review.path_rules.db.severity"})

    def test_bad_rule_id_and_shape_rejected(self):
        problems = problems_of(with_review({"path_rules": {
            "DB": {"paths": ["a/**"], "rule": "r"}, "ok": "text"}}))
        self.assertEqual(paths(problems),
                         {"review.path_rules.DB", "review.path_rules.ok"})
        self.assertIn("review.path_rules", paths(problems_of(
            with_review({"path_rules": ["a/**"]}))))

    def test_unknown_review_key_rejected(self):
        """``review.confidence_threshold`` is IDD's, never the
        manifest's."""
        problems = problems_of(with_review(
            {"confidence_threshold": 80}))
        self.assertEqual(paths(problems),
                         {"review.confidence_threshold"})

    def test_bad_security_notes_rejected(self):
        problems = problems_of(with_review(
            {"security_notes": ["ok", 3, ""]}))
        self.assertEqual(paths(problems),
                         {"review.security_notes[1]",
                          "review.security_notes[2]"})
        self.assertEqual(paths(problems_of(with_review(
            {"security_notes": "one note"}))),
                         {"review.security_notes"})

    def test_null_sub_keys_rejected(self):
        """A bare ``path_rules:`` or ``security_notes:`` line is a named
        error, not a crash."""
        self.assertEqual(paths(problems_of(with_review(
            {"path_rules": None}))), {"review.path_rules"})
        self.assertEqual(paths(problems_of(with_review(
            {"security_notes": None}))), {"review.security_notes"})

    def test_non_mapping_review_rejected(self):
        self.assertEqual(paths(problems_of(with_review(["x"]))),
                         {"review"})

    def test_reference_example_validates(self):
        """AC4: the commented example in the reference manifest is a
        valid review group."""
        text = MANIFEST.read_text(encoding="utf-8") + review_example_text()
        effective = schema.load_manifest(text)
        self.assertEqual(sorted(effective["review"]["path_rules"]),
                         ["auth-no-token-logs", "db-parameterized"])
        self.assertEqual(len(effective["review"]["security_notes"]), 2)

    def test_own_manifest_rules_cover_sensitive_packages(self):
        """AC3: this repo's manifest declares path rules for intake,
        approval, merge and notifications, and security notes."""
        review = schema.load_manifest_file(OWN)["review"]
        globs = {g for spec in review["path_rules"].values()
                 for g in spec["paths"]}
        for package in ("intake", "approval", "merge", "notifications"):
            self.assertIn(f"factory_kit/{package}/**", globs)
            self.assertTrue((ROOT / "factory_kit" / package).is_dir())
        self.assertTrue(review["security_notes"])



#: The publication group as an operator would declare it (#144).
PUBLICATION_BLOCK = ("\npublication:\n"
                     "  github_login: factory-bot\n"
                     "  token: \"env:FACTORY_KIT_PUBLICATION_TOKEN\"\n")

#: The reference manifest's digests, computed on the base branch before
#: the publication group existed (#144 AC2). A manifest without the group
#: must keep both byte-identical.
REFERENCE_EFFECTIVE_DIGEST = (
    "8776478710e8d991df524467a2d783c3ee5a596984ba4ca5630c6204860f5dc0")
REFERENCE_POLICY_DIGEST = (
    "ca4ecfbc3acfa7a4543198a00970f02b38b26d0cdc11fd1e0dc9bc2f587c25c2")


def publication_raw(**publication):
    """The reference manifest with a ``publication`` group; keyword
    arguments replace or (as None) drop its keys."""
    raw = yamlmini.load(MANIFEST.read_text(encoding="utf-8")
                        + PUBLICATION_BLOCK)
    for key, value in publication.items():
        if value is None:
            raw["publication"].pop(key, None)
        else:
            raw["publication"][key] = value
    return raw


def publication_problems(**publication):
    with unittest.TestCase().assertRaises(schema.ConfigError) as ctx:
        schema.validate(publication_raw(**publication))
    return ctx.exception.problems


class PublicationIdentityTests(unittest.TestCase):
    """#144/#146: an optional publication identity, distinct from every
    operator, supplied through an approved secret reference."""

    def test_declared_identity_validates_into_the_effective_config(self):
        """#144 AC1: the group declares a login and a secret reference."""
        effective = schema.validate(publication_raw())
        self.assertEqual(effective["publication"], {
            "github_login": "factory-bot",
            "token": "env:FACTORY_KIT_PUBLICATION_TOKEN"})
        self.assertEqual(schema.publication_identity(effective),
                         effective["publication"])

    def test_absent_group_keeps_the_reference_digests(self):
        """#144 AC2: the base branch's digests, byte for byte."""
        effective = schema.load_manifest_file(MANIFEST)
        self.assertNotIn("publication", effective)
        self.assertIsNone(schema.publication_identity(effective))
        self.assertEqual(schema.effective_digest(effective),
                         REFERENCE_EFFECTIVE_DIGEST)
        self.assertEqual(schema.policy_digest(effective),
                         REFERENCE_POLICY_DIGEST)

    def test_declaring_the_group_rekeys_both_digests(self):
        declared = schema.validate(publication_raw())
        self.assertNotEqual(schema.effective_digest(declared),
                            REFERENCE_EFFECTIVE_DIGEST)
        self.assertNotEqual(schema.policy_digest(declared),
                            REFERENCE_POLICY_DIGEST)

    def test_an_operator_login_is_refused_in_any_case(self):
        """The one overlap check (#144, #146): the publication login may
        not be an operator, compared casefolded."""
        for login in ("luongnv89", "LuongNV89", "LUONGNV89"):
            with self.subTest(login=login):
                problems = publication_problems(github_login=login)
                self.assertEqual(paths(problems),
                                 {"publication.github_login"})
                self.assertIn("must not be an operator",
                              problems[0]["message"])

    def test_a_literal_token_is_refused(self):
        canary = "ghp_" + "A" * 36
        problems = publication_problems(token=canary)
        self.assertEqual(paths(problems), {"publication.token"})
        self.assertIn("literal secret rejected", problems[0]["message"])
        self.assertNotIn(canary, problems[0]["message"])

    def test_a_token_that_is_not_an_approved_reference_is_refused(self):
        for token in ("plain-text", "file:/etc/token", ["env:X"]):
            with self.subTest(token=token):
                self.assertEqual(
                    paths(publication_problems(token=token)),
                    {"publication.token"})

    def test_every_approved_scheme_validates(self):
        for scheme in schema.SECRET_REF_SCHEMES:
            with self.subTest(scheme=scheme):
                effective = schema.validate(
                    publication_raw(token=f"{scheme}:factory/pub-token"))
                self.assertEqual(effective["publication"]["token"],
                                 f"{scheme}:factory/pub-token")

    def test_gh_ambient_token_names_are_refused(self):
        """A ref naming gh's own variable would hand the operator's gh
        calls the publication token."""
        for name in schema.RESERVED_TOKEN_ENV:
            with self.subTest(name=name):
                problems = publication_problems(token=f"env:{name}")
                self.assertEqual(paths(problems), {"publication.token"})
                self.assertIn("dedicated variable", problems[0]["message"])

    def test_missing_and_unknown_keys_are_refused(self):
        self.assertEqual(paths(publication_problems(github_login=None)),
                         {"publication.github_login"})
        self.assertEqual(paths(publication_problems(token=None)),
                         {"publication.token"})
        self.assertEqual(paths(publication_problems(scopes=["repo"])),
                         {"publication.scopes"})

    def test_a_malformed_login_is_refused(self):
        for login in ("-bot", "bot_name", "a" * 40, "bot name", ""):
            with self.subTest(login=login):
                self.assertEqual(
                    paths(publication_problems(github_login=login)),
                    {"publication.github_login"})

    def test_a_github_app_login_validates(self):
        """#156 AC3: an App installation token's ``<slug>[bot]`` login."""
        for login in ("factory-kit[bot]", "Factory-Kit[bot]",
                      "a" * 34 + "[bot]", "x[BOT]"):
            with self.subTest(login=login):
                effective = schema.validate(
                    publication_raw(github_login=login))
                self.assertEqual(
                    schema.publication_identity(effective)["github_login"],
                    login)

    def test_a_malformed_app_login_is_refused(self):
        for login in ("[bot]", "a[b]", "x[bot][bot]", "a" * 35 + "[bot]",
                      "Factory Kit[bot]", "-kit[bot]", "kit_x[bot]",
                      "kit[bot]\n", "[bot]kit"):
            with self.subTest(login=login):
                problems = publication_problems(github_login=login)
                self.assertEqual(paths(problems),
                                 {"publication.github_login"})

    def test_an_app_login_is_publication_authorized(self):
        declared = schema.validate(
            publication_raw(github_login="factory-kit[bot]"))
        for actor, expected in (("factory-kit[bot]", True),
                                ("Factory-Kit[BOT]", True),
                                ("factory-kit", False),
                                ("app/factory-kit", False),
                                ("other-kit[bot]", False),
                                ("factory-bot", False)):
            with self.subTest(actor=actor):
                self.assertIs(schema.is_publication_authorized(
                    declared, github_actor=actor), expected)
        self.assertEqual(schema.factory_actors(declared),
                         ("factory-kit[bot]",))

    def test_publication_authorization_truth_table(self):
        """#144 AC3: a separate deny-by-default check."""
        declared = schema.validate(publication_raw())
        absent = schema.load_manifest_file(MANIFEST)
        opted_out = copy.deepcopy(declared)
        opted_out["authorization"]["execution_opt_in"] = False
        cases = (
            (declared, "factory-bot", True),
            (declared, "Factory-Bot", True),
            (declared, "luongnv89", False),
            (declared, "", False),
            (declared, None, False),
            (opted_out, "factory-bot", False),
            (absent, "factory-bot", False),
            (absent, "luongnv89", False),
            (None, "factory-bot", False),
        )
        for effective, actor, expected in cases:
            with self.subTest(actor=actor, declared=bool(
                    (effective or {}).get("publication"))):
                self.assertIs(schema.is_publication_authorized(
                    effective, github_actor=actor), expected)

    def test_execution_authorization_is_unchanged_and_denies_the_bot(self):
        declared = schema.validate(publication_raw())
        self.assertTrue(schema.is_execution_authorized(
            declared, github_actor="luongnv89"))
        self.assertFalse(schema.is_execution_authorized(
            declared, github_actor="factory-bot"))

    def test_factory_actors_is_the_declared_login_or_nothing(self):
        """#146: the intake guard's factory actors."""
        self.assertEqual(
            schema.factory_actors(schema.validate(publication_raw())),
            ("factory-bot",))
        self.assertEqual(
            schema.factory_actors(schema.load_manifest_file(MANIFEST)), ())

    def test_github_review_channel_needs_a_publication_identity(self):
        """#147 AC3: the channel validates only beside a declared
        publication identity; the error names the channel entry."""
        raw = load_valid()
        raw["endpoint"]["merge"]["approval_channels"] = [
            "operator-cli", "github-review"]
        with self.assertRaises(schema.ConfigError) as ctx:
            schema.validate(raw)
        problems = ctx.exception.problems
        self.assertEqual(paths(problems),
                         {"endpoint.merge.approval_channels[1]"})
        self.assertIn("publication", problems[0]["message"])

        declared = publication_raw()
        declared["endpoint"]["merge"]["approval_channels"] = [
            "github-review"]
        effective = schema.validate(declared)
        self.assertEqual(
            effective["endpoint"]["merge"]["approval_channels"],
            ["github-review"])

    def test_adding_the_channel_keeps_unlisted_manifests_digests(self):
        """#147: a manifest that does not list the new channel keeps its
        digests byte for byte."""
        self.assertIn("github-review", schema.APPROVAL_CHANNELS)
        self.assertEqual(schema.APPROVAL_CHANNELS[:1], ("telegram",))
        effective = schema.load_manifest_file(MANIFEST)
        self.assertEqual(schema.effective_digest(effective),
                         REFERENCE_EFFECTIVE_DIGEST)
        self.assertEqual(schema.policy_digest(effective),
                         REFERENCE_POLICY_DIGEST)

    def test_factory_actors_never_returns_an_operator(self):
        """The backstop behind validation: an effective config that
        somehow pairs an operator login with the group yields nothing."""
        effective = schema.validate(publication_raw())
        effective["publication"]["github_login"] = "LuongNV89"
        self.assertEqual(schema.factory_actors(effective), ())

    def test_the_addendum_lists_only_the_vercel_gap(self):
        """#156 AC5: the publication addendum's "Not covered yet" bullet
        no longer lists App tokens or the Pages push."""
        doc = (ROOT / "docs" / "decisions" / "credential-mechanism.md") \
            .read_text(encoding="utf-8")
        bullet = doc.split("- **Not covered yet.**", 1)[1] \
            .split("\n## ", 1)[0]
        self.assertIn("Vercel", bullet)
        for gap in ("[bot]", "App", "Pages", "#156"):
            self.assertNotIn(gap, bullet)

    def test_reference_example_parses_when_uncommented(self):
        """The commented example in the reference manifest is valid."""
        lines = MANIFEST.read_text(encoding="utf-8").splitlines()
        start = lines.index("# publication:")
        block = "\n".join(line[2:] for line in lines[start:start + 3])
        effective = schema.load_manifest(
            MANIFEST.read_text(encoding="utf-8") + "\n" + block + "\n")
        self.assertEqual(effective["publication"]["github_login"],
                         "factory-bot")


CLI_BLOCK = """cli:
  profile: "ops"
  state_dir: "/srv/factory-kit/ops"
  format: json
"""


def cli_problems(cli):
    return paths(problems_of(lambda r: r.update(cli=cli)))


class CliGroupTests(unittest.TestCase):
    """#175: the optional ``cli`` group holds the factorykit CLI's
    display defaults. It validates like any group, and stays out of the
    effective config so neither digest moves."""

    def test_declared_group_validates_from_manifest_text(self):
        text = MANIFEST.read_text(encoding="utf-8")
        effective = schema.load_manifest(text + "\n" + CLI_BLOCK)
        self.assertEqual(effective["factory_kit"], 1)

    def test_group_keeps_both_digests(self):
        """With and without the group, byte for byte — and both equal
        the reference values the shipped manifest is pinned to."""
        text = MANIFEST.read_text(encoding="utf-8")
        without = schema.load_manifest(text)
        declared = schema.load_manifest(text + "\n" + CLI_BLOCK)
        self.assertNotIn("cli", declared)
        self.assertEqual(schema.effective_digest(declared),
                         schema.effective_digest(without))
        self.assertEqual(schema.policy_digest(declared),
                         schema.policy_digest(without))
        self.assertEqual(schema.effective_digest(declared),
                         REFERENCE_EFFECTIVE_DIGEST)
        self.assertEqual(schema.policy_digest(declared),
                         REFERENCE_POLICY_DIGEST)

    def test_each_key_is_optional(self):
        for cli in ({}, {"profile": "ops"}, {"state_dir": "/srv/fk"},
                    {"format": "text"}, {"format": "json"}):
            raw = load_valid()
            raw["cli"] = cli
            self.assertEqual(schema.validate(raw)["factory_kit"], 1)

    def test_format_outside_text_json_rejected(self):
        self.assertEqual(cli_problems({"format": "xml"}), {"cli.format"})
        self.assertEqual(cli_problems({"format": "JSON"}), {"cli.format"})

    def test_unknown_cli_key_rejected(self):
        self.assertEqual(cli_problems({"color": False}), {"cli.color"})

    def test_wrong_types_rejected(self):
        self.assertEqual(cli_problems({"profile": 3}), {"cli.profile"})
        self.assertEqual(cli_problems({"state_dir": ""}),
                         {"cli.state_dir"})
        self.assertEqual(cli_problems({"format": True}), {"cli.format"})

    def test_group_must_be_a_mapping(self):
        self.assertEqual(cli_problems("json"), {"cli"})

    def test_unknown_field_message_lists_cli(self):
        problems = problems_of(lambda r: r.update(clii={}))
        self.assertIn("'cli'", problems[0]["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
