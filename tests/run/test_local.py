#!/usr/bin/env python3
"""Local task scheduling and supervision tests (issue #213).

Every repository, state directory, worktree and fixture process here is
disposable. The tests exercise the dedicated CLI in subprocesses where
restart behaviour matters, and the scheduler in process where a crash
window must be injected deterministically.
"""

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.durable.store import IntakeStore, IntakeStoreError  # noqa: E402
from factory_kit.execution.lane import ExecutionLane  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402
from factory_kit.run import local as localmod  # noqa: E402
from factory_kit.recovery.service import RecoveryService  # noqa: E402
from factory_kit.run.driver import Driver  # noqa: E402
from tests.fixtures import setup_repo as fx  # noqa: E402

REAL_FIXTURE = localmod.fixture.__file__


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )


class LocalFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        self.state = root / "state"
        self.repo.mkdir()
        self.state.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "local@example.test")
        _git(self.repo, "config", "user.name", "Local Test")
        (self.repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        _git(self.repo, "add", "seed.txt")
        _git(self.repo, "commit", "-qm", "initial")
        self._stores = []

    def tearDown(self):
        for store in self._stores:
            store.close()

    def run_local(self, command, *args, timeout=10):
        state_args = [] if self.state is None else ["--state-dir", str(self.state)]
        env = dict(
            os.environ,
            HOME=self.tmp.name,
            XDG_STATE_HOME=str(Path(self.tmp.name) / "xdg"),
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "factory_kit.run.local",
                command,
                "--repo",
                str(self.repo),
                *args,
                *state_args,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc

    def submit(self, task_id="task", description="plain local work"):
        return self.run_local("submit", "--id", task_id, "--description", description)

    def tick(self, execute=False):
        args = ["--execute"] if execute else []
        proc = self.run_local("tick", *args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def store(self):
        store = IntakeStore(self.state / "intake.db")
        self._stores.append(store)
        return store

    def scheduler(self):
        store = self.store()
        common = localmod._git_common(str(self.repo))
        repo_id = localmod.fixture.local_repository_id(common)
        effective = localmod._plain_effective(repo_id)
        return localmod.LocalScheduler(
            str(self.repo), str(self.state), store, effective
        )

    def controlled_fixture(self, *, duration=0.1, fail=False, ignore_cancel=False):
        """A disposable wrapper with test-only keyword controls.

        The production fixture has no input-, environment- or argv-controlled
        behavior; this wrapper imports it by absolute path and passes keyword
        arguments directly, so descriptions remain inert in every mode.
        """
        path = Path(self.tmp.name) / (f"fixture-{duration}-{fail}-{ignore_cancel}.py")
        path.write_text(
            "import importlib.util\n"
            f"spec = importlib.util.spec_from_file_location('real', {REAL_FIXTURE!r})\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "raise SystemExit(module.fixture_main("
            f"duration={duration!r}, fail={fail!r}, "
            f"ignore_cancel={ignore_cancel!r}))\n",
            encoding="utf-8",
        )
        return str(path)

    def use_fixture(self, path):
        return mock.patch.object(localmod.fixture, "__file__", path)

    def rows(self):
        return self.store().work_rows()

    def write_manifest(self, extra="", *, opt_in=True, version=1):
        text = fx.manifest_text().replace(
            "execution_opt_in: true", f"execution_opt_in: {str(opt_in).lower()}"
        )
        if version != 1:
            text = text.replace("factory_kit: 1", f"factory_kit: {version}", 1)
        (self.repo / ".factory-kit.yml").write_text(text + extra, encoding="utf-8")

    def wait_child_exit(self, scheduler, timeout=3.0):
        self.assertTrue(scheduler._processes, "fixture was not launched")
        scheduler._processes[0].wait(timeout=timeout)
        scheduler._reap_processes()

    def wait_settled(self, timeout=5.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.tick()
            if last["settled"]:
                return last
            time.sleep(0.05)
        self.fail(f"task did not settle; last tick: {last}")

    def wait_heartbeat(self, timeout=3.0):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            last = self.tick()
            if last["heartbeats"]:
                return last
            time.sleep(0.05)
        self.fail(f"no live heartbeat observed; last tick: {last}")


class TestLocalAdmission(LocalFixture):
    def test_manifest_without_execution_opt_in_refuses_before_rows(self):
        self.write_manifest(opt_in=False)
        proc = self.submit("denied", "must not run")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("execution-not-opted-in", proc.stderr)
        db = sqlite3.connect(self.state / "intake.db")
        try:
            exists = db.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='work'"
            ).fetchone()[0]
            count = (
                db.execute("SELECT COUNT(*) FROM work").fetchone()[0] if exists else 0
            )
        finally:
            db.close()
        self.assertEqual(count, 0)

    def test_preimplementation_gate_and_enabled_plan_are_not_bypassed(self):
        gate_flow = """flow:
  gates:
    design-needed:
      labels: [needs-design]
      before: implement
      require: [testowner]
"""
        self.write_manifest(gate_flow, version=2)
        proc = self.submit("gated", "must not run")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("local-gate-unsupported", proc.stderr)

        plan_flow = """flow:
  stages:
    plan:
      enabled: true
      role: implementation
      skill: issue-resolver
"""
        self.write_manifest(plan_flow, version=2)
        proc = self.submit("planned", "must not run")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("local-plan-unsupported", proc.stderr)

    def test_duplicate_submit_reuses_same_content_and_conflicts_changed(self):
        first = self.submit("same", "same durable input")
        self.assertEqual(first.returncode, 0, first.stderr)
        one = json.loads(first.stdout)
        second = self.submit("same", "same durable input")
        self.assertEqual(second.returncode, 0, second.stderr)
        two = json.loads(second.stdout)
        self.assertEqual(two["outcome"], "existing")
        self.assertEqual(two["work_key"], one["work_key"])
        changed = self.submit("same", "changed durable input")
        self.assertEqual(changed.returncode, 1)
        self.assertEqual(json.loads(changed.stdout)["outcome"], "conflict")
        self.assertEqual(len(self.rows()), 1)
        work = self.rows()[0]
        self.assertLess(work["issue"], 0)
        self.assertTrue(work["task_id"].startswith("local:"))
        self.assertTrue(work["work_key"].startswith("local:"))

    def test_tick_execute_is_not_enabled_by_abbreviation(self):
        self.write_manifest()
        proc = self.submit("abbrev", "ordinary input")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        denied = self.run_local("tick", "--e")
        self.assertEqual(denied.returncode, 2)
        self.assertIn("unrecognized arguments", denied.stderr)
        reconciled = self.tick()
        self.assertEqual(reconciled["outcome"], "ready")
        self.assertEqual(reconciled["queued"][0]["reason"], "execute-not-requested")

    def test_invalid_manifest_still_allows_reconcile_and_cancel_not_launch(self):
        self.write_manifest()
        proc = self.submit("disabled", "ordinary input")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (self.repo / ".factory-kit.yml").write_text(
            "factory-kit: [not valid", encoding="utf-8"
        )
        reconciled = self.tick()
        self.assertEqual(reconciled["outcome"], "ready")
        launch = self.run_local("tick", "--execute")
        self.assertEqual(launch.returncode, 1)
        self.assertIn("manifest-", launch.stderr)
        cancel = self.run_local("cancel", "--id", "disabled")
        self.assertEqual(cancel.returncode, 0, cancel.stderr)
        self.assertEqual(json.loads(cancel.stdout)["outcome"], "canceled")

    def test_digest_drift_parks_before_any_attempt(self):
        self.write_manifest()
        proc = self.submit("drift", "digest-bound work")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = (self.repo / ".factory-kit.yml").read_text(encoding="utf-8")
        (self.repo / ".factory-kit.yml").write_text(
            text.replace('    - "make test"', '    - "make test-more"'),
            encoding="utf-8",
        )
        report = self.tick(execute=True)
        self.assertEqual(report["outcome"], "parked")
        self.assertEqual(report["parked"][0]["reason"], "config-drift")
        work = self.rows()[0]
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"], "config-drift")
        self.assertEqual(self.store().attempt_record_rows(work["work_key"]), [])


class TestLocalExecution(LocalFixture):
    def _assert_worktree_and_clone_identity(self):
        first_proc = self.submit()
        self.assertEqual(first_proc.returncode, 0, first_proc.stderr)
        first = json.loads(first_proc.stdout)
        self.assertEqual(first["outcome"], "accepted")
        original = self.repo

        linked = Path(self.tmp.name) / "linked"
        _git(original, "worktree", "add", "--detach", str(linked))
        self.repo = linked
        linked_proc = self.submit()
        self.assertEqual(linked_proc.returncode, 0, linked_proc.stderr)
        linked_out = json.loads(linked_proc.stdout)
        self.assertEqual(linked_out["outcome"], "existing")
        self.assertEqual(linked_out["task_id"], first["task_id"])
        self.assertEqual(linked_out["work_key"], first["work_key"])

        clone = Path(self.tmp.name) / "clone"
        subprocess.run(
            ["git", "clone", "-q", str(original), str(clone)],
            capture_output=True,
            text=True,
            check=True,
        )
        self.repo = clone
        clone_proc = self.submit()
        self.assertEqual(clone_proc.returncode, 0, clone_proc.stderr)
        clone_out = json.loads(clone_proc.stdout)
        self.assertEqual(clone_out["outcome"], "accepted")
        self.assertNotEqual(clone_out["task_id"], first["task_id"])
        self.assertNotEqual(clone_out["work_key"], first["work_key"])

    def test_independent_checkout_identity_worktree_and_clone(self):
        self.state = None
        self._assert_worktree_and_clone_identity()

    def test_shared_explicit_state_identity_worktree_and_clone(self):
        self._assert_worktree_and_clone_identity()
        self.assertEqual(len(self.rows()), 2)

    def test_explicit_legacy_state_identity_worktree_and_clone(self):
        legacy = Path(self.tmp.name) / ".hermes" / "factory-kit"
        legacy.mkdir(parents=True)
        (legacy / "intake.db").touch()
        # The fixture never discovers legacy state on its own; selecting
        # it requires the explicit --state-dir passed by this helper.
        self.state = legacy
        self._assert_worktree_and_clone_identity()
        self.assertEqual(len(self.rows()), 2)

    def test_bound_checkout_rename(self):
        self.state = None
        first = json.loads(self.submit().stdout)
        self.repo = self.repo.rename(self.repo.with_name("moved"))
        second = json.loads(self.submit().stdout)
        self.assertEqual(second["outcome"], "existing")
        self.assertEqual(second["work_key"], first["work_key"])
        self.assertEqual(self.tick(execute=True)["outcome"], "launched")

        self.repo = self.repo.rename(self.repo.with_name("moved-again"))
        settled = self.wait_settled()
        self.assertEqual(len(settled["settled"]), 1)
        self.assertEqual(settled["settled"][0]["work_key"], first["work_key"])
        self.assertEqual(settled["settled"][0]["outcome"], "completed")
        idle = self.tick(execute=True)
        self.assertEqual(idle["outcome"], "idle")
        self.assertEqual(idle["launched"], [])
        self.assertEqual(idle["settled"], [])

        env = {
            "HOME": self.tmp.name,
            "XDG_STATE_HOME": str(Path(self.tmp.name) / "xdg"),
        }
        with mock.patch.object(
            localmod.state_paths, "HERMES_HOME", Path(self.tmp.name) / ".hermes"
        ):
            self.state = localmod.state_paths.checkout_state(
                self.repo, "default", env=env, fixture_only=True
            ).path
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["work_key"], first["work_key"])
        self.assertEqual(rows[0]["state"], "completed")
        self.assertEqual(len(self.store().attempt_record_rows(first["work_key"])), 1)

    def test_fixture_never_probes_profiles(self):
        self.state = None
        env = {
            "HOME": self.tmp.name,
            "XDG_STATE_HOME": str(Path(self.tmp.name) / "xdg"),
        }
        for profile in ("default", "named"):
            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(
                    localmod.state_paths,
                    "profile_state_dir",
                    side_effect=AssertionError("profile lookup"),
                ),
                mock.patch("sys.stdout", new_callable=io.StringIO),
            ):
                submit = localmod.main(
                    [
                        "--profile",
                        profile,
                        "submit",
                        "--repo",
                        str(self.repo),
                        "--id",
                        "one",
                        "--description",
                        "example",
                    ]
                )
                tick = localmod.main(
                    ["--profile", profile, "tick", "--repo", str(self.repo)]
                )
                cancel = localmod.main(
                    [
                        "--profile",
                        profile,
                        "cancel",
                        "--repo",
                        str(self.repo),
                        "--id",
                        "one",
                    ]
                )
            self.assertEqual(submit, 0)
            self.assertEqual(tick, 0)
            self.assertEqual(cancel, 0)

    def test_implicit_fixture_leaves_seeded_legacy_untouched(self):
        self.state = None
        legacy = Path(self.tmp.name) / ".hermes" / "factory-kit"
        legacy.mkdir(parents=True)
        intake = legacy / "intake.db"
        intake.touch()
        proc = self.submit()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        work_key = json.loads(proc.stdout)["work_key"]
        self.assertEqual(intake.stat().st_size, 0)

        env = {
            "HOME": self.tmp.name,
            "XDG_STATE_HOME": str(Path(self.tmp.name) / "xdg"),
        }
        with mock.patch.object(
            localmod.state_paths, "HERMES_HOME", Path(self.tmp.name) / ".hermes"
        ):
            # The fixture shares the one live binding, so pre-existing
            # legacy evidence plus that binding is exactly the live
            # ambiguity case and resolution refuses.
            with self.assertRaisesRegex(
                localmod.state_paths.StateError, "ambiguous checkout state"
            ):
                localmod.state_paths.checkout_state(self.repo, "default", env=env)
        self.assertEqual(list(legacy.iterdir()), [intake])
        self.assertFalse((legacy / "run.lock").exists())

        fixture_state = localmod.state_paths.checkout_state(
            self.repo, "default", env=env, fixture_only=True
        )
        self.assertEqual(fixture_state.kind, "checkout")
        self.assertNotEqual(fixture_state.path, legacy)
        self.state = fixture_state.path
        self.assertEqual([row["work_key"] for row in self.rows()], [work_key])

    def test_existing_shared_binding_is_reused_by_implicit_submit(self):
        self.state = None
        env = {
            "HOME": self.tmp.name,
            "XDG_STATE_HOME": str(Path(self.tmp.name) / "xdg"),
        }
        with mock.patch.object(
            localmod.state_paths, "HERMES_HOME", Path(self.tmp.name) / ".hermes"
        ):
            bound = localmod.state_paths.checkout_state(
                self.repo, "default", initialize=True, env=env
            )
        self.assertEqual(bound.kind, "checkout")
        proc = self.submit()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        work_key = json.loads(proc.stdout)["work_key"]

        # The pre-existing live binding is shared as-is: fixture
        # resolution returns the identical checkout state.
        self.assertEqual(
            localmod.state_paths.checkout_state(
                self.repo, "default", env=env, fixture_only=True
            ),
            bound,
        )
        with mock.patch.object(
            localmod.state_paths, "HERMES_HOME", Path(self.tmp.name) / ".hermes"
        ):
            again = localmod.state_paths.checkout_state(self.repo, "default", env=env)
        self.assertEqual(again.kind, "checkout")
        self.assertEqual(again.path, bound.path)

        self.state = bound.path
        self.assertEqual([row["work_key"] for row in self.rows()], [work_key])

    def test_fixture_first_shares_live_lane(self):
        self.state = None
        proc = self.submit()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        work_key = json.loads(proc.stdout)["work_key"]
        env = {
            "HOME": self.tmp.name,
            "XDG_STATE_HOME": str(Path(self.tmp.name) / "xdg"),
        }
        fixture_state = localmod.state_paths.checkout_state(
            self.repo, "default", env=env, fixture_only=True
        )
        self.state = fixture_state.path
        store = self.store()
        store.acquire_lane(work_key, "local-task")
        with mock.patch.object(
            localmod.state_paths, "HERMES_HOME", Path(self.tmp.name) / ".hermes"
        ):
            live = localmod.state_paths.checkout_state(
                self.repo, "default", initialize=True, env=env
            )
        self.assertEqual(live.path, fixture_state.path)

        live_store = IntakeStore(live.path / "intake.db")
        self._stores.append(live_store)
        with self.assertRaisesRegex(run_cli.Refusal, "main lane"):
            run_cli.refuse_local_lane_occupant(live_store)
        store.set_work_state(work_key, "quarantined")
        with self.assertRaisesRegex(run_cli.Refusal, "main lane"):
            run_cli.refuse_local_lane_occupant(live_store)

    def test_tick_requires_execute_and_duplicate_tick_never_relaunches(self):
        self.assertEqual(self.submit("one", "ordinary input").returncode, 0)
        ready = self.tick()
        self.assertEqual(ready["outcome"], "ready")
        launched = self.tick(execute=True)
        self.assertEqual(launched["outcome"], "launched")
        again = self.tick(execute=True)
        self.assertEqual(again["outcome"], "running")
        work = self.rows()[0]
        attempts = self.store().attempt_record_rows(work["work_key"])
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["runtime"], "local-fixture")
        self.assertEqual(attempts[0]["role"], "implementation")
        self.wait_settled()
        self.assertEqual(len(self.store().attempt_record_rows(work["work_key"])), 1)

    def test_detached_workspace_inert_input_and_no_remote_dependency(self):
        marker = "LOCAL_TASK_WOULD_HAVE_RUN"
        _git(self.repo, "remote", "add", "origin", str(self.repo / "missing-remote"))
        description = f"touch {marker}\necho sibling-shell-text\n"
        self.assertEqual(self.submit("inert", description).returncode, 0)
        self.tick(execute=True)
        report = self.wait_settled()
        settled = report["settled"][0]
        store = self.store()
        rec = store.attempt_record_rows(settled["work_key"])[0]
        workspace = Path(rec["workspace"])
        self.assertTrue(workspace.is_dir())
        self.assertNotEqual(workspace.resolve(), self.repo.resolve())
        self.assertIn(str(self.state / "local" / "workspaces"), str(workspace))
        branch = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(branch, "HEAD")
        self.assertFalse((self.repo / marker).exists())
        self.assertFalse((workspace / marker).exists())
        session = (
            Path(self.state)
            / "local"
            / "sessions"
            / localmod.fixture.safe_name(rec["attempt_id"])
        )
        receipt = json.loads((session / "receipt.json").read_text())
        expected = hashlib.sha256(description.encode()).hexdigest()
        self.assertEqual(receipt["input_sha256"], expected)
        self.assertEqual(receipt["cwd"], str(workspace))
        self.assertNotIn(description, json.dumps(store.event_rows(), default=str))

    def test_restart_process_observes_live_heartbeat_then_success(self):
        self.assertEqual(self.submit("heartbeat", "ordinary input").returncode, 0)
        launched = self.tick(execute=True)
        self.assertEqual(launched["outcome"], "launched")
        beating = self.wait_heartbeat()
        self.assertEqual(beating["outcome"], "running")
        work_key = beating["heartbeats"][0]["work_key"]
        store = self.store()
        rec = store.attempt_record_rows(work_key)[0]
        self.assertGreaterEqual(rec["beats"], 1)
        self.assertIsNotNone(rec["session_id"])
        report = self.wait_settled()
        self.assertEqual(report["settled"][0]["outcome"], "completed")
        work = store.get_work(work_key)
        self.assertEqual(work["state"], "completed")
        queue = store.queue_entry(work_key)
        self.assertEqual(queue["state"], "done")
        self.assertNotEqual(queue["state"], "reviewed")

    def test_nonzero_exit_settles_failed_without_publication(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("failure", "ordinary input")
        wrapper = self.controlled_fixture(duration=0.05, fail=True)
        with self.use_fixture(wrapper):
            self.assertEqual(scheduler.tick(execute=True)["outcome"], "launched")
        deadline = time.time() + 3
        report = None
        while time.time() < deadline:
            report = scheduler.tick()
            if report["settled"]:
                break
            time.sleep(0.05)
        self.assertEqual(report["settled"][0]["outcome"], "failed")
        store = scheduler.store
        work_key = submitted["work_key"]
        work = store.get_work(work_key)
        rec = store.attempt_record_rows(work_key)[0]
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"], "local-failed")
        self.assertEqual(rec["outcome"], "failed")
        self.assertIsNone(work["linked_pr"])
        self.assertEqual(store._rows("publication_intents"), [])
        self.assertNotEqual(store.queue_entry(work["work_key"])["state"], "reviewed")

    def test_nonlocal_lane_occupant_blocks_local_fifo_visibly(self):
        self.assertEqual(self.submit("waiting", "queued input").returncode, 0)
        store = self.store()
        store.acquire_lane("gh:R_other#7:g1", "fk-other")
        report = self.tick(execute=True)
        self.assertEqual(report["outcome"], "occupied")
        work = store.work_rows()[0]
        self.assertEqual(
            store.queue_entry(work["work_key"])["reason"],
            "lane-occupied:gh:R_other#7:g1",
        )
        self.assertEqual(store.attempt_record_rows(work["work_key"]), [])


class TestLocalCrashWindows(LocalFixture):
    def test_changed_detached_head_quarantines_receipt_on_restart(self):
        scheduler = self.scheduler()
        work = scheduler.submit("moved", "ordinary input")
        self.assertEqual(scheduler.tick(execute=True)["outcome"], "launched")
        self.wait_child_exit(scheduler)
        (rec,) = self.store().attempt_record_rows(work["work_key"])
        _git(rec["workspace"], "commit", "--allow-empty", "-qm", "foreign")
        report = self.scheduler().tick()
        self.assertIn(
            {"work_key": work["work_key"], "reason": "workspace-invalid"},
            report["quarantined"],
        )
        self.assertFalse(report["settled"])

    def test_preclaim_interrupt_is_the_only_safe_resume(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("preclaim", "ordinary input")
        self.assertEqual(submitted["outcome"], "accepted")
        real_workspace = scheduler._workspace

        def crash_after_workspace(work):
            real_workspace(work)
            raise RuntimeError("injected controller crash")

        with mock.patch.object(
            scheduler, "_workspace", side_effect=crash_after_workspace
        ):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                scheduler.tick(execute=True)
        store = self.store()
        self.assertEqual(store.attempt_record_rows(submitted["work_key"]), [])
        self.assertEqual(
            (store.lane("main") or {})["occupied_work"], submitted["work_key"]
        )

        restarted = self.scheduler()
        wrapper = self.controlled_fixture(duration=0.1)
        with self.use_fixture(wrapper):
            second = restarted.tick(execute=True)
        self.assertEqual(second["outcome"], "launched")
        self.assertEqual(len(store.attempt_record_rows(submitted["work_key"])), 1)
        self.wait_settled()
        restarted._reap_processes()
        self.assertEqual(len(store.attempt_record_rows(submitted["work_key"])), 1)
        parent = (
            Path(self.state)
            / "local"
            / "workspaces"
            / localmod.fixture.safe_name(submitted["work_key"])
        )
        self.assertEqual(len([p for p in parent.iterdir() if p.is_dir()]), 1)
        self.assertEqual(len(list(parent.glob(".*.factory-kit.json"))), 1)

    def test_postlaunch_interrupt_quarantines_and_never_relaunches(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("postlaunch", "ordinary input")
        self.assertEqual(submitted["outcome"], "accepted")
        real_popen = subprocess.Popen
        spawned = []

        def spawn_then_crash(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            if args and args[0] and args[0][0] == sys.executable:
                spawned.append(proc)
                raise RuntimeError("injected controller crash")
            return proc

        wrapper = self.controlled_fixture(duration=0.2)
        with (
            self.use_fixture(wrapper),
            mock.patch(
                "factory_kit.run.local.subprocess.Popen", side_effect=spawn_then_crash
            ),
        ):
            report = scheduler.tick(execute=True)
        self.assertEqual(report["outcome"], "quarantined")
        store = self.store()
        work_key = submitted["work_key"]
        self.assertEqual(len(store.attempt_record_rows(work_key)), 1)
        self.assertEqual((store.lane("main") or {})["occupied_work"], work_key)
        spawned[0].wait(timeout=2)
        again = scheduler.tick(execute=True)
        self.assertEqual(again["outcome"], "quarantined")
        self.assertEqual(len(store.attempt_record_rows(work_key)), 1)
        self.assertEqual(store.get_work(work_key)["state"], "quarantined")

    def test_finished_record_crash_window_settles_once_after_restart(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("finish-window", "input")
        self.assertEqual(scheduler.tick(execute=True)["outcome"], "launched")
        store = scheduler.store
        rec = store.attempt_record_rows(submitted["work_key"])[0]
        session = scheduler._session_dir(rec["attempt_id"])
        deadline = time.time() + 3
        while time.time() < deadline:
            locked = localmod._lock_held(os.path.join(session, "worker.lock"))
            receipt = localmod._json_file(os.path.join(session, "receipt.json"))
            if not locked and receipt is not None:
                break
            time.sleep(0.05)
        else:
            self.fail("fixture did not exit with a receipt")

        def crash_before_state(*args, **kwargs):
            raise RuntimeError("injected settle crash")

        with mock.patch.object(store, "set_work_state", side_effect=crash_before_state):
            with self.assertRaisesRegex(IntakeStoreError, "settle crash"):
                scheduler.tick()
        self.assertIsNotNone(
            store.attempt_record_rows(submitted["work_key"])[0]["ended"]
        )
        self.assertEqual(
            (store.lane("main") or {})["occupied_work"], submitted["work_key"]
        )

        restarted = self.scheduler()
        recovered = restarted.tick()
        self.assertEqual(recovered["settled"][0]["finish"], "already-closed")
        self.assertEqual(store.get_work(submitted["work_key"])["state"], "completed")
        self.assertIsNone((store.lane("main") or {}).get("occupied_work"))
        self.assertEqual(len(store.attempt_record_rows(submitted["work_key"])), 1)

    def test_missing_lock_fail_closed_even_with_valid_receipt(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("missing-lock", "input")
        wrapper = self.controlled_fixture(duration=0.05)
        with self.use_fixture(wrapper):
            self.assertEqual(scheduler.tick(execute=True)["outcome"], "launched")
        self.wait_child_exit(scheduler)
        store = scheduler.store
        rec = store.attempt_record_rows(submitted["work_key"])[0]
        session = scheduler._session_dir(rec["attempt_id"])
        os.unlink(os.path.join(session, "worker.lock"))
        report = scheduler.tick()
        self.assertEqual(report["outcome"], "quarantined")
        self.assertEqual(report["quarantined"][0]["reason"], "worker-lock-unreadable")
        self.assertEqual(store.get_work(submitted["work_key"])["state"], "quarantined")
        self.assertEqual(
            (store.lane("main") or {})["occupied_work"], submitted["work_key"]
        )

    def test_rejected_result_quarantines_without_finish_or_release(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("rejected", "input")
        wrapper = self.controlled_fixture(duration=0.05)
        with self.use_fixture(wrapper):
            self.assertEqual(scheduler.tick(execute=True)["outcome"], "launched")
        self.wait_child_exit(scheduler)
        store = scheduler.store
        denied = {"accepted": False, "outcome": "denied", "reason": "injected-denial"}
        with mock.patch.object(scheduler.lane, "accept_result", return_value=denied):
            report = scheduler.tick()
        self.assertEqual(report["outcome"], "quarantined")
        work_key = submitted["work_key"]
        rec = store.attempt_record_rows(work_key)[0]
        self.assertIsNone(rec["ended"])
        self.assertEqual(store.get_work(work_key)["state"], "quarantined")
        self.assertEqual((store.lane("main") or {})["occupied_work"], work_key)

    def test_missing_handle_after_claim_quarantines_retaining_lane(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("missing", "input")
        self.assertEqual(submitted["outcome"], "accepted")
        original = localmod.LocalScheduler._write_session

        def claim_then_skip_handle(self, ctx, description):
            raise OSError("injected before handle")

        with mock.patch.object(
            localmod.LocalScheduler, "_write_session", claim_then_skip_handle
        ):
            report = scheduler.tick(execute=True)
        self.assertEqual(report["outcome"], "quarantined")
        store = self.store()
        self.assertEqual(len(store.attempt_record_rows(submitted["work_key"])), 1)
        self.assertEqual(
            (store.lane("main") or {})["occupied_work"], submitted["work_key"]
        )
        self.assertIs(original, localmod.LocalScheduler._write_session)


class TestLocalCancellation(LocalFixture):
    def test_queued_cancel_is_confirmed_and_never_launches(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("queued", "never starts")
        out = scheduler.cancel("queued")
        self.assertEqual(out["outcome"], "canceled")
        store = self.store()
        work = store.get_work(submitted["work_key"])
        self.assertEqual(work["state"], "canceled")
        self.assertEqual(
            store.fence_state(work["work_key"])["termination"], "confirmed"
        )
        report = scheduler.tick(execute=True)
        self.assertEqual(report["outcome"], "idle")
        self.assertEqual(store.attempt_record_rows(work["work_key"]), [])

    def test_running_cancel_is_cooperative_and_confirmed(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("running", "ordinary input")
        wrapper = self.controlled_fixture(duration=2.0)
        with self.use_fixture(wrapper):
            launched = scheduler.tick(execute=True)
        self.assertEqual(launched["outcome"], "launched")
        out = scheduler.cancel("running", wait_s=1.5)
        self.assertEqual(out["outcome"], "canceled")
        store = self.store()
        work_key = submitted["work_key"]
        work = store.get_work(work_key)
        self.assertEqual(work["state"], "canceled")
        self.assertEqual(store.fence_state(work_key)["termination"], "confirmed")
        self.assertIsNone((store.lane("main") or {}).get("occupied_work"))
        rec = store.attempt_record_rows(work_key)[0]
        self.assertIsNotNone(rec["ended"])
        self.assertEqual(rec["verdict"], "canceled")
        ledger = [
            r for r in store.attempt_rows() if r["attempt_id"] == rec["attempt_id"]
        ][0]
        self.assertEqual(ledger["state"], "fenced")

    def test_cancel_after_normal_exit_accepts_valid_exit_proof(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("natural-exit", "ordinary input")
        wrapper = self.controlled_fixture(duration=0.05)
        with self.use_fixture(wrapper):
            self.assertEqual(scheduler.tick(execute=True)["outcome"], "launched")
        self.wait_child_exit(scheduler)
        out = scheduler.cancel("natural-exit", wait_s=0.5)
        self.assertEqual(out["outcome"], "canceled")
        store = scheduler.store
        work_key = submitted["work_key"]
        self.assertEqual(store.get_work(work_key)["state"], "canceled")
        self.assertEqual(store.fence_state(work_key)["termination"], "confirmed")
        self.assertIsNone((store.lane("main") or {}).get("occupied_work"))

    def test_cancel_after_exit_quarantines_changed_detached_head(self):
        scheduler = self.scheduler()
        work_key = scheduler.submit("moved", "ordinary input")["work_key"]
        self.assertEqual(scheduler.tick(execute=True)["outcome"], "launched")
        self.wait_child_exit(scheduler)
        store = scheduler.store
        (rec,) = store.attempt_record_rows(work_key)
        _git(rec["workspace"], "commit", "--allow-empty", "-qm", "foreign")

        out = scheduler.cancel("moved", wait_s=0.5)
        self.assertEqual(out["outcome"], "quarantined")
        self.assertEqual(out["termination"], "quarantined")
        self.assertEqual(store.get_work(work_key)["state"], "quarantined")
        self.assertEqual(store.fence_state(work_key)["termination"], "quarantined")
        self.assertEqual((store.lane("main") or {})["occupied_work"], work_key)

    def test_uncertain_cancel_quarantines_blocks_next_and_rejects_late_output(self):
        scheduler = self.scheduler()
        first = scheduler.submit("uncertain", "ordinary input")
        second = scheduler.submit("next", "ordinary input")
        wrapper = self.controlled_fixture(duration=0.6, ignore_cancel=True)
        with self.use_fixture(wrapper):
            launched = scheduler.tick(execute=True)
        self.assertEqual(launched["outcome"], "launched")
        out = scheduler.cancel("uncertain", wait_s=0.05)
        self.assertEqual(out["outcome"], "quarantined")
        store = self.store()
        first_key = first["work_key"]
        self.assertEqual(store.get_work(first_key)["state"], "quarantined")
        self.assertEqual(store.fence_state(first_key)["termination"], "quarantined")
        self.assertEqual((store.lane("main") or {})["occupied_work"], first_key)
        blocked = scheduler.tick(execute=True)
        self.assertEqual(blocked["outcome"], "quarantined")
        self.assertEqual(store.attempt_record_rows(second["work_key"]), [])
        rec = store.attempt_record_rows(first_key)[0]
        beat = scheduler.lane.record_heartbeat(rec["attempt_id"])
        self.assertNotEqual(beat["outcome"], "beat")
        result = scheduler.lane.accept_result(
            "late-result", rec["attempt_id"], detail="completed"
        )
        self.assertFalse(result["accepted"])
        scheduler._processes[0].wait(timeout=2)
        late = scheduler.tick(execute=True)
        self.assertEqual(late["outcome"], "quarantined")
        self.assertEqual((store.lane("main") or {})["occupied_work"], first_key)
        self.assertEqual(store.attempt_record_rows(second["work_key"]), [])


class TestLiveBoundary(LocalFixture):
    def test_live_lane_and_driver_do_not_dispatch_or_drive_local_rows(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("boundary", "local only")
        store = self.store()
        lane = ExecutionLane(
            store, {}, {}, worker=None, workspace_root=self.state / "unused"
        )
        lane._reg = lambda repo_id: {"active_generation": 1, "generations": []}
        self.assertEqual(lane._ready_work(), [])
        work_key = submitted["work_key"]
        store.acquire_lane(work_key, "local-task")
        self.assertIsNone(lane._recover_lane(0))
        self.assertEqual((store.lane("main") or {})["occupied_work"], work_key)
        store.release_lane("main", expected_work=work_key)
        store.set_work_state(work_key, "active")
        store.enqueue_work(work_key, 99, state="reviewed")
        driver = object.__new__(Driver)
        driver.store = store
        report = {"stages": {}}
        driver._drive(work_key, report)
        self.assertEqual(report["stages"], {})
        self.assertEqual(store._rows("publication_intents"), [])

    def test_live_heartbeat_sweep_neither_fences_nor_releases_local_attempt(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("sweep", "ordinary input")
        self.assertEqual(scheduler.tick(execute=True)["outcome"], "launched")
        store = self.store()
        lane = ExecutionLane(
            store, {}, {}, worker=None, workspace_root=self.state / "unused"
        )
        swept = lane.sweep(timeout_s=0)
        self.assertEqual(swept["fenced"], [])
        work_key = submitted["work_key"]
        self.assertEqual(store.get_work(work_key)["state"], "active")
        self.assertEqual((store.lane("main") or {})["occupied_work"], work_key)
        self.assertEqual(scheduler.cancel("sweep")["outcome"], "canceled")

    def test_restart_recovery_leaves_pending_local_rows_to_run_local(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("recovery", "ordinary input")
        store = scheduler.store
        recovery = RecoveryService(store, {}, {})
        report = recovery.recover()
        self.assertEqual(report["errors"], [])
        work = store.get_work(submitted["work_key"])
        self.assertEqual(work["state"], "pending")
        self.assertEqual(
            store.queue_entry(submitted["work_key"])["reason"], "local-pending"
        )
        self.assertEqual(store.fence_state(submitted["work_key"]), None)

    def test_live_build_refusal_is_triggered_by_local_lane_occupant(self):
        scheduler = self.scheduler()
        submitted = scheduler.submit("occupied", "local only")
        store = self.store()
        store.acquire_lane(submitted["work_key"], "local-task")
        with self.assertRaises(run_cli.Refusal) as raised:
            run_cli.refuse_local_lane_occupant(store)
        self.assertEqual(raised.exception.reason, "local-lane-occupied")


if __name__ == "__main__":
    unittest.main()
