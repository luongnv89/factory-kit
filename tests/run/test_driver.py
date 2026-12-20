#!/usr/bin/env python3
"""The live driver's post-lane stage orchestration over scripted ports.

The composition is the same ``compose()`` the CLI uses — only the ports
are fixtures: a scripted remote (GitHub), a scripted preview provider
(Vercel), a scripted issue source, and a worker that mints a real git
worktree per dispatch so the driver's head/branch reads exercise real
git, not a mock's claim.

The staged walk asserts the full dogfood path in durable order:
opted-in issue → lane reviewed → review recorded → PR published+linked
→ pending checks wait → green → verified → preview verified → approval
requested → operator approve → merged → work completed + preview
terminated. Plus the serialization (a second issue never overlaps the
first), the registration-not-enabled refusal and the F12 stale-smoke →
resmoke → fresh-approval path.
"""

import contextlib
import fcntl
import itertools
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.config import (  # noqa: E402
    flow_extends,
    registration,
    schema,
)
from factory_kit.durable import store as durable  # noqa: E402
from factory_kit.events import schema as event_schema  # noqa: E402
from factory_kit.execution import plan as fkplan  # noqa: E402
from factory_kit.execution.harness import (  # noqa: E402
    HarnessRegistration,
    HarnessRegistry,
)
from factory_kit.execution.worker import (  # noqa: E402
    SessionHandle,
    WorkerError,
    WorkerResult,
    WorkerPort,
)
from factory_kit.preview import ScriptedPreview  # noqa: E402
from factory_kit.preview.port import PreviewError  # noqa: E402
from factory_kit.publication import OPERATION_PR_PUBLISH  # noqa: E402
from factory_kit.publication.remote import (  # noqa: E402
    RemoteError,
    ScriptedRemote,
)
from factory_kit.recovery.poller import ScriptedIssueSource  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402
from factory_kit.run.driver import (  # noqa: E402
    Driver,
    _plan_binding_reader,
    compose,
)
from factory_kit.triage.engine import (  # noqa: E402
    EngineError,
    EnginePending,
    TriageSubject,
)

MANIFEST = ROOT / "docs" / "examples" / "reference.factory-kit.yml"
READY = {
    "verdict": "ready",
    "dispatch": "allowed",
    "blockers": [],
    "checked_at": "2026-10-05T00:00:00Z",
}
VERSIONS = ["factory-kit/0.1.0", "manifest/1", "hermes/0.21.5"]
READINGS = {
    "tools": {
        "git": "/usr/bin/git",
        "gh": "/x/gh",
        "hermes": "/x/hermes",
        "vercel": "/x/vercel",
    },
    "models": {"openai-codex": {"authenticated": True, "available": ["gpt-6-luna"]}},
    "skills": {"issue-resolver": "0.19.0", "issue-pr-review": "0.19.0"},
}
BODY = "Intent.\n\n## Acceptance Criteria\n\n- [ ] A1. it works\n"
# The opt-in label's timeline event: the poller's sender (#68).
LABELED = [{"label": "factory-kit", "actor": "luongnv89", "created_at": "2026-10-05"}]
GREEN = [
    {
        "id": "1",
        "name": "Code Quality & Build",
        "status": "completed",
        "conclusion": "success",
        "app": "github-actions",
        "details_url": "https://ci.test/1",
    },
    {
        "id": "2",
        "name": "Security Scan",
        "status": "completed",
        "conclusion": "success",
        "app": "github-actions",
        "details_url": "https://ci.test/2",
    },
    {
        "id": "3",
        "name": "Test guard",
        "status": "completed",
        "conclusion": "success",
        "app": "github-actions",
        "details_url": "https://ci.test/3",
    },
]
PENDING = [dict(r, status="in_progress", conclusion=None) for r in GREEN]


def _git(repo, *argv):
    proc = subprocess.run(
        ["git", "-C", str(repo), *argv], capture_output=True, text=True, env=_GIT_ENV
    )
    assert proc.returncode == 0, (argv, proc.stderr)
    return proc.stdout.strip()


_GIT_ENV = dict(
    os.environ,
    GIT_AUTHOR_NAME="fk",
    GIT_AUTHOR_EMAIL="f@f",
    GIT_COMMITTER_NAME="fk",
    GIT_COMMITTER_EMAIL="f@f",
)


class DriverWorker(WorkerPort):
    """A worker that behaves like the Hermes adapter's *observable*
    surface: each dispatch turns the lane's empty workspace dir into a
    real git repo on the ``fk/issue-<n>-g<g>`` branch with one commit
    (the implementation "work"), and ``result_for`` re-reads the stored
    per-attempt terminal record — the restart-recovery surface."""

    def __init__(self):
        self.started = []
        self.results = {}  # attempt_id -> info dict
        self.cleaned = []
        self.calls = 0

    def start(self, ctx):
        self.calls += 1
        ws = ctx.workspace
        if ctx.role == "implementation":
            _git(ws, "init", "-b", f"fk/issue-{ctx.issue}-g{ctx.generation}")
            Path(ws, "change.txt").write_text(f"impl of issue {ctx.issue}\n")
            _git(ws, "add", "change.txt")
            _git(ws, "commit", "-m", f"implement #{ctx.issue}")
        # Review runs against the existing worktree the implementation
        # left — the same reuse contract the Hermes adapter asserts.
        head = _git(ws, "rev-parse", "HEAD")
        handle = SessionHandle(
            session_id=ctx.session_id,
            attempt_id=ctx.attempt_id,
            role=ctx.role,
            started_epoch=0.0,
            runtime_ref=f"t-{ctx.attempt_id}",
        )
        self.started.append(ctx)
        if ctx.role == "implementation":
            self.results[ctx.attempt_id] = {
                "kanban_task_id": handle.runtime_ref,
                "status": "done",
                "summary": "implemented",
                "observed_head": head,
                "metadata": {"head_sha": head, "acceptance": "passed"},
                "role": "implementation",
                "result": WorkerResult(verdict="completed", detail="implemented"),
            }
        else:
            self.results[ctx.attempt_id] = {
                "kanban_task_id": handle.runtime_ref,
                "status": "done",
                "summary": "approved: looks right",
                "observed_head": head,
                "metadata": {
                    "verdict": "approved",
                    "reviewed_sha": head,
                    "findings": [],
                },
                "role": "review",
                "result": WorkerResult(
                    verdict="approved", detail="approved: looks right"
                ),
            }
        return handle

    def heartbeat(self, handle):
        pass

    def collect(self, handle):
        return self.results[handle.attempt_id]["result"]

    def terminate(self, handle):
        return "confirmed"

    def result_for(self, attempt_id):
        return self.results.get(attempt_id)

    def cleanup_workspace(self, workspace, *, work, head):
        self.cleaned.append(str(workspace))

    @property
    def model_calls(self):
        return self.calls


class DriverWorld(unittest.TestCase):
    """One wired driver world: temp state dir + scripted ports."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.clock = [time.time()]
        self.logs = []
        self.eff = self._effective()
        self.eff["endpoint"]["merge"]["approval_channels"] = list(self.CHANNELS)
        self.repo_id = self.eff["identity"]["repo_id"]
        self.full_name = (
            f"{self.eff['identity']['owner']}/{self.eff['identity']['name']}"
        )
        self.registrations = registration.RegistrationStore(
            self.root / "registrations.json"
        )
        self.registrations.register(
            self.eff, readiness=READY, supported_versions=self.VERSIONS
        )
        self.store = durable.IntakeStore(self.root / "intake.db")
        self.remote = ScriptedRemote(self.repo_id, self.full_name)
        self.remote.actor_login = "luongnv89"
        # CI starts as soon as the branch lands: unscripted heads read
        # back as *pending* (status blocked + check-incomplete) — the
        # driver's wait path — while explicit ``checks[sha]`` rows
        # still drive the green/failed cases.
        orig_check_runs = self.remote.check_runs

        def check_runs(sha):
            rows = orig_check_runs(sha)
            return rows if rows else [dict(r) for r in PENDING]

        self.remote.check_runs = check_runs
        self.provider = ScriptedPreview(now=self._now)
        self.source = ScriptedIssueSource(
            self.repo_id,
            self.full_name,
            issues={
                42: {
                    "title": "Add the thing",
                    "body": BODY,
                    "labels": ["factory-kit"],
                    "state": "open",
                    "author": "luongnv89",
                    "timeline": LABELED,
                    "updated_at": "2026-10-05",
                }
            },
        )
        self.worker = DriverWorker()
        self.services = compose(
            store=self.store,
            registrations=self.registrations,
            effective=self.eff,
            worker=self.worker,
            remote=self.remote,
            preview_port=self.provider,
            issue_source=self.source,
            workspace_root=str(self.root / "ws"),
            readings=READINGS,
            now=self._now,
        )
        self.driver = Driver(
            str(self.repo),
            store=self.store,
            registrations=self.registrations,
            effective=self.eff,
            services=self.services,
            worker=self.worker,
            remote=self.remote,
            now=self._now,
            log=self.logs.append,
        )

    VERSIONS = VERSIONS
    CHANNELS = ("telegram", "operator-cli")

    def _effective(self):
        return schema.load_manifest_file(MANIFEST)

    def _now(self):
        return self.clock[0]

    def _accept(self, issue=42):
        env = {
            "delivery_id": f"d-{issue}",
            "channel": "reconciliation",
            "repo_id": self.repo_id,
            "repository": self.full_name,
            "issue": issue,
            "action": "reconcile",
            "sender": "luongnv89",
            "labels": ["factory-kit"],
            "issue_title": "t",
            "issue_body": BODY,
            "issue_revision": "2026-10-05",
        }
        ack = self.services.intake.deliver(env)
        assert ack["outcome"] == "accepted", ack
        return ack["work_key"]

    def _head(self, work_key):
        recs = self.store.attempt_record_rows(work_key)
        return _git(recs[-1]["workspace"], "rev-parse", "HEAD")


class TestLifecycle(DriverWorld):
    def test_full_stage_flow(self):
        work_key = self._accept(42)

        # Tick 1: lane dispatch (impl+review) → reviewed, then the
        # post-lane stages run immediately — review recorded, branch +
        # PR published and linked; checks pending → verify waits.
        report = self.driver.tick()
        self.assertEqual(report["lane"]["dispatched"], [work_key])
        self.assertEqual(self.store.queue_entry(work_key)["state"], "reviewed")
        self.assertEqual(self.store.get_work(work_key)["state"], "active")
        review = self.store.latest_review(work_key)
        self.assertIsNotNone(review)
        self.assertEqual(review["sha"], self._head(work_key))
        self.assertEqual(review["verdict"], "approved")
        work = self.store.get_work(work_key)
        self.assertTrue(work["linked_pr"])
        pr = self.remote.pulls[str(work["linked_pr"])]
        self.assertEqual(pr["head"], "fk/issue-42-g1")
        self.assertEqual(pr["base"], "main")
        self.assertEqual(pr["title"], "Add the thing (#42)")
        # Checks registered but pending — the gate waits *without*
        # writing an evidence row; a premature required-check-missing
        # failure would park the work on a lie.
        self.assertIsNone(self.store.latest_evidence(work_key))
        self.assertEqual(self.store.get_work(work_key)["state"], "active")

        # Tick 2: checks green → verified → preview deployed+smoked →
        # approval requested and presented.
        self.remote.checks[self._head(work_key)] = list(GREEN)
        report = self.driver.tick()
        ev = self.store.latest_evidence(work_key)
        self.assertEqual(ev["status"], "verified")
        st = self.services.preview.status(work_key)
        self.assertEqual(st["status"], "verified")
        req = self.services.approval.status(work_key)["live_request"]
        self.assertIsNotNone(req)
        self.assertEqual(req["state"], "awaiting")
        self.assertEqual(self.store.queue_entry(work_key)["state"], "awaiting-approval")
        self.assertTrue(
            any("--request" in line or "approve" in line for line in self.logs)
        )

        # Operator decision through the CLI-shaped surface.
        dec = self.services.approval.decide_operator(
            request_id=req["request_id"],
            github_login="luongnv89",
            verified_login="luongnv89",
            verdict="approve",
            host="test-host",
        )
        self.assertEqual(dec["outcome"], "approved")

        # Tick 3: merge lands — work completed + queue done, preview
        # terminated, workspace cleaned.
        report = self.driver.tick()
        self.assertEqual(self.store.get_work(work_key)["state"], "completed")
        self.assertEqual(self.store.queue_entry(work_key)["state"], "done")
        intent = self.store.merge_intent_for_request(req["request_id"])
        self.assertEqual(intent["state"], "merged")
        self.assertTrue(intent["merge_sha"])
        self.assertTrue(self.worker.cleaned)
        self.assertFalse(self.provider.deployments)
        self.assertEqual([c["op"] for c in self.provider.calls].count("remove"), 1)

    def test_post_lane_rejects_unowned_reviewed_workspace(self):
        key = self._accept(42)
        self.driver.tick()
        self.assertEqual(self.store.latest_review(key)["sha"], self._head(key))
        work = self.store.get_work(key)
        workspace = self.store.attempt_record_rows(key)[-1]["workspace"]

        class RejectingProvider:
            def validate_workspace(self, workspace, *, work):
                raise WorkerError("workspace ownership mismatch")

        provider = RejectingProvider()
        self.driver.cleanup = provider
        stages = []
        with (
            mock.patch.object(
                provider, "validate_workspace", wraps=provider.validate_workspace
            ) as validate,
            mock.patch.object(self.driver, "_stage_review") as review,
            mock.patch.object(self.driver, "_stage_publish") as publish,
        ):
            self.driver._stages(work, stages)
            validate.assert_called_once_with(workspace, work=work)
            review.assert_not_called()
            publish.assert_not_called()
        self.assertEqual(self.store.get_work(key)["state"], "parked")
        self.assertEqual(stages[-1]["reason"], "head-unreadable")

    def test_second_issue_never_overlaps_in_flight(self):
        first = self._accept(42)
        self.source.issues[43] = {
            "title": "Second",
            "body": BODY,
            "labels": ["factory-kit"],
            "state": "open",
            "author": "luongnv89",
            "timeline": LABELED,
            "updated_at": "x",
        }
        env = {
            "delivery_id": "d-43",
            "channel": "reconciliation",
            "repo_id": self.repo_id,
            "repository": self.full_name,
            "issue": 43,
            "action": "reconcile",
            "sender": "luongnv89",
            "labels": ["factory-kit"],
            "issue_title": "s",
            "issue_body": BODY,
            "issue_revision": "x",
        }
        ack = self.services.intake.deliver(env)
        second = ack["work_key"]
        self.assertEqual(ack["outcome"], "accepted")

        # The first tick dispatches only issue 42 (max_dispatch=1) and
        # while it is in post-lane flight the second never starts.
        self.driver.tick()
        self.assertEqual(
            [c.role for c in self.worker.started], ["implementation", "review"]
        )
        self.assertEqual(self._attempts(second), [])
        # Still in flight (awaiting checks): another tick leaves the
        # second untouched.
        self.driver.tick()
        self.assertEqual(self._attempts(second), [])

        # Land the first: green checks → approval → merge.
        self.remote.checks[self._head(first)] = list(GREEN)
        self.driver.tick()
        req = self.services.approval.status(first)["live_request"]
        self.services.approval.decide_operator(
            request_id=req["request_id"],
            github_login="luongnv89",
            verified_login="luongnv89",
            verdict="approve",
            host="t",
        )
        self.driver.tick()
        self.assertEqual(self.store.get_work(first)["state"], "completed")

        # Now the lane is free — the second dispatches on the next tick.
        report = self.driver.tick()
        self.assertEqual(report["lane"]["dispatched"], [second])
        self.assertEqual(self.store.queue_entry(second)["state"], "reviewed")

    def _attempts(self, work_key):
        return self.store.attempt_record_rows(work_key)


class TestLaneScoreSweep(DriverWorld):
    """#160 — every tick records the deterministic scores of each lane
    that reached a scored state, once, and never raises."""

    def test_tick_scores_a_finished_lane_once(self):
        work_key = self._accept(42)
        report = self.driver.tick()
        self.assertEqual(report["scored"], [])
        self.assertEqual(self.store.event_rows("lane_scored"), [])
        self.store.set_work_state(work_key, "parked", reason="deploy-ambiguous")
        self.assertEqual(self.driver.tick()["scored"], [work_key])
        events = self.store.event_rows("lane_scored")
        self.assertEqual(
            sorted(json.loads(e["detail"])["scorer"] for e in events),
            ["efficiency", "scope-discipline", "test-signal"],
        )
        for e in events:
            self.assertEqual(e["work_key"], work_key)
            detail = json.loads(e["detail"])
            self.assertTrue(
                event_schema.validate_event(
                    "lane_scored", dict(detail, work_key=work_key)
                )["ok"]
            )
        self.assertEqual(self.driver.tick()["scored"], [])
        self.assertEqual(len(self.store.event_rows("lane_scored")), 3)

    def test_sweep_failure_is_reported_not_raised(self):
        with mock.patch(
            "factory_kit.diagnostics.scorers.record_terminal_lane_scores",
            side_effect=durable.IntakeStoreError("disk full"),
        ):
            report = self.driver.tick()
        self.assertEqual(report["scored"], [])
        self.assertIn(
            {
                "stage": "lane-scores",
                "error": "IntakeStoreError",
                "detail": "disk full",
            },
            report["errors"],
        )


class TestClaimThroughTheDriver(DriverWorld):
    """#83 — the live composition claims the issue it dispatches and
    releases it after the merge; a refused label write never stops the
    post-lane stages."""

    LABEL = "agent:working"

    def _merge(self, work_key):
        self.remote.checks[self._head(work_key)] = list(GREEN)
        self.driver.tick()
        req = self.services.approval.status(work_key)["live_request"]
        self.services.approval.decide_operator(
            request_id=req["request_id"],
            github_login="luongnv89",
            verified_login="luongnv89",
            verdict="approve",
            host="t",
        )
        self.driver.tick()
        self.assertEqual(self.store.get_work(work_key)["state"], "completed")

    def _labels(self):
        return self.remote.issue_labels.get(42, [])

    def test_label_held_through_the_run_and_released_after_merge(self):
        work_key = self._accept(42)
        self.driver.tick()
        self.assertIn(self.LABEL, self._labels())
        self._merge(work_key)
        self.services.recovery.reconcile_once()
        self.assertNotIn(self.LABEL, self._labels())

    def test_refused_label_write_never_stops_the_stages(self):
        self.remote.faults["claim-label-add"] = "raise"
        work_key = self._accept(42)
        report = self.driver.tick()
        self.assertEqual(report["lane"]["dispatched"], [work_key])
        self.assertTrue(self.store.get_work(work_key)["linked_pr"])
        self.assertNotIn(self.LABEL, self._labels())
        del self.remote.faults["claim-label-add"]
        self.services.recovery.reconcile_once()  # the claim pass re-adds
        self.assertIn(self.LABEL, self._labels())
        self._merge(work_key)
        self.services.recovery.reconcile_once()
        self.assertNotIn(self.LABEL, self._labels())


class TestBuildRefusals(unittest.TestCase):
    def _repo(self, manifest_text=None):
        """A temp clone carrying ``manifest_text`` (or the shipped
        manifest) plus a ready registration in a temp state dir."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        repo.mkdir()
        if manifest_text is not None:
            (repo / ".factory-kit.yml").write_text(manifest_text)
        else:
            import shutil

            shutil.copy(MANIFEST, repo / ".factory-kit.yml")
        state = Path(tmp.name) / "state"
        state.mkdir()
        eff = schema.load_manifest_file(repo / ".factory-kit.yml")
        regs = registration.RegistrationStore(state / "registrations.json")
        regs.register(eff, readiness=READY, supported_versions=VERSIONS)
        args = type(
            "A",
            (),
            {
                "repo": str(repo),
                "state_dir": str(state),
                "profile": "default",
                "board": None,
            },
        )()
        return eff, args

    _PAGES_MANIFEST = None

    @classmethod
    def _pages_manifest(cls):
        if cls._PAGES_MANIFEST is None:
            cls._PAGES_MANIFEST = (
                MANIFEST.read_text()
                .replace("provider: vercel", "provider: github-pages")
                .replace(
                    "    smoke:",
                    "    build:\n"
                    '      commands: ["npm ci", "npm run build"]\n'
                    "      output_dir: dist\n"
                    "      base_env: SITE_BASE\n"
                    "    smoke:",
                    1,
                )
            )
        return cls._PAGES_MANIFEST

    def _build(self, eff, args, *, pages=None):
        fake_remote = mock.Mock()
        fake_remote.repository_identity.return_value = {
            "repo_id": eff["identity"]["repo_id"],
            "full_name": "o/r",
        }
        patches = [
            mock.patch.object(run_cli, "GhCliRemote", return_value=fake_remote),
            mock.patch.object(run_cli, "_preflight_readings", return_value=READINGS),
        ]
        if pages is not None:
            patches.append(mock.patch.object(run_cli, "GitHubPagesPreview", pages))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return run_cli.build(args, recover=False)

    _BASE = (
        b"flow:\n  gates:\n    security-areas:\n"
        b'      paths: ["src/auth/**"]\n      before: merge\n'
        b"      require: [luongnv89]\n"
    )
    _PINS = {
        "source": "luongnv89/factory-flows:flows/default.flow.yml",
        "revision": "5e6f7a8b9c" * 4,
        "digest": flow_extends.digest_of(_BASE),
    }

    def _extends_repo(self):
        """#91 — a ready registration whose manifest extends a base
        cached in the temp state dir, as setup leaves it."""
        text = MANIFEST.read_text().replace("factory_kit: 1", "factory_kit: 2", 1) + (
            "\nflow:\n  extends:\n"
            f'    source: "{self._PINS["source"]}"\n'
            f'    revision: "{self._PINS["revision"]}"\n'
            f'    digest: "{self._PINS["digest"]}"\n'
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        repo.mkdir()
        (repo / ".factory-kit.yml").write_text(text)
        state = Path(tmp.name) / "state"
        self.assertTrue(flow_extends.store_base(state, self._PINS, self._BASE))
        eff = schema.load_manifest_file(
            repo / ".factory-kit.yml", flow_base=flow_extends.cache_reader(state)
        )
        registration.RegistrationStore(state / "registrations.json").register(
            eff, readiness=READY, supported_versions=VERSIONS
        )
        args = type(
            "A",
            (),
            {
                "repo": str(repo),
                "state_dir": str(state),
                "profile": "default",
                "board": None,
            },
        )()
        target = next((state / "flows").rglob("*.yml"))
        return eff, args, target

    def _refused_without_remote(self, args, reason):
        with mock.patch.object(run_cli, "GhCliRemote") as gh:
            with self.assertRaises(run_cli.Refusal) as cm:
                run_cli.build(args, recover=False)
        self.assertEqual(cm.exception.reason, reason)
        gh.assert_not_called()

    def test_a_verified_base_cache_passes_the_manifest_check(self):
        eff, args, _ = self._extends_repo()
        self.assertIn("security-areas", eff["flow"]["gates"])
        # The build gets past the manifest and the remote identity to
        # the first preview precondition the temp clone lacks.
        with self.assertRaises(run_cli.Refusal) as cm:
            self._build(eff, args)
        self.assertEqual(cm.exception.reason, "vercel-project-unlinked")

    def test_missing_base_cache_refuses_before_any_remote_call(self):
        _, args, target = self._extends_repo()
        target.unlink()
        self._refused_without_remote(args, "flow-base-missing")

    def test_changed_base_cache_refuses_before_any_remote_call(self):
        _, args, target = self._extends_repo()
        target.write_bytes(self._BASE.replace(b"src/auth", b"src/x"))
        self._refused_without_remote(args, "flow-base-digest-mismatch")

    def test_invalid_cached_base_refuses_before_any_remote_call(self):
        # Setup caches any bytes that hash to the pin, so a base that
        # fails validation can sit in the cache; the driver names it.
        _, args, _ = self._extends_repo()
        bad = self._BASE.replace(b"[luongnv89]", b"[mallory]")
        pins = {
            **self._PINS,
            "revision": "9c8b7a6f5e" * 4,
            "digest": flow_extends.digest_of(bad),
        }
        self.assertTrue(flow_extends.store_base(args.state_dir, pins, bad))
        manifest = Path(args.repo) / ".factory-kit.yml"
        manifest.write_text(
            manifest.read_text()
            .replace(self._PINS["revision"], pins["revision"])
            .replace(self._PINS["digest"], pins["digest"])
        )
        self._refused_without_remote(args, "flow-base-invalid")

    def test_registration_not_enabled(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        repo.mkdir()
        # A valid manifest but no registration row at all → refused
        # before any remote call.
        import shutil

        shutil.copy(MANIFEST, repo / ".factory-kit.yml")
        state = Path(tmp.name) / "state"
        args = type(
            "A",
            (),
            {
                "repo": str(repo),
                "state_dir": str(state),
                "profile": "default",
                "board": None,
            },
        )()
        with self.assertRaises(run_cli.Refusal) as cm:
            run_cli.build(args, recover=False)
        self.assertEqual(cm.exception.reason, "registration-not-enabled")

    def test_unsupported_harness_refused_before_any_hermes_probe(self):
        for alter, name in itertools.product(("runtime", "role"), ("unknown", "pi")):
            with self.subTest(alter=alter, name=name):
                eff, args = self._repo()
                if alter == "runtime":
                    eff["runtime"]["name"] = name
                else:
                    eff["runtime"]["roles"]["review"]["harness"] = name
                with (
                    mock.patch.object(run_cli, "_manifest", return_value=eff),
                    mock.patch(
                        "factory_kit.execution.hermes.worker_profiles",
                        side_effect=AssertionError("hermes probe"),
                    ) as probe,
                ):
                    with self.assertRaises(run_cli.Refusal) as raised:
                        self._build(eff, args)
                self.assertEqual(raised.exception.reason, "unsupported-harness")
                probe.assert_not_called()

    def test_vibe_runtime_with_triage_stage_enabled_is_refused_at_build(self):
        """#249 AC1 at the composition root — a vibe manifest whose triage
        stage is enabled fails driver build with the named unsupported-harness
        refusal naming the missing triage capability (the Vibe registration
        binds results+cleanup only)."""
        eff, args = self._repo()
        eff["runtime"]["name"] = "vibe"
        eff["flow"]["stages"]["triage"]["enabled"] = True
        eff["endpoint"]["preview"]["provider"] = "none"
        with mock.patch.object(run_cli, "_manifest", return_value=eff):
            with self.assertRaises(run_cli.Refusal) as raised:
                self._build(eff, args)
        self.assertEqual(raised.exception.reason, "unsupported-harness")
        self.assertIn("triage", str(raised.exception))

    def test_preflight_readings_probe_is_hermes_scoped(self):
        from factory_kit.execution import hermes as hermes_mod

        effective = {
            "runtime": {
                "name": "hermes-kanban",
                "roles": {"implementation": {"model": "demo/model"}},
            }
        }
        with (
            mock.patch(
                "factory_kit.execution.hermes._auth_providers",
                return_value={"demo"},
            ) as auth,
            mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
        ):
            executable, models = hermes_mod.preflight_readings(
                effective, hermes_bin="fake-hermes"
            )
        self.assertEqual(executable, "/usr/bin/fake-hermes")
        self.assertEqual(
            models, {"demo": {"authenticated": True, "available": None}}
        )
        auth.assert_called_once_with("fake-hermes")

    def test_github_pages_provider_selects_pages_port(self):
        eff, args = self._repo(self._pages_manifest())
        captured = {}

        class FakePages:
            def __init__(self, **kw):
                captured.update(kw)

            def provider_name(self):
                return "github-pages"

            def _site(self):
                return "https://o.github.io/r/"

        self._build(eff, args, pages=FakePages)
        self.assertEqual(captured["base_env"], "SITE_BASE")
        self.assertEqual(captured["output_dir"], "dist")
        self.assertEqual(tuple(captured["build_commands"]), ("npm ci", "npm run build"))
        self.assertIn("/pages/", captured["worktree_dir"])
        self.assertEqual(captured["repo_root"], args.repo)
        self.assertEqual(
            captured["full_name"],
            f"{eff['identity']['owner']}/{eff['identity']['name']}",
        )

    def test_pages_not_configured_refusal(self):
        eff, args = self._repo(self._pages_manifest())

        class FakePages:
            def __init__(self, **kw):
                pass

            def provider_name(self):
                return "github-pages"

            def _site(self):
                from factory_kit.preview.port import PreviewError

                raise PreviewError("pages-not-configured: serves 'main':'/docs'")

        with self.assertRaises(run_cli.Refusal) as cm:
            self._build(eff, args, pages=FakePages)
        self.assertEqual(cm.exception.reason, "pages-not-configured")

    def test_vercel_provider_still_requires_link(self):
        eff, args = self._repo()  # shipped manifest → vercel
        with self.assertRaises(run_cli.Refusal) as cm:
            self._build(eff, args)
        self.assertEqual(cm.exception.reason, "vercel-project-unlinked")

    @classmethod
    def _triage_pages_manifest(cls):
        text = cls._pages_manifest().replace("factory_kit: 1", "factory_kit: 2", 1)
        text = text.replace(
            '    review:\n      model: "openai-codex/gpt-6-luna"\n',
            '    review:\n      model: "openai-codex/gpt-6-luna"\n'
            '    triage:\n      model: "openai-codex/gpt-6-luna"\n',
            1,
        )
        text = text.replace(
            '    issue-pr-review: "0.19.0"\n',
            '    issue-pr-review: "0.19.0"\n    issue-triage: "0.19.0"\n',
            1,
        )
        return text + (
            "\nflow:\n  stages:\n    triage:\n"
            "      enabled: true\n      role: triage\n"
            "      skill: issue-triage\n"
            "      engine: hermes-issue-triage\n"
        )

    def test_distinct_capability_providers_wire_without_fallback(self):
        eff, args = self._repo(self._triage_pages_manifest())

        class FakePages:
            def __init__(self, **kw):
                pass

            def provider_name(self):
                return "github-pages"

            def _site(self):
                return "https://o.github.io/r/"

        core = mock.Mock(spec=WorkerPort)
        results = mock.Mock()
        cleanup = mock.Mock()
        triage = mock.Mock()
        registry = HarnessRegistry(
            {
                "name": "default",
                "roles": {
                    "implementation": {"harness": "implementation-role"},
                    "review": {"harness": "review-role"},
                    "triage": {"harness": "triage-role"},
                },
            },
            {
                "default": HarnessRegistration(core),
                "implementation-role": HarnessRegistration(core, cleanup=cleanup),
                "review-role": HarnessRegistration(core, results=results),
                "triage-role": HarnessRegistration(core, triage=triage),
            },
        )
        with mock.patch.object(run_cli, "HarnessRegistry", return_value=registry):
            driver = self._build(eff, args, pages=FakePages)

        self.assertIs(driver.services.lane.worker, core)
        self.assertIs(driver.results, results)
        self.assertIs(driver.cleanup, cleanup)
        self.assertIs(driver.services.triage.engine.worker, triage)
        for optional in (
            "result_for",
            "cleanup_workspace",
            "triage_session",
            "cancel_triage",
        ):
            self.assertFalse(hasattr(core, optional))

        ctx = {
            "work_key": "wk-review",
            "head": "head-sha",
            "records": [
                {
                    "role": "review",
                    "ended": "done",
                    "attempt_id": "review-attempt",
                    "session_id": "review-session",
                }
            ],
        }
        stages = []
        results.result_for.return_value = None
        with mock.patch.object(
            driver.store, "latest_review", return_value=None
        ) as latest_review:
            self.assertFalse(driver._stage_review(ctx, stages))
        latest_review.assert_called_once_with("wk-review", "head-sha")
        results.result_for.assert_called_once_with("review-attempt")
        self.assertEqual(
            stages,
            [{"stage": "review", "outcome": "waiting", "reason": "result-unresolved"}],
        )

        ctx = {
            "work_key": "wk-merge",
            "work": {"work_key": "wk-merge"},
            "head": "verified-sha",
            "workspace": "/workspace/wk-merge",
            "live": {"request_id": "request-1"},
        }
        stages = []
        with (
            mock.patch.object(
                driver.services.merge,
                "merge",
                return_value={"outcome": "merged", "merge_sha": "merge-sha"},
            ) as merge,
            mock.patch.object(driver.services.preview, "terminate") as terminate,
        ):
            self.assertTrue(driver._stage_merge(ctx, stages))
        merge.assert_called_once_with("wk-merge", request_id="request-1")
        terminate.assert_called_once_with("wk-merge", reason="merged")
        cleanup.cleanup_workspace.assert_called_once_with(
            "/workspace/wk-merge", work={"work_key": "wk-merge"}, head="verified-sha"
        )

        engine = driver.services.triage.engine
        clock = [100.0]
        engine._clock = lambda: clock[0]
        engine.timeout_s = 10.0
        triage.triage_session.return_value = {
            "state": "pending",
            "task_id": "triage-task",
        }
        questions = {"in_scope": "Is the issue in scope? (yes/no)"}
        subject = TriageSubject(
            repository="o/r",
            issue=42,
            title="title",
            body="body",
            issue_digest="digest",
        )
        with self.assertRaises(EnginePending):
            engine.raw_answer(questions, subject)
        clock[0] += 11.0
        with self.assertRaises(EngineError) as caught:
            engine.raw_answer(questions, subject)
        self.assertEqual(caught.exception.cause, "engine-timeout")
        triage.cancel_triage.assert_called_once_with("triage-task")
        self.assertEqual(triage.triage_session.call_count, 2)
        request = triage.triage_session.call_args.args[0]
        self.assertEqual(request.key, engine.session_key(questions, subject))
        self.assertEqual(request.role, "triage")
        self.assertEqual(request.model, "openai-codex/gpt-6-luna")
        self.assertEqual(
            triage.triage_session.call_args_list,
            [mock.call(request), mock.call(request)],
        )


class TestCheckGrace(DriverWorld):
    """The publish→verify race: check-runs register asynchronously —
    the gate waits without an evidence row until every required
    context completed, one completed red, or the grace window since
    the pr-publish intent's commit elapsed."""

    def test_no_runs_waits_without_evidence(self):
        work_key = self._accept(42)
        self.remote.check_runs = lambda sha: []
        self.driver.tick()
        self.assertIsNone(self.store.latest_evidence(work_key))
        self.assertEqual(self.store.get_work(work_key)["state"], "active")

    def test_partial_runs_wait(self):
        work_key = self._accept(42)
        self.driver.tick()
        self._head(work_key)
        self.remote.check_runs = lambda sha: [
            GREEN[0],
            {**PENDING[1], "name": "Security Scan"},
        ]
        self.driver.tick()
        self.assertIsNone(self.store.latest_evidence(work_key))
        self.assertEqual(self.store.get_work(work_key)["state"], "active")

    def test_red_completed_runs_verify_and_park(self):
        work_key = self._accept(42)
        self.driver.tick()
        self._head(work_key)
        red = {**GREEN[1], "conclusion": "failure"}
        self.remote.check_runs = lambda sha: [dict(GREEN[0]), dict(red)]
        self.driver.tick()
        ev = self.store.latest_evidence(work_key)
        self.assertEqual(ev["status"], "failed")
        self.assertIn("check-conclusion", ev["reason"])
        self.assertEqual(self.store.get_work(work_key)["state"], "parked")

    def test_grace_elapsed_records_the_failure(self):
        work_key = self._accept(42)
        self.driver.tick()  # published; checks pending → wait
        self.remote.check_runs = lambda sha: []  # never registered
        # Grace runs from the pr-publish intent's created_at, which the
        # store stamps from the real wall clock, not self.clock: anchor
        # there so a slow setUp → publish cannot eat the margin.
        stamps = [
            durable._iso_to_epoch(intent["created_at"])
            for intent in self.store.intent_rows(work_key)
            if intent.get("operation") == OPERATION_PR_PUBLISH
        ]
        self.assertTrue(stamps, "no pr-publish intent to anchor grace")
        self.clock[0] = min(stamps) + 901  # past check_grace_s (900)
        self.driver.tick()
        ev = self.store.latest_evidence(work_key)
        self.assertEqual(ev["status"], "failed")
        self.assertIn("required-check-missing", ev["reason"])
        self.assertEqual(self.store.get_work(work_key)["state"], "parked")


class TestResmoke(DriverWorld):
    """F12: stale smoke evidence can never carry a merge — the driver
    re-observes the deployment and mints a *fresh* request."""

    def _to_approved(self):
        work_key = self._accept(42)
        self.driver.tick()
        self.remote.checks[self._head(work_key)] = list(GREEN)
        self.driver.tick()
        req = self.services.approval.status(work_key)["live_request"]
        dec = self.services.approval.decide_operator(
            request_id=req["request_id"],
            github_login="luongnv89",
            verified_login="luongnv89",
            verdict="approve",
            host="t",
        )
        assert dec["outcome"] == "approved", dec
        return work_key, req

    def test_stale_smoke_resmokes_then_requires_fresh_approval(self):
        work_key, req = self._to_approved()
        # Age the smoke past max_smoke_age_minutes (10) but inside the
        # request's 60-minute expiry.
        self.clock[0] += 11 * 60
        self.driver.tick()
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "active")
        # The stale grant was invalidated and a NEW request is live.
        old = self.store.get_approval_request(req["request_id"])
        self.assertNotEqual(old["state"], "approved")
        live = self.services.approval.status(work_key)["live_request"]
        self.assertIsNotNone(live)
        self.assertNotEqual(live["request_id"], req["request_id"])
        self.assertEqual(live["state"], "awaiting")
        # No merge intent was ever committed under the dead grant.
        self.assertEqual(self.store.merge_intent_rows(work_key), [])
        # A fresh approval then merges.
        self.services.approval.decide_operator(
            request_id=live["request_id"],
            github_login="luongnv89",
            verified_login="luongnv89",
            verdict="approve",
            host="t",
        )
        self.driver.tick()
        self.assertEqual(
            work["state"] if False else self.store.get_work(work_key)["state"],
            "completed",
        )


class TestRemoteWatermarkGate(DriverWorld):
    """While the reconcile watermark is not ``fresh`` the driver runs
    no post-lane stage and dispatches nothing — the verify → request →
    invalidate flap observed live during a ~25-minute outage."""

    def _to_reviewed(self):
        work_key = self._accept(42)
        self.driver.tick()  # dispatch + publish; checks wait
        self.assertTrue(self.store.get_work(work_key)["linked_pr"])
        return work_key

    def _go_stale(self):
        """Mark the watermark the way a >5-minute outage leaves it and
        keep every remote read failing so reconcile cannot refresh."""
        stale_since = self.clock[0] - 400.0
        with self.store.transact() as tx:
            tx.update_reconcile_watermark(
                remote_state="stale",
                last_attempt_epoch=stale_since,
                stale_since_epoch=stale_since,
            )
        self.source.faults["poll"] = "down"
        self.source.faults["observe"] = "down"
        import collections

        self.remote.faults = collections.defaultdict(lambda: "raise")

    def test_stale_watermark_pauses_then_fresh_resumes(self):
        work_key = self._to_reviewed()
        self.remote.checks[self._head(work_key)] = list(GREEN)
        self._go_stale()

        report = self.driver.tick()
        # Paused: no verification row, no approval request, no lane
        # dispatch, no stages — one log line per tick instead.
        self.assertIsNone(self.store.latest_evidence(work_key))
        self.assertEqual(self.store.approval_request_rows(work_key), [])
        self.assertEqual(report["stages"], {})
        self.assertIsNone(report["lane"])
        self.assertTrue(
            any(
                "evidence stages paused" in line and "remote stale" in line
                for line in self.logs
            ),
            self.logs,
        )
        self.assertEqual(len(self.worker.started), 2)  # impl+review

        # The remote answers again: the next due reconcile marks the
        # watermark fresh and the pipeline resumes where it stopped.
        self.source.faults.clear()
        self.remote.faults = {}
        self.clock[0] += 61  # past next_due (interval ≤60s)
        self.driver.tick()
        ev = self.store.latest_evidence(work_key)
        self.assertEqual(ev["status"], "verified")
        live = self.services.approval.status(work_key)["live_request"]
        self.assertIsNotNone(live)
        self.assertEqual(live["state"], "awaiting")


class TestErrorTails(DriverWorld):
    """Remote failures surface a redacted 200-char cause — bare
    ``remote unavailable`` was undiagnosable during the live outage."""

    _CANARY = "ghp_" + "x" * 24  # schema.SECRET_CANARY_RES hit

    def test_checks_gate_logs_redacted_tail(self):
        self._accept(42)
        self.driver.tick()

        def boom(sha):
            raise RemoteError(
                f"check-runs: HTTP 401 — credential {self._CANARY} "
                f"rejected by api.github.com"
            )

        self.remote.check_runs = boom
        self.driver.tick()
        line = next(l for l in self.logs if "remote unavailable" in l)
        self.assertIn("HTTP 401", line)
        self.assertIn("[redacted]", line)
        self.assertNotIn(self._CANARY, line)

    def test_stage_error_reports_redacted_tail(self):
        work_key = self._accept(42)
        self.driver.tick()
        self.remote.checks[self._head(work_key)] = list(GREEN)

        def boom(*a, **kw):
            raise PreviewError(f"deploy refused: auth {self._CANARY} invalid")

        self.services.preview.deploy_preview = boom
        report = self.driver.tick()
        self.assertTrue(report["errors"])
        detail = report["errors"][0]["detail"]
        self.assertIn("[redacted]", detail)
        self.assertNotIn(self._CANARY, detail)
        self.assertLessEqual(len(detail), 200)
        self.assertTrue(any("[redacted]" in l for l in self.logs))


class TestCliNoRecover(unittest.TestCase):
    """approve/reject/status/retry run as second processes beside a
    live ``watch`` — they build with ``recover=False`` so the running
    driver stays recovery's only owner (seen live: an approve printed
    ``recovery_completed``)."""

    def _args(self):
        return type(
            "A",
            (),
            {
                "repo": "/x",
                "state_dir": "/x/state",
                "profile": "d",
                "board": None,
                "request": "apr-1",
                "actor": "u",
                "reason": "r",
                "issue": 3,
            },
        )()

    def _driver(self):
        driver = mock.MagicMock()
        driver.status.return_value = {"repo": "/x", "work": []}
        driver.stage_view.return_value = {
            "flow": [],
            "banner": None,
            "stages": [],
            "stuck": [],
        }
        driver.remote.actor_identity.return_value = {"login": "u"}
        driver.services.approval.decide_operator.return_value = {"outcome": "approved"}
        driver.services.lane.request_retry.return_value = {
            "outcome": "retry-authorized"
        }
        driver.effective = {"identity": {"repo_id": "R_x"}}
        return driver

    def test_status_never_builds_an_execution_driver(self):
        with (
            mock.patch.object(run_cli, "build") as build,
            mock.patch.object(
                run_cli,
                "observe_status",
                return_value={"flow": [], "stages": [], "work": []},
            ),
        ):
            run_cli.cmd_status(self._args())
        build.assert_not_called()

    def test_decide_and_retry_never_recover(self):
        for cmd in (run_cli.cmd_approve, run_cli.cmd_reject, run_cli.cmd_retry):
            driver = self._driver()
            with mock.patch.object(run_cli, "build", return_value=driver) as build:
                cmd(self._args())
            self.assertIs(build.call_args.kwargs.get("recover"), False, cmd.__name__)


class TestSmokeAwareApproval(DriverWorld):
    """The presented request names its approve-before deadline. An
    awaiting request is re-smoked and re-minted ONLY once its smoke
    evidence has already aged past max_smoke_age — the request can no
    longer merge by then, so re-keying loses nothing, and the fresh
    observation pushes the deadline a full window out (at most once
    per window). Inside the window the request id is stable, so an
    operator's ``approve --request <id>`` never hits a rotated id.
    An ``approved`` grant is never touched."""

    def _to_awaiting(self):
        work_key = self._accept(42)
        self.driver.tick()
        self.remote.checks[self._head(work_key)] = list(GREEN)
        self.driver.tick()
        live = self.services.approval.status(work_key)["live_request"]
        assert live is not None and live["state"] == "awaiting", live
        return work_key, live

    def _smokes(self):
        return [c for c in self.provider.calls if c["op"] == "smoke"]

    def test_presentation_logs_approve_before(self):
        work_key, live = self._to_awaiting()
        deadline = self.driver._smoke_deadline(work_key)
        expect = time.strftime(
            "%H:%M:%S UTC", time.gmtime(min(float(live["expires_epoch"]), deadline))
        )
        self.assertTrue(
            any(f"approve before {expect}" in line for line in self.logs), self.logs
        )

    def test_awaiting_request_is_stable_inside_the_window(self):
        """The default 10-minute window: several ticks below the smoke
        deadline keep the same request id — zero resmokes."""
        work_key, live = self._to_awaiting()
        before = len(self._smokes())
        for _ in range(3):
            self.clock[0] += 60.0  # 180s into the 600s window
            self.driver.tick()
            cur = self.services.approval.status(work_key)["live_request"]
            self.assertEqual(cur["request_id"], live["request_id"])
        self.assertEqual(len(self._smokes()), before)
        self.assertFalse(any("re-smoked" in l for l in self.logs))

    def test_expired_smoke_resmokes_once_and_mints_fresh_request(self):
        work_key, live = self._to_awaiting()
        before = len(self._smokes())
        self.clock[0] += 601.0  # past observed_at + 600s
        self.driver.tick()
        self.assertEqual(len(self._smokes()), before + 1)
        old = self.store.get_approval_request(live["request_id"])
        self.assertNotEqual(old["state"], "awaiting")
        fresh = self.services.approval.status(work_key)["live_request"]
        self.assertIsNotNone(fresh)
        self.assertNotEqual(fresh["request_id"], live["request_id"])
        self.assertEqual(fresh["state"], "awaiting")
        self.assertTrue(any("re-smoked" in l for l in self.logs), self.logs)
        # The fresh observation reset the deadline — the next tick
        # does not resmoke again (at most once per smoke window).
        self.clock[0] += 30.0
        self.driver.tick()
        self.assertEqual(len(self._smokes()), before + 1)
        self.assertEqual(
            self.services.approval.status(work_key)["live_request"]["request_id"],
            fresh["request_id"],
        )

    def _evidence_count(self, work_key):
        return len([r for r in self.store.evidence_rows() if r["work_key"] == work_key])

    def test_awaiting_request_on_unchanged_head_writes_no_evidence(self):
        """#74 AC2: while a live request binds the current head and its
        required checks are unchanged, ticks write no evidence rows and
        never call verify()."""
        work_key, live = self._to_awaiting()
        rows = self._evidence_count(work_key)
        verify = mock.Mock(wraps=self.services.verifier.verify)
        self.services.verifier.verify = verify
        for _ in range(3):
            self.clock[0] += 60.0
            report = self.driver.tick()
        self.assertEqual(self._evidence_count(work_key), rows)
        verify.assert_not_called()
        self.assertEqual(
            self.services.approval.status(work_key)["live_request"]["request_id"],
            live["request_id"],
        )
        self.assertIn(
            {
                "stage": "verify",
                "status": "verified",
                "reason": "bound-by-live-request",
            },
            report["stages"][work_key],
        )

    def test_non_required_check_finishing_keeps_the_request(self):
        """#74 AC1 at the driver: a third-party app's run finishing
        after the request was presented leaves it live."""
        work_key = self._accept(42)
        self.driver.tick()
        head = self._head(work_key)
        socket = {
            "id": "9",
            "name": "Socket Security: Project Report",
            "status": "in_progress",
            "conclusion": None,
            "app": "socket-security",
            "details_url": "https://socket.test/9",
        }
        self.remote.checks[head] = list(GREEN) + [socket]
        self.driver.tick()
        live = self.services.approval.status(work_key)["live_request"]
        self.assertEqual(live["state"], "awaiting")
        self.remote.checks[head] = list(GREEN) + [
            dict(socket, status="completed", conclusion="success")
        ]
        self.clock[0] += 35.0
        self.driver.tick()
        cur = self.services.approval.status(work_key)["live_request"]
        self.assertEqual(cur["request_id"], live["request_id"])
        self.assertEqual(cur["state"], "awaiting")

    def test_required_check_regression_still_voids_the_request(self):
        """#74 AC3 at the driver: a required check re-run that fails on
        the same head is recorded and voids the live request."""
        work_key, live = self._to_awaiting()
        head = self._head(work_key)
        self.remote.checks[head] = [
            dict(GREEN[0], id="3", conclusion="failure"),
            GREEN[1],
        ]
        self.clock[0] += 30.0
        self.driver.tick()
        self.assertEqual(self.store.latest_evidence(work_key)["status"], "failed")
        self.assertEqual(
            self.store.get_approval_request(live["request_id"])["state"], "invalidated"
        )
        self.assertIsNone(self.services.approval.status(work_key)["live_request"])

    def test_contract_change_still_voids_the_request(self):
        """A changed verification contract on an unchanged head and
        unchanged checks still re-verifies (``contract-changed``)."""
        work_key, live = self._to_awaiting()
        self.eff["verification"]["required_checks"]["conclusions"] = [
            "success",
            "neutral",
        ]
        self.clock[0] += 30.0
        self.driver.tick()
        ev = self.store.latest_evidence(work_key)
        self.assertEqual((ev["status"], ev["reason"]), ("stale", "contract-changed"))
        self.assertEqual(
            self.store.get_approval_request(live["request_id"])["state"], "invalidated"
        )

    def test_check_order_does_not_move_the_evidence(self):
        """The same required runs listed in another order are the same
        evidence — no re-verify, the request stays."""
        work_key, live = self._to_awaiting()
        rows = self._evidence_count(work_key)
        self.remote.checks[self._head(work_key)] = list(reversed(GREEN))
        self.clock[0] += 30.0
        self.driver.tick()
        self.assertEqual(self._evidence_count(work_key), rows)
        self.assertEqual(
            self.services.approval.status(work_key)["live_request"]["request_id"],
            live["request_id"],
        )

    def test_invalidated_request_reverifies_on_the_next_tick(self):
        """Once the live request dies (here: evidence marked stale by
        a reconcile), the next tick verifies afresh."""
        work_key, live = self._to_awaiting()
        rows = self._evidence_count(work_key)
        self.services.verifier.mark_stale(work_key, "remote-base-moved")
        self.assertEqual(
            self.store.get_approval_request(live["request_id"])["state"], "invalidated"
        )
        self.clock[0] += 30.0
        self.driver.tick()
        self.assertGreater(self._evidence_count(work_key), rows + 1)
        self.assertEqual(self.store.latest_evidence(work_key)["status"], "verified")

    def test_approved_request_is_never_resmoked(self):
        work_key, live = self._to_awaiting()
        dec = self.services.approval.decide_operator(
            request_id=live["request_id"],
            github_login="luongnv89",
            verified_login="luongnv89",
            verdict="approve",
            host="t",
        )
        assert dec["outcome"] == "approved", dec
        self.clock[0] += 30.0
        before = len(self._smokes())
        self.driver.tick()
        self.assertEqual(len(self._smokes()), before)
        self.assertEqual(self.store.get_work(work_key)["state"], "completed")


# ---------------------------------------------------------------------------
# Declared gates in the driver (#100, part 3 of #89)
# ---------------------------------------------------------------------------


def gated_manifest(gates_yaml):
    """The reference manifest at schema 2 with ``gates_yaml`` under
    ``flow.gates``."""
    text = MANIFEST.read_text(encoding="utf-8")
    text = text.replace("factory_kit: 1", "factory_kit: 2", 1)
    return text + "\nflow:\n  gates:\n" + gates_yaml


#: Matches every opted-in issue (the intake label), before merge.
MERGE_GATE = """\
    release-review:
      labels: [factory-kit]
      before: merge
      require: [luongnv89]
"""

#: A labels gate the opted-in issue does not carry.
OTHER_LABEL_GATE = """\
    design-needed:
      labels: [needs-design]
      before: merge
      require: [luongnv89]
"""

#: A semantic-only gate: it applies unless a classifier says "no".
WHEN_GATE = """\
    billing:
      when: "Does this change touch billing?"
      before: merge
      require: [luongnv89]
"""


class ScriptedAnswer:
    """A classifier port that answers every question the same way, or
    raises."""

    ref = "scripted/1"

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def classify(self, question, subject):
        self.calls.append(question)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


class GatedDriverWorld(DriverWorld):
    """The driver world over a schema-2 manifest declaring ``GATES``."""

    GATES = MERGE_GATE
    VERSIONS = VERSIONS + ["manifest/2"]

    def _effective(self):
        return schema.load_manifest(gated_manifest(self.GATES))

    def _gate_rows(self, work_key):
        return self.store.gate_request_rows(work_key)

    def _gate_required(self, work_key):
        return [
            e
            for e in self.store.event_rows("gate_required")
            if e["work_key"] == work_key
        ]

    def _decide_gate(self, request_id, verdict="approve"):
        return self.services.gates.decide_operator(
            request_id=request_id,
            github_login="luongnv89",
            verified_login="luongnv89",
            verdict=verdict,
            host="t",
        )

    def _through_preview(self, work_key):
        """Lane + review + publish, then green checks: verify and
        preview pass on the second pass."""
        self.driver.tick()
        self.remote.checks[self._head(work_key)] = list(GREEN)
        self.driver.tick()
        self.assertEqual(self.store.latest_evidence(work_key)["status"], "verified")
        self.assertEqual(self.services.preview.status(work_key)["status"], "verified")

    def _assert_held_before_merge(self, work_key):
        queued = self.store.queue_entry(work_key)
        self.assertEqual(queued["state"], "awaiting-gate")
        self.assertEqual(queued["reason"], "gate:driver:merge")
        self.assertEqual(self.store.get_work(work_key)["state"], "active")
        # No stage effect past the gate: no merge request, no merge.
        self.assertEqual(self.store.approval_request_rows(work_key), [])
        self.assertEqual(self.store.merge_intent_rows(work_key), [])
        self.assertEqual(self.remote.mergers, {})
        [row] = [r for r in self._gate_rows(work_key) if r["state"] == "awaiting"]
        return row


class TestMergeGate(GatedDriverWorld):
    """Parent AC3 (driver side) and AC7."""

    def test_gate_holds_before_merge_and_the_merge_approval_stays(self):
        work_key = self._accept(42)
        self._through_preview(work_key)
        gate = self._assert_held_before_merge(work_key)
        self.assertEqual(gate["gate_id"], "release-review")
        self.assertEqual(gate["before_stage"], "merge")
        self.assertEqual(gate["head_sha"], self._head(work_key))
        self.assertTrue(any(gate["request_id"] in line for line in self.logs))

        # Another pass reuses the live request: no second request, no
        # second gate_required event.
        self.driver.tick()
        self._assert_held_before_merge(work_key)
        self.assertEqual(
            [r["request_id"] for r in self._gate_rows(work_key)], [gate["request_id"]]
        )
        self.assertEqual(len(self._gate_required(work_key)), 1)

        # The gate is approved and consumed: only now is the merge
        # request minted, and the merge waits on its own approval.
        self.assertEqual(self._decide_gate(gate["request_id"])["outcome"], "approved")
        self.driver.tick()
        self.assertEqual(
            self.store.get_gate_request(gate["request_id"])["state"], "consumed"
        )
        live = self.services.approval.status(work_key)["live_request"]
        self.assertIsNotNone(live)
        self.assertEqual(live["state"], "awaiting")
        self.assertEqual(self.store.queue_entry(work_key)["state"], "awaiting-approval")
        self.assertEqual(self.store.merge_intent_rows(work_key), [])

        # A consumed gate grant is not merge authority: the merge does
        # not run while the merge request awaits.
        self.driver.tick()
        self.assertEqual(self.store.merge_intent_rows(work_key), [])
        self.assertEqual(self.store.get_work(work_key)["state"], "active")

        dec = self.services.approval.decide_operator(
            request_id=live["request_id"],
            github_login="luongnv89",
            verified_login="luongnv89",
            verdict="approve",
            host="t",
        )
        self.assertEqual(dec["outcome"], "approved")
        self.driver.tick()
        self.assertEqual(self.store.get_work(work_key)["state"], "completed")
        intent = self.store.merge_intent_for_request(live["request_id"])
        self.assertEqual(intent["state"], "merged")
        # The merge stage re-read the consumed grant: never re-prompted.
        self.assertEqual(len(self._gate_required(work_key)), 1)
        self.assertEqual(len(self._gate_rows(work_key)), 1)

    def test_rejected_gate_parks_with_its_reason(self):
        work_key = self._accept(42)
        self._through_preview(work_key)
        gate = self._assert_held_before_merge(work_key)
        self.assertEqual(
            self._decide_gate(gate["request_id"], "reject")["outcome"], "rejected"
        )
        self.driver.tick()
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"], "gate-rejected:release-review")
        self.assertEqual(self.store.queue_entry(work_key)["state"], "parked")
        self.assertEqual(self.store.approval_request_rows(work_key), [])
        self.assertEqual(self.store.merge_intent_rows(work_key), [])

    def test_lapsed_gate_parks_with_its_reason(self):
        work_key = self._accept(42)
        self._through_preview(work_key)
        gate = self._assert_held_before_merge(work_key)
        self.clock[0] = gate["expires_epoch"] + 1
        self.driver.tick()
        self.assertEqual(
            self.store.get_gate_request(gate["request_id"])["state"], "expired"
        )
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"], "gate-lapsed:release-review:expired")
        self.assertEqual(self.store.approval_request_rows(work_key), [])


class TestLaneGateThroughTheDriver(GatedDriverWorld):
    """A gate before implement holds the dispatch in the composed
    driver: no worker session starts, and the operator is shown the
    request to decide."""

    GATES = """\
    design-needed:
      labels: [factory-kit]
      before: implement
      require: [luongnv89]
"""

    def test_dispatch_is_held_and_the_request_presented(self):
        work_key = self._accept(42)
        report = self.driver.tick()
        self.assertEqual(report["lane"]["dispatched"], [])
        self.assertEqual(self.worker.started, [])
        self.assertEqual(self.store.attempt_record_rows(work_key), [])
        queued = self.store.queue_entry(work_key)
        self.assertEqual(queued["state"], "awaiting-gate")
        self.assertEqual(queued["reason"], "gate:lane:implement")
        [gate] = self._gate_rows(work_key)
        self.assertTrue(
            any(f"--request {gate['request_id']}" in line for line in self.logs)
        )
        # A lane hold is the lane's: the driver never drives it.
        self.assertEqual(self.driver._post_lane_rows(), [])

        self._decide_gate(gate["request_id"])
        report = self.driver.tick()
        self.assertEqual(report["lane"]["dispatched"], [work_key])
        self.assertEqual(
            [c.role for c in self.worker.started], ["implementation", "review"]
        )
        self.assertEqual(
            self.store.get_gate_request(gate["request_id"])["state"], "consumed"
        )


class TestNonMatchingGate(GatedDriverWorld):
    """A declared gate whose labels the issue lacks never holds."""

    GATES = OTHER_LABEL_GATE

    def test_gate_that_does_not_match_never_holds(self):
        work_key = self._accept(42)
        self._through_preview(work_key)
        self.assertEqual(self._gate_rows(work_key), [])
        self.assertEqual(self.store.queue_entry(work_key)["state"], "awaiting-approval")
        live = self.services.approval.status(work_key)["live_request"]
        self.assertEqual(live["state"], "awaiting")


class TestWhenGate(GatedDriverWorld):
    """A ``when:`` gate fails closed without a classifier (the live CLI
    composition builds the driver with none)."""

    GATES = WHEN_GATE

    def _driver_with(self, classifier):
        self.driver = Driver(
            str(self.repo),
            store=self.store,
            registrations=self.registrations,
            effective=self.eff,
            services=self.services,
            worker=self.worker,
            remote=self.remote,
            now=self._now,
            log=self.logs.append,
            classifier=classifier,
        )

    def test_without_a_classifier_the_when_gate_applies(self):
        self.assertIsNone(self.driver.classifier)
        work_key = self._accept(42)
        self._through_preview(work_key)
        gate = self._assert_held_before_merge(work_key)
        self.assertEqual(gate["gate_id"], "billing")

    def test_a_classifier_error_applies_the_gate(self):
        self._driver_with(ScriptedAnswer(TimeoutError("slow")))
        work_key = self._accept(42)
        self._through_preview(work_key)
        self._assert_held_before_merge(work_key)

    def test_a_later_no_never_lifts_an_undecided_request(self):
        classifier = ScriptedAnswer("yes")
        self._driver_with(classifier)
        work_key = self._accept(42)
        self._through_preview(work_key)
        gate = self._assert_held_before_merge(work_key)
        # Evaluation only adds gates: the live request stays required.
        classifier.answer = "no"
        self.driver.tick()
        self.assertEqual(
            self._assert_held_before_merge(work_key)["request_id"], gate["request_id"]
        )

    def test_an_explicit_no_lets_the_work_through(self):
        classifier = ScriptedAnswer("No.")
        self._driver_with(classifier)
        work_key = self._accept(42)
        self._through_preview(work_key)
        self.assertEqual(self._gate_rows(work_key), [])
        self.assertIn("Does this change touch billing?", classifier.calls)
        self.assertEqual(self.store.queue_entry(work_key)["state"], "awaiting-approval")


# ---------------------------------------------------------------------------
# Out-of-plan files as review findings (#109, part 4 of #82)
# ---------------------------------------------------------------------------

#: The plan the scripted planning session reports.
PLAN = {
    "files": ["a.py", "docs/**"],
    "tasks": [{"id": "T1", "summary": "Do A", "criteria": ["A1"]}],
    "tests": ["a unit test for A"],
    "risks": [],
}

#: What the scripted reviewer reports.
REVIEWER_FINDINGS = ["nit: name the helper"]


def plan_manifest():
    """The reference manifest at schema 2 with the plan stage enabled."""
    text = MANIFEST.read_text(encoding="utf-8")
    text = text.replace("factory_kit: 1", "factory_kit: 2", 1)
    return text + (
        "\nflow:\n  stages:\n    plan:\n"
        "      enabled: true\n      role: implementation\n"
    )


class OutOfPlanWorker(DriverWorker):
    """A plan session that reports ``PLAN``, an implementation that
    branches off a ``main`` base commit (so the driver can read the
    diff) and changes ``a.py``, ``docs/x.md`` and ``b.py``, and a
    reviewer that approves with ``REVIEWER_FINDINGS``. ``on_review``
    runs as the review session starts."""

    def __init__(self):
        super().__init__()
        self.on_review = None

    def start(self, ctx):
        ws = ctx.workspace
        if ctx.role == "plan":
            self.calls += 1
            self.started.append(ctx)
            self.results[ctx.attempt_id] = {
                "kanban_task_id": f"t-{ctx.attempt_id}",
                "status": "done",
                "role": "plan",
                "metadata": {"plan": PLAN},
                "result": WorkerResult(verdict="completed", metadata={"plan": PLAN}),
            }
            return SessionHandle(
                session_id=ctx.session_id,
                attempt_id=ctx.attempt_id,
                role="plan",
                started_epoch=0.0,
                runtime_ref=f"t-{ctx.attempt_id}",
            )
        if ctx.role == "implementation":
            _git(ws, "init", "-b", "main")
            Path(ws, "base.txt").write_text("base\n")
            _git(ws, "add", "base.txt")
            _git(ws, "commit", "-m", "base")
            _git(ws, "checkout", "-b", f"fk/issue-{ctx.issue}-g{ctx.generation}")
            Path(ws, "docs").mkdir()
            for name in ("a.py", "docs/x.md", "b.py"):
                Path(ws, name).write_text(f"{name}\n")
            _git(ws, "add", "-A")
            _git(ws, "commit", "-m", f"implement #{ctx.issue}")
            self.calls += 1
            head = _git(ws, "rev-parse", "HEAD")
            self.started.append(ctx)
            self.results[ctx.attempt_id] = {
                "kanban_task_id": f"t-{ctx.attempt_id}",
                "status": "done",
                "summary": "implemented",
                "observed_head": head,
                "metadata": {"head_sha": head, "acceptance": "passed"},
                "role": "implementation",
                "result": WorkerResult(verdict="completed", detail="implemented"),
            }
            return SessionHandle(
                session_id=ctx.session_id,
                attempt_id=ctx.attempt_id,
                role=ctx.role,
                started_epoch=0.0,
                runtime_ref=f"t-{ctx.attempt_id}",
            )
        if self.on_review is not None:
            self.on_review(ctx)
        handle = super().start(ctx)
        self.results[ctx.attempt_id]["metadata"]["findings"] = list(REVIEWER_FINDINGS)
        return handle


class OutOfPlanWorld(DriverWorld):
    """The driver world with the plan stage on and ``OutOfPlanWorker``."""

    VERSIONS = VERSIONS + ["manifest/2"]

    def _effective(self):
        return schema.load_manifest(plan_manifest())

    def setUp(self):
        super().setUp()
        self.worker = OutOfPlanWorker()
        self.services = compose(
            store=self.store,
            registrations=self.registrations,
            effective=self.eff,
            worker=self.worker,
            remote=self.remote,
            preview_port=self.provider,
            issue_source=self.source,
            workspace_root=str(self.root / "ws"),
            readings=READINGS,
            now=self._now,
        )
        self.driver = Driver(
            str(self.repo),
            store=self.store,
            registrations=self.registrations,
            effective=self.eff,
            services=self.services,
            worker=self.worker,
            remote=self.remote,
            now=self._now,
            log=self.logs.append,
        )

    def _changed_files(self, work_key):
        ws = self.store.attempt_record_rows(work_key)[-1]["workspace"]
        return sorted(
            _git(ws, "diff", "--name-only", "--no-renames", "main", "HEAD").splitlines()
        )

    def _findings(self, review):
        findings = review["findings"]
        return json.loads(findings) if isinstance(findings, str) else findings


class TestOutOfPlanFindings(OutOfPlanWorld):
    """Parent AC4: the review reports changed files outside the plan."""

    def test_one_out_of_plan_finding_next_to_the_reviewers(self):
        work_key = self._accept(42)
        self.driver.tick()
        self.assertEqual(
            [c.role for c in self.worker.started], ["plan", "implementation", "review"]
        )
        live = self.store.live_plan(work_key)
        self.assertEqual(live["files"], ["a.py", "docs/**"])
        self.assertEqual(self._changed_files(work_key), ["a.py", "b.py", "docs/x.md"])
        review = self.store.latest_review(work_key, self._head(work_key))
        self.assertIsNotNone(review)
        self.assertEqual(review["verdict"], "approved")
        self.assertEqual(
            self._findings(review), ["out-of-plan: b.py"] + REVIEWER_FINDINGS
        )
        # Reported, never a hold: the work goes on to publish.
        self.assertTrue(self.store.get_work(work_key)["linked_pr"])
        self.assertEqual(self.store.get_work(work_key)["state"], "active")

    def test_out_of_plan_findings_stay_within_the_caps(self):
        work_key = self._accept(42)
        long_name = "/".join(["d" * 50] * 6) + "/f.py"  # > 300 chars
        long_findings = [f"reviewer {i}" for i in range(25)]
        original = OutOfPlanWorker.start

        def start(worker, ctx):
            handle = original(worker, ctx)
            if ctx.role == "implementation":
                ws = ctx.workspace
                Path(ws, long_name).parent.mkdir(parents=True)
                Path(ws, long_name).write_text("x\n")
                _git(ws, "add", "-A")
                _git(ws, "commit", "-m", "long")
                head = _git(ws, "rev-parse", "HEAD")
                info = worker.results[ctx.attempt_id]
                info["observed_head"] = head
                info["metadata"]["head_sha"] = head
            elif ctx.role == "review":
                worker.results[ctx.attempt_id]["metadata"]["findings"] = list(
                    long_findings
                )
            return handle

        with mock.patch.object(OutOfPlanWorker, "start", start):
            self.driver.tick()
        review = self.store.latest_review(work_key, self._head(work_key))
        findings = self._findings(review)
        self.assertEqual(len(findings), 20)
        self.assertTrue(all(len(f) <= 300 for f in findings))
        # The kit's own findings come first, so a long reviewer list
        # cannot push them out.
        self.assertEqual(findings[0], "out-of-plan: b.py")
        self.assertEqual(findings[1], ("out-of-plan: " + long_name)[:300])
        self.assertEqual(findings[2:], long_findings[:18])


class TestNoLivePlanKeepsTodaysFindings(OutOfPlanWorld):
    """With no live plan the review record's findings are exactly the
    reviewer's, for the same out-of-plan head."""

    def test_plan_invalidated_before_the_review_is_recorded(self):
        work_key = self._accept(42)

        def invalidate(ctx):
            self.assertIsNotNone(self.store.live_plan(work_key))
            self.store.invalidate_plan(work_key, "issue-edited")

        self.worker.on_review = invalidate
        self.driver.tick()
        self.assertIsNone(self.store.live_plan(work_key))
        self.assertIn("b.py", self._changed_files(work_key))
        review = self.store.latest_review(work_key, self._head(work_key))
        self.assertEqual(self._findings(review), REVIEWER_FINDINGS)

    def test_unreadable_diff_adds_nothing(self):
        work_key = self._accept(42)
        with mock.patch.object(Driver, "_diff_listing", return_value=None):
            self.driver.tick()
        review = self.store.latest_review(work_key, self._head(work_key))
        self.assertEqual(self._findings(review), REVIEWER_FINDINGS)


class TestStageDisabledKeepsTodaysFindings(OutOfPlanWorld):
    """The default flow (no plan stage) over the same worker and head.
    A recorded plan row left over from a run with the stage on changes
    nothing."""

    VERSIONS = VERSIONS

    def _effective(self):
        return schema.load_manifest_file(MANIFEST)

    def test_stage_disabled_ignores_a_leftover_plan_row(self):
        work_key = self._accept(42)
        plan = fkplan.parse_plan(PLAN)
        self.store.record_plan(
            "plan-left",
            work_key=work_key,
            generation=1,
            binding_fingerprint=_plan_binding_reader(self.source, self.services.intake)(
                self.store.get_work(work_key)
            ),
            plan_digest=fkplan.plan_digest(plan),
            files=list(plan.files),
            plan=plan.as_dict(),
        )
        self.driver.tick()
        self.assertEqual(
            [c.role for c in self.worker.started], ["implementation", "review"]
        )
        self.assertIsNotNone(self.store.live_plan(work_key))
        self.assertIn("b.py", self._changed_files(work_key))
        review = self.store.latest_review(work_key, self._head(work_key))
        self.assertEqual(self._findings(review), REVIEWER_FINDINGS)


class TestRunLock(unittest.TestCase):
    """``tick`` under ``hermes cron`` (#72): a tick that still holds
    ``<state-dir>/run.lock`` makes the next one exit 1
    ``driver-already-running`` before it builds anything, so a long lane
    session never runs beside a second driver."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        self.argv = [
            "--state-dir",
            str(self.state),
            "tick",
            "--repo",
            str(Path(tmp.name) / "repo"),
        ]

    def _tick(self, build):
        err = io.StringIO()
        with (
            mock.patch.object(run_cli, "build", build),
            contextlib.redirect_stderr(err),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            rc = run_cli.main(self.argv)
        return rc, err.getvalue()

    def test_held_lock_refuses_before_build(self):
        self.state.mkdir()
        fd = os.open(self.state / "run.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        build = mock.Mock(side_effect=AssertionError("build reached"))
        rc, err = self._tick(build)
        self.assertEqual(rc, 1)
        self.assertIn(
            f"✗ driver-already-running: another driver holds {self.state / 'run.lock'}",
            err,
        )
        build.assert_not_called()

    def test_running_tick_blocks_the_next_until_it_exits(self):
        driver = mock.MagicMock()
        driver.tick.return_value = {"lane": None, "stages": []}
        build = mock.Mock(return_value=driver)
        held = []
        self.addCleanup(lambda: [os.close(fd) for fd in held])
        real_locked = run_cli._locked

        def locked(args, log):
            fd = real_locked(args, log)
            held.append(fd)
            return fd

        with mock.patch.object(run_cli, "_locked", locked):
            rc, _ = self._tick(build)
            self.assertEqual(rc, 0)
            self.assertEqual(build.call_count, 1)
            # The first tick's lock is still held, as while its lane
            # session runs: the next tick is refused.
            rc, err = self._tick(build)
            self.assertEqual(rc, 1)
            self.assertIn("driver-already-running", err)
            self.assertEqual(build.call_count, 1)
            os.close(held.pop())  # the first tick exits
            rc, _ = self._tick(build)
            self.assertEqual(rc, 0)
            self.assertEqual(build.call_count, 2)
            os.close(held.pop())


# ---------------------------------------------------------------------------
# #86 — live Telegram leg: one approval message and one park message per
# allowlisted chat, restart-safe through the outbox


TELEGRAM_CHATS = [-100111, -100222]


class TelegramDriverWorld(DriverWorld):
    """The driver world with two allowlisted chats and a capturing
    transport wired through ``compose(transport=…)``."""

    def _effective(self):
        eff = super()._effective()
        eff["authorization"]["telegram_chats"] = list(TELEGRAM_CHATS)
        return eff

    def setUp(self):
        super().setUp()
        self.sent = []
        self.services, self.driver = self._build(self.store)

    def _transport(self, dest, text):
        self.sent.append((dest, text))

    def _build(self, store, *, log=None):
        services = compose(
            store=store,
            registrations=self.registrations,
            effective=self.eff,
            worker=self.worker,
            remote=self.remote,
            preview_port=self.provider,
            issue_source=self.source,
            workspace_root=str(self.root / "ws"),
            readings=READINGS,
            now=self._now,
            transport=self._transport,
        )
        driver = Driver(
            str(self.repo),
            store=store,
            registrations=self.registrations,
            effective=self.eff,
            services=services,
            worker=self.worker,
            remote=self.remote,
            now=self._now,
            log=log or self.logs.append,
        )
        return services, driver

    def _messages(self, prefix):
        return [(d, t) for d, t in self.sent if t.startswith(prefix)]

    def _to_awaiting(self):
        work_key = self._accept(42)
        self.driver.tick()
        self.remote.checks[self._head(work_key)] = list(GREEN)
        self.driver.tick()
        live = self.services.approval.status(work_key)["live_request"]
        assert live is not None and live["state"] == "awaiting", live
        return work_key, live


class TestApprovalMessage(TelegramDriverWorld):
    def _assert_one_per_chat(self, work_key, live):
        msgs = self._messages("Ready to approve:")
        self.assertEqual(
            sorted(d for d, _ in msgs), sorted(f"telegram:{c}" for c in TELEGRAM_CHATS)
        )
        row = self.store.get_approval_request(live["request_id"])
        for _, text in msgs:
            self.assertIn(row["pr_url"], text)
            self.assertIn(f"Head: {self._head(work_key)}", text)
            self.assertIn("Add the thing (#42)", text)
            self.assertIn(
                "Approve: python3 -m factory_kit.run approve "
                f"--repo {self.driver.repo} --request "
                f"{live['request_id']}",
                text,
            )
            self.assertIn("Reject: python3 -m factory_kit.run reject", text)
            self.assertIn("Required checks: ", text)
            self.assertIn("Review: approved; open findings: 0", text)

    def test_one_message_per_chat_across_ticks_and_restart(self):
        work_key, live = self._to_awaiting()
        self._assert_one_per_chat(work_key, live)
        # A second tick sends nothing new.
        self.clock[0] += 30.0
        self.driver.tick()
        self._assert_one_per_chat(work_key, live)
        # A freshly built driver over the same database (restart).
        store2 = durable.IntakeStore(self.root / "intake.db")
        _, driver2 = self._build(store2)
        self.clock[0] += 30.0
        driver2.tick()
        self._assert_one_per_chat(work_key, live)

    def test_crash_before_the_send_still_yields_the_message(self):
        """The request committed but the process died before the send:
        the next awaiting tick sends it, once per chat."""
        work_key = self._accept(42)
        self.driver.tick()
        self.remote.checks[self._head(work_key)] = list(GREEN)
        with mock.patch.object(Driver, "_notify_approval", return_value=None):
            self.driver.tick()
        self.assertEqual(self._messages("Ready to approve:"), [])
        live = self.services.approval.status(work_key)["live_request"]
        self.assertEqual(live["state"], "awaiting")
        self.clock[0] += 30.0
        self.driver.tick()
        self._assert_one_per_chat(work_key, live)

    def test_tick_drains_a_pending_row(self):
        """An outage leaves the approval rows pending; the next tick's
        drain delivers them exactly once."""
        down = [True]

        def flaky(dest, text):
            if down[0]:
                raise OSError("hermes down")
            self.sent.append((dest, text))

        self._transport = flaky
        self.services, self.driver = self._build(self.store)
        work_key, live = self._to_awaiting()
        self.assertEqual(self.sent, [])
        down[0] = False
        self.clock[0] += 30.0
        report = self.driver.tick()
        self.assertTrue(
            any(r.get("outcome") == "delivered" for r in report["notifications"])
        )
        self._assert_one_per_chat(work_key, live)


class TestParkMessage(TelegramDriverWorld):
    def test_driver_park_sends_one_message_per_chat(self):
        work_key = self._accept(42)
        self.driver._park(
            work_key, "head-unreadable", "no readable head in the bound workspace"
        )
        msgs = self._messages("Parked:")
        self.assertEqual(
            sorted(d for d, _ in msgs), sorted(f"telegram:{c}" for c in TELEGRAM_CHATS)
        )
        for _, text in msgs:
            self.assertIn("issue #42", text)
            self.assertIn("Reason: head-unreadable", text)
            self.assertIn("Next: Check the bound workspace", text)
            self.assertIn(
                f"python3 -m factory_kit.run retry --repo "
                f"{self.driver.repo} --issue 42",
                text,
            )

    def test_open_blocking_findings_park_sends_the_reason(self):
        from factory_kit.execution import findings as fkfindings

        work_key = self._accept(42)
        self.driver.tick()
        head = self._head(work_key)
        self.store.record_review_round(
            work_key,
            generation=1,
            attempt_id="rev-extra",
            head_sha=head,
            findings=fkfindings.parse_findings(
                [
                    {
                        "id": "F1",
                        "severity": "major",
                        "category": "correctness",
                        "path": "change.txt",
                        "line": 1,
                        "evidence": "inverted",
                    }
                ]
            ),
        )
        self.remote.checks[head] = list(GREEN)
        self.driver.tick()
        self.assertEqual(
            self.store.get_work(work_key)["parked_reason"], "open-blocking-findings"
        )
        msgs = self._messages("Parked:")
        self.assertEqual(len(msgs), len(TELEGRAM_CHATS))
        for _, text in msgs:
            self.assertIn("Reason: open-blocking-findings", text)
            self.assertIn("Detail: open findings: F1", text)
            self.assertIn("Next: Fix the open blocking findings", text)
        self.assertEqual(self._messages("Ready to approve:"), [])

    def _park_elsewhere(self, work_key, reason, detail):
        """A park committed by a service other than the driver (the
        lane, preview, verification, steering…): no notifier call."""
        with self.store.transact() as tx:
            tx.set_work_state(work_key, "parked", reason=reason)
            tx.enqueue_work(
                work_key, tx.next_seq(), state="parked", reason=reason, detail=detail
            )
            tx.record_event(
                "work_parked", work_key=work_key, reason=reason, detail=detail
            )

    def test_tick_sweep_notifies_a_park_from_any_service(self):
        work_key = self._accept(42)
        self._park_elsewhere(
            work_key, "deploy-ambiguous", "two deployments for one head"
        )
        self.assertEqual(self._messages("Parked:"), [])
        report = self.driver.tick()
        self.assertEqual(report["parks"], [work_key])
        msgs = self._messages("Parked:")
        self.assertEqual(
            sorted(d for d, _ in msgs), sorted(f"telegram:{c}" for c in TELEGRAM_CHATS)
        )
        for _, text in msgs:
            self.assertIn("issue #42", text)
            self.assertIn("Reason: deploy-ambiguous", text)
            self.assertIn("Detail: two deployments for one head", text)
            self.assertIn("Next: ", text)
        # Later ticks and a restarted driver send nothing new.
        self.clock[0] += 30.0
        self.assertEqual(self.driver.tick()["parks"], [])
        _, driver2 = self._build(durable.IntakeStore(self.root / "intake.db"))
        self.clock[0] += 30.0
        self.assertEqual(driver2.tick()["parks"], [])
        self.assertEqual(len(self._messages("Parked:")), len(TELEGRAM_CHATS))

    def test_sweep_does_not_resend_a_recovery_park(self):
        """A recovery park already sent its message (at ``high``); the
        sweep finds it in the outbox and sends no second copy."""
        work_key = self._accept(42)
        self.services.recovery._park(
            work_key, "remote-irreconcilable", source="poll", severity="high"
        )
        self.assertEqual(len(self._messages("Parked:")), len(TELEGRAM_CHATS))
        self.assertEqual(self.driver.tick()["parks"], [])
        self.assertEqual(len(self._messages("Parked:")), len(TELEGRAM_CHATS))

    def test_sweep_skips_a_park_older_than_the_window(self):
        """A park older than PARK_NOTICE_WINDOW_S on the driver's clock
        gets no message from the sweep; a fresh one does."""
        import datetime

        from factory_kit.notifications.format import PARK_NOTICE_WINDOW_S

        old = self._accept(42)
        self._park_elsewhere(old, "plan-failed", None)
        self.clock[0] += PARK_NOTICE_WINDOW_S + 3600.0
        fresh = self._accept(43)
        with mock.patch(
            "factory_kit.durable.store._utcnow",
            return_value=datetime.datetime.fromtimestamp(
                self.clock[0], datetime.timezone.utc
            ).isoformat(timespec="milliseconds"),
        ):
            self._park_elsewhere(fresh, "plan-failed", None)
        report = self.driver.tick()
        self.assertEqual(report["parks"], [fresh])
        msgs = self._messages("Parked:")
        self.assertEqual(len(msgs), len(TELEGRAM_CHATS))
        for _, text in msgs:
            self.assertIn("issue #43", text)
            self.assertNotIn("issue #42", text)

    def test_a_missed_park_goes_only_to_the_chats_without_it(self):
        """Recovery's fan-out reached chat A (at ``high``) and then the
        process died: the sweep sends chat B its one message and never a
        second copy to chat A."""
        from factory_kit.notifications import format as ntf

        work_key = self._accept(42)
        self._park_elsewhere(work_key, "remote-irreconcilable", None)
        seq = ntf.park_sequence(self.store, work_key)
        chat_a, chat_b = (f"telegram:{c}" for c in TELEGRAM_CHATS)
        self.services.notifier.notify(
            "work-parked",
            f"{ntf.park_key(work_key, seq)}@{chat_a}",
            "high",
            destination_ref=chat_a,
            body="Parked: (recovery)",
            work_key=work_key,
        )
        self.assertEqual([d for d, _ in self._messages("Parked:")], [chat_a])
        report = self.driver.tick()
        self.assertEqual(report["parks"], [work_key])
        dests = [d for d, _ in self._messages("Parked:")]
        self.assertEqual(dests.count(chat_a), 1)
        self.assertEqual(dests.count(chat_b), 1)
        self.clock[0] += 30.0
        self.assertEqual(self.driver.tick()["parks"], [])
        self.assertEqual(len(self._messages("Parked:")), 2)

    def test_a_re_park_is_a_new_message(self):
        work_key = self._accept(42)
        self._park_elsewhere(work_key, "plan-failed", None)
        self.driver.tick()
        self._park_elsewhere(work_key, "plan-failed", None)
        self.driver.tick()
        self.assertEqual(len(self._messages("Parked:")), 2 * len(TELEGRAM_CHATS))


PUBLICATION_BLOCK = (
    "\npublication:\n"
    "  github_login: factory-bot\n"
    '  token: "env:FACTORY_KIT_PUBLICATION_TOKEN"\n'
)
PUBLICATION_ENV = "FACTORY_KIT_PUBLICATION_TOKEN"


def _envelope(world, sender, delivery):
    return {
        "delivery_id": delivery,
        "channel": "reconciliation",
        "repo_id": world.repo_id,
        "repository": world.full_name,
        "issue": 42,
        "action": "reconcile",
        "sender": sender,
        "labels": ["factory-kit"],
        "issue_title": "t",
        "issue_body": BODY,
        "issue_revision": "2026-10-05",
    }


class PublicationDriverWorld(DriverWorld):
    """The composed services over a manifest that declares a
    publication identity (#144)."""

    def _effective(self):
        return schema.load_manifest(
            MANIFEST.read_text(encoding="utf-8") + PUBLICATION_BLOCK
        )


class TestPublicationFactoryActors(PublicationDriverWorld):
    """#146: compose() fills factory_actors from the declared identity."""

    def test_factory_actors_holds_the_declared_login(self):
        """AC1: the declared login is the intake's factory actor."""
        self.assertEqual(self.services.intake.factory_actors, {"factory-bot"})

    def test_the_factorys_own_event_is_ignored(self):
        """AC1: an event the publication identity caused opens no work,
        whatever case GitHub reports the sender in."""
        for i, sender in enumerate(("factory-bot", "Factory-Bot")):
            with self.subTest(sender=sender):
                ack = self.services.intake.deliver(
                    _envelope(self, sender, f"d-self-{i}")
                )
                self.assertEqual(ack["outcome"], "denied")
                self.assertEqual(ack["reason"], "factory-self-event")
        self.assertEqual(self.store.counts()["work"], 0)

    def test_an_operator_opt_in_is_still_honoured(self):
        """AC2: the operator's opt-in is accepted with an identity
        declared."""
        ack = self.services.intake.deliver(_envelope(self, "luongnv89", "d-operator"))
        self.assertEqual(ack["outcome"], "accepted", ack)


class TestNoPublicationIdentity(DriverWorld):
    """#146 AC3 and #144 AC4 over the shipped reference manifest."""

    def test_factory_actors_stays_empty(self):
        self.assertEqual(self.services.intake.factory_actors, set())
        ack = self.services.intake.deliver(_envelope(self, "luongnv89", "d-operator"))
        self.assertEqual(ack["outcome"], "accepted", ack)

    def test_an_unresolvable_identity_waits_actor_unresolved(self):
        """#144 AC4: the publication remote's fail-closed RemoteError
        stops publication with an actor-unresolved wait; the broker is
        never asked."""
        work_key = self._accept()

        def unresolved():
            raise RemoteError(
                "publication credential unavailable: "
                "env:FACTORY_KIT_PUBLICATION_TOKEN: not set"
            )

        self.remote.actor_identity = unresolved
        stages = []
        work = {"work_key": work_key, "repo_id": self.repo_id, "issue": 42}
        self.assertFalse(self.driver._publish(work, "a" * 40, "fk/issue-42-g1", stages))
        self.assertEqual(
            stages,
            [{"stage": "publish", "outcome": "waiting", "reason": "actor-unresolved"}],
        )
        self.assertEqual(self.store.intent_rows(work_key), [])


def _review(review_id, live, *, after_s=1, login="luongnv89", state="APPROVED"):
    """A review row on the request's PR, submitted ``after_s`` whole
    seconds past the second the request was issued in (#147)."""
    issued = datetime.fromisoformat(live["issued_at"]).replace(microsecond=0)
    at = issued + timedelta(seconds=after_s)
    return {
        "id": review_id,
        "login": login,
        "state": state,
        "commit_id": live["head_sha"],
        "submitted_at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


class GithubReviewDriverWorld(PublicationDriverWorld):
    """A publication identity plus the github-review channel (#147)."""

    CHANNELS = ("operator-cli", "github-review")

    def setUp(self):
        super().setUp()
        if schema.publication_identity(self.eff) is not None:
            self.remote.actor_login = "factory-bot"

    def _to_awaiting(self):
        work_key = self._accept(42)
        self.driver.tick()
        self.remote.checks[self._head(work_key)] = list(GREEN)
        self.driver.tick()
        live = self.services.approval.status(work_key)["live_request"]
        assert live is not None and live["state"] == "awaiting", live
        return work_key, live

    def _review_rows(self, live):
        return [
            r
            for r in self.store.approval_decision_rows(live["request_id"])
            if str(r["chat_ref"]).startswith("github-review:")
        ]

    def _review_reads(self):
        return [c for c in self.remote.calls if c["op"] == "pr-reviews"]

    def _state(self, live):
        return self.store.get_approval_request(live["request_id"])["state"]


class TestGithubReviewApproval(GithubReviewDriverWorld):
    def test_an_approving_review_approves_and_merges(self):
        """AC1: an allowlisted operator's approving review on the
        current head approves the request on the next tick, and the
        merge follows in the same tick."""
        work_key, live = self._to_awaiting()
        self.assertTrue(
            any(
                f"approve the PR on GitHub at head {live['head_sha']}" in line
                for line in self.logs
            ),
            self.logs,
        )
        self.remote.reviews[live["pr_number"]] = [_review("901", live)]
        self.driver.tick()
        rows = self._review_rows(live)
        self.assertEqual(
            [(r["outcome"], r["chat_ref"], r["actor_ref"]) for r in rows],
            [("accepted", "github-review:901", "github:luongnv89")],
        )
        self.assertEqual(self._state(live), "consumed")
        self.assertEqual(self.store.get_work(work_key)["state"], "completed")

    def test_a_later_changes_requested_review_withdraws_the_approval(self):
        work_key, live = self._to_awaiting()
        reads = len(self._review_reads())
        self.remote.reviews[live["pr_number"]] = [
            _review("901", live, after_s=1),
            _review("902", live, after_s=2, state="CHANGES_REQUESTED"),
        ]
        self.driver.tick()
        self.assertEqual(len(self._review_reads()), reads + 1)
        self.assertEqual(self._review_rows(live), [])
        self.assertEqual(self._state(live), "awaiting")

    def test_a_dismissed_approval_grants_nothing(self):
        """GitHub turns a dismissed approval's state to DISMISSED."""
        work_key, live = self._to_awaiting()
        self.remote.reviews[live["pr_number"]] = [
            _review("901", live, state="DISMISSED")
        ]
        self.driver.tick()
        self.assertEqual(self._review_rows(live), [])
        self.assertEqual(self._state(live), "awaiting")

    def test_a_bot_approval_is_recorded_once(self):
        """A reviewer login no operator can have is denied once per
        request, not on every tick."""
        work_key, live = self._to_awaiting()
        self.remote.reviews[live["pr_number"]] = [
            _review("901", live, login="github-actions[bot]")
        ]
        for _ in range(3):
            self.driver.tick()
        self.assertEqual(
            [r["reason"] for r in self._review_rows(live)], ["malformed-review"]
        )
        self.assertEqual(self._state(live), "awaiting")

    def test_a_later_comment_leaves_the_approval_standing(self):
        work_key, live = self._to_awaiting()
        self.remote.reviews[live["pr_number"]] = [
            _review("901", live, after_s=1),
            _review("902", live, after_s=2, state="COMMENTED"),
        ]
        self.driver.tick()
        self.assertEqual(
            [r["chat_ref"] for r in self._review_rows(live)], ["github-review:901"]
        )
        self.assertEqual(self.store.get_work(work_key)["state"], "completed")

    def test_an_unreadable_review_list_decides_nothing(self):
        work_key, live = self._to_awaiting()
        reads = len(self._review_reads())
        self.remote.reviews[live["pr_number"]] = [_review("901", live)]
        self.remote.faults["pr-reviews"] = "raise"
        self.driver.tick()
        self.assertEqual(len(self._review_reads()), reads + 1)
        self.assertEqual(self._review_rows(live), [])
        self.assertEqual(self._state(live), "awaiting")
        self.assertTrue(
            any("GitHub reviews not read" in line for line in self.logs), self.logs
        )


class TestGithubReviewNotOffered(GithubReviewDriverWorld):
    """AC3: with the channel off, no PR review is read or offered."""

    CHANNELS = ("telegram", "operator-cli")

    def test_no_review_read_without_the_channel(self):
        work_key, live = self._to_awaiting()
        self.remote.reviews[live["pr_number"]] = [_review("901", live)]
        self.driver.tick()
        self.assertEqual(self._review_reads(), [])
        self.assertEqual(self._state(live), "awaiting")
        self.assertFalse(any("on GitHub" in line for line in self.logs))


class TestGithubReviewWithoutPublication(GithubReviewDriverWorld):
    """AC3: the channel listed without a publication identity (which
    validation refuses) still reads no review."""

    def _effective(self):
        return schema.load_manifest_file(MANIFEST)

    def test_no_review_read_without_a_publication_identity(self):
        work_key, live = self._to_awaiting()
        self.remote.reviews[live["pr_number"]] = [_review("901", live)]
        self.driver.tick()
        self.assertEqual(self._review_reads(), [])
        self.assertEqual(self._state(live), "awaiting")
        self.assertFalse(any("on GitHub" in line for line in self.logs))


class TestPublicationBuild(unittest.TestCase):
    """#144: build() keeps a token-less operator remote and gives the
    driver a tokened publication remote; the token leaves the process
    environment before anything is spawned."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        repo.mkdir()
        text = MANIFEST.read_text(encoding="utf-8")
        text, n = re.subn(
            r"  preview:\n(?:    .*\n)+",
            "  preview:\n    provider: none\n",
            text,
            count=1,
        )
        assert n == 1, "reference manifest lost its endpoint.preview block"
        (repo / ".factory-kit.yml").write_text(text + PUBLICATION_BLOCK)
        state = Path(tmp.name) / "state"
        state.mkdir()
        self.eff = schema.load_manifest_file(repo / ".factory-kit.yml")
        registration.RegistrationStore(state / "registrations.json").register(
            self.eff, readiness=READY, supported_versions=VERSIONS
        )
        self.args = type(
            "A",
            (),
            {
                "repo": str(repo),
                "state_dir": str(state),
                "profile": "default",
                "board": None,
                "actor": None,
                "request": "apr-unknown",
                "reason": None,
            },
        )()
        self.operator = mock.Mock(name="operator-remote")
        self.operator.repository_identity.return_value = {
            "repo_id": self.eff["identity"]["repo_id"],
            "full_name": "o/r",
        }
        self.operator.actor_identity.return_value = {"login": "luongnv89"}
        self.publication = mock.Mock(name="publication-remote")
        self.publication.actor_identity.return_value = {"login": "factory-bot"}
        self.constructed = []

        def construct(*a, **kw):
            self.constructed.append((kw, PUBLICATION_ENV in os.environ))
            # Each build constructs the operator's remote first.
            return self.operator if len(self.constructed) % 2 == 1 else self.publication

        for patch in (
            mock.patch.object(run_cli, "GhCliRemote", side_effect=construct),
            mock.patch.object(run_cli, "_preflight_readings", return_value=READINGS),
            mock.patch.dict(os.environ, {PUBLICATION_ENV: "tok-x"}),
            mock.patch.dict(run_cli._CAPTURED_ENV, clear=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_two_remotes_and_the_token_seam_reach_the_right_places(self):
        driver = run_cli.build(self.args, recover=False)
        self.assertIs(driver.remote, self.publication)
        self.assertIs(driver.operator_remote, self.operator)
        (op_kw, _), (pub_kw, _) = self.constructed
        self.assertNotIn("token_ref", op_kw)
        self.assertEqual(pub_kw["publication_login"], "factory-bot")
        self.assertEqual(pub_kw["token_ref"], f"env:{PUBLICATION_ENV}")
        self.assertEqual(pub_kw["environ"], {PUBLICATION_ENV: "tok-x"})
        # The repository identity is read on the operator's remote.
        self.operator.repository_identity.assert_called_once_with()
        self.publication.repository_identity.assert_not_called()

    def test_the_token_leaves_the_environment_before_any_remote(self):
        """B1: popped right after the manifest loads, before any remote
        or subprocess exists."""
        run_cli.build(self.args, recover=False)
        self.assertEqual(
            [inherited for _, inherited in self.constructed], [False, False]
        )
        self.assertNotIn(PUBLICATION_ENV, os.environ)
        # A second build in the same process still resolves it.
        self.constructed.clear()
        run_cli.build(self.args, recover=False)
        self.assertEqual(self.constructed[1][0]["environ"], {PUBLICATION_ENV: "tok-x"})

    def test_operator_commands_verify_on_the_token_less_remote(self):
        """Q3: approve/reject read the operator's login, never the
        publication identity."""
        with contextlib.redirect_stdout(io.StringIO()):
            run_cli._decide(self.args, "approve")
        self.operator.actor_identity.assert_called_once_with()
        self.publication.actor_identity.assert_not_called()
        driver = run_cli.build(self.args, recover=False)
        self.assertEqual(run_cli._verified_login(driver), "luongnv89")

    def test_an_unreadable_operator_login_is_none(self):
        self.operator.actor_identity.side_effect = RemoteError("down")
        driver = run_cli.build(self.args, recover=False)
        self.assertIsNone(run_cli._verified_login(driver))
        self.publication.actor_identity.assert_not_called()

    def test_no_declaration_builds_one_shared_remote(self):
        manifest = Path(self.args.repo) / ".factory-kit.yml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8").replace(PUBLICATION_BLOCK, "")
        )
        eff = schema.load_manifest_file(manifest)
        registration.RegistrationStore(
            Path(self.args.state_dir) / "registrations.json"
        ).register(eff, readiness=READY, supported_versions=VERSIONS)
        driver = run_cli.build(self.args, recover=False)
        self.assertEqual(len(self.constructed), 1)
        self.assertIs(driver.remote, driver.operator_remote)
        self.assertIn(PUBLICATION_ENV, os.environ)

    def _pages_build(self, *, publication):
        """build() over a github-pages manifest; returns the patched
        GitHubPagesPreview class."""
        manifest = Path(self.args.repo) / ".factory-kit.yml"
        text = (
            MANIFEST.read_text(encoding="utf-8")
            .replace("provider: vercel", "provider: github-pages")
            .replace(
                "    smoke:",
                "    build:\n"
                '      commands: ["npm run build"]\n'
                "      output_dir: dist\n"
                "      base_env: SITE_BASE\n"
                "    smoke:",
                1,
            )
        )
        manifest.write_text(text + (PUBLICATION_BLOCK if publication else ""))
        eff = schema.load_manifest_file(manifest)
        registration.RegistrationStore(
            Path(self.args.state_dir) / "registrations.json"
        ).register(eff, readiness=READY, supported_versions=VERSIONS)
        with mock.patch.object(run_cli, "GitHubPagesPreview") as pages:
            pages.return_value.provider_name.return_value = "github-pages"
            run_cli.build(self.args, recover=False)
        return pages

    def test_pages_previews_push_through_the_publication_remote(self):
        """#156 AC1: the gh-pages push gets the tokened remote."""
        pages = self._pages_build(publication=True)
        self.assertIs(pages.call_args.kwargs["publisher"], self.publication)
        # The Pages site read stays on the port's operator credential.
        pages.return_value._site.assert_called_once_with()

    def test_pages_previews_without_publication_have_no_publisher(self):
        """#156 AC2: nothing declared, the ambient push is unchanged."""
        pages = self._pages_build(publication=False)
        self.assertIsNone(pages.call_args.kwargs["publisher"])
        self.assertEqual(len(self.constructed), 1)


if __name__ == "__main__":
    unittest.main()
