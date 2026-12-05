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
