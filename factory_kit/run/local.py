#!/usr/bin/env python3
"""Local task scheduling and fixture-worker supervision.

``python3 -m factory_kit.run.local`` is intentionally separate from the
live driver CLI. It accepts an explicitly submitted local task, binds it
into the shared durable intake store, and supervises exactly one bounded
fixture process through the same main execution lane. Local rows never
enter publication, review, preview, approval or merge stages.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from factory_kit.config import flow as _config_flow
from factory_kit.config import paths as state_paths
from factory_kit.config import schema
from factory_kit.durable.store import _iso_to_epoch, work_key_for
from factory_kit.execution import local as fixture
from factory_kit.execution.lane import ExecutionLane
from factory_kit.execution import limits as limitmod
from factory_kit.execution.limits import LaneLimits
from factory_kit.execution.worker import DispatchContext, new_session_id

from .cli import Refusal, _locked, _manifest, _open_store, _state_info

CANCEL_WAIT_S = 2.0
TERMINAL_STATES = ("completed", "parked", "quarantined", "blocked",
                   "canceled")


def _git_common(repo):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GIT_")}
    try:
        common = state_paths._git_common_dir(repo, env)
    except state_paths.StateError as exc:
        raise Refusal("git-metadata-unreadable", str(exc)) from exc
    if common is None:
        raise Refusal("not-git-checkout",
                      f"{repo} is not the root of a git checkout")
    return str(Path(common).resolve())


def _plain_effective(repo_id):
    return {
        "factory_kit": 1,
        "identity": {"repo_id": repo_id, "owner": "local",
                     "name": "local"},
        "registration": {"owner": "local"},
        "authorization": {"execution_opt_in": True,
                          "github_actors": [], "github_roles": [],
                          "telegram_users": [], "telegram_chats": []},
        "runtime": {"name": "local-fixture",
                    "roles": {"implementation": {"model": "local-fixture"}},
                    "tools": {"allow": [], "deny": []},
                    "capabilities": {"allow": [], "deny": []}},
        "skills": {"approved": {}, "auto_discover": False},
        "limits": dict(schema.DEFAULT_LIMITS),
    }


def _effective_for(repo, state_dir, repo_id):
    path = os.path.join(repo, ".factory-kit.yml")
    if not os.path.lexists(path):
        return _plain_effective(repo_id), False
    effective = _manifest(repo, state_dir)
    authz = effective.get("authorization") or {}
    if authz.get("execution_opt_in") is not True:
        raise Refusal("execution-not-opted-in",
                      "authorization.execution_opt_in is not true")
    if "plan" in _config_flow.sequence(effective):
        raise Refusal("local-plan-unsupported",
                      "local tasks do not bypass an enabled plan stage")
    for gate_id, gate in _config_flow.gates_of(effective).items():
        if (gate or {}).get("before") in ("triage", "plan", "implement"):
            raise Refusal(
                "local-gate-unsupported",
                f"declared pre-implementation gate {gate_id!r} cannot "
                "be bypassed by local execution")
    return effective, True


def _lock_held(path) -> bool:
    """Fresh-open nonblocking probe: True while any inherited fd holds it."""
    fd = os.open(path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        return False
    finally:
        os.close(fd)


def _json_file(path):
    return fixture.read_json(path)


class LocalScheduler:
    """Submit, supervise and cancel this checkout's local fixture tasks."""

    def __init__(self, repo, state_dir, store, effective, *,
                 manifest_present=False, now=None, identity=None):
        self.repo = os.path.abspath(repo)
        self.state_dir = os.path.abspath(state_dir)
        self.store = store
        self.effective = effective
        self.manifest_present = manifest_present
        self._now = now or time.time
        self.common_dir = _git_common(self.repo)
        self.identity = identity if identity is not None else self.common_dir
        self.repo_id = fixture.local_repository_id(self.identity)
        self.authority = self.repo_id
        self.config_digest = schema.effective_digest(effective)
        self.policy_digest = schema.policy_digest(effective)
        self.limits = LaneLimits.from_effective(effective)
        self.root = os.path.join(self.state_dir, "local")
        self.session_root = os.path.join(self.root, "sessions")
        self.workspace_root = os.path.join(self.root, "workspaces")
        self.input_root = os.path.join(self.root, "inputs")
        self._processes = []
        self.lane = ExecutionLane(
            store, {}, {self.repo_id: effective}, worker=None,
            workspace_root=self.workspace_root, now=self._now)


    # ------------------------------------------------------------------
    # identity and durable rows
    # ------------------------------------------------------------------

    def task_key(self, public_id) -> str:
        return fixture.local_task_key(self.identity, public_id)

    def _find_task(self, public_id):
        task_id = self.task_key(public_id)
        row = self.store._q(
            "SELECT work_key FROM work WHERE authority_key=? AND task_id=?"
            " ORDER BY rowid LIMIT 1", (self.authority, task_id)).fetchone()
        return self.store.get_work(row[0]) if row else None

    def _input_path(self, task_id):
        return os.path.join(self.input_root, fixture.safe_name(task_id))

    def _write_input_once(self, task_id, data: bytes, digest: str):
        """Store the accepted input once; an existing byte-different file
        is evidence of an interrupted/changed write, never overwritten."""
        path = self._input_path(task_id)
        if os.path.lexists(path):
            try:
                with open(path, "rb") as handle:
                    existing = handle.read()
            except OSError:
                return False
            return hashlib.sha256(existing).hexdigest() == digest and \
                existing == data
        fixture.atomic_write(path, data)
        return True

    def _payload(self, work):
        path = self._input_path(work["task_id"])
        try:
            with open(path, "rb") as handle:
                data = handle.read()
        except OSError:
            return None
        digest = hashlib.sha256(data).hexdigest()
        if digest != work.get("content_fingerprint"):
            return None
        return {"description": data, "description_digest": digest,
                "input_path": path}

    def _local_rows(self):
        rows = [w for w in self.store.work_rows()
                if w.get("repo_id") == self.repo_id and
                fixture.is_local_authority(w.get("authority_key"))]
        def order(work):
            queued = self.store.queue_entry(work["work_key"]) or {}
            return (int(queued.get("enqueued_seq") or 2**62),
                    work.get("created_at") or "", work["work_key"])
        return sorted(rows, key=order)

    def submit(self, public_id, description):
        """Durably accept one local task; duplicate IDs converge by content."""
        if not str(public_id):
            raise Refusal("local-id-empty", "--id must not be empty")
        if not isinstance(description, str) or not description:
            raise Refusal("local-description-empty",
                          "--description must not be empty")
        task_id = self.task_key(public_id)
        digest = hashlib.sha256(description.encode("utf-8")).hexdigest()
        data = description.encode("utf-8")
        with self.store.transact() as tx:
            row = tx._q(
                "SELECT work_key,content_fingerprint FROM work"
                " WHERE authority_key=? AND task_id=? ORDER BY rowid LIMIT 1",
                (self.authority, task_id)).fetchone()
            if row is not None:
                if row[1] == digest:
                    work = tx.get_work(row[0])
                    if work is not None:
                        return {"outcome": "existing", "task_id": task_id,
                                "work_key": work["work_key"],
                                "state": work["state"]}
                return {"outcome": "conflict", "reason": "content-changed",
                        "task_id": task_id, "work_key": row[0]}
            issue = -tx.next_seq()
            generation = 1
            work_key = work_key_for(self.authority, issue, generation)
            evidence = {
                "via": "local-cli", "actor": "local-operator",
                "opt_in": "tick --execute required",
                "description_digest": digest,
                "policy_digest": self.policy_digest,
            }
            if not self._write_input_once(task_id, data, digest):
                return {"outcome": "conflict", "reason": "input-store-conflict",
                        "task_id": task_id}
            tx.insert_work(
                work_key, self.authority, self.repo_id, issue, generation,
                task_id, "pending", digest, "local",
                json.dumps(evidence, sort_keys=True),
                self.config_digest, self.policy_digest,
                content_fingerprint=digest)
            tx.bind_task(work_key, task_id)
            tx.enqueue_work(work_key, tx.next_seq(), state="queued",
                            reason="local-pending")
            tx.record_event("work_accepted", work_key=work_key,
                            config_digest=self.config_digest,
                            detail=f"channel=local task={task_id}")
        return {"outcome": "accepted", "task_id": task_id,
                "work_key": work_key, "issue": issue,
                "generation": generation}

    # ------------------------------------------------------------------
    # queue and dispatch guards
    # ------------------------------------------------------------------

    def _queue(self, work_key, state, reason=None, detail=None):
        with self.store.transact() as tx:
            tx.enqueue_work(work_key, tx.next_seq(), state=state,
                            reason=reason, detail=detail)

    def _park(self, work, reason):
        work_key = work["work_key"]
        with self.store.transact() as tx:
            tx.set_work_state(work_key, "parked", reason=reason)
            tx.enqueue_work(work_key, tx.next_seq(), state="parked",
                            reason=reason)
            tx.record_event("work_parked", work_key=work_key,
                            reason=reason)
        return {"outcome": "parked", "reason": reason,
                "work_key": work_key}

    def _eligible(self, work):
        if work["task_state"] != "bound":
            return "task-unbound"
        if work["state"] in TERMINAL_STATES:
            return "terminal"
        if work["state"] == "active" and \
                self.store.count_attempts(work["work_key"]) != 0:
            return "attempt-claimed"
        if work["state"] not in ("pending", "active"):
            return "state-" + str(work["state"])
        fence = self.store.fence_state(work["work_key"])
        if fence and fence["fenced"]:
            return "fenced"
        if self.store.pause_info(work["work_key"])["pause_state"] in \
                ("requested", "paused"):
            return "paused"
        return None

    def _digest_block(self, work):
        if work["config_digest"] != self.config_digest:
            return "config-drift"
        if work["policy_digest"] != self.policy_digest:
            return "policy-drift"
        return None

    def _limit_block(self, work):
        work_key = work["work_key"]
        attempts = self.store.count_attempts(work_key, role="implementation")
        if attempts >= self.limits.implementation_attempts:
            return "attempts-exhausted"
        measured, unknown = self.store.work_active_seconds(work_key)
        starts = [_iso_to_epoch(r["started"])
                  for r in self.store.attempt_record_rows(work_key)]
        wall_start = min(starts) if starts else self._now()
        status = limitmod.budget_status(
            measured_active_s=measured, unknown_usage=unknown,
            attempts_used=attempts,
            wall_elapsed_s=self._now() - wall_start,
            limits=self.limits)
        if status["status"] == "exhausted":
            return "budget-exhausted:" + ",".join(status["exceeded"])
        return None

    # ------------------------------------------------------------------
    # workspace, claim and fixed-process launch
    # ------------------------------------------------------------------

    def _git_env(self):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GIT_")}
        env["GIT_NO_LAZY_FETCH"] = "1"
        env["GIT_LFS_SKIP_SMUDGE"] = "1"
        return env

    def _git_probe(self, cwd, *args):
        try:
            return subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "-C", cwd, *args],
                env=self._git_env(), capture_output=True, text=True,
                timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refusal("workspace-unavailable",
                          f"git validation failed: {type(exc).__name__}") \
                from exc

    def _valid_workspace(self, path):
        if os.path.islink(path) or not os.path.isdir(path):
            return False
        resolved = str(Path(path).resolve())
        top = self._git_probe(path, "rev-parse", "--show-toplevel")
        if (top.returncode != 0 or
                str(Path(top.stdout.strip()).resolve()) != resolved):
            return False
        common = self._git_probe(path, "rev-parse", "--path-format=absolute",
                                 "--git-common-dir")
        if (common.returncode != 0 or
                str(Path(common.stdout.strip()).resolve()) != self.common_dir):
            return False
        branch = self._git_probe(path, "symbolic-ref", "-q", "HEAD")
        head = self._git_probe(path, "rev-parse", "--verify", "HEAD")
        return branch.returncode == 1 and head.returncode == 0

    def _workspace(self, work):
        parent = os.path.join(self.workspace_root,
                              fixture.safe_name(work["work_key"]))
        os.makedirs(parent, exist_ok=True)
        path = os.path.join(parent, fixture.safe_name(work["task_id"]))
        if os.path.lexists(path):
            if not self._valid_workspace(path):
                raise Refusal(
                    "workspace-invalid",
                    "stable local workspace exists but is not the expected "
                    "detached worktree")
            return path
        try:
            proc = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "worktree", "add",
                 "--detach", path, "HEAD"],
                cwd=self.repo, env=self._git_env(), capture_output=True,
                text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refusal("workspace-unavailable",
                          f"git worktree add failed: {type(exc).__name__}") \
                from exc
        if proc.returncode != 0:
            raise Refusal("workspace-unavailable",
                          (proc.stderr or proc.stdout or
                           "git worktree add failed").strip()[:200])
        return path

    def _session_dir(self, attempt_id):
        return os.path.join(self.session_root, fixture.safe_name(attempt_id))

    def _write_session(self, ctx, description: bytes, input_path):
        session = self._session_dir(ctx.attempt_id)
        os.makedirs(session, exist_ok=True)
        handle = {
            "version": 1, "attempt_id": ctx.attempt_id,
            "work_key": ctx.work_key, "session_id": ctx.session_id,
            "task_id": ctx.task_id, "workspace": ctx.workspace,
            "input_sha256": hashlib.sha256(description).hexdigest(),
            "created_epoch": self._now(),
        }
        fixture.atomic_json(os.path.join(session, "handle.json"), handle)
        return session, input_path, handle

    def _spawn(self, session, input_path, workspace):
        lock_path = os.path.join(session, "worker.lock")
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        input_handle = None
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            input_handle = open(input_path, "rb")
            script = os.path.abspath(fixture.__file__)
            proc = subprocess.Popen(
                [sys.executable, "-I", "-S", script, session],
                cwd=workspace, env={}, stdin=input_handle,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(lock_fd,), start_new_session=True)
            self._processes.append(proc)
            os.close(lock_fd)
        except BaseException:
            try:
                os.close(lock_fd)
            except OSError:
                pass
            raise
        finally:
            if input_handle is not None:
                input_handle.close()

    def _reap_processes(self):
        for proc in self._processes:
            proc.poll()

    def _claim_context(self, work, workspace):
        task_id = work["task_id"]
        attempt_id = f"{task_id}-a01"
        return DispatchContext(
            work_key=work["work_key"], task_id=task_id,
            issue=work["issue"], generation=work["generation"],
            attempt_id=attempt_id, role="implementation",
            session_id=new_session_id(), runtime="local-fixture",
            model="local-fixture", skills={},
            config_digest=work["config_digest"],
            policy_digest=work["policy_digest"], workspace=workspace,
            limits=self.limits.as_dict(),
            acceptance_ref=(
                f"{work['authority_key']}#{work['issue']}"
                f"/criteria@{(work['context_fingerprint'] or '')[:12]}"),
            tools_allow=())

    def _dispatch(self, work, report):
        work_key = work["work_key"]
        blocked = self._digest_block(work) or self._limit_block(work)
        if blocked:
            report["parked"].append(self._park(work, blocked))
            return False
        payload = self._payload(work)
        if payload is None:
            report["parked"].append(self._park(work, "local-data-invalid"))
            return False
        acq = self.store.acquire_lane(work_key, work["task_id"], lane="main")
        if acq["outcome"] != "acquired":
            reason = f"lane-occupied:{acq.get('occupied_by')}"
            self._queue(work_key, "queued", reason=reason)
            report["queued"].append({"work_key": work_key, "reason": reason})
            return False
        self.store.activate_work(work_key)
        try:
            workspace = self._workspace(work)
        except Refusal as exc:
            self.store.set_work_state(work_key, "pending", reason=exc.reason)
            self._queue(work_key, "queued", reason=exc.reason)
            self.store.release_lane("main", expected_work=work_key)
            report["queued"].append({"work_key": work_key,
                                     "reason": exc.reason})
            return False
        ctx = self._claim_context(work, workspace)
        started = self._now()
        begun = self.lane.claim_attempt(ctx, started)
        if begun["outcome"] != "active":
            self.store.set_work_state(work_key, "pending",
                                      reason=f"claim-{begun['reason']}")
            self._queue(work_key, "queued",
                        reason=f"claim-{begun['reason']}")
            self.store.release_lane("main", expected_work=work_key)
            report["queued"].append(
                {"work_key": work_key,
                 "reason": f"claim-{begun['reason']}"})
            return False
        try:
            session, input_path, _handle = self._write_session(
                ctx, payload["description"], payload["input_path"])
            self._spawn(session, input_path, workspace)
        except BaseException as exc:
            # The attempt is durable, so nothing may be relaunched. A
            # spawn/write failure cannot prove whether a child exists.
            self._quarantine(work, "launch-uncertain")
            report["quarantined"].append(
                {"work_key": work_key, "reason": "launch-uncertain",
                 "error": type(exc).__name__})
            return False
        report["launched"].append({"work_key": work_key,
                                   "attempt_id": ctx.attempt_id,
                                   "session_id": ctx.session_id})
        return True

    # ------------------------------------------------------------------
    # reconciliation and finalization
    # ------------------------------------------------------------------

    def _valid_beat(self, session, rec):
        beat = _json_file(os.path.join(session, "heartbeat.json"))
        if not isinstance(beat, dict):
            return None
        if beat.get("attempt_id") != rec["attempt_id"] or \
                beat.get("session_id") != rec["session_id"] or \
                not isinstance(beat.get("epoch"), (int, float)) or \
                not isinstance(beat.get("pid"), int):
            return None
        return beat

    def _valid_handle(self, handle, work, rec):
        if not isinstance(handle, dict):
            return False
        checks = (
            handle.get("attempt_id") == rec["attempt_id"],
            handle.get("session_id") == rec["session_id"],
            handle.get("work_key") == work["work_key"],
            handle.get("task_id") == work["task_id"],
            handle.get("workspace") == rec.get("workspace"),
            handle.get("input_sha256") == work.get("content_fingerprint"),
        )
        return all(checks)

    def _valid_receipt(self, session, rec, handle):
        receipt = _json_file(os.path.join(session, "receipt.json"))
        if not isinstance(receipt, dict) or not isinstance(handle, dict):
            return None
        checks = (
            receipt.get("attempt_id") == rec["attempt_id"],
            receipt.get("session_id") == rec["session_id"],
            receipt.get("input_sha256") == handle.get("input_sha256"),
            receipt.get("cwd") == handle.get("workspace"),
            receipt.get("cwd") == rec.get("workspace"),
            isinstance(receipt.get("pid"), int) and receipt["pid"] > 0,
            isinstance(receipt.get("exit_code"), int),
            isinstance(receipt.get("completed_epoch"), (int, float)),
        )
        return receipt if all(checks) else None

    def _quarantine(self, work, reason):
        """Fence, quarantine, park and mark work in one durable commit."""
        work_key = work["work_key"]
        with self.store.transact() as tx:
            fence = tx.fence_state(work_key)
            if fence is None or not fence["fenced"]:
                tx.fence_work_tx(work_key, reason, work["generation"])
                fence = tx.fence_state(work_key)
            if fence and fence.get("termination") != "quarantined":
                tx.resolve_fence_tx(
                    work_key, "quarantined",
                    "termination unconfirmed — fixture process state uncertain")
            tx.set_work_state(work_key, "quarantined",
                              reason="termination-uncertain")
            tx.enqueue_work(work_key, tx.next_seq(), state="parked",
                            reason="termination-uncertain")
        self.store.emit_alert("local-supervision", work_key, "high",
                              detail=reason)
        # The lane is deliberately retained: freeing it could authorize
        # overlapping work while process termination is uncertain.

    def _terminal_state(self, work_key, state, queue_state, reason):
        """Persist terminal work state and its visible queue row atomically."""
        with self.store.transact() as tx:
            tx.set_work_state(work_key, state, reason=reason)
            tx.enqueue_work(work_key, tx.next_seq(), state=queue_state,
                            reason=reason)
            tx.record_event("lane_finished", work_key=work_key,
                            reason=reason, detail=f"state={state}")

    def _finish_record(self, rec, verdict, outcome, duration, active):
        if outcome == "fenced":
            return self.store.end_attempt_record(
                rec["attempt_id"], outcome="fenced", verdict=verdict,
                duration_s=duration, active_seconds=active, usage={})
        return self.store.finish_execution_attempt(
            rec["attempt_id"], verdict=verdict, outcome=outcome,
            active_seconds=active, usage={}, duration_s=duration)

    def _settle(self, work, rec, receipt, report, *, canceled=False):
        work_key = work["work_key"]
        attempt_id = rec["attempt_id"]
        active = receipt.get("active_seconds")
        if not isinstance(active, (int, float)):
            active = None
        if isinstance(active, (int, float)):
            duration = float(active)
        else:
            duration = max(
                0.0, float(receipt.get("completed_epoch") or 0.0) -
                float(rec.get("heartbeat_epoch") or 0.0))
        fence = self.store.fence_state(work_key)
        if not canceled and fence and fence["fenced"]:
            self._quarantine(work, "noncancel-fence-pending")
            report["quarantined"].append(
                {"work_key": work_key, "reason": "noncancel-fence-pending"})
            return "quarantined"
        if canceled:
            verdict, outcome = "canceled", "fenced"
        elif receipt.get("exit_code") == 0:
            verdict, outcome = "completed", "completed"
        else:
            verdict, outcome = "failed", "failed"
        if not canceled:
            accepted = self.lane.accept_result(
                f"{attempt_id}-result", attempt_id, detail=verdict)
            if not accepted["accepted"]:
                self._quarantine(work, "result-rejected")
                report["quarantined"].append(
                    {"work_key": work_key, "reason": "result-rejected"})
                return "quarantined"
        finished = self._finish_record(rec, verdict, outcome, duration,
                                       active)
        if finished.get("outcome") == "denied":
            self._quarantine(work, "finish-denied")
            report["quarantined"].append(
                {"work_key": work_key, "reason": "finish-denied"})
            return "quarantined"
        if canceled:
            self.store.resolve_fence(work_key, "confirmed",
                                     "fixture lock released and receipt valid")
            state, queue_state, reason = "canceled", "parked", "cancel"
        elif outcome == "completed":
            state, queue_state, reason = "completed", "done", "local-completed"
        else:
            state, queue_state, reason = "parked", "parked", "local-failed"
        self._terminal_state(work_key, state, queue_state, reason)
        self.store.release_lane("main", expected_work=work_key)
        self._reap_processes()
        report["settled"].append({"work_key": work_key,
                                  "attempt_id": attempt_id,
                                  "outcome": outcome,
                                  "finish": finished.get("outcome")})
        return "settled"

    def _settle_finished_record(self, work, rec, report):
        """Close the crash window after a durable finish but before settle."""
        work_key = work["work_key"]
        if rec.get("outcome") == "completed" and \
                rec.get("verdict") == "completed":
            state, queue_state, reason = "completed", "done", "local-completed"
        elif rec.get("outcome") == "fenced" and \
                rec.get("verdict") == "canceled":
            fence = self.store.fence_state(work_key)
            if fence and fence["fenced"] and \
                    fence.get("termination") == "pending":
                self.store.resolve_fence(
                    work_key, "confirmed",
                    "durable canceled attempt end recovered")
            state, queue_state, reason = "canceled", "parked", "cancel"
        else:
            state, queue_state, reason = "parked", "parked", "local-failed"
        self._terminal_state(work_key, state, queue_state, reason)
        self.store.release_lane("main", expected_work=work_key)
        report["settled"].append({"work_key": work_key,
                                  "attempt_id": rec["attempt_id"],
                                  "outcome": rec.get("outcome"),
                                  "finish": "already-closed"})
        return "settled"

    def _reconcile_attempt(self, work, rec, report):
        work_key = work["work_key"]
        fence = self.store.fence_state(work_key)
        if fence and fence["fenced"] and \
                fence.get("termination") == "quarantined":
            report["quarantined"].append({"work_key": work_key,
                                           "reason": "termination-uncertain"})
            return "quarantined"
        if rec.get("ended") and work["state"] in TERMINAL_STATES:
            self.store.release_lane("main", expected_work=work_key)
            return "released"
        if rec.get("ended"):
            return self._settle_finished_record(work, rec, report)
        session = self._session_dir(rec["attempt_id"])
        handle = _json_file(os.path.join(session, "handle.json"))
        if not self._valid_handle(handle, work, rec):
            self._quarantine(work, "missing-session-handle")
            report["quarantined"].append(
                {"work_key": work_key, "reason": "missing-session-handle"})
            return "quarantined"
        try:
            locked = _lock_held(os.path.join(session, "worker.lock"))
        except OSError:
            self._quarantine(work, "worker-lock-unreadable")
            report["quarantined"].append(
                {"work_key": work_key, "reason": "worker-lock-unreadable"})
            return "quarantined"
        if locked:
            beat = self._valid_beat(session, rec)
            now = self._now()
            if beat is not None and now - float(beat["epoch"]) <= \
                    self.limits.heartbeat_timeout_s:
                recorded = float(rec.get("heartbeat_epoch") or 0.0)
                if float(beat["epoch"]) > recorded:
                    out = self.lane.record_heartbeat(rec["attempt_id"])
                    if out["outcome"] == "beat":
                        report["heartbeats"].append(
                            {"work_key": work_key,
                             "attempt_id": rec["attempt_id"],
                             "epoch": beat["epoch"]})
                return "running"
            created = handle.get("created_epoch")
            if beat is None and isinstance(created, (int, float)) and \
                    now - float(created) <= self.limits.heartbeat_timeout_s:
                return "running"
            self._quarantine(work, "heartbeat-stale")
            report["quarantined"].append({"work_key": work_key,
                                           "reason": "heartbeat-stale"})
            return "quarantined"
        receipt = self._valid_receipt(session, rec, handle)
        if receipt is not None:
            canceled = bool(receipt.get("canceled")) or bool(
                fence and fence["fenced"] and
                fence.get("fence_reason") == "cancel")
            return self._settle(work, rec, receipt, report,
                                canceled=canceled)
        self._quarantine(work, "missing-exit-receipt")
        report["quarantined"].append(
            {"work_key": work_key, "reason": "missing-exit-receipt"})
        return "quarantined"

    def _reconcile_occupant(self, work_key, report):
        work = self.store.get_work(work_key)
        if work is None or work.get("repo_id") != self.repo_id:
            return "foreign"
        fence = self.store.fence_state(work_key)
        if fence and fence["fenced"] and \
                fence.get("termination") == "quarantined":
            report["quarantined"].append({"work_key": work_key,
                                           "reason": "termination-uncertain"})
            return "quarantined"
        records = self.store.attempt_record_rows(work_key)
        if not records:
            # No durable claim means no fixture ever received authority:
            # the acquire/activate crash window is the one safe resume.
            self.store.release_lane("main", expected_work=work_key)
            report["recovered"] = {"work_key": work_key,
                                   "reason": "preclaim"}
            return "released"
        return self._reconcile_attempt(work, records[-1], report)

    def tick(self, *, execute=False):
        """One explicit supervision pass; only ``--execute`` may launch."""
        self._reap_processes()
        report = {"outcome": "idle", "execute": bool(execute),
                  "launched": [], "settled": [], "heartbeats": [],
                  "queued": [], "parked": [], "quarantined": []}
        while True:
            lane = self.store.lane("main")
            occupied = lane["occupied_work"] if lane else None
            if occupied:
                if not fixture.is_local_work_key(occupied):
                    for work in self._local_rows():
                        if self._eligible(work) is None:
                            reason = f"lane-occupied:{occupied}"
                            self._queue(work["work_key"], "queued",
                                        reason=reason)
                            report["queued"].append(
                                {"work_key": work["work_key"],
                                 "reason": reason})
                    report["outcome"] = "occupied"
                    report["occupied"] = occupied
                    return report
                state = self._reconcile_occupant(occupied, report)
                if state == "foreign":
                    report["outcome"] = "occupied"
                    report["occupied"] = occupied
                    return report
                if state in ("running", "quarantined"):
                    report["outcome"] = state
                    report["occupied"] = occupied
                    return report
                # settled/released: continue the FIFO pass on the free lane
            candidates = []
            for work in self._local_rows():
                ineligible = self._eligible(work)
                if ineligible is None:
                    candidates.append(work)
                elif ineligible == "attempt-claimed":
                    # A claimed attempt is never relaunched. Without proof
                    # of its process state it is quarantined and the lane is
                    # retained rather than overlapping replacement authority.
                    acq = self.store.acquire_lane(
                        work["work_key"], work["task_id"], lane="main")
                    if acq["outcome"] in ("acquired",):
                        self._quarantine(work, "attempt-orphaned")
                        report["quarantined"].append(
                            {"work_key": work["work_key"],
                             "reason": "attempt-orphaned"})
                        report["outcome"] = "quarantined"
                        return report
            if not candidates:
                report["outcome"] = "parked" if report["parked"] else "idle"
                return report
            if not execute:
                work = candidates[0]
                reason = "execute-not-requested"
                self._queue(work["work_key"], "queued", reason=reason)
                report["queued"].append({"work_key": work["work_key"],
                                         "reason": reason})
                report["outcome"] = "ready"
                return report
            launched = self._dispatch(candidates[0], report)
            if launched:
                report["outcome"] = "launched"
                return report
            if report["quarantined"]:
                report["outcome"] = "quarantined"
                return report
            if report["parked"]:
                continue
            report["outcome"] = "queued"
            return report

    # ------------------------------------------------------------------
    # cancellation
    # ------------------------------------------------------------------

    def cancel(self, public_id, *, wait_s=CANCEL_WAIT_S):
        self._reap_processes()
        work = self._find_task(public_id)
        if work is None:
            return {"outcome": "denied", "reason": "unknown-task"}
        work_key = work["work_key"]
        if work["state"] == "canceled":
            return {"outcome": "already-canceled", "work_key": work_key}
        if work["state"] in TERMINAL_STATES:
            return {"outcome": "already-terminal", "work_key": work_key,
                    "state": work["state"]}
        fence = self.store.fence_state(work_key)
        if fence is None or not fence["fenced"]:
            self.store.fence_work(work_key, "cancel", work["generation"])
        records = self.store.attempt_record_rows(work_key)
        if not records:
            # No durable claim is positive proof no fixture process exists.
            self.store.resolve_fence(work_key, "confirmed",
                                     "cancellation reached preclaim work")
            self._terminal_state(work_key, "canceled", "parked", "cancel")
            lane = self.store.lane("main")
            if lane and lane.get("occupied_work") == work_key:
                self.store.release_lane("main", expected_work=work_key)
            return {"outcome": "canceled", "work_key": work_key,
                    "termination": "confirmed"}
        rec = records[-1]
        if rec.get("ended"):
            # A durable end is positive proof the process exited; the
            # cancel fence already won ordering, so confirmation cannot
            # resurrect or overlap the finished attempt.
            self.store.resolve_fence(work_key, "confirmed",
                                     "attempt record ended before cancel")
            self._terminal_state(work_key, "canceled", "parked", "cancel")
            lane = self.store.lane("main")
            if lane and lane.get("occupied_work") == work_key:
                self.store.release_lane("main", expected_work=work_key)
            return {"outcome": "canceled", "work_key": work_key,
                    "termination": "confirmed"}
        session = self._session_dir(rec["attempt_id"])
        handle = _json_file(os.path.join(session, "handle.json"))
        if not self._valid_handle(handle, work, rec):
            self._quarantine(work, "cancel-handle-missing")
            return {"outcome": "quarantined", "work_key": work_key,
                    "termination": "quarantined"}
        fixture.atomic_json(os.path.join(session, "cancel.requested"),
                            {"requested_epoch": self._now(),
                             "attempt_id": rec["attempt_id"]})
        deadline = time.monotonic() + float(wait_s)
        while True:
            receipt = self._valid_receipt(session, rec, handle)
            try:
                locked = _lock_held(os.path.join(session, "worker.lock"))
            except OSError:
                self._quarantine(work, "worker-lock-unreadable")
                return {"outcome": "quarantined", "work_key": work_key,
                        "termination": "quarantined"}
            # The fence already won ordering. Once the lock is free any
            # valid receipt — cooperative or natural — is positive proof
            # the process exited and cannot overlap replacement authority.
            if receipt is not None and not locked:
                report = {"settled": []}
                self._settle(work, rec, receipt, report, canceled=True)
                return {"outcome": "canceled", "work_key": work_key,
                        "termination": "confirmed"}
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        self._reap_processes()
        self._quarantine(work, "cancel-unconfirmed")
        return {"outcome": "quarantined", "work_key": work_key,
                "termination": "quarantined"}


# ----------------------------------------------------------------------
# dedicated CLI
# ----------------------------------------------------------------------


def _parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m factory_kit.run.local",
        description="submit, supervise and cancel local fixture tasks")
    parser.add_argument("--profile", default="default")
    parser.add_argument("--state-dir")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("submit", "tick", "cancel"):
        p = sub.add_parser(name, allow_abbrev=False)
        p.add_argument("--repo", required=True)
        p.add_argument("--state-dir", default=argparse.SUPPRESS)
        if name == "submit":
            p.add_argument("--id", required=True)
            p.add_argument("--description", required=True)
        elif name == "tick":
            p.add_argument("--execute", action="store_true")
        else:
            p.add_argument("--id", required=True)
    return parser


def _build_scheduler(args):
    repo = os.path.abspath(args.repo)
    state = _state_info(args)
    state_dir = str(state.path)
    # Validate repository identity first; it keys every local row.
    common = _git_common(repo)
    # _locked pins the validated binding path as an explicit argument.
    bound = state.kind == "checkout" or \
        getattr(args, "state_dir_source", None) == "checkout-claimed"
    identity = f"checkout:{state.path.name}" if bound else common
    repo_id = fixture.local_repository_id(identity)
    admission = args.command == "submit" or \
        (args.command == "tick" and args.execute)
    try:
        effective, present = _effective_for(repo, state_dir, repo_id)
    except Refusal:
        if admission:
            raise
        # Reconciliation and cancellation do not authorize new execution;
        # keep them available even when the manifest was later disabled or
        # became unreadable. ``tick --execute`` remains fail-closed above.
        effective, present = _plain_effective(repo_id), False
    store = _open_store(state_dir)
    return store, LocalScheduler(
        repo, state_dir, store, effective, manifest_present=present,
        identity=identity)


def _print(payload):
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


def main(argv=None):
    args = _parser().parse_args(argv)
    fd = None
    store = None
    try:
        fd = _locked(args, None)
        store, scheduler = _build_scheduler(args)
        if args.command == "submit":
            out = scheduler.submit(args.id, args.description)
            _print(out)
            return 0 if out["outcome"] in ("accepted", "existing") else 1
        if args.command == "tick":
            out = scheduler.tick(execute=args.execute)
            _print(out)
            return 0
        out = scheduler.cancel(args.id)
        _print(out)
        return 0 if out["outcome"] in ("canceled", "already-canceled") else 1
    except state_paths.StateError as exc:
        print(f"✗ checkout-state-error: {exc}", file=sys.stderr)
        return 3
    except Refusal as exc:
        print(f"✗ {exc.reason}: {exc.detail or ''}", file=sys.stderr)
        return 1
    finally:
        if store is not None:
            store.close()
        if fd is not None:
            os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
