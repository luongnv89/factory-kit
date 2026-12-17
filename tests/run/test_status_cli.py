#!/usr/bin/env python3
"""``python3 -m factory_kit.run status`` end to end (issue #90).

The real CLI over a temp ``--state-dir``: a registered, ready repo
with a ``provider: none`` manifest, an intake store seeded with work,
and only the GitHub remote and the preflight readings patched (the
same seams ``TestBuildRefusals`` uses).

- AC3 — the text output is grouped by stage in flow order and carries
  no ANSI escape; ``--json`` carries the stage view plus the per-work
  blocks ``Driver.status()`` returns, unchanged, under ``work``.
- AC4 — status is read-only: event and queue row counts are unchanged
  and the recovery pass never runs.
- AC5 — the free-text reasons of the ``--json`` work blocks are
  redacted; a block with no secret is exactly ``Driver.status()``'s.
- AC7 — a watermark that is not ``fresh`` puts the driver's pause line
  first.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.config import paths, registration, schema  # noqa: E402
from factory_kit.durable.store import IntakeStore, work_key_for  # noqa: E402
from factory_kit.recovery import RecoveryService  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402

from tests.diagnostics.test_stage_view import _canaries  # noqa: E402
from tests.run.test_driver import READINGS, READY, VERSIONS  # noqa: E402
from tests.run.test_no_preview import _none_manifest  # noqa: E402

#: The keys of one ``Driver.status()`` block — the contract existing
#: ``--json`` consumers read.
BLOCK_KEYS = {"issue", "work_key", "state", "state_reason",
              "queue_state", "queue_reason", "attempts", "head_sha",
              "linked_pr", "verification", "preview", "approval",
              "merge", "flow_override"}


class StatusCli(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        _none_manifest(self.repo / ".factory-kit.yml")
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        self.eff = schema.load_manifest_file(
            self.repo / ".factory-kit.yml")
        registration.RegistrationStore(
            self.state / "registrations.json").register(
            self.eff, readiness=READY, supported_versions=VERSIONS)
        self.store = IntakeStore(self.state / "intake.db")
        remote = mock.Mock()
        remote.repository_identity.return_value = {
            "repo_id": self.eff["identity"]["repo_id"],
            "full_name": "o/r"}
        for patch in (
                mock.patch.object(run_cli, "GhCliRemote",
                                  return_value=remote),
                mock.patch.object(run_cli, "_preflight_readings",
                                  return_value=READINGS)):
            patch.start()
            self.addCleanup(patch.stop)

    def seed(self):
        queued = work_key_for("gh:R_1", 11, 1)
        self.store.insert_work(queued, "gh:R_1", "R_1", 11, 1, "t-11",
                               "pending", "fp", "rev", "{}", "c", "p")
        self.store.enqueue_work(queued, 1, state="queued")
        self.store.record_event("work_accepted", work_key=queued)
        parked = work_key_for("gh:R_1", 12, 1)
        self.store.insert_work(parked, "gh:R_1", "R_1", 12, 1, "t-12",
                               "pending", "fp", "rev", "{}", "c", "p")
        self.store.set_work_state(parked, "parked",
                                  reason="review-verdict-missing")
        self.store.enqueue_work(parked, 2, state="parked",
                                reason="review-verdict-missing")
        self.store.record_event("work_parked", work_key=parked,
                                reason="review-verdict-missing")
        return queued, parked

    def run_status(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_cli.main(["--state-dir", str(self.state),
                                 "status", "--repo", str(self.repo),
                                 *extra])
        self.assertEqual(code, 0)
        return out.getvalue()

    def snapshot(self):
        return (self.store.counts(), self.store.queue_rows(),
                self.store.work_rows(),
                self.store.reconcile_watermark())

    def test_text_grouped_by_flow_order_without_ansi(self):
        queued, parked = self.seed()
        self.store.update_reconcile_watermark(remote_state="fresh")
        text = self.run_status()
        self.assertNotIn("\x1b", text)
        self.assertTrue(text.startswith("FACTORY STATUS:"))
        flow = list(self.eff["flow"]["order"])
        enabled = [s for s in flow
                   if self.eff["flow"]["stages"][s]["enabled"]]
        positions = [text.index(f"Stage {name}:") for name in enabled]
        self.assertEqual(positions, sorted(positions))
        implement = text[text.index("Stage implement:"):
                         text.index("Stage review:")]
        self.assertIn(queued, implement)
        parked_block = text[text.index("Stage parked:"):]
        self.assertIn(parked, parked_block)
        self.assertIn("Stuck: 1", text)

    def test_json_is_the_stage_view_plus_the_work_blocks(self):
        _, parked = self.seed()
        out = json.loads(self.run_status("--json"))
        for key in ("flow", "banner", "stages", "stuck", "rules",
                    "remote", "repo", "work"):
            self.assertIn(key, out)
        self.assertEqual([s["work_key"] for s in out["stuck"]], [parked])
        # The previous per-work blocks, unchanged.
        driver = run_cli.build(type("A", (), {
            "repo": str(self.repo), "state_dir": str(self.state),
            "profile": "default", "board": None})(), recover=False)
        expected = json.loads(json.dumps(driver.status(), default=str))
        self.assertEqual(out["work"], expected["work"])
        self.assertEqual(out["repo"], expected["repo"])
        for block in out["work"]:
            self.assertEqual(set(block), BLOCK_KEYS)

    def test_json_work_reasons_never_carry_canaries(self):
        # AC5 — every SECRET_CANARY_RES shape, seeded in the free-text
        # reasons a work block carries (parked reason, queue reason,
        # verification reason), never reaches --json stdout.
        canaries = _canaries()
        self.assertEqual(len(canaries), len(schema.SECRET_CANARY_RES))
        for i, canary in enumerate(canaries):
            key = work_key_for("gh:R_1", 200 + i, 1)
            self.store.insert_work(key, "gh:R_1", "R_1", 200 + i, 1,
                                   f"t-{200 + i}", "pending", "fp", "rev",
                                   "{}", "c", "p")
            self.store.set_work_state(key, "parked",
                                      reason=f"remote said {canary}")
            self.store.enqueue_work(key, i + 1, state="parked",
                                    reason=f"queue said {canary}")
            with self.store.transact() as tx:
                tx.record_evidence(f"ev-{i}", work_key=key,
                                   status="unknown",
                                   reason=f"checks said {canary}")
        raw = self.run_status("--json")
        for canary in canaries:
            self.assertNotIn(canary, raw)
        work = json.loads(raw)["work"]
        self.assertEqual(len(work), len(canaries))
        for block in work:
            self.assertIn("[redacted]", block["state_reason"])
            self.assertIn("[redacted]", block["queue_reason"])
            self.assertIn("[redacted]", block["verification"]["reason"])

    def test_json_work_without_secrets_is_exactly_driver_status(self):
        self.seed()
        out = json.loads(self.run_status("--json"))
        driver = run_cli.build(type("A", (), {
            "repo": str(self.repo), "state_dir": str(self.state),
            "profile": "default", "board": None})(), recover=False)
        self.assertEqual(
            out["work"],
            json.loads(json.dumps(driver.status()["work"], default=str)))

    def test_read_only_and_no_recovery(self):
        self.seed()
        before = self.snapshot()
        with mock.patch.object(RecoveryService, "recover") as recover, \
                mock.patch.object(RecoveryService, "tick") as tick:
            self.run_status()
            self.run_status("--json")
        recover.assert_not_called()
        tick.assert_not_called()
        self.assertEqual(before, self.snapshot())
        self.assertEqual(
            self.store.event_rows("recovery_completed"), [])

    def test_status_selects_legacy_profile_without_state_dir(self):
        home = self.state.parent / ".hermes"
        named = home / "profiles" / "fk-ops" / "factory-kit"
        for directory, issue in ((home / "factory-kit", 21), (named, 42)):
            directory.mkdir(parents=True)
            registration.RegistrationStore(
                directory / "registrations.json").register(
                self.eff, readiness=READY, supported_versions=VERSIONS)
            store = IntakeStore(directory / "intake.db")
            key = work_key_for("gh:R_1", issue, 1)
            store.insert_work(key, "gh:R_1", "R_1", issue, 1, f"t-{issue}",
                              "pending", "fp", "rev", "{}", "c", "p")
            store.enqueue_work(key, 1, state="queued")
        with mock.patch.object(paths, "HERMES_HOME", home):
            for flags, issue in (([], 21), (["--profile", "fk-ops"], 42)):
                with self.subTest(flags=flags):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = run_cli.main(
                            [*flags, "status", "--repo", str(self.repo),
                             "--json"])
                    self.assertEqual(code, 0)
                    self.assertEqual(
                        [w["issue"]
                         for w in json.loads(out.getvalue())["work"]],
                        [issue])

    def test_stale_watermark_banner_first(self):
        self.seed()
        with self.store.transact() as tx:
            tx.update_reconcile_watermark(
                remote_state="stale", stale_since_epoch=1_800_000_000.0)
        first = self.run_status().splitlines()[0]
        self.assertEqual(
            first, "remote stale since 2027-01-15T08:00:00+00:00 — "
                   "evidence stages paused until reconciliation "
                   "succeeds")


class IsolatedLocalStatus(unittest.TestCase):
    """No manifest, no origin and no credentials: both front doors are
    exact local observations over a real git checkout."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        self.home = root / "home"
        self.xdg = root / "xdg"
        self.bin = root / "bin"
        for directory in (self.repo, self.home, self.xdg, self.bin):
            directory.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "a@example.test"],
                       cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "A"],
                       cwd=self.repo, check=True)
        (self.repo / "file").write_text("x", encoding="utf-8")
        subprocess.run(["git", "add", "file"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.repo,
                       check=True)
        os.symlink(shutil.which("git"), self.bin / "git")

    def env(self):
        return {"HOME": str(self.home), "XDG_STATE_HOME": str(self.xdg),
                "PATH": str(self.bin), "PYTHONPATH": str(ROOT),
                "TMPDIR": tempfile.gettempdir()}

    def run_front(self, module):
        argv = [sys.executable, "-m", module, "status", "--repo",
                str(self.repo)]
        argv += ["--json"] if module == "factory_kit.run" else \
            ["--format", "json"]
        return subprocess.run(argv, capture_output=True, text=True,
                              env=self.env(), timeout=60)

    def assert_empty_observation(self, proc):
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        out = json.loads(proc.stdout)
        self.assertEqual(out["repo"], str(self.repo))
        self.assertEqual(out["work"], [])
        self.assertEqual(out["stuck"], [])
        self.assertEqual(out["remote"], None)
        self.assertEqual(out["flow"], ["implement", "review", "publish",
                                       "verify", "preview", "approve",
                                       "merge"])
        self.assertEqual(
            [(stage["stage"], stage["count"], stage["items"])
             for stage in out["stages"]],
            [(stage, 0, []) for stage in
             ["implement", "review", "publish", "verify", "preview",
              "approve", "merge", "paused", "parked", "quarantined",
              "blocked", "completed", "canceled"]])
        self.assertEqual(set(out), {"flow", "banner", "stages", "stuck",
                                    "rules", "remote", "repo", "work",
                                    "now_epoch"})
        self.assertIsInstance(out["now_epoch"], float)
        self.assertEqual([p for base in (self.home, self.xdg)
                          for p in base.rglob("*")], [])

    def test_both_fronts_empty_git_only_exact_json_and_no_files(self):
        for module in ("factory_kit.run", "factory_kit"):
            with self.subTest(module=module):
                self.assert_empty_observation(self.run_front(module))

    def test_independent_bound_seeded_checkout_without_execution_services(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.home),
                                          "XDG_STATE_HOME": str(self.xdg)},
                             clear=False), \
                mock.patch.object(paths, "HERMES_HOME",
                                  self.home / ".hermes"), \
                mock.patch.object(run_cli, "build") as build, \
                mock.patch.object(run_cli, "GhCliRemote") as remote, \
                mock.patch.object(run_cli, "_preflight_readings") as preflight, \
                mock.patch.object(RecoveryService, "recover") as recover:
            state = paths.checkout_state(self.repo, "default",
                                         initialize=True).path
            store = IntakeStore(state / "intake.db")
            key = work_key_for("gh:R_local", 7, 1)
            store.insert_work(key, "gh:R_local", "R_local", 7, 1,
                              "task-7", "pending", "fp", "rev", "{}",
                              "c", "p")
            store.enqueue_work(key, 1, state="queued")
            store.close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = run_cli.main(["status", "--repo", str(self.repo),
                                     "--json"])
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual([w["work_key"] for w in payload["work"]], [key])
            for seam in (build, remote, preflight, recover):
                seam.assert_not_called()


if __name__ == "__main__":
    unittest.main()
