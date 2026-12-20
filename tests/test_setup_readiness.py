#!/usr/bin/env python3
"""Unit tests for factory_kit.setup.readiness — substantive probes (A3–A5).

Maps to issue #7 acceptance criteria:

- A3: executable capability, configured model/authentication, supported
  host/Hermes/runtime/skill versions and cancellation probes; every
  missing prerequisite is a *named* blocker and dispatch stays denied.
- A4: a competing automation-owner reading blocks activation.
- A5: the report records permissions/scopes, version set, pinned skill
  revisions, concrete verification commands and cancellation capability —
  and passes the secret-canary scan.

Issue #71 adds what the live driver refuses on at start: missing worker
profiles, approved skills a profile cannot load, an unconfigured preview
provider — and requires the Telegram adapter only when the manifest uses
Telegram. Each new blocker has a recorded-readings fixture.

Issue #145 checks a declared publication identity under its own token:
it must authenticate as the declared login and hold push, pull-request
and merge permission. Without the group the report is unchanged.

Fixture ``readings`` documents reuse the spike probe's shape
(``tests/fixtures/readiness/*.json``); the manifest comes from
``tests/fixtures/setup_repo.py``.

Run:  python3 -m unittest discover -s tests -v
  or: python3 tests/test_setup_readiness.py
"""

import contextlib
import copy
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_MOD_PATH = ROOT / "tests" / "fixtures" / "setup_repo.py"
READINESS_FIXTURES = ROOT / "tests" / "fixtures" / "readiness"

sys.path.insert(0, str(ROOT))
from factory_kit.config import schema  # noqa: E402
from factory_kit.setup import readiness  # noqa: E402

spec_fx = importlib.util.spec_from_file_location(
    "setup_repo", FIXTURE_MOD_PATH)
fx = importlib.util.module_from_spec(spec_fx)
spec_fx.loader.exec_module(fx)

EFFECTIVE = schema.load_manifest(fx.manifest_text())


def readings(name="ready"):
    return json.loads(
        (READINESS_FIXTURES / f"{name}.json").read_text())


def codes(report):
    return report["blocker_codes"]


class EvaluateFixtureTests(unittest.TestCase):
    """A3 — each missing prerequisite is a named blocker; dispatch
    remains disabled on every failing path."""

    def test_ready_allows_dispatch(self):
        report = readiness.evaluate(readings(), EFFECTIVE,
                                    project_id="R_TEST0001")
        self.assertEqual(report["verdict"], "ready")
        self.assertEqual(report["dispatch"], "allowed")
        self.assertEqual(report["blockers"], [])
        self.assertFalse(report["dispatched"])

    def test_missing_executable_blocks(self):
        r = readings()
        r["hermes"] = {"version": None,
                       "error": "hermes not found"}
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("missing-executable", codes(report))
        self.assertEqual(report["dispatch"], "denied")
        self.assertFalse(report["dispatched"])

    def test_unsupported_hermes_version_blocks(self):
        report = readiness.evaluate(readings("unsupported-version"),
                                    EFFECTIVE)
        self.assertIn("unsupported-version", codes(report))
        self.assertEqual(report["dispatch"], "denied")

    def test_capability_blockers_partition_execution_and_publication(self):
        execution = readiness.evaluate(readings("model-unavailable"),
                                       EFFECTIVE)
        self.assertIn("model-unavailable",
                      execution["capability_blockers"]["execution"])
        self.assertNotIn("model-unavailable",
                         execution["capability_blockers"]["publication"])
        publication = readiness.evaluate(readings("base-unprotected"),
                                         EFFECTIVE)
        self.assertIn("base-unprotected",
                      publication["capability_blockers"]["publication"])
        self.assertNotIn("base-unprotected",
                         publication["capability_blockers"]["execution"])
        schema_bad = dict(EFFECTIVE, factory_kit=99)
        schema_report = readiness.evaluate(readings(), schema_bad)
        self.assertIn("unsupported-version",
                      schema_report["capability_blockers"]["execution"])
        self.assertNotIn("unsupported-version",
                         schema_report["capability_blockers"]["publication"])
        for report in (execution, publication, schema_report):
            self.assertEqual(report["dispatch"], "denied")
            self.assertFalse(report["dispatched"])
            accounted = (report["capability_blockers"]["execution"] +
                         report["capability_blockers"]["publication"])
            self.assertEqual(sorted(accounted),
                             sorted(report["blocker_codes"]))

    def test_publication_identity_blockers_are_publication_only(self):
        published = with_publication(EFFECTIVE)
        pages = with_preview(EFFECTIVE, "github-pages")
        for fixture, code, effective in (
                ("publication-identity-unauthenticated",
                 "publication-identity-unauthenticated", published),
                ("publication-identity-insufficient-permission",
                 "publication-identity-insufficient-permission", published),
                ("pages-not-configured", "pages-not-configured", pages),
                ("vercel-project-unlinked", "vercel-project-unlinked",
                 EFFECTIVE)):
            with self.subTest(fixture=fixture):
                report = readiness.evaluate(readings(fixture), effective)
                self.assertIn(code, report["capability_blockers"]
                              ["publication"])
                self.assertNotIn(code, report["capability_blockers"]
                                 ["execution"])
                self.assertEqual(report["dispatch"], "denied")

    def test_missing_hermes_version_is_not_marked_pass(self):
        report = readiness.evaluate(readings(), EFFECTIVE)
        self.assertEqual(report["prerequisite_outcomes"][1]["name"],
                         "hermes-version")
        r = readings()
        r["hermes"] = {"version": None, "error": "hermes not found"}
        report = readiness.evaluate(r, EFFECTIVE)
        outcome = [o for o in report["prerequisite_outcomes"]
                   if o["name"] == "hermes-version"][0]
        self.assertEqual(outcome["status"], "blocked")
        self.assertIn("missing-executable",
                      report["capability_blockers"]["execution"])

    def test_unsupported_runtime_blocks(self):
        effective = dict(EFFECTIVE)
        effective["runtime"] = dict(EFFECTIVE["runtime"],
                                    name="external-cli-lane")
        report = readiness.evaluate(readings(), effective)
        self.assertIn("unsupported-runtime", codes(report))

    def test_unsupported_host_blocks(self):
        r = readings()
        r["host"]["os"] = "Windows"
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("unsupported-host", codes(report))

    def test_undetermined_host_blocks(self):
        """An unmeasurable host is not a supported host — readiness
        certifies only what it verified."""
        r = readings()
        del r["host"]
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("unsupported-host", codes(report))
        self.assertEqual(report["dispatch"], "denied")

    def test_unverifiable_protection_blocks(self):
        """A skipped repo-rules reading means the merge precondition was
        never verified — named blocker, not a silent pass."""
        r = readings()
        r["repo_rules"] = {"skipped": "repository unknown"}
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("base-unprotected", codes(report))
        self.assertEqual(report["dispatch"], "denied")

    def test_unavailable_model_blocks(self):
        report = readiness.evaluate(readings("model-unavailable"),
                                    EFFECTIVE)
        self.assertIn("model-unavailable", codes(report))
        self.assertEqual(report["dispatch"], "denied")

    def test_failed_auth_blocks(self):
        r = readings()
        r["model"]["provider"] = "otherprovider"
        r["model"]["auth_status"] = "not logged in"
        r["model"]["auth_providers"] = []
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("model-auth-failed", codes(report))
        self.assertEqual(report["dispatch"], "denied")

    def test_model_not_listed_blocks(self):
        r = readings()
        r["model"]["endpoint"]["models"] = ["some-other-model"]
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("model-unavailable", codes(report))

    def test_missing_kanban_interface_blocks(self):
        report = readiness.evaluate(readings("missing-interface"),
                                    EFFECTIVE)
        self.assertIn("unsupported-interface", codes(report))

    def test_inadequate_cancellation_named(self):
        r = readings()
        r["hermes"]["kanban_verbs"] = [
            v for v in r["hermes"]["kanban_verbs"]
            if v not in ("block", "reclaim")]
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("cancellation-inadequate", codes(report))
        self.assertFalse(report["cancellation"]["supported"])
        self.assertEqual(report["dispatch"], "denied")

    def test_skill_pin_mismatch_blocks(self):
        r = readings()
        r["idd"]["skills"]["issue-resolver"] = "0.9.9"
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("skill-version-mismatch", codes(report))

    def test_missing_skill_blocks(self):
        r = readings()
        r["idd"]["skills"] = {}
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("skill-version-mismatch", codes(report))

    def test_conflicting_owner_blocks_activation(self):
        report = readiness.evaluate(readings("conflicting-owner"),
                                    EFFECTIVE)
        self.assertIn("conflicting-task-owner", codes(report))
        self.assertEqual(report["dispatch"], "denied")

    def test_base_unprotected_blocks(self):
        report = readiness.evaluate(readings("base-unprotected"),
                                    EFFECTIVE)
        self.assertIn("base-unprotected", codes(report))

    def test_verification_contract_uncovered_blocks(self):
        r = readings()
        r["repo_rules"]["required_checks"] = ["Other Check"]
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("verification-contract-unmet", codes(report))

    def test_missing_transport_blocks(self):
        r = readings()
        r["transport"]["telegram_adapter"] = False
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertIn("missing-transport", codes(report))


def with_profile(effective, profile="fk-worker", roles=("implementation",)):
    eff = copy.deepcopy(effective)
    for role in roles:
        eff["runtime"]["roles"][role]["profile"] = profile
    return eff


def with_preview(effective, provider):
    eff = copy.deepcopy(effective)
    eff["endpoint"]["preview"]["provider"] = provider
    return eff


def without_telegram(effective):
    eff = copy.deepcopy(effective)
    eff["endpoint"]["merge"]["approval_channels"] = ["operator-cli"]
    eff["authorization"]["telegram_chats"] = []
    return eff


class DriverPrerequisiteTests(unittest.TestCase):
    """#71 — readiness names what the live driver refuses on at start;
    dispatch stays denied on each blocker."""

    def assertBlocked(self, report, code):
        self.assertIn(code, codes(report))
        self.assertEqual(report["verdict"], "not-ready")
        self.assertEqual(report["dispatch"], "denied")
        self.assertFalse(report["dispatched"])

    def test_missing_worker_profile_fixture_blocks(self):
        report = readiness.evaluate(readings("missing-worker-profile"),
                                    with_profile(EFFECTIVE))
        self.assertBlocked(report, "missing-worker-profile")
        blocker = next(b for b in report["blockers"]
                       if b["code"] == "missing-worker-profile")
        self.assertIn("role implementation", blocker["detail"])
        self.assertIn("fk-worker", blocker["detail"])
        self.assertTrue(blocker["remediation"])

    def test_missing_profiles_reading_fails_closed(self):
        r = readings()
        del r["profiles"]
        report = readiness.evaluate(r, with_profile(EFFECTIVE))
        self.assertBlocked(report, "missing-worker-profile")

    def test_shared_profile_reported_once_naming_roles(self):
        eff = with_profile(EFFECTIVE, roles=("implementation", "review"))
        report = readiness.evaluate(readings("missing-worker-profile"),
                                    eff)
        found = [b for b in report["blockers"]
                 if b["code"] == "missing-worker-profile"]
        self.assertEqual(len(found), 1)
        self.assertIn("implementation, review", found[0]["detail"])

    def test_no_declared_profiles_pass(self):
        report = readiness.evaluate(readings(), EFFECTIVE)
        outcome = next(o for o in report["prerequisite_outcomes"]
                       if o["name"] == "worker-profiles")
        self.assertEqual(outcome["status"], "pass")

    def test_worker_skill_unloadable_fixture_blocks(self):
        report = readiness.evaluate(readings("worker-skill-unloadable"),
                                    with_profile(EFFECTIVE))
        self.assertBlocked(report, "worker-skill-unloadable")
        blocker = next(b for b in report["blockers"]
                       if b["code"] == "worker-skill-unloadable")
        self.assertIn("issue-resolver", blocker["detail"])
        self.assertIn("dangling symlink", blocker["detail"])

    def test_unchecked_skill_in_profile_blocks(self):
        r = readings("worker-skill-unloadable")
        r["profiles"]["fk-worker"]["skills"] = {}
        report = readiness.evaluate(r, with_profile(EFFECTIVE))
        self.assertBlocked(report, "worker-skill-unloadable")

    def test_default_profile_with_loadable_skills_is_ready(self):
        r = readings()
        r["profiles"] = {"default": {
            "home": "/home/op/.hermes", "exists": True,
            "skills": {"issue-resolver": {"loadable": True,
                                          "detail": "ok"}}}}
        report = readiness.evaluate(
            r, with_profile(EFFECTIVE, "default",
                            ("implementation", "review")))
        self.assertEqual(report["verdict"], "ready", report["blockers"])

    def test_pages_not_configured_fixture_blocks(self):
        report = readiness.evaluate(readings("pages-not-configured"),
                                    with_preview(EFFECTIVE, "github-pages"))
        self.assertBlocked(report, "pages-not-configured")
        blocker = next(b for b in report["blockers"]
                       if b["code"] == "pages-not-configured")
        self.assertIn("'main'", blocker["detail"])

    def test_pages_configured_is_ready(self):
        r = readings()
        r["preview"] = {"provider": "github-pages", "pages": {
            "branch": "gh-pages", "path": "/",
            "html_url": "https://acme.github.io/finapp/"}}
        report = readiness.evaluate(r, with_preview(EFFECTIVE,
                                                    "github-pages"))
        self.assertEqual(report["verdict"], "ready", report["blockers"])

    def test_pages_error_and_missing_url_block(self):
        for pages in ({"error": "gh api failed"},
                      {"branch": "gh-pages", "path": "/",
                       "html_url": ""}):
            r = readings()
            r["preview"] = {"provider": "github-pages", "pages": pages}
            report = readiness.evaluate(
                r, with_preview(EFFECTIVE, "github-pages"))
            self.assertBlocked(report, "pages-not-configured")

    def test_vercel_project_unlinked_fixture_blocks(self):
        report = readiness.evaluate(readings("vercel-project-unlinked"),
                                    EFFECTIVE)
        self.assertBlocked(report, "vercel-project-unlinked")

    def test_missing_preview_reading_fails_closed(self):
        r = readings()
        del r["preview"]
        report = readiness.evaluate(r, EFFECTIVE)
        self.assertBlocked(report, "vercel-project-unlinked")

    def test_no_preview_declared_has_no_preview_blocker(self):
        r = readings()
        del r["preview"]
        report = readiness.evaluate(r, with_preview(EFFECTIVE, "none"))
        self.assertNotIn("vercel-project-unlinked", codes(report))
        self.assertNotIn("pages-not-configured", codes(report))
        self.assertEqual(report["verdict"], "ready", report["blockers"])

    def test_telegram_not_required_fixture_is_ready(self):
        report = readiness.evaluate(readings("telegram-not-required"),
                                    without_telegram(EFFECTIVE))
        self.assertEqual(report["verdict"], "ready", report["blockers"])
        outcome = next(o for o in report["prerequisite_outcomes"]
                       if o["name"] == "transport")
        self.assertEqual(outcome["status"], "pass")
        self.assertIn("telegram not required", outcome["detail"])

    def test_telegram_required_by_default_approval_channel(self):
        eff = copy.deepcopy(EFFECTIVE)
        eff["endpoint"]["merge"].pop("approval_channels", None)
        eff["authorization"]["telegram_chats"] = []
        self.assertTrue(readiness.telegram_required(eff))
        report = readiness.evaluate(readings("telegram-not-required"), eff)
        self.assertBlocked(report, "missing-transport")

    def test_telegram_required_by_notification_chats(self):
        eff = without_telegram(EFFECTIVE)
        eff["authorization"]["telegram_chats"] = [-100123]
        self.assertTrue(readiness.telegram_required(eff))
        report = readiness.evaluate(readings("telegram-not-required"), eff)
        self.assertBlocked(report, "missing-transport")

    def test_telegram_not_required_helper(self):
        self.assertFalse(readiness.telegram_required(
            without_telegram(EFFECTIVE)))

    def test_gateway_unsupervised_blocks_without_telegram(self):
        r = readings("telegram-not-required")
        r["hermes"]["gateway"]["supervised"] = False
        report = readiness.evaluate(r, without_telegram(EFFECTIVE))
        self.assertBlocked(report, "missing-transport")
        blocker = next(b for b in report["blockers"]
                       if b["code"] == "missing-transport")
        self.assertIn("gateway", blocker["detail"])


class DriverPrerequisiteCollectorTests(unittest.TestCase):
    """#71 — the live collectors read profile homes, skill links and the
    preview provider the way the driver does."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / ".hermes"
        self.home.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _skill(self, root, name):
        path = root / name
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text("---\nname: x\n---\n")
        return path

    def test_missing_profile_home(self):
        out = readiness._collect_profiles(with_profile(EFFECTIVE),
                                          str(self.home))
        self.assertFalse(out["fk-worker"]["exists"])
        self.assertEqual(out["fk-worker"]["home"],
                         str(self.home / "profiles" / "fk-worker"))

    def test_default_profile_maps_to_hermes_home(self):
        self._skill(self.home / "skills", "issue-resolver")
        out = readiness._collect_profiles(
            with_profile(EFFECTIVE, "default"), str(self.home))
        self.assertEqual(out["default"]["home"], str(self.home))
        self.assertTrue(out["default"]["exists"])
        self.assertEqual(out["default"]["skills"]["issue-resolver"],
                         {"loadable": True, "detail": "ok"})

    def test_dangling_symlink_not_loadable(self):
        skills = self.home / "profiles" / "fk-worker" / "skills"
        skills.mkdir(parents=True)
        os.symlink("../../skills/issue-resolver",
                   skills / "issue-resolver")
        out = readiness._collect_profiles(with_profile(EFFECTIVE),
                                          str(self.home))
        entry = out["fk-worker"]["skills"]["issue-resolver"]
        self.assertFalse(entry["loadable"])
        self.assertEqual(entry["detail"],
                         "dangling symlink -> ../../skills/issue-resolver")

    def test_category_nested_skill_loadable(self):
        skills = self.home / "profiles" / "fk-worker" / "skills"
        self._skill(skills / "idd", "issue-resolver")
        out = readiness._collect_profiles(with_profile(EFFECTIVE),
                                          str(self.home))
        self.assertTrue(
            out["fk-worker"]["skills"]["issue-resolver"]["loadable"])

    def test_absent_skill_and_missing_skill_md(self):
        skills = self.home / "profiles" / "fk-worker" / "skills"
        skills.mkdir(parents=True)
        out = readiness._collect_profiles(with_profile(EFFECTIVE),
                                          str(self.home))
        self.assertEqual(out["fk-worker"]["skills"]["issue-resolver"],
                         {"loadable": False, "detail": "not present"})
        (skills / "issue-resolver").mkdir()
        out = readiness._collect_profiles(with_profile(EFFECTIVE),
                                          str(self.home))
        self.assertEqual(out["fk-worker"]["skills"]["issue-resolver"],
                         {"loadable": False, "detail": "SKILL.md missing"})

    def test_vercel_link_present_and_absent(self):
        repo = Path(self._tmp.name) / "repo"
        repo.mkdir()
        out = readiness._collect_preview(EFFECTIVE, str(repo))
        self.assertEqual(out["vercel"], {"link": ".vercel/project.json",
                                         "project_id": False,
                                         "org_id": False})
        (repo / ".vercel").mkdir()
        (repo / ".vercel" / "project.json").write_text(json.dumps(
            {"projectId": "prj_secretish", "orgId": "team_x"}))
        out = readiness._collect_preview(EFFECTIVE, str(repo))
        self.assertTrue(out["vercel"]["project_id"])
        self.assertTrue(out["vercel"]["org_id"])
        self.assertNotIn("prj_secretish", json.dumps(out))

    def test_pages_reading(self):
        eff = with_preview(EFFECTIVE, "github-pages")
        api = {"source": {"branch": "gh-pages", "path": "/"},
               "html_url": "https://testowner.github.io/testrepo/"}
        with mock.patch.object(readiness, "_gh_json",
                               return_value=api) as gh:
            out = readiness._collect_preview(eff, None)
        gh.assert_called_once_with(
            ["api", "repos/testowner/testrepo/pages"])
        self.assertEqual(out["pages"], {
            "branch": "gh-pages", "path": "/",
            "html_url": "https://testowner.github.io/testrepo/"})
        with mock.patch.object(readiness, "_gh_json", return_value=None):
            out = readiness._collect_preview(eff, None)
        self.assertIn("error", out["pages"])

    def test_collect_readings_adds_driver_readings_with_effective(self):
        repo = Path(self._tmp.name) / "repo"
        repo.mkdir()
        stubs = {name: mock.patch.object(readiness, name,
                                         return_value={})
                 for name in ("_collect_repo", "_collect_hermes",
                              "_collect_model", "_collect_idd",
                              "_collect_credentials",
                              "_collect_repo_rules",
                              "_collect_transport")}
        for patcher in stubs.values():
            patcher.start()
            self.addCleanup(patcher.stop)
        out = readiness.collect_readings(
            hermes_home=str(self.home), effective=with_profile(EFFECTIVE),
            repo_root=str(repo))
        self.assertFalse(out["profiles"]["fk-worker"]["exists"])
        self.assertEqual(out["preview"]["provider"], "vercel")
        bare = readiness.collect_readings(hermes_home=str(self.home))
        self.assertNotIn("profiles", bare)
        self.assertNotIn("preview", bare)

    def test_run_setup_checked_live_collection_gets_effective(self):
        with mock.patch.object(readiness, "collect_readings",
                               return_value=readings()) as collect:
            report = readiness.run_setup_checked(
                project_id="R_TEST0001", effective=EFFECTIVE)
        collect.assert_called_once_with(effective=EFFECTIVE)
        self.assertEqual(report["verdict"], "ready")

    def test_no_preview_reading(self):
        self.assertEqual(
            readiness._collect_preview(with_preview(EFFECTIVE, "none"),
                                       None),
            {"provider": "none"})


class ReportContentTests(unittest.TestCase):
    """A5 — the report records versions, scopes, skill pins, commands and
    cancellation capability; canary scan is clean."""

    def test_report_records_required_fields(self):
        report = readiness.evaluate(readings(), EFFECTIVE,
                                    project_id="R_TEST0001",
                                    duration_ms=42)
        self.assertEqual(report["duration_ms"], 42)
        self.assertIn("repo", report["permissions"]["github"]["token_scopes"],
                      "credential *scopes* recorded, never values")
        self.assertEqual(
            report["version_set"]["skills"]["issue-resolver"]["pin"],
            "0.19.0")
        self.assertEqual(
            report["version_set"]["skills"]["issue-resolver"]["installed"],
            "0.19.0")
        self.assertEqual(report["recipe"]["runtime"], "hermes-kanban")
        self.assertEqual(report["recipe"]["preview"], "vercel")
        self.assertEqual(report["recipe"]["merge"], "squash")
        self.assertIn("make test", report["verification_commands"])
        self.assertTrue(report["cancellation"]["supported"])
        self.assertEqual(report["cancellation"]["required_verbs"],
                         ["block", "reclaim"])
        names = {o["name"] for o in report["prerequisite_outcomes"]}
        self.assertIn("cancellation", names)
        self.assertIn("skill-versions", names)

    def test_report_canary_scan_clean(self):
        report = readiness.evaluate(readings(), EFFECTIVE)
        self.assertEqual(report["canary_scan"], "clean")
        blob = json.dumps(report)
        self.assertNotIn("ghp_", blob)
        self.assertNotIn("TELEGRAM_BOT_TOKEN=", blob)


TOKEN = "tok-" + "p" * 24     # built here; never a real-looking token
TOKEN_VAR = "FACTORY_KIT_PUBLICATION_TOKEN"
PUBLICATION_YAML = ("publication:\n"
                    "  github_login: factory-bot\n"
                    f"  token: \"env:{TOKEN_VAR}\"\n")


def with_publication(effective, login="factory-bot"):
    eff = copy.deepcopy(effective)
    eff["publication"] = {"github_login": login,
                          "token": f"env:{TOKEN_VAR}"}
    return eff


def permitted(**overrides):
    """A publication reading for a token that authenticates as
    factory-bot with a write role and the repo scope."""
    reading = {"declared_login": "factory-bot", "login": "factory-bot",
               "authenticated": True,
               "permissions": {"admin": False, "maintain": False,
                               "push": True, "triage": True,
                               "pull": True},
               "token_scopes": ["repo", "workflow"]}
    reading.update(overrides)
    return reading


def blocker(report, code):
    return next(b for b in report["blockers"] if b["code"] == code)


def outcome(report, name):
    return next((o for o in report["prerequisite_outcomes"]
                 if o["name"] == name), None)


class PublicationIdentityTests(unittest.TestCase):
    """#145 — a declared publication identity must authenticate as its
    login (AC1) and hold push, PR and merge permission (AC2); without
    the group readiness is unchanged (AC3)."""

    def setUp(self):
        self.eff = with_publication(EFFECTIVE)

    def evaluate(self, reading, effective=None, **rules):
        r = readings()
        r["publication"] = reading
        r["repo_rules"].update(rules)
        return readiness.evaluate(r, effective or self.eff)

    def assertOnly(self, report, code):
        self.assertEqual(codes(report), [code])
        self.assertEqual(report["verdict"], "not-ready")
        self.assertEqual(report["dispatch"], "denied")
        self.assertEqual(outcome(report, "publication-identity")["status"],
                         "blocked")
        self.assertEqual(blocker(report, code)["remediation"],
                         readiness.BLOCKER_REMEDIATION[code])

    def test_the_publication_yaml_validates_to_the_helper_group(self):
        loaded = schema.load_manifest(fx.manifest_text() + PUBLICATION_YAML)
        self.assertEqual(loaded["publication"], self.eff["publication"])

    # -- AC1 ---------------------------------------------------------------

    def test_unauthenticated_fixture_blocks(self):
        report = readiness.evaluate(
            readings("publication-identity-unauthenticated"), self.eff)
        self.assertOnly(report, "publication-identity-unauthenticated")
        detail = blocker(report,
                         "publication-identity-unauthenticated")["detail"]
        self.assertIn("factory-bot", detail)
        self.assertIn(f"env:{TOKEN_VAR}: not set", detail)
        self.assertEqual(report["permissions"]["publication"], {
            "login": "factory-bot", "authenticated": False, "push": None,
            "pull_request": None, "merge": None})

    def test_missing_publication_reading_fails_closed(self):
        report = readiness.evaluate(readings(), self.eff)
        self.assertOnly(report, "publication-identity-unauthenticated")
        self.assertIn("no publication reading", blocker(
            report, "publication-identity-unauthenticated")["detail"])

    def test_a_token_for_another_login_is_unauthenticated(self):
        report = self.evaluate(permitted(login="luongnv89"))
        self.assertOnly(report, "publication-identity-unauthenticated")
        self.assertIn("'luongnv89'", blocker(
            report, "publication-identity-unauthenticated")["detail"])

    def test_the_login_compares_case_insensitively(self):
        report = self.evaluate(permitted(login="Factory-Bot"))
        self.assertEqual(report["verdict"], "ready", report["blockers"])

    # -- AC2 ---------------------------------------------------------------

    def test_insufficient_permission_fixture_names_each_permission(self):
        report = readiness.evaluate(
            readings("publication-identity-insufficient-permission"),
            self.eff)
        self.assertOnly(report,
                        "publication-identity-insufficient-permission")
        detail = blocker(
            report, "publication-identity-insufficient-permission")["detail"]
        for what in ("push —", "pull-request create —", "merge —"):
            self.assertIn(what, detail)
        self.assertIn("no write access", detail)
        self.assertEqual(report["permissions"]["publication"], {
            "login": "factory-bot", "authenticated": True, "push": False,
            "pull_request": False, "merge": False})

    def test_each_write_role_grants_push_pr_and_merge(self):
        for role in ("push", "maintain", "admin"):
            with self.subTest(role=role):
                perms = {"admin": False, "maintain": False, "push": False,
                         "triage": True, "pull": True, role: True}
                report = self.evaluate(permitted(permissions=perms))
                self.assertEqual(report["verdict"], "ready",
                                 report["blockers"])

    def test_a_classic_token_needs_the_repo_scope(self):
        for scopes in (["read:org"], [], ["public_repo"]):
            with self.subTest(scopes=scopes):
                report = self.evaluate(permitted(token_scopes=scopes))
                self.assertOnly(
                    report, "publication-identity-insufficient-permission")
                self.assertIn("lacks the repo scope", blocker(
                    report, "publication-identity-insufficient-permission"
                )["detail"])

    def test_public_repo_scope_suffices_on_a_public_repository(self):
        r = readings()
        r["repository"]["private"] = False
        r["publication"] = permitted(token_scopes=["public_repo"])
        report = readiness.evaluate(r, self.eff)
        self.assertEqual(report["verdict"], "ready", report["blockers"])

    def test_a_fine_grained_token_has_no_scopes_to_check(self):
        report = self.evaluate(permitted(token_scopes=None))
        self.assertEqual(report["verdict"], "ready", report["blockers"])

    def test_unreadable_scopes_block(self):
        report = self.evaluate(permitted(
            token_scopes=None, token_scopes_error="gh api exited 1"))
        self.assertOnly(report,
                        "publication-identity-insufficient-permission")

    def test_unreadable_role_blocks(self):
        report = self.evaluate(permitted(
            permissions=None, permissions_error="gh api exited 1: 404"))
        self.assertOnly(report,
                        "publication-identity-insufficient-permission")
        self.assertIn("404", blocker(
            report, "publication-identity-insufficient-permission")["detail"])

    def test_push_restrictions_without_the_login_block_merge_only(self):
        report = self.evaluate(permitted(), push_restrictions={
            "users": ["release-bot"], "teams": ["core"], "apps": []})
        self.assertOnly(report,
                        "publication-identity-insufficient-permission")
        detail = blocker(
            report, "publication-identity-insufficient-permission")["detail"]
        self.assertIn("merge — main restricts pushes", detail)
        self.assertNotIn("push —", detail)
        self.assertEqual(report["permissions"]["publication"]["merge"],
                         False)
        self.assertEqual(report["permissions"]["publication"]["push"], True)

    def test_push_restrictions_listing_the_login_pass(self):
        report = self.evaluate(permitted(), push_restrictions={
            "users": ["Factory-Bot"], "teams": [], "apps": []})
        self.assertEqual(report["verdict"], "ready", report["blockers"])

    def test_unverified_protection_leaves_merge_unverified(self):
        r = readings()
        r["repo_rules"] = {"skipped": "repository unknown"}
        r["publication"] = permitted()
        report = readiness.evaluate(r, self.eff)
        self.assertIn("publication-identity-insufficient-permission",
                      codes(report))
        self.assertIn("merge — base branch protection unverified", blocker(
            report, "publication-identity-insufficient-permission")["detail"])

    def test_a_permitted_identity_is_ready(self):
        report = self.evaluate(permitted())
        self.assertEqual(report["verdict"], "ready", report["blockers"])
        self.assertEqual(outcome(report, "publication-identity")["status"],
                         "pass")
        self.assertEqual(report["permissions"]["publication"], {
            "login": "factory-bot", "authenticated": True, "push": True,
            "pull_request": True, "merge": True})

    # -- AC3 ---------------------------------------------------------------

    def test_without_the_group_readiness_is_unchanged(self):
        fixed = {"project_id": "R_TEST0001",
                 "checked_at": "2026-12-06T00:00:00.000+00:00",
                 "duration_ms": 7}
        plain = readiness.evaluate(readings(), EFFECTIVE, **fixed)
        stray = readings()
        stray["publication"] = {"authenticated": False, "error": "x"}
        self.assertEqual(readiness.evaluate(stray, EFFECTIVE, **fixed),
                         plain)
        self.assertEqual(sorted(plain["permissions"]),
                         ["github", "telegram", "vercel"])
        self.assertIsNone(outcome(plain, "publication-identity"))
        self.assertEqual(plain["verdict"], "ready")

    def test_the_report_never_carries_the_token(self):
        runner = GhApiFake(error=(1, "bad credentials"))
        remote = publication_remote(runner, {TOKEN_VAR: TOKEN})
        r = readings()
        r["publication"] = readiness._collect_publication(
            remote, "factory-bot")
        report = readiness.evaluate(r, self.eff)
        self.assertEqual(report["canary_scan"], "clean")
        self.assertNotIn(TOKEN, json.dumps(r))
        self.assertNotIn(TOKEN, json.dumps(report))


class GhApiFake:
    """The tokened GhCliRemote runner seam: answers ``gh api`` by the
    arguments after ``api`` and records each call's argv and env."""

    def __init__(self, answers=None, error=(1, "HTTP 404: Not Found")):
        self.answers = answers or {}
        self.error = error
        self.calls = []

    def __call__(self, argv, cwd=None, timeout=None, **kw):
        argv = [str(a) for a in argv]
        self.calls.append({"argv": argv, "kw": kw})
        code, out = self.answers.get(tuple(argv[2:]), self.error)
        return subprocess.CompletedProcess(
            argv, code, stdout=out if code == 0 else "",
            stderr="" if code == 0 else out)


def publication_remote(runner, environ):
    from factory_kit.publication.remote import GhCliRemote
    return GhCliRemote("R_TEST0001", "testowner/testrepo", runner=runner,
                       publication_login="factory-bot",
                       token_ref=f"env:{TOKEN_VAR}", environ=environ)


ROLE = {"admin": False, "maintain": False, "push": True, "triage": True,
        "pull": True}
API_ANSWERS = {
    ("user",): (0, json.dumps({"login": "factory-bot"})),
    ("repos/testowner/testrepo",): (0, json.dumps({"permissions": ROLE})),
    ("--include", "user"): (0, ("HTTP/2.0 200 OK\r\n"
                                 "X-Oauth-Scopes: repo, workflow\r\n\r\n"
                                 "{\"login\": \"factory-bot\"}")),
}


class PublicationCollectorTests(unittest.TestCase):
    """#145 — the publication reading is taken under the publication
    token alone, only when the group is declared, and never raises."""

    def test_reads_login_role_and_scopes_under_the_token(self):
        runner = GhApiFake(API_ANSWERS)
        out = readiness._collect_publication(
            publication_remote(runner, {TOKEN_VAR: TOKEN}), "factory-bot")
        self.assertEqual(out, {"declared_login": "factory-bot",
                               "login": "factory-bot",
                               "authenticated": True,
                               "permissions": ROLE,
                               "token_scopes": ["repo", "workflow"]})
        self.assertEqual(len(runner.calls), 3)
        for call in runner.calls:
            self.assertEqual(call["kw"]["env"]["GH_TOKEN"], TOKEN)
            self.assertNotIn(TOKEN, " ".join(call["argv"]))

    def test_an_unresolvable_token_is_unauthenticated_and_runs_nothing(self):
        runner = GhApiFake(API_ANSWERS)
        out = readiness._collect_publication(
            publication_remote(runner, {}), "factory-bot")
        self.assertFalse(out["authenticated"])
        self.assertIn(f"env:{TOKEN_VAR}: not set", out["error"])
        self.assertEqual(runner.calls, [])

    def test_a_mismatched_login_is_unauthenticated(self):
        answers = dict(API_ANSWERS)
        answers[("user",)] = (0, json.dumps({"login": "luongnv89"}))
        out = readiness._collect_publication(
            publication_remote(GhApiFake(answers), {TOKEN_VAR: TOKEN}),
            "factory-bot")
        self.assertFalse(out["authenticated"])
        self.assertIn("mismatch", out["error"])

    def test_failed_role_and_scope_reads_are_recorded(self):
        answers = {("user",): API_ANSWERS[("user",)]}
        out = readiness._collect_publication(
            publication_remote(GhApiFake(answers), {TOKEN_VAR: TOKEN}),
            "factory-bot")
        self.assertTrue(out["authenticated"])
        self.assertIsNone(out["permissions"])
        self.assertIn("404", out["permissions_error"])
        self.assertIsNone(out["token_scopes"])
        self.assertIn("404", out["token_scopes_error"])

    def _collect(self, effective, **kw):
        stubs = {name: mock.patch.object(readiness, name, return_value={})
                 for name in ("_collect_repo", "_collect_hermes",
                              "_collect_model", "_collect_idd",
                              "_collect_credentials",
                              "_collect_repo_rules", "_collect_transport",
                              "_collect_profiles", "_collect_preview")}
        for patcher in stubs.values():
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(readiness, "GhCliRemote") as remote, \
                mock.patch.object(readiness, "_collect_publication",
                                  return_value={"authenticated": True}):
            out = readiness.collect_readings(effective=effective, **kw)
        return out, remote

    def test_no_group_takes_no_publication_reading(self):
        out, remote = self._collect(EFFECTIVE)
        self.assertNotIn("publication", out)
        remote.assert_not_called()

    def test_a_declared_group_reads_through_a_tokened_remote(self):
        environ = {TOKEN_VAR: TOKEN}
        out, remote = self._collect(with_publication(EFFECTIVE),
                                    repo_root="/repo",
                                    publication_environ=environ)
        self.assertEqual(out["publication"], {"authenticated": True})
        remote.assert_called_once_with(
            "R_TEST0001", "testowner/testrepo", cwd="/repo",
            publication_login="factory-bot", token_ref=f"env:{TOKEN_VAR}",
            environ=environ)

    def test_repo_rules_record_push_restrictions(self):
        prot = {"required_status_checks": {"contexts": ["CI"]},
                "restrictions": {"users": [{"login": "release-bot"}],
                                 "teams": [{"slug": "core"}],
                                 "apps": [{"slug": "ci-app"}]}}
        repo = {"name": "testowner/testrepo", "default_branch": "main"}

        def gh_json(args):
            return prot if args[-1].endswith("/protection") else {}
        with mock.patch.object(readiness, "_gh_json", side_effect=gh_json), \
                mock.patch.object(readiness, "_run",
                                  return_value={"ok": False, "out": ""}):
            rules = readiness._collect_repo_rules(repo)
            self.assertEqual(rules["push_restrictions"], {
                "users": ["release-bot"], "teams": ["core"],
                "apps": ["ci-app"]})
            del prot["restrictions"]
            self.assertIsNone(
                readiness._collect_repo_rules(repo)["push_restrictions"])

    def test_repo_rules_record_squash_merge_commit_settings(self):
        """#246: _collect_repo_rules surfaces the repository's squash
        merge commit title/message — the defaults a merge that omits
        commit_title/commit_message falls back to, so a hand (or
        kit-driven) squash merge preserves the PR body when they are
        PR_TITLE/PR_BODY."""
        repo = {"name": "testowner/testrepo", "default_branch": "main"}
        meta = {"squash_merge_commit_title": "PR_TITLE",
                "squash_merge_commit_message": "PR_BODY"}

        def gh_json(args):
            if args[-1].endswith("/protection"):
                return {}
            if args[-1] == "repos/testowner/testrepo":
                return meta
            return {}

        with mock.patch.object(readiness, "_gh_json", side_effect=gh_json), \
                mock.patch.object(readiness, "_run",
                                  return_value={"ok": False, "out": ""}):
            rules = readiness._collect_repo_rules(repo)
            self.assertEqual(rules["squash_merge_commit_title"], "PR_TITLE")
            self.assertEqual(rules["squash_merge_commit_message"], "PR_BODY")
            meta.clear()
            rules = readiness._collect_repo_rules(repo)
            self.assertIsNone(rules["squash_merge_commit_title"])
            self.assertIsNone(rules["squash_merge_commit_message"])


APP = "factory-kit[bot]"


def app_permitted(**overrides):
    """A publication reading for an App installation token that
    authenticates as factory-kit[bot] with every permission granted."""
    reading = {"declared_login": APP, "login": APP, "authenticated": True,
               "permissions": dict(ROLE),
               "pull_request_probe": "granted", "issues_probe": "granted",
               "branch_protection_readable": True}
    reading.update(overrides)
    return reading


class AppPublicationIdentityTests(unittest.TestCase):
    """#156 AC4: an App installation token is reported unauthenticated
    or insufficiently permitted from its own installation readings —
    never from a user's role or OAuth scopes."""

    def setUp(self):
        self.eff = with_publication(EFFECTIVE, login=APP)

    def evaluate(self, reading, **rules):
        r = readings()
        r["publication"] = reading
        r["repo_rules"].update(rules)
        return readiness.evaluate(r, self.eff)

    def assertOnly(self, report, code):
        self.assertEqual(codes(report), [code])
        self.assertEqual(report["verdict"], "not-ready")
        self.assertEqual(outcome(report, "publication-identity")["status"],
                         "blocked")

    def detail(self, report):
        return blocker(report,
                       "publication-identity-insufficient-permission")[
                           "detail"]

    def test_a_fully_permitted_app_is_ready(self):
        report = self.evaluate(app_permitted())
        self.assertEqual(report["verdict"], "ready", report["blockers"])
        self.assertEqual(report["permissions"]["publication"], {
            "login": APP, "authenticated": True, "push": True,
            "pull_request": True, "merge": True, "issues": True})

    def test_no_scope_gate_applies_to_an_app(self):
        report = self.evaluate(app_permitted(token_scopes=["read:org"],
                                             token_scopes_error="x"))
        self.assertEqual(report["verdict"], "ready", report["blockers"])

    def test_an_unverified_viewer_is_unauthenticated(self):
        for reading in (
                app_permitted(login="factory-kit"),
                app_permitted(login="other-app[bot]"),
                {"declared_login": APP, "authenticated": False,
                 "error": "publication identity unresolved"},
                None):
            with self.subTest(reading=reading):
                self.assertOnly(self.evaluate(reading),
                                "publication-identity-unauthenticated")

    def test_an_app_not_installed_on_the_repository_is_insufficient(self):
        report = self.evaluate(app_permitted(
            permissions=None,
            permissions_error="the App is not installed on the repository"))
        self.assertOnly(report,
                        "publication-identity-insufficient-permission")
        self.assertIn("not installed", self.detail(report))

    def test_an_installation_without_write_access_is_insufficient(self):
        perms = dict(ROLE, push=False)
        report = self.evaluate(app_permitted(permissions=perms))
        self.assertOnly(report,
                        "publication-identity-insufficient-permission")
        for what in ("push —", "pull-request create —", "merge —"):
            self.assertIn(what, self.detail(report))

    def test_unreadable_branch_protection_blocks_merge(self):
        for readable, extra, phrase in (
                (False, {}, "Administration: read"),
                (None, {"branch_protection_error": "HTTP 500"},
                 "HTTP 500")):
            with self.subTest(readable=readable):
                report = self.evaluate(app_permitted(
                    branch_protection_readable=readable, **extra))
                self.assertOnly(
                    report, "publication-identity-insufficient-permission")
                detail = self.detail(report)
                self.assertIn("merge —", detail)
                self.assertIn(phrase, detail)
                self.assertNotIn("push —", detail)

    def test_pull_request_create_is_probed_not_copied_from_push(self):
        """B1: push granted, the PR probe denied or unread — a gap."""
        for probe, extra in (("denied", {}),
                             (None, {"pull_request_probe_error": "x"})):
            with self.subTest(probe=probe):
                report = self.evaluate(app_permitted(
                    pull_request_probe=probe, **extra))
                self.assertOnly(
                    report, "publication-identity-insufficient-permission")
                detail = self.detail(report)
                self.assertIn("pull-request create —", detail)
                self.assertNotIn("push —", detail)
                self.assertFalse(
                    report["permissions"]["publication"]["pull_request"])
                self.assertTrue(report["permissions"]["publication"]["push"])

    def test_issue_writes_are_probed_separately(self):
        report = self.evaluate(app_permitted(issues_probe="denied"))
        self.assertOnly(report,
                        "publication-identity-insufficient-permission")
        detail = self.detail(report)
        self.assertIn("issue writes —", detail)
        self.assertNotIn("pull-request create —", detail)
        self.assertFalse(report["permissions"]["publication"]["issues"])

    def test_push_restrictions_must_list_the_app_slug(self):
        report = self.evaluate(app_permitted(), push_restrictions={
            "users": ["factory-kit"], "teams": [], "apps": ["ci-app"]})
        self.assertOnly(report,
                        "publication-identity-insufficient-permission")
        self.assertIn("factory-kit is not a listed app", self.detail(report))
        report = self.evaluate(app_permitted(), push_restrictions={
            "users": [], "teams": [], "apps": ["Factory-Kit"]})
        self.assertEqual(report["verdict"], "ready", report["blockers"])


APP_ANSWERS = {
    ("graphql", "-f", "query={viewer{login}}"):
        (0, json.dumps({"data": {"viewer": {"login": APP}}})),
    ("installation/repositories?per_page=100", "--paginate", "--jq",
     ".repositories[] | {full_name, permissions} | @json"):
        (0, json.dumps({"full_name": "testowner/testrepo",
                        "permissions": ROLE}) + "\n"),
    ("-X", "POST", "repos/testowner/testrepo/pulls", "-f",
     "factory_kit_probe=readiness"):
        (1, "gh: Validation Failed (HTTP 422)"),
    ("-X", "POST", "repos/testowner/testrepo/issues", "-f",
     "factory_kit_probe=readiness"):
        (1, "gh: Validation Failed (HTTP 422)"),
    ("repos/testowner/testrepo/branches/main/protection",):
        (0, json.dumps({"required_status_checks": {}})),
}


def app_remote(runner, environ):
    from factory_kit.publication.remote import GhCliRemote
    return GhCliRemote("R_TEST0001", "testowner/testrepo", runner=runner,
                       publication_login=APP,
                       token_ref=f"env:{TOKEN_VAR}", environ=environ)


class AppPublicationCollectorTests(unittest.TestCase):
    """#156 AC4: an App installation token's reading — viewer identity,
    installation permissions, write probes and the protection probe —
    taken under its own token, never raising."""

    def collect(self, answers, environ=None, base="main"):
        runner = GhApiFake(answers)
        out = readiness._collect_publication(
            app_remote(runner, {TOKEN_VAR: TOKEN} if environ is None
                       else environ), APP, base=base)
        return out, runner

    def test_reads_the_installation_surface_under_the_token(self):
        out, runner = self.collect(APP_ANSWERS)
        self.assertEqual(out, {"declared_login": APP, "login": APP,
                               "authenticated": True, "permissions": ROLE,
                               "pull_request_probe": "granted",
                               "issues_probe": "granted",
                               "branch_protection_readable": True})
        self.assertEqual(len(runner.calls), 5)
        self.assertNotIn(("user",), [tuple(c["argv"][2:])
                                     for c in runner.calls])
        self.assertNotIn(("--include", "user"),
                         [tuple(c["argv"][2:]) for c in runner.calls])
        for call in runner.calls:
            self.assertEqual(call["kw"]["env"]["GH_TOKEN"], TOKEN)
        r = readings()
        r["publication"] = out
        report = readiness.evaluate(r, with_publication(EFFECTIVE, APP))
        self.assertEqual(report["verdict"], "ready", report["blockers"])

    def test_a_bare_slug_viewer_reads_as_unauthenticated(self):
        answers = dict(APP_ANSWERS)
        answers[("graphql", "-f", "query={viewer{login}}")] = (
            0, json.dumps({"data": {"viewer": {"login": "factory-kit"}}}))
        out, runner = self.collect(answers)
        self.assertFalse(out["authenticated"])
        self.assertIn("mismatch", out["error"])
        self.assertEqual(len(runner.calls), 1)
        r = readings()
        r["publication"] = out
        report = readiness.evaluate(r, with_publication(EFFECTIVE, APP))
        self.assertEqual(codes(report),
                         ["publication-identity-unauthenticated"])

    def test_a_refused_viewer_read_is_unauthenticated(self):
        answers = dict(APP_ANSWERS)
        answers[("graphql", "-f", "query={viewer{login}}")] = (
            1, "gh: Bad credentials (HTTP 401)")
        out, _ = self.collect(answers)
        self.assertFalse(out["authenticated"])
        self.assertIn("401", out["error"])

    def test_denied_probes_and_an_absent_repository_are_recorded(self):
        answers = dict(APP_ANSWERS)
        answers[APP_ANSWERS_KEYS["repos"]] = (0, json.dumps(
            {"full_name": "testowner/other", "permissions": ROLE}) + "\n")
        answers[APP_ANSWERS_KEYS["issues"]] = (
            1, "gh: Resource not accessible by integration (HTTP 403)")
        answers[APP_ANSWERS_KEYS["protection"]] = (
            1, "gh: Resource not accessible by integration (HTTP 403)")
        out, _ = self.collect(answers)
        self.assertIsNone(out["permissions"])
        self.assertIn("not installed", out["permissions_error"])
        self.assertEqual(out["pull_request_probe"], "granted")
        self.assertEqual(out["issues_probe"], "denied")
        self.assertIs(out["branch_protection_readable"], False)

    def test_failed_reads_are_recorded_never_raised(self):
        answers = {APP_ANSWERS_KEYS["viewer"]: APP_ANSWERS[
            APP_ANSWERS_KEYS["viewer"]]}
        out, _ = self.collect(answers)
        self.assertTrue(out["authenticated"])
        self.assertIsNone(out["permissions"])
        self.assertIn("404", out["permissions_error"])
        for key in ("pull_request_probe", "issues_probe"):
            self.assertIsNone(out[key])
            self.assertIn("404", out[f"{key}_error"])
        self.assertIsNone(out["branch_protection_readable"])
        self.assertIn("404", out["branch_protection_error"])

    def test_an_unknown_base_leaves_protection_unverified(self):
        out, runner = self.collect(APP_ANSWERS, base=None)
        self.assertIsNone(out["branch_protection_readable"])
        self.assertEqual(out["branch_protection_error"],
                         "base branch unknown")
        self.assertEqual(len(runner.calls), 4)

    def test_collect_readings_passes_the_base_branch(self):
        stubs = {name: mock.patch.object(readiness, name, return_value={})
                 for name in ("_collect_hermes", "_collect_model",
                              "_collect_idd", "_collect_credentials",
                              "_collect_repo_rules", "_collect_transport",
                              "_collect_profiles", "_collect_preview")}
        for patcher in stubs.values():
            patcher.start()
            self.addCleanup(patcher.stop)
        with mock.patch.object(readiness, "_collect_repo", return_value={
                    "name": "testowner/testrepo",
                    "default_branch": "trunk"}), \
                mock.patch.object(readiness, "GhCliRemote") as remote, \
                mock.patch.object(readiness, "_collect_publication",
                                  return_value={}) as collect:
            readiness.collect_readings(
                effective=with_publication(EFFECTIVE, APP))
        collect.assert_called_once_with(remote.return_value, APP,
                                        base="trunk")


APP_ANSWERS_KEYS = {
    "viewer": ("graphql", "-f", "query={viewer{login}}"),
    "repos": ("installation/repositories?per_page=100", "--paginate",
              "--jq", ".repositories[] | {full_name, permissions} | @json"),
    "issues": ("-X", "POST", "repos/testowner/testrepo/issues", "-f",
               "factory_kit_probe=readiness"),
    "protection": ("repos/testowner/testrepo/branches/main/protection",),
}


class ReviewPolicyReadinessTests(unittest.TestCase):
    """#85 AC1 — an invalid ``review`` entry fails setup readiness
    with the dotted path of the entry and exit 3, before any probe."""

    def _readiness(self, review_text):
        from factory_kit.setup import cli as setup_cli
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / ".factory-kit.yml"
            manifest.write_text(fx.manifest_text() + review_text,
                                encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = setup_cli.main([
                    "readiness", "--repo", tmp, "--manifest",
                    str(manifest), "--state-dir", tmp,
                    "--state", str(Path(tmp) / "setup.sqlite"),
                    "--registrations", str(Path(tmp) / "reg.sqlite")])
            return rc, err.getvalue()

    def test_invalid_path_rule_glob_named(self):
        rc, err = self._readiness(
            "review:\n"
            "  path_rules:\n"
            "    db-parameterized:\n"
            "      paths: [\"src/db/\"]\n"
            "      rule: \"Queries must be parameterized.\"\n")
        self.assertEqual(rc, 3)
        self.assertIn(
            "review.path_rules.db-parameterized.paths[0]: invalid glob "
            "'src/db/': must not end with '/'", err)

    def test_invalid_security_note_named(self):
        rc, err = self._readiness(
            "review:\n"
            "  security_notes:\n"
            "    - \"webhooks are internet-facing\"\n"
            "    - \"\"\n")
        self.assertEqual(rc, 3)
        self.assertIn("review.security_notes[1]: must be a non-empty "
                      "string", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
