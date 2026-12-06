#!/usr/bin/env python3
"""End-to-end setup flow tests — plan → accept → apply → readiness →
register (A6, with A1/A2 wired in).

Maps to issue #7 acceptance criterion A6:

- ``setup_checked`` events persist local project ID, version set,
  duration and per-prerequisite outcomes;
- registration is enabled only with the accepted plan AND passing
  substantive readiness;
- failed setup remains diagnosable without presenting queued work as
  authorized — a failing verdict registers nothing, and every report
  keeps ``dispatched: false`` / ``dispatch: denied``.

A manifest whose flow extends a base (#91, AC3/AC6) goes through the
same pipeline from an empty state directory: ``plan`` fetches the
pinned base through the remote port (a scripted one here, so no
network) into the state directory's cache, and ``readiness`` reaches
ready. A base it cannot verify is a named not-ready blocker, and a
ready registration stops being ready.

A declared publication identity (#145, AC1/AC2) that does not
authenticate, or lacks push, pull-request or merge permission, is a
named not-ready blocker through the same CLI.

Run:  python3 -m unittest discover -s tests -v
  or: python3 tests/test_setup_flow.py
"""

import contextlib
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
from factory_kit.config import flow_extends, schema  # noqa: E402
from factory_kit.config.registration import RegistrationStore  # noqa: E402
from factory_kit import VERSION  # noqa: E402
from factory_kit.publication.remote import ScriptedRemote  # noqa: E402
from factory_kit.setup import apply as apply_mod  # noqa: E402
from factory_kit.setup import cli as setup_cli  # noqa: E402
from factory_kit.setup import plan as plan_mod  # noqa: E402
from factory_kit.setup import readiness  # noqa: E402
from factory_kit.setup.ownership import SetupStore  # noqa: E402

spec_fx = importlib.util.spec_from_file_location(
    "setup_repo", FIXTURE_MOD_PATH)
fx = importlib.util.module_from_spec(spec_fx)
spec_fx.loader.exec_module(fx)


def readings(name="ready"):
    return json.loads(
        (READINESS_FIXTURES / f"{name}.json").read_text())


class FullFlowTests(unittest.TestCase):
    """The A6 contract across the whole pipeline."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = fx.build_repo(Path(self.tmp.name) / "repo")
        self.manifest = Path(self.tmp.name) / "candidate.yml"
        self.manifest.write_text(fx.manifest_text(), encoding="utf-8")
        self.store = SetupStore(str(Path(self.tmp.name) / "state.json"))
        self.reg = RegistrationStore(
            str(Path(self.tmp.name) / "registrations.json"))

    def _apply(self):
        plan = plan_mod.inspect(self.repo, manifest_source=self.manifest)
        accepted = plan_mod.accept(plan, "operator-1")
        return apply_mod.apply_plan(
            accepted, self.repo, self.store,
            registration_store=self.reg,
            supported_versions=["factory-kit/0.1.0",
                             "manifest/1"])

    def test_happy_path_enables_registration(self):
        result = self._apply()
        self.assertEqual(result["outcome"], "applied")
        effective = schema.load_manifest(
            self.manifest.read_text())
        report = readiness.run_setup_checked(
            project_id="R_TEST0001", effective=effective,
            store=self.store, registration_store=self.reg,
            supported_versions=["factory-kit/0.1.0",
                             "manifest/1"],
            readings=readings())
        self.assertEqual(report["verdict"], "ready")
        self.assertTrue(report["setup_enabled"])
        record = self.reg.get("R_TEST0001")
        self.assertEqual(record["readiness"]["verdict"], "ready")
        self.assertTrue(record["readiness"]["setup_enabled"])
        self.assertEqual(record["supported_versions"][0],
                         "factory-kit/0.1.0")
        self.assertEqual(VERSION, "0.2.0b1")
        self.assertEqual(report["version_set"]["kit"], VERSION)

        events = self.store.events("setup_checked")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["project_id"], "R_TEST0001")
        self.assertIn("hermes", event["version_set"])
        self.assertIsInstance(event["duration_ms"], int)
        names = {o["name"] for o in event["prerequisite_outcomes"]}
        self.assertIn("cancellation", names)
        self.assertIn("model", names)

    def test_failed_readiness_registers_nothing_enabled(self):
        self._apply()
        effective = schema.load_manifest(
            self.manifest.read_text())
        report = readiness.run_setup_checked(
            project_id="R_TEST0001", effective=effective,
            store=self.store, registration_store=self.reg,
            supported_versions=["factory-kit/0.1.0",
                             "manifest/1"],
            readings=readings("conflicting-owner"))
        self.assertEqual(report["verdict"], "not-ready")
        self.assertFalse(report["setup_enabled"])
        self.assertEqual(report["dispatch"], "denied")
        record = self.reg.get("R_TEST0001")
        self.assertEqual(record["readiness"]["verdict"], "not-ready")
        self.assertFalse(record["readiness"]["setup_enabled"],
                         "the stored row records the failing verdict — "
                         "dispatch stays disabled and diagnosable")
        events = self.store.events("setup_checked")
        self.assertEqual(events[0]["verdict"], "not-ready")
        self.assertIn("conflicting-task-owner",
                      events[0]["blocker_codes"])

    def test_readiness_without_accepted_plan_registers_nothing(self):
        """A6 — readiness alone must not create or enable a
        registration: only an accepted plan may."""
        effective = schema.load_manifest(
            self.manifest.read_text())
        report = readiness.run_setup_checked(
            project_id="R_TEST0001", effective=effective,
            store=self.store, registration_store=self.reg,
            readings=readings())
        self.assertEqual(report["verdict"], "ready")
        self.assertFalse(report["setup_enabled"])
        self.assertEqual(report["registration"]["status"], "absent")
        self.assertIsNone(self.reg.get("R_TEST0001"),
                          "no row appears without an accepted plan")
        # The event still persisted — the failed/incomplete setup is
        # diagnosable, and nothing presents queued work as authorized.
        self.assertEqual(len(self.store.events("setup_checked")), 1)

    def test_repeated_setup_checked_events_accumulate(self):
        self._apply()
        effective = schema.load_manifest(
            self.manifest.read_text())
        readiness.run_setup_checked(
            project_id="R_TEST0001", effective=effective,
            store=self.store, registration_store=self.reg,
            readings=readings("conflicting-owner"))
        readiness.run_setup_checked(
            project_id="R_TEST0001", effective=effective,
            store=self.store, registration_store=self.reg,
            readings=readings())
        events = self.store.events("setup_checked")
        self.assertEqual([e["verdict"] for e in events],
                         ["not-ready", "ready"],
                         "the durable trail keeps the failure and the "
                         "later pass — diagnosable, not rewritten")

    def test_cli_plan_is_read_only_and_json(self):
        import subprocess
        out = Path(self.tmp.name) / "plan.json"
        proc = subprocess.run(
            [sys.executable, "-m", "factory_kit.setup", "plan",
             "--repo", str(self.repo), "--manifest", str(self.manifest),
             "--out", str(out)],
            capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plan = json.loads(out.read_text())
        self.assertTrue(plan["appliable"])
        self.assertIn("entries", plan)

    def test_cli_apply_requires_accepted_by(self):
        import subprocess
        plan_path = Path(self.tmp.name) / "plan.json"
        subprocess.run(
            [sys.executable, "-m", "factory_kit.setup", "plan",
             "--repo", str(self.repo), "--manifest", str(self.manifest),
             "--out", str(plan_path)],
            capture_output=True, text=True, cwd=str(ROOT), check=True)
        proc = subprocess.run(
            [sys.executable, "-m", "factory_kit.setup", "apply",
             "--repo", str(self.repo), "--plan", str(plan_path)],
            capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(proc.returncode, 2,
                         "missing --accepted-by is a usage error")


FLOW_REPO = "testowner/factory-flows"
FLOW_PATH = "flows/default.flow.yml"
REVISION = "3c4d5e6f7a" * 4
BUMPED = "7a6f5e4d3c" * 4
BASE = b"""flow:
  stages:
    implement:
      role: implementation
      skill: issue-resolver
  gates:
    security-areas:
      paths: ["src/auth/**"]
      before: merge
      require: [testowner]
"""


PUBLICATION_VAR = "FACTORY_KIT_PUBLICATION_TOKEN"
PUBLICATION = ("publication:\n"
               "  github_login: factory-bot\n"
               f"  token: \"env:{PUBLICATION_VAR}\"\n")


def extends_manifest(revision=REVISION, data=BASE, extra=""):
    """The fixture manifest at schema 2, extending the base pinned at
    ``revision`` with ``data``'s digest."""
    return fx.manifest_text().replace("factory_kit: 1", "factory_kit: 2") \
        + extra + (
            "flow:\n"
            "  extends:\n"
            f"    source: \"{FLOW_REPO}:{FLOW_PATH}\"\n"
            f"    revision: \"{revision}\"\n"
            f"    digest: \"{flow_extends.digest_of(data)}\"\n")


class FlowBaseSetupTests(unittest.TestCase):
    """#91 — setup fetches the pinned base once; readiness names a base
    it cannot verify."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = fx.build_repo(self.tmp / "repo")
        self.state = self.tmp / "state"
        self.manifest = self.tmp / "candidate.yml"
        self.manifest.write_text(extends_manifest(), encoding="utf-8")
        self.remote = ScriptedRemote("R_TEST0001", "testowner/testrepo")
        self.remote.files[(FLOW_REPO, FLOW_PATH, REVISION)] = BASE
        patch = mock.patch.object(setup_cli, "GhCliRemote",
                                  side_effect=lambda *a, **kw: self.remote)
        self.gh = patch.start()
        self.addCleanup(patch.stop)

    def _cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = setup_cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def _setup_paths(self):
        return ("--state", str(self.state / "setup-state.json"),
                "--registrations", str(self.state / "registrations.json"))

    def _plan_and_apply(self):
        plan_path = self.tmp / "plan.json"
        code, _, err = self._cli("plan", "--repo", str(self.repo),
                                 "--manifest", str(self.manifest),
                                 "--state-dir", str(self.state),
                                 "--out", str(plan_path))
        self.assertEqual(code, 0, err)
        code, _, err = self._cli("apply", "--repo", str(self.repo),
                                 "--plan", str(plan_path),
                                 "--accepted-by", "operator-1",
                                 *self._setup_paths())
        self.assertEqual(code, 0, err)

    def _readiness(self, fixture="ready"):
        code, out, err = self._cli(
            "readiness", "--repo", str(self.repo),
            "--manifest", str(self.manifest),
            "--readings", str(READINESS_FIXTURES / f"{fixture}.json"),
            *self._setup_paths())
        return code, json.loads(out) if out else None, err

    def _registration(self):
        return RegistrationStore(
            str(self.state / "registrations.json")).get("R_TEST0001")

    def test_first_setup_from_an_empty_state_dir_reaches_ready(self):
        self.assertFalse(self.state.exists())
        self._plan_and_apply()
        code, report, err = self._readiness()
        self.assertEqual(code, 0, err)
        self.assertEqual(report["verdict"], "ready")
        self.assertTrue(report["setup_enabled"])
        self.assertEqual(self._registration()["readiness"]["verdict"],
                         "ready")
        self.assertEqual(
            [(c["op"], c["full_name"], c["path"], c["revision"])
             for c in self.remote.calls],
            [("file-read", FLOW_REPO, FLOW_PATH, REVISION)],
            "fetched once at plan; readiness reads the cache")
        self.assertEqual(
            flow_extends.cache_reader(self.state)(
                f"{FLOW_REPO}:{FLOW_PATH}", REVISION), BASE)

    def test_the_plan_masks_only_the_pins_in_its_canary_scan(self):
        self._plan_and_apply()
        other = "ab12" * 10
        self.manifest.write_text(extends_manifest(
            extra=f"# stray token {other}\n"), encoding="utf-8")
        code, _, _ = self._cli("plan", "--repo", str(self.repo),
                               "--manifest", str(self.manifest),
                               "--state-dir", str(self.state),
                               "--out", str(self.tmp / "plan2.json"))
        plan = json.loads((self.tmp / "plan2.json").read_text())
        self.assertEqual(code, 1)
        self.assertEqual([c["source"] for c in plan["conflicts"]],
                         ["secret-canary"])

    def _blocked(self, code, report, expected):
        self.assertEqual(code, 1)
        self.assertEqual(report["verdict"], "not-ready")
        self.assertEqual(report["dispatch"], "denied")
        self.assertEqual(report["blocker_codes"], [expected])
        self.assertEqual(report["blockers"][0]["remediation"],
                         readiness.BLOCKER_REMEDIATION[expected])
        self.assertFalse(report["setup_enabled"])
        record = self._registration()
        self.assertEqual(record["readiness"]["verdict"], "not-ready",
                         "a ready registration stops being ready")
        self.assertEqual(record["readiness"]["dispatch"], "denied")
        event = SetupStore(str(self.state / "setup-state.json")) \
            .events("setup_checked")[-1]
        self.assertEqual(event["blocker_codes"], [expected])

    def test_a_base_that_cannot_be_fetched_is_flow_base_missing(self):
        self._plan_and_apply()
        self.assertEqual(self._readiness()[0], 0)
        self.manifest.write_text(extends_manifest(BUMPED),
                                 encoding="utf-8")
        code, report, _ = self._readiness()
        self._blocked(code, report, "flow-base-missing")

    def test_fetched_bytes_off_the_digest_are_a_mismatch_and_uncached(self):
        self._plan_and_apply()
        self.assertEqual(self._readiness()[0], 0)
        self.remote.files[(FLOW_REPO, FLOW_PATH, BUMPED)] = \
            BASE.replace(b"src/auth", b"src/other")
        self.manifest.write_text(extends_manifest(BUMPED),
                                 encoding="utf-8")
        code, report, _ = self._readiness()
        self._blocked(code, report, "flow-base-digest-mismatch")
        self.assertIsNone(flow_extends.cache_reader(self.state)(
            f"{FLOW_REPO}:{FLOW_PATH}", BUMPED))

    def test_a_base_that_fails_validation_is_flow_base_invalid(self):
        self._plan_and_apply()
        self.assertEqual(self._readiness()[0], 0)
        bad = BASE.replace(b"[testowner]", b"[mallory]")
        self.remote.files[(FLOW_REPO, FLOW_PATH, BUMPED)] = bad
        self.manifest.write_text(extends_manifest(BUMPED, bad),
                                 encoding="utf-8")
        code, report, _ = self._readiness()
        self._blocked(code, report, "flow-base-invalid")
        self.assertIn("mallory", report["blockers"][0]["detail"])

    def _declare_publication(self):
        self.manifest.write_text(extends_manifest(extra=PUBLICATION),
                                 encoding="utf-8")
        self._plan_and_apply()

    def test_an_unauthenticated_publication_identity_blocks(self):
        """#145 AC1."""
        self._declare_publication()
        code, report, _ = self._readiness(
            "publication-identity-unauthenticated")
        self._blocked(code, report, "publication-identity-unauthenticated")

    def test_a_publication_identity_without_write_access_blocks(self):
        """#145 AC2."""
        self._declare_publication()
        code, report, _ = self._readiness(
            "publication-identity-insufficient-permission")
        self._blocked(code, report,
                      "publication-identity-insufficient-permission")

    def test_live_readiness_moves_the_token_out_of_the_environment(self):
        """#145: the probes readiness spawns never inherit the
        publication token; only the publication reading gets it."""
        self._declare_publication()
        seen = {}

        def collect(**kw):
            seen.update(kw, inherited=PUBLICATION_VAR in os.environ)
            return readings()
        with mock.patch.dict(os.environ, {PUBLICATION_VAR: "tok-x"}), \
                mock.patch.object(readiness, "collect_readings",
                                  side_effect=collect):
            code, _, err = self._cli(
                "readiness", "--repo", str(self.repo),
                "--manifest", str(self.manifest), *self._setup_paths())
        self.assertEqual(code, 1, err)  # ready.json has no publication
        self.assertFalse(seen["inherited"])
        self.assertEqual(seen["publication_environ"],
                         {PUBLICATION_VAR: "tok-x"})

    def test_without_a_registration_nothing_is_registered(self):
        self.manifest.write_text(extends_manifest(BUMPED),
                                 encoding="utf-8")
        code, report, _ = self._readiness()
        self.assertEqual(code, 1)
        self.assertEqual(report["blocker_codes"], ["flow-base-missing"])
        self.assertEqual(report["registration"]["status"], "absent")
        self.assertIsNone(self._registration())


if __name__ == "__main__":
    unittest.main(verbosity=2)
