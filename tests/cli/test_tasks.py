#!/usr/bin/env python3
"""Task-board projection and serving tests (issue #216).

The local rows come from real ``factory_kit.run.local submit`` fixtures
over disposable repositories — never a dispatch. Hosted rows are durable
intake-store fixtures. The tests cover the board's closed display
vocabulary, heartbeat freshness, safe blocked labels, event ordering,
validated links, read-only observation and the authenticated HTTP path.
"""

import argparse
import http.client
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli.tasks import task_view  # noqa: E402
from factory_kit.config import schema  # noqa: E402
from factory_kit.durable.store import IntakeStore, _utcnow, work_key_for  # noqa: E402
from factory_kit.execution import local as fixture  # noqa: E402
from factory_kit.execution.limits import HEARTBEAT_TIMEOUT_S  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402

from tests.cli.test_main import _env  # noqa: E402
from tests.fixtures import setup_repo  # noqa: E402

SECRET = "ghp_taskboardSECRETvalue123"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True)


class TaskFixture(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.state = self.root / "state"
        self.repo.mkdir()
        self.state.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "tasks@example.test")
        _git(self.repo, "config", "user.name", "Task Test")
        (self.repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        _git(self.repo, "add", "seed.txt")
        _git(self.repo, "commit", "-qm", "initial")
        (self.repo / ".factory-kit.yml").write_text(
            setup_repo.manifest_text(), encoding="utf-8")
        self.store = IntakeStore(self.state / "intake.db")
        self.addCleanup(self.store.close)
        self.effective = schema.load_manifest_file(
            self.repo / ".factory-kit.yml")

    def submit(self, task_id="alpha", description="ordinary local input"):
        env = dict(os.environ, HOME=self.root,
                   XDG_STATE_HOME=str(self.root / "xdg"))
        proc = subprocess.run(
            [sys.executable, "-m", "factory_kit.run.local", "submit",
             "--repo", str(self.repo), "--state-dir", str(self.state),
             "--id", task_id, "--description", description],
            cwd=ROOT, capture_output=True, text=True, timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def view(self, *, now=None):
        return task_view(self.store, self.effective, str(self.state),
                         now=time.time() if now is None else now)

    def hosted(self, issue=11, generation=2, *, state="pending",
               queue_state="queued", reason=None, linked_pr=None,
               repo_id="R_TEST0001"):
        authority = f"gh:{repo_id}"
        key = work_key_for(authority, issue, generation)
        self.store.insert_work(key, authority, repo_id, issue, generation,
                               f"hosted-task-{issue}", "pending", "fp",
                               "rev", "{}", "c", "p")
        if state != "pending":
            self.store.set_work_state(key, state, reason=reason)
        self.store.enqueue_work(key, issue, state=queue_state,
                                reason=reason)
        self.store.record_event("work_accepted", work_key=key)
        if linked_pr is not None:
            self.store._q("UPDATE work SET linked_pr=? WHERE work_key=?",
                          (str(linked_pr), key))
        return key

    def activate_local(self, accepted, now):
        key = accepted["work_key"]
        self.store.set_work_state(key, "active")
        out = self.store.begin_execution_attempt(
            key, attempt_id=accepted["task_id"] + "-a01",
            role="implementation", task_id=accepted["task_id"],
            generation=accepted["generation"],
            session_id="session-" + SECRET, runtime="local-fixture",
            model="model-" + SECRET, skills="{}",
            config_digest="c", policy_digest="p",
            workspace="/tmp/raw-workspace-" + SECRET,
            limits="{}", now_epoch=now)
        self.assertEqual(out["outcome"], "active")
        return out["attempt_id"]

    def serialized(self, payload):
        return json.dumps(payload, sort_keys=True)


class LocalRows(TaskFixture):

    def test_empty_projection_is_exact(self):
        self.assertEqual(self.view(),
                         {"version": 1, "hosted": "unknown", "tasks": []})

    def test_submitted_local_task_is_queued_safe_and_read_only(self):
        accepted = self.submit(description="private input " + SECRET)
        before = (self.store.counts(), self.store.work_rows(),
                  self.store.queue_rows(), self.store.event_rows(),
                  self.store.attempt_record_rows())
        payload = self.view()
        after = (self.store.counts(), self.store.work_rows(),
                 self.store.queue_rows(), self.store.event_rows(),
                 self.store.attempt_record_rows())
        self.assertEqual(after, before)
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["hosted"], "unknown")
        self.assertEqual(len(payload["tasks"]), 1)
        row = payload["tasks"][0]
        self.assertRegex(row["display"], r"^local:[0-9a-f]{12}$")
        self.assertEqual(row["kind"], "local")
        self.assertEqual(row["generation"], 1)
        self.assertEqual(row["stage"], "implement")
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["harness"], "unknown")
        self.assertEqual(row["heartbeat"],
                         {"at": None, "freshness": "unknown"})
        self.assertIsNone(row["blocked_reason"])
        self.assertEqual(row["links"], {"checks": None, "worktree": None})
        self.assertEqual([a["label"] for a in row["activity"]],
                         ["work accepted"])
        self.assertRegex(row["activity"][0]["at"],
                         r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        raw = self.serialized(payload)
        for sensitive in (SECRET, "private input", accepted["task_id"],
                          accepted["work_key"], str(self.state)):
            self.assertNotIn(sensitive, raw)
        self.assertNotIn("task_id", raw)
        self.assertNotIn("work_key", raw)

    def test_active_attempt_is_fresh_then_stale_without_attempt_details(self):
        accepted = self.submit()
        now = 1_800_000_000.0
        attempt_id = self.activate_local(accepted, now)
        fresh = self.view(now=now + 30.0)["tasks"][0]
        self.assertEqual(fresh["state"], "active")
        self.assertEqual(fresh["harness"], "local-fixture")
        self.assertEqual(fresh["heartbeat"],
                         {"at": "2027-01-15T08:00:00Z",
                          "freshness": "fresh"})
        self.assertEqual(self.store.heartbeat(attempt_id, now - 61.0)
                         ["outcome"], "beat")
        stale = self.view(now=now)["tasks"][0]
        self.assertEqual(stale["heartbeat"]["freshness"], "stale")
        raw = self.serialized(stale)
        for sensitive in (SECRET, attempt_id, accepted["task_id"],
                          accepted["work_key"], "session-", "model-",
                          "raw-workspace"):
            self.assertNotIn(sensitive, raw)

    def test_missing_invalid_future_and_terminal_heartbeat_labels(self):
        accepted = self.submit()
        now = 1_800_000_000.0
        attempt_id = self.activate_local(accepted, now)
        for value in (None, "not-a-number", now + 1.0, 1e100):
            self.store._q("UPDATE attempt_records SET heartbeat_epoch=?"
                          " WHERE attempt_id=?", (value, attempt_id))
            row = self.view(now=now)["tasks"][0]
            self.assertEqual(row["heartbeat"],
                             {"at": None, "freshness": "unknown"}, value)
        self.store._q("UPDATE attempt_records SET heartbeat_epoch=?"
                      " WHERE attempt_id=?",
                      (now - HEARTBEAT_TIMEOUT_S - 100.0, attempt_id))
        self.assertEqual(self.store.finish_execution_attempt(
            attempt_id, verdict="accepted", outcome="completed",
            active_seconds=1.0, usage=None, duration_s=1.0)["outcome"],
            "completed")
        self.store.set_work_state(accepted["work_key"], "completed")
        row = self.view(now=now)["tasks"][0]
        ended_beat = now - HEARTBEAT_TIMEOUT_S - 100.0
        at = datetime.fromtimestamp(
            ended_beat, timezone.utc).isoformat(timespec="seconds").replace(
                "+00:00", "Z")
        self.assertEqual(row["state"], "terminal")
        self.assertEqual(row["heartbeat"],
                         {"at": at, "freshness": "historical"})

    def test_blocked_reasons_are_fixed_labels_or_unknown(self):
        safe = self.submit("safe")
        preview = self.submit("preview")
        unsafe = self.submit("unsafe")
        for accepted, reason in (
                (safe, "heartbeat-lost"),
                (preview, "preview-failed:deploy-ambiguous"),
                (unsafe, "operator pasted " + SECRET + " in a reason")):
            self.store.set_work_state(accepted["work_key"], "blocked",
                                      reason=reason)
            self.store.enqueue_work(accepted["work_key"], 10,
                                    state="blocked", reason=reason)
        rows = {r["display"]: r for r in self.view()["tasks"]}
        labels = sorted(r["blocked_reason"] for r in rows.values())
        self.assertEqual(labels,
                         ["the preview deployment failed",
                          "the worker heartbeat was lost", "unknown"])
        self.assertNotIn(SECRET, self.serialized(self.view()))

    def test_expected_worktree_is_relative_and_unexpected_paths_are_ignored(self):
        accepted = self.submit()
        key = accepted["work_key"]
        relative = Path("local") / "workspaces" / fixture.safe_name(key) / \
            fixture.safe_name(accepted["task_id"])
        expected = self.state / relative
        expected.mkdir(parents=True)
        self.assertIsNone(self.view()["tasks"][0]["links"]["worktree"],
                          "an empty directory is not a worktree")
        (expected / ".git").write_text("gitdir: fixture\n",
                                       encoding="utf-8")
        row = self.view()["tasks"][0]
        self.assertEqual(row["links"]["worktree"], relative.as_posix())
        self.assertNotIn(str(self.state), self.serialized(row))
        outside = self.root / "outside"
        outside.mkdir()
        renamed = self.root / "renamed-worktree"
        expected.rename(renamed)
        os.symlink(outside, expected)
        self.assertIsNone(self.view()["tasks"][0]["links"]["worktree"])


class HostedRows(TaskFixture):

    def test_hosted_links_watermark_approval_and_terminal_rows(self):
        awaiting = self.hosted(issue=12, generation=3, state="active",
                               queue_state="awaiting-approval",
                               reason="reviewed", linked_pr="123")
        terminal = self.hosted(issue=13, generation=1, state="completed",
                               queue_state="dispatched", linked_pr=124)
        self.assertIsNotNone(terminal)
        payload = self.view()
        self.assertEqual(payload["hosted"], "unknown")
        rows = {r["display"]: r for r in payload["tasks"]}
        self.assertEqual(sorted(rows), ["#12", "#13"])
        self.assertEqual(rows["#12"]["generation"], 3)
        self.assertEqual(rows["#12"]["state"], "awaiting approval")
        self.assertEqual(rows["#12"]["links"]["checks"],
                         "https://github.com/testowner/testrepo/pull/123/"
                         "checks")
        self.assertIsNone(rows["#12"]["links"]["worktree"])
        self.assertEqual(rows["#13"]["state"], "terminal")
        self.assertNotIn(awaiting, self.serialized(payload))

        self.store.update_reconcile_watermark(remote_state="fresh")
        self.assertEqual(self.view()["hosted"], "fresh")
        self.store.update_reconcile_watermark(remote_state="stale")
        self.assertEqual(self.view()["hosted"], "stale")

    def test_harness_allowlists_hermes_and_rejects_other_runtime_names(self):
        key = self.hosted(issue=22, state="active", queue_state="dispatched")
        out = self.store.begin_execution_attempt(
            key, attempt_id="hosted-attempt-1", role="implementation",
            task_id="hosted-task-22", generation=2, session_id="session",
            runtime="hermes-kanban", model="model", skills="{}",
            config_digest="c", policy_digest="p", workspace="/tmp/worker",
            limits="{}", now_epoch=time.time())
        self.assertEqual(out["outcome"], "active")
        self.assertEqual(self.view()["tasks"][0]["harness"], "Hermes")
        self.store._q("UPDATE attempt_records SET runtime='custom-runtime'"
                      " WHERE attempt_id='hosted-attempt-1'")
        self.assertEqual(self.view()["tasks"][0]["harness"], "unknown")

    def test_gate_hold_is_awaiting_approval(self):
        key = self.hosted(issue=21, state="active",
                          queue_state="awaiting-gate",
                          reason="gate:driver:approve")
        self.store.insert_gate_request(
            "gate-request-1", work_key=key, generation=2, gate_id="owner",
            before_stage="approve", binding="head", policy_digest="p",
            issued_at=_utcnow(), expires_epoch=time.time() + 300,
            authority_key="gh:R_TEST0001", repo_id="R_TEST0001",
            head_sha="a" * 40, matched_files=[], matched_digest="m")
        row = self.view()["tasks"][0]
        self.assertEqual(row["state"], "awaiting approval")
        labels = [a["label"] for a in row["activity"]]
        self.assertIn("gate required", labels)

    def test_invalid_hosted_identity_or_pull_number_has_no_checks_link(self):
        mismatched = self.hosted(issue=31, repo_id="R_OTHER", linked_pr=10)
        self.hosted(issue=32, linked_pr="0")
        text = self.hosted(issue=33, linked_pr="not-a-number")
        self.assertIsNotNone(mismatched)
        self.assertIsNotNone(text)
        rows = {r["display"]: r for r in self.view()["tasks"]}
        for display in ("#31", "#32", "#33"):
            self.assertIsNone(rows[display]["links"]["checks"], display)
        broken = dict(self.effective)
        broken["identity"] = dict(self.effective["identity"],
                                  owner="bad/owner")
        payload = task_view(self.store, broken, str(self.state),
                            now=time.time())
        self.assertNotIn("https://github.com", self.serialized(payload))

    def test_unavailable_hosted_watermark_does_not_hide_local_rows(self):
        self.submit("local-visible")
        self.hosted(issue=41)
        payload = self.view()
        self.assertEqual(payload["hosted"], "unknown")
        self.assertEqual(sorted(r["kind"] for r in payload["tasks"]),
                         ["hosted", "local"])
        with mock.patch.object(
                self.store, "reconcile_watermark",
                side_effect=sqlite3.OperationalError("offline")):
            payload = self.view()
        self.assertEqual(payload["hosted"], "unknown")
        self.assertEqual(sorted(r["kind"] for r in payload["tasks"]),
                         ["hosted", "local"])
        corrupt = {"remote_state": "fresh", "stale_since_epoch": 1e100,
                   "last_attempt_epoch": None, "last_success_epoch": None,
                   "updated_at": "not-a-date"}
        with mock.patch.object(self.store, "reconcile_watermark",
                               return_value=corrupt):
            payload = self.view()
        self.assertEqual(payload["hosted"], "unknown")
        self.assertEqual(len(payload["tasks"]), 2)


class ActivityRows(TaskFixture):

    def test_activity_is_newest_first_known_labeled_and_limited(self):
        key = self.hosted(issue=51)
        for kind in ("attempt_started", "attempt_finished"):
            self.store.record_event(kind, work_key=key,
                                    detail='{"secret":"' + SECRET + '"}')
        row = self.view()["tasks"][0]
        self.assertEqual([a["label"] for a in row["activity"]],
                         ["attempt ended", "attempt started",
                          "work accepted"])
        for event in row["activity"]:
            self.assertRegex(event["at"],
                             r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertEqual(sorted(event), ["at", "label"])
        self.assertNotIn(SECRET, self.serialized(row))

        for kind in ("work_parked", "work_resumed", "gate_required",
                     "review_recorded", "evidence_checked",
                     "merge_observed"):
            self.store.record_event(kind, work_key=key)
        activity = self.view()["tasks"][0]["activity"]
        self.assertEqual(len(activity), 6)
        self.assertEqual([a["label"] for a in activity],
                         ["merge observed", "checks observed",
                          "review recorded", "gate required",
                          "work resumed", "work parked"])
        self.store.record_event("not-a-registered-kind", work_key=key)
        labels = [a["label"] for a in self.view()["tasks"][0]["activity"]]
        self.assertNotIn("not-a-registered-kind", labels)


class ReadOnlyObservation(TaskFixture):

    def test_observe_status_projection_avoids_status_git_and_writes(self):
        self.submit()
        before = (self.store.counts(), self.store.work_rows(),
                  self.store.queue_rows(), self.store.event_rows())
        args = argparse.Namespace(repo=str(self.repo),
                                  state_dir=str(self.state),
                                  state_dir_source=None,
                                  profile="default", board=None)
        with mock.patch.object(run_cli, "work_status",
                               side_effect=AssertionError("status ran")), \
                mock.patch.object(run_cli, "git_read",
                                  side_effect=AssertionError("git ran")), \
                mock.patch.object(run_cli, "Driver",
                                  side_effect=AssertionError("driver ran")):
            self.store.close()
            payload = run_cli.observe_status(args, projection=task_view)
            self.store = IntakeStore(self.state / "intake.db")
            self.addCleanup(self.store.close)
        after = (self.store.counts(), self.store.work_rows(),
                 self.store.queue_rows(), self.store.event_rows())
        self.assertEqual(after, before)
        self.assertEqual(len(payload["tasks"]), 1)
        self.assertNotIn("work", payload)
        self.assertNotIn("repo", payload)



class ServeEndToEnd(TaskFixture):

    def test_factorykit_serve_serves_the_task_projection(self):
        accepted = self.submit("served")
        self.store.close()
        proc = subprocess.Popen(
            [sys.executable, "-m", "factory_kit", "serve", "--repo",
             str(self.repo), "--state-dir", str(self.state), "--port", "0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            cwd=self.root, env=_env())
        keyfile = None
        try:
            url = proc.stdout.readline().strip()
            keyline = proc.stdout.readline().strip()
            self.assertTrue(url.startswith("http://127.0.0.1:"), url)
            keyfile = Path(keyline.split(": ", 1)[1])
            code = keyfile.read_text(encoding="utf-8")
            port = int(url.rsplit(":", 1)[1].rstrip("/"))
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/api/v1/tasks",
                         headers={"Authorization": f"Bearer {code}"})
            response = conn.getresponse()
            body = response.read()
            conn.close()
            self.assertEqual(response.status, 200)
            payload = json.loads(body)
            self.assertEqual(len(payload["tasks"]), 1)
            self.assertEqual(payload["tasks"][0]["state"], "queued")
            self.assertNotIn(accepted["task_id"], body.decode())
            self.assertNotIn(accepted["work_key"], body.decode())
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
            _, stderr = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 130, stderr)
        if keyfile is not None:
            self.assertFalse(keyfile.exists())


if __name__ == "__main__":
    unittest.main()
