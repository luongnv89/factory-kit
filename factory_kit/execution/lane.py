#!/usr/bin/env python3
"""The one bounded sequential IDD execution lane — F03 (issue #9 /
Task 2.4).

:class:`ExecutionLane` is Hermes-owned work made real inside the kit:
it consumes the durable intake rows Task 2.3 wrote (``work`` in
``pending`` state with a bound task association), binds each to the
registration's active generation via ``record_work`` (left for this
lane by Task 2.2), and runs the *implementation → review* session pair
sequentially on a single bounded lane — with a bounded fix pass — under
the configured limits.

Boundaries (what this module deliberately never does):

- **No second scheduler / backlog loop.** ``tick()`` is one explicit
  pass; there is no thread, no poll loop, no IDD-side backlog scanner.
  Eligibility is read from durable rows; the kanban dispatcher remains
  the only scheduler (boundary map).
- **No implicit auto-merge.** The lane ends at implementation+review;
  publication intents (Task 2.5), verification (F04) and merge (F12)
  are later owners. The worker port exposes only supported
  claims/transitions — ``merge`` is not a verb it can name.
- **No provider/model fallback.** The dispatch context carries the
  configured model for the role; the pre-dispatch gate blocks an
  unavailable one rather than substituting another (A3).
- **Not a security boundary.** The workspace directory isolates files;
  the trust boundary is the credential/fence contract from the spike,
  not the directory (implementation note in the issue body).

Declared gates (#100): the gates before the lane's stages are checked
at dispatch (``triage``, ``plan``, ``implement``: before the lane is
acquired, so no attempt starts) and at the session boundary
(``review``: before the review session starts). With the plan stage
enabled (#108), the gates before ``implement`` are checked after the
plan instead, before every implementation attempt: their facts read the
live plan's file list (:class:`~factory_kit.policy.gates.GateFacts`
with ``plan_entries``), their requests bind that plan, and they include
the reserved ``plan-approval`` gate of ``flow.stages.plan.approval:
operator`` (:func:`factory_kit.config.flow.gates_of`). No implementation
attempt starts without a live plan for the work's generation and every
such gate satisfied for it; without one the stage plans again. A waiting gate holds the
work in the ``awaiting-gate`` queue state (``gate:lane:<stage>``) without
changing its state, so it is skipped until every request is decided; a
rejected or lapsed gate parks it (:meth:`GateService.hold`).

Plan stage (#107): while ``flow.stages.plan`` is enabled, a dispatch
that would start at implementation first runs the plan stage. When the
work has no live plan for the issue's current content
(:meth:`IntakeStore.live_plan` with the binding fingerprint the
``plan_binding`` seam reads), a plan-only session runs under the
stage's bound role and skill. It is ledgered as role ``plan`` with its
own attempt ids (``<task>-pNN``), so it never counts against
``limits.implementation_attempts`` or shifts implementation numbering.
Its typed plan is recorded as the live plan and posted as the issue's
one plan comment through ``RemotePort.upsert_issue_comment`` (a stable
marker, so a re-plan edits the same comment); the comment id goes on
the record. Implementation and review briefs then carry the live plan.
A live plan whose comment is posted needs no worker and no remote call.
A failed planning session parks with an enumerated reason
(:data:`factory_kit.execution.plan.PLAN_FAILURE_REASONS`) and starts no
implementation; an unreadable issue or a failed comment write leaves the
work ``pending`` (``plan-binding-pending`` / ``plan-comment-pending``)
to retry on the next pass without re-planning.

Triage hold (#104): while the triage stage is enabled, pending work
whose issue's stored verdict is ``needs-human`` is not eligible until an
operator re-confirms that verdict (:func:`factory_kit.run.flow.triage_hold`).
It stays ``pending`` with the queue reason ``triage-needs-human``; it is
checked before any gate, so a held row mints no gate request and starts
no attempt, and it is not a park — the pass after the re-confirmation
dispatches it.

Issue claim (#83): with the ``claims`` seam installed (the publication
broker), a first dispatch reads the issue's labels before any gate or
attempt. The configured claim label set by anyone but the kit — the
store holds no claim of it for this issue under any work key — parks the
work ``claimed-elsewhere`` with no attempt and no lane acquired; labels
that cannot be read hold it ``pending`` with the queue reason
``claim-unknown``, never dispatched and never parked. A dispatch then
adds the label through the broker. Releasing it is the broker's claim
pass on the recovery cadence, whatever parked, canceled or merged the
work.

All durable transitions go through :class:`IntakeStore` — one
``BEGIN IMMEDIATE`` commit per claim/fence/finish, so the
acknowledgement ordering the spike proved holds here too.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import time
from datetime import datetime

from ..config import flow as _config_flow
from ..config import schema as _schema
from ..durable.store import work_key_for
from ..policy import gates as _policy_gates
from ..run import flow as _run_flow
from ..run import override as _override
from . import findings as _findings
from .local import is_local_authority
from . import limits as _limits
from . import plan as _plan
from .preflight import dispatch_gate
from .worker import DispatchContext, WorkerError, new_session_id

__all__ = ["LaneError", "ExecutionLane"]


class LaneError(Exception):
    """The lane could not evaluate or commit a transition."""


def _iso_to_epoch(ts) -> float:
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except ValueError, TypeError:
        return 0.0


def _workspace_name(work_key) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", work_key)


class ExecutionLane:
    """One bounded sequential lane over the durable intake rows.

    - ``store`` — :class:`factory_kit.durable.store.IntakeStore`
      (work/attempt/fence/event/alert tables).
    - ``registrations`` — :class:`RegistrationStore`; dispatch binds to
      its ``active_generation`` and digests.
    - ``configs`` — ``{repo_id: effective}`` validated manifests.
    - ``worker`` — a :class:`WorkerPort` (the Hermes kanban adapter in
      production; ``ScriptedWorker`` in tests).
    - ``workspace_root`` — directory the isolated per-work workspaces
      are created under.
    - ``readings`` — host facts for the pre-dispatch gate
      (:func:`dispatch_gate`); absent ⇒ the gate fails closed.
    - ``now`` — epoch-seconds clock, injectable so heartbeat/wall
      boundaries test deterministically.
    - ``gates`` — the :class:`~factory_kit.approval.GateService` the
      declared gates hold work through (#100); one over the same rows
      is built when none is given, so a declared gate always holds.
      ``gate_inputs`` (a seam the driver installs) supplies the gate
      facts and classifier answers; without it every fact is unknown
      and every gate applies.
    - ``remote`` — the :class:`~factory_kit.publication.remote.RemotePort`
      the plan stage (#107) posts its one plan comment through.
      ``plan_binding`` (a seam the composition installs) reads the
      issue and returns its plan binding fingerprint, computed exactly
      as intake computes it. Neither is touched while the plan stage is
      disabled; enabled without both, the plan stage parks the work
      (``plan-unavailable``).
    """

    #: The stages whose gates hold a dispatch, before the lane is
    #: acquired; ``review`` is held at the session boundary (#100). With
    #: the plan stage on, ``implement``'s are held after the plan (#108,
    #: :meth:`_dispatch_gate_stages`).
    DISPATCH_GATE_STAGES = ("triage", "plan", "implement")

    def __init__(
        self,
        store,
        registrations,
        configs,
        *,
        worker,
        workspace_root,
        readings=None,
        lane_id="main",
        now=None,
        gates=None,
        remote=None,
    ):
        self.store = store
        self.registrations = registrations
        self.configs = dict(configs)
        self.worker = worker
        self.workspace_root = str(workspace_root)
        self.readings = readings
        self.lane_id = lane_id
        self._now = now or time.time
        if gates is None:
            # Lane-local: approval.gates imports execution.limits, so a
            # module-level import would cycle through this package.
            from ..approval.gates import GateService

            gates = GateService(store, registrations, self.configs, now=self._now)
        self.gates = gates
        #: ``fn(work, stages, workspace) -> {facts, answers, head_sha,
        #: changed_files, listing_complete}``, installed by the driver.
        self.gate_inputs = None
        #: The plan stage's remote (#107) and its binding seam:
        #: ``fn(work) -> binding fingerprint | None``.
        self.remote = remote
        self.plan_binding = None
        #: The issue claim seam (#83): the publication broker
        #: (``claim_check``, ``claim_dispatched``). ``None`` leaves the
        #: claim off.
        self.claims = None
        self._handles = {}  # attempt_id -> live SessionHandle
        self._first_dispatch = {}  # work_key -> epoch of first attempt
        # Optional post-apply hook for steering's service-level
        # invalidation (F09 A3 — preview retirement). The control
        # service installs ``ControlService._steer_post_apply``;
        # store-level approvals/evidence always move inside apply_tx.
        self.steer_post_apply = None

    # ------------------------------------------------------------------
    # Eligibility + queue visibility
    # ------------------------------------------------------------------

    def _reg(self, repo_id):
        return self.registrations.get(repo_id)

    def eligible_work(self):
        """Ready work (:meth:`_ready_work`) that no triage hold keeps
        back (#104), in FIFO order."""
        return [w for w in self._ready_work() if self._triage_hold(w) is None]

    def _triage_hold(self, work):
        """The queue reason a triage ``needs-human`` verdict holds
        ``work`` with, or ``None`` (:func:`_run_flow.triage_hold`)."""
        return _run_flow.triage_hold(
            self.store, self.configs.get(work["repo_id"]), work
        )

    def _mark_triage_holds(self, report):
        """Write the hold of every ready row a triage verdict keeps back
        (#104): the queue row reads ``queued`` / ``triage-needs-human``
        (rewritten only when it differs), an ``active`` row from the
        activation crash window returns to ``pending``, and the row is
        reported under ``held``."""
        for work in self._ready_work():
            reason = self._triage_hold(work)
            if reason is None:
                continue
            work_key = work["work_key"]
            if work["state"] == "active":
                self.store.set_work_state(work_key, "pending")
            queued = self.store.queue_entry(work_key) or {}
            if (
                queued.get("state") != "queued"
                or queued.get("reason") != reason
                or queued.get("detail") is not None
            ):
                self._mark_queued(work_key, "queued", reason=reason)
            report["held"].append({"work_key": work_key, "reason": reason})

    def _ready_work(self):
        """Ready work in FIFO order: intake-accepted, task association
        bound, bound to the registration's *active* generation, not
        fenced, and not under a pause boundary (``requested`` or
        ``paused`` — Task 2.7). Parked/quarantined/canceled/completed
        rows are never eligible.

        A row is eligible while ``pending``, or while ``active`` with
        zero attempt records — that is exactly the crash window between
        activation and the first durable claim, so re-dispatching it
        can never resurrect a worker that ran.

        Work a declared gate holds (queue ``awaiting-gate``, #100) is
        skipped while any of its gate requests awaits a decision, and
        re-admitted once none does: the dispatch (or, for a review-
        session hold, the session boundary) re-evaluates its gates,
        spending approved grants or parking on a rejection or lapse. A
        hold the driver owns is never the lane's to dispatch."""
        out = []
        for work in self.store.work_rows():
            if is_local_authority(work.get("authority_key")):
                continue  # local rows belong to run.local alone
            if work["task_state"] != "bound":
                continue
            hold = _run_flow.gate_hold(self.store.queue_entry(work["work_key"]))
            if hold is not None:
                if (
                    hold[0] != "lane"
                    or work["state"] not in ("pending", "active")
                    or self._gate_waiting(work["work_key"])
                ):
                    continue
            elif (
                work["state"] == "active" and self._lane_attempts(work["work_key"]) == 0
            ):
                pass  # crashed pre-claim — safe to retry
            elif (
                work["state"] == "active"
                and self.store.pending_steer(work["work_key"]) is not None
                and not self.store.has_active_attempt(work["work_key"])
            ):
                # F09 crash window: the steer fence committed but the
                # apply never did — the checkpoint apply is owed.
                pass
            elif work["state"] != "pending":
                continue
            reg = self._reg(work["repo_id"])
            if reg is None or work["generation"] != reg["active_generation"]:
                continue
            fence = self.store.fence_state(work["work_key"])
            if fence and fence["fenced"]:
                continue
            if self.store.pause_info(work["work_key"])["pause_state"] in (
                "requested",
                "paused",
            ):
                continue  # held at a stage boundary (2.7)
            out.append(work)
        return out

    def _lane_attempts(self, work_key):
        """Attempt records the lane's crash-window rules count
        (:meth:`IntakeStore.started_attempts`): a finished plan attempt
        (#107) does not count, an unfinished one does."""
        return self.store.started_attempts(work_key)

    def _gate_waiting(self, work_key):
        """Whether a gate request of ``work_key`` awaits a decision."""
        return any(
            r["state"] == "awaiting" for r in self.store.live_gate_requests(work_key)
        )

    def _dispatch_gate_stages(self, work, plan_skipped=None):
        """The stages whose gates hold ``work``'s dispatch: with the plan
        stage on, ``implement``'s wait for the plan (#108). Work an
        operator override skips the plan for (#92) has no plan boundary,
        so its ``implement`` gates hold the dispatch."""
        if self._work_plan_spec(work, plan_skipped) is not None:
            return tuple(s for s in self.DISPATCH_GATE_STAGES if s != "implement")
        return self.DISPATCH_GATE_STAGES

    def _gate_hold(self, work, stages, workspace=None, plan=None):
        """Hold ``work`` before ``stages`` while a declared gate waits
        (#100) and write the lane side of the outcome: ``held`` moves the
        queue row to ``awaiting-gate`` (``gate:lane:<stage>``) and leaves
        the work state alone; ``parked`` parks live work with the
        enumerated gate reason. Returns :meth:`GateService.hold`'s
        result (``clear`` when no gate is declared before ``stages``).

        ``plan`` (the live plan row, #108) makes the change's files the
        plan's file list, keeping the seam's labels and answers, and
        binds every request to that plan."""
        work_key = work["work_key"]
        effective = self.configs.get(work["repo_id"])
        declared = _config_flow.gates_of(effective) if effective is not None else {}
        if not any(g.get("before") in stages for g in declared.values()):
            return {"outcome": "clear", "applying": [], "waiting": []}
        inputs = {}
        if self.gate_inputs is not None:
            try:
                inputs = self.gate_inputs(work, tuple(stages), workspace) or {}
            except Exception:  # unknown facts: gates apply
                inputs = {}
        if plan is not None:
            inputs = dict(
                inputs, plan=plan, facts=self._plan_facts(inputs.get("facts"), plan)
            )
        out = self.gates.hold(work_key, tuple(stages), **inputs)
        if out["outcome"] == "held":
            reason = _run_flow.gate_hold_reason("lane", out["stage"])
            detail = ",".join(w["request_id"] for w in out["waiting"])
            queued = self.store.queue_entry(work_key) or {}
            if (
                queued.get("state") != _run_flow.GATE_STATE
                or queued.get("reason") != reason
                or queued.get("detail") != detail
            ):
                self._mark_queued(
                    work_key, _run_flow.GATE_STATE, reason=reason, detail=detail
                )
        elif out["outcome"] == "parked":
            fresh = self.store.get_work(work_key)
            if fresh is not None and fresh["state"] in _run_flow.LIVE_STATES:
                with self.store.transact() as tx:
                    tx.set_work_state(work_key, "parked", reason=out["reason"])
                    tx.enqueue_work(
                        work_key, tx.next_seq(), state="parked", reason=out["reason"]
                    )
                    tx.record_event(
                        "work_parked",
                        work_key=work_key,
                        reason=out["reason"],
                        detail=f"gate before {','.join(stages)}",
                    )
        return out

    @staticmethod
    def _plan_facts(facts, plan):
        """``facts`` (the seam's, or none: every fact unknown) with the
        live plan's file list as the change (#108). A file list the
        matchers cannot read leaves the files unknown, so every paths
        gate applies."""
        facts = (
            facts
            if isinstance(facts, _policy_gates.GateFacts)
            else _policy_gates.GateFacts()
        )
        try:
            return dataclasses.replace(
                facts,
                changed_files=tuple(plan.get("files") or ()),
                listing_complete=True,
                plan_entries=True,
                changed_file_count=None,
            )
        except TypeError, ValueError:
            return dataclasses.replace(
                facts,
                changed_files=None,
                listing_complete=False,
                plan_entries=True,
                changed_file_count=None,
            )

    def _claim_hold(self, work):
        """Hold or park ``work`` before its first dispatch on the issue
        claim (#83), or ``None`` when it may go on: the label is absent
        or the kit's own. Unreadable labels hold it (``claim-unknown``);
        another agent's label parks it (``claimed-elsewhere``)."""
        if self.claims is None:
            return None
        claim = self.claims.claim_check(work)
        if claim == "unknown":
            return self._plan_hold(work["work_key"], "claim-unknown")
        if claim == "foreign":
            out = self._block(
                work,
                "claimed-elsewhere",
                "the claim label is on the issue and the store holds no claim of it",
                state="parked",
            )
            return dict(out, outcome="parked", final="parked")
        return None

    def _mark_queued(self, work_key, state, reason=None, detail=None):
        with self.store.transact() as tx:
            tx.enqueue_work(
                work_key, tx.next_seq(), state=state, reason=reason, detail=detail
            )

    # ------------------------------------------------------------------
    # One scheduling pass
    # ------------------------------------------------------------------

    def tick(self, max_dispatch=None):
        """One sequential pass: dispatch eligible work while the single
        lane is free; leave the rest durably queued with the visible
        ``lane-occupied`` reason (A1). Returns the pass report.

        ``max_dispatch`` caps the dispatches this pass may start —
        the driver uses ``max_dispatch=1`` so post-lane stages can run
        before another implementation begins. When the cap stops the
        pass while eligible work remains the outcome is ``limited``
        (the leftover rows stay eligible, never consumed)."""
        report = {
            "dispatched": [],
            "queued": [],
            "blocked": [],
            "completed": [],
            "parked": [],
            "paused": [],
            "gated": [],
            "held": [],
        }
        gated = set()  # held or parked by a gate in this pass
        # Triage holds first: a held row is never eligible, so it mints
        # no gate request and the occupied-lane rewrite never touches it.
        self._mark_triage_holds(report)
        while True:
            eligible = [w for w in self.eligible_work() if w["work_key"] not in gated]
            lane = self.store.lane(self.lane_id)
            occupied = lane["occupied_work"] if lane else None
            if occupied:
                for work in eligible:
                    if _run_flow.gate_hold(self.store.queue_entry(work["work_key"])):
                        # A re-admitted gate hold keeps its row: the
                        # review-session hold resumes from it (#100).
                        continue
                    reason = f"lane-occupied:{occupied}"
                    self._mark_queued(work["work_key"], "queued", reason=reason)
                    report["queued"].append(
                        {"work_key": work["work_key"], "reason": reason}
                    )
                report["outcome"] = "occupied"
                return report
            if not eligible:
                report["outcome"] = "idle"
                return report
            if max_dispatch is not None and len(report["dispatched"]) >= max_dispatch:
                report["outcome"] = "limited"
                return report
            work = eligible[0]
            # One reading of the operator's plan skip (#92) for this
            # dispatch: the gates below and the session loop must agree,
            # so an override recorded between them can never move the
            # implement gates off both the dispatch and the plan boundary.
            plan_skipped = self._plan_skipped(work)
            if work["state"] == "pending" or self._lane_attempts(work["work_key"]) == 0:
                claim = self._claim_hold(work)
                if claim is not None:
                    gated.add(work["work_key"])
                    report[claim["final"]].append(
                        {
                            "work_key": work["work_key"],
                            "outcome": claim["outcome"],
                            "reason": claim["reason"],
                        }
                    )
                    continue
                # Gates before the lane's first stages hold the work
                # before the lane is acquired: no attempt starts (#100).
                gate = self._gate_hold(
                    work, self._dispatch_gate_stages(work, plan_skipped)
                )
                if gate["outcome"] != "clear":
                    gated.add(work["work_key"])
                    bucket = "parked" if gate["outcome"] == "parked" else "gated"
                    report[bucket].append(
                        {
                            "work_key": work["work_key"],
                            "outcome": gate["outcome"],
                            "reason": gate.get("reason") or gate.get("stage"),
                            "waiting": gate.get("waiting") or [],
                        }
                    )
                    continue
            result = self._dispatch(work, plan_skipped=plan_skipped)
            if result.get("final") == "held":
                gated.add(work["work_key"])
                report["held"].append(
                    {"work_key": work["work_key"], "reason": result["reason"]}
                )
                continue
            report["dispatched"].append(work["work_key"])
            entry = {
                "work_key": work["work_key"],
                "outcome": result["outcome"],
                "reason": result.get("reason"),
            }
            if result.get("final") == "gated":
                entry["waiting"] = result.get("waiting") or []
            report[result.get("final", "completed")].append(entry)
            # Sequential: the lane is free again (or the task
            # terminally blocked) → keep draining the queue.

    # ------------------------------------------------------------------
    # Dispatch one work row through the bounded session pair
    # ------------------------------------------------------------------

    def _dispatch(self, work, plan_skipped=None):
        work_key = work["work_key"]
        repo_id = work["repo_id"]
        effective = self.configs.get(repo_id)
        reg = self._reg(repo_id)
        if effective is None or reg is None:
            return self._block(
                work, "config-unavailable", "no effective config/registration"
            )
        # A triage hold re-read before activation (#104): a verdict
        # recorded since the eligibility read still keeps the work back.
        held = self._triage_hold(self.store.get_work(work_key) or work)
        if held is not None:
            return {"outcome": "held", "reason": held, "final": "held"}

        # Bind to the registration's *current* active generation; a
        # superseded or drifted row never dispatches (A5). Superseded
        # work parks — it is rebindable via an authorized retry, not
        # a broken row.
        active = None
        for gen in reg.get("generations") or []:
            if gen["generation"] == reg["active_generation"]:
                active = gen
        if active is None or work["generation"] != reg["active_generation"]:
            return self._block(
                work,
                "generation-superseded",
                "work bound to a superseded generation",
                state="parked",
            )
        if work["config_digest"] != active["config_digest"]:
            return self._block(
                work, "config-drift", "bound config digest != active generation digest"
            )

        # A3 — the pre-dispatch gate: missing tool, unavailable model,
        # unsupported capability or unsatisfied skill pin blocks
        # *before* any session exists.
        gate = dispatch_gate(effective, readings=self.readings)
        if not gate["dispatchable"]:
            codes = ",".join(b["code"] for b in gate["blockers"])
            self.store.emit_alert("dispatch-blocked", work_key, "high", detail=codes)
            return self._block(
                work,
                f"dispatch-blocked:{codes}",
                "pre-dispatch gate",
                blockers=gate["blockers"],
            )

        # Registration binding (Task 2.2's record_work) + activation.
        self.registrations.record_work(repo_id, work_key)
        self.store.activate_work(work_key)
        acq = self.store.acquire_lane(work_key, work["task_id"], lane=self.lane_id)
        if acq["outcome"] != "acquired":
            # Lost the race — revert the activation so the row is
            # eligible (and visibly queued) rather than stranded
            # 'active' outside the lane.
            self.store.set_work_state(work_key, "pending")
            self._mark_queued(
                work_key, "queued", reason=f"lane-occupied:{acq['occupied_by']}"
            )
            return {
                "outcome": "queued",
                "reason": f"lane-occupied:{acq['occupied_by']}",
                "final": "queued",
            }
        # A review-session gate hold (#100) resumes at the review
        # session: the implementation it held after already finished.
        resume_stage = None
        held_at = _run_flow.gate_hold(self.store.queue_entry(work_key))
        if (
            held_at == ("lane", "review")
            and self.store.count_attempts(work_key, role="implementation") > 0
        ):
            resume_stage = "review"
        elif (
            held_at == ("lane", "implement")
            and self._work_plan_spec(work, plan_skipped) is not None
        ):
            # A plan-boundary hold (#108) resumes at the implementation
            # it held, even past a later recorded pause stage.
            resume_stage = "implementation"
        self._mark_queued(work_key, "dispatched")

        limits = _limits.LaneLimits.from_effective(effective)
        workspace = os.path.join(self.workspace_root, _workspace_name(work_key))
        os.makedirs(workspace, exist_ok=True)
        acceptance_ref = (
            f"{work['authority_key']}#{work['issue']}"
            f"/criteria@{(work['context_fingerprint'] or '')[:12]}"
        )
        dispatch_base = {
            "work_key": work_key,
            "task_id": work["task_id"],
            "issue": work["issue"],
            "generation": work["generation"],
            "runtime": gate["selected"]["runtime"],
            "skills": gate["selected"]["skills"],
            "config_digest": work["config_digest"],
            "policy_digest": work["policy_digest"],
            "workspace": workspace,
            "limits": limits.as_dict(),
            "acceptance_ref": acceptance_ref,
            "tools_allow": tuple(gate["selected"]["tools"]),
        }
        # F09 A2 — bind the revision the replacement runs under into
        # its durable limits snapshot: the recorded remaining budgets
        # the steer granted ride the attempt row, so "the replacement
        # received the revised criteria and the remaining budgets" is
        # per-attempt auditable, not an inference.
        applied_steer = self.store.latest_steer(work_key, state="applied")
        if (
            applied_steer is not None
            and applied_steer["criteria_fingerprint"] == work["context_fingerprint"]
        ):
            budgets = (
                json.loads(applied_steer["budgets"]) if applied_steer["budgets"] else {}
            )
            dispatch_base["limits"] = {
                **dispatch_base["limits"],
                "steer": {
                    "steer_id": applied_steer["steer_id"],
                    "revision": applied_steer["revision"],
                    "remaining": budgets.get("remaining"),
                },
            }
        try:
            if self.claims is not None:
                self.claims.claim_dispatched(work_key)
            outcome = self._run_sessions(
                work,
                dispatch_base,
                limits,
                start_stage=resume_stage,
                plan_skipped=plan_skipped,
            )
        except Exception as exc:
            # A failed/ambiguous durable write must raise (store
            # contract) — but the work is parked and the failure is
            # visible first, so the exception never strands it inside
            # the lane.
            self.store.emit_alert(
                "lane-error", work_key, "high", detail=type(exc).__name__
            )
            self.store.set_work_state(
                work_key, "parked", reason=f"lane-error:{type(exc).__name__}"
            )
            self._mark_queued(work_key, "parked", reason="lane-error")
            raise
        finally:
            self.store.release_lane(self.lane_id, expected_work=work_key)
        return outcome

    # -- the sequential session pair --------------------------------------

    def _budget(self, work_key, limits):
        measured, unknown = self.store.work_active_seconds(work_key)
        return _limits.budget_status(
            measured_active_s=measured,
            unknown_usage=unknown,
            attempts_used=self.store.count_attempts(work_key, role="implementation"),
            wall_elapsed_s=self._now() - self._wall_start(work_key),
            limits=limits,
        )

    def _wall_start(self, work_key):
        """The wall clock anchored to the *earliest durable attempt
        start* — a restart mid-run can never gift the task fresh wall
        hours (A4's 24h bound is per task, not per process)."""
        starts = [
            _iso_to_epoch(r["started"])
            for r in self.store.attempt_record_rows(work_key)
        ]
        if starts:
            return min(starts)
        return self._first_dispatch.get(work_key, self._now())

    def _warn_budget(self, work_key, status):
        # Warn once per (work, budget) identity — dedup makes the
        # single-warning contract structural, and per-budget identity
        # keeps each crossing's detail intact.
        for name in status["warnings"]:
            self.store.emit_alert(
                "budget", f"{work_key}:{name}", "medium", detail=f"{name}>=80%"
            )
        if status["usage_unknown"]:
            self.store.emit_alert(
                "budget",
                work_key,
                "low",
                detail="usage unknown — measured "
                "totals are a floor, not "
                "the whole spend",
            )

    def _run_sessions(self, work, base, limits, start_stage=None, plan_skipped=None):
        """[plan →] implementation → review, sequentially, with at most
        ``limits.implementation_attempts`` implementation attempts —
        the default 2 is *initial + one fix* (A2/A4). Every attempt is a
        fresh session_id on the shared runtime; the worker's verdict is
        a request the lane commits or denies. With the plan stage
        enabled (#107), a dispatch that would start at implementation
        runs the plan stage first (:meth:`_plan_ready`)."""
        work_key = work["work_key"]
        self._first_dispatch.setdefault(work_key, self._now())
        # Resume lands on the durably recorded boundary stage — a
        # restart can never resume *earlier* than the stage the pause
        # committed at (Task 2.7 A2).
        pause = self.store.pause_info(work_key)
        stage = (
            (pause["paused_stage"] or "implementation")
            if pause["pause_state"] == "resumed"
            else "implementation"
        )
        if start_stage is not None:
            stage = start_stage
        plan_spec = self._work_plan_spec(work, plan_skipped)
        if plan_spec is None:
            if stage == _plan.PLAN_ROLE:
                stage = "implementation"  # the stage was turned off
        else:
            if stage == "implementation":
                stage = _plan.PLAN_ROLE
            # A dispatch resuming at review still briefs the live plan.
            live = self.store.live_plan(work_key, generation=work["generation"])
            if live is not None and live.get("plan") is not None:
                base = dict(base, plan=live["plan"])
        plan_binding = None
        # Fix rounds are bounded by ``limits.implementation_attempts``
        # alone (#84): every round — the fix state, its open findings and
        # its head — is read from the durable store, so a pause, a gate
        # hold or a restart resumes the same round.
        while stage is not None:
            # The pause gate: a requested pause commits ``paused`` at
            # this stage boundary — the *current* stage already
            # finished, the *next* stage does not start until an
            # authorized resume writes ``resumed`` (A2). The work
            # returns to ``pending`` so resume re-dispatches it; the
            # boundary stage is durable, so a crash mid-pause resumes
            # at the same stage.
            pause = self.store.pause_info(work_key)
            # ``paused`` is gated too, not only ``requested``: a pause
            # committed on the no-active-attempt path can land between
            # the eligibility read and this gate — the stage must not
            # start just because the boundary already says ``paused``.
            if pause["pause_state"] in ("requested", "paused"):
                with self.store.transact() as tx:
                    # A fence may have committed between the gate read
                    # and this write — recheck inside the transaction
                    # so a canceled/fenced work is never written back
                    # to ``pending``.
                    fence = tx.fence_state(work_key)
                    if fence is not None and fence["fenced"]:
                        return {
                            "outcome": "fenced",
                            "reason": fence["fence_reason"],
                            "final": "parked",
                        }
                    tx.set_pause(
                        work_key,
                        "paused",
                        stage=stage,
                        detail="pause took effect at stage boundary",
                    )
                    tx.set_work_state(work_key, "pending", reason="paused")
                    tx.enqueue_work(
                        work_key, tx.next_seq(), state="paused", reason="pause-boundary"
                    )
                    tx.record_event(
                        "work_paused",
                        work_key=work_key,
                        reason="pause-boundary",
                        detail=f"stage={stage}",
                    )
                return {
                    "outcome": "paused",
                    "reason": "pause-boundary",
                    "final": "paused",
                    "stage": stage,
                }
            # F09 checkpoint gate (Task 4.1): a recorded-but-unapplied
            # scope change commits here — the stage boundary IS the
            # supported checkpoint. The apply fences any live attempt
            # first and re-queues the work under the revised criteria
            # with the recorded remaining budgets; a checkpoint that
            # cannot be safely fenced parks with its reason — never
            # overlapping authority (A2/A5). Reached only when the
            # pause boundary is clear, so the apply always re-enters
            # at ``stage``.
            steer = self.store.pending_steer(work_key)
            if steer is not None:
                applied = self._apply_pending_steer(work, steer, stage)
                if applied["outcome"] == "parked":
                    return {
                        "outcome": "parked",
                        "reason": applied["reason"],
                        "final": "parked",
                    }
                if applied["outcome"] == "applied":
                    work, base = self._steered_dispatch(work_key, base, applied)
                    if plan_spec is not None:
                        # The steer retired the live plan (#106): the
                        # replacement is planned again before it
                        # implements, and never briefed the old plan.
                        base.pop("plan", None)
                        if stage == "implementation":
                            stage = _plan.PLAN_ROLE
            status = self._budget(work_key, limits)
            # Emit every crossing warning — even when the same
            # checkpoint is already exhausted, the 80% crossing still
            # happened and must be recorded once (dedup keeps it a
            # single alert per budget identity).
            if status["warnings"] or status["usage_unknown"]:
                self._warn_budget(work_key, status)
            if (
                stage in ("implementation", _plan.PLAN_ROLE)
                and status["attempts_used"] >= limits.implementation_attempts
            ):
                self.store.emit_alert(
                    "budget", work_key, "high", detail="attempts-exhausted"
                )
                return self._finish(
                    work_key,
                    "parked",
                    "attempts-exhausted",
                    final="parked",
                    detail=self._open_detail(work),
                )
            if status["status"] == "exhausted":
                reason = "budget-exhausted:" + ",".join(status["exceeded"])
                self.store.emit_alert("budget", work_key, "high", detail=reason)
                return self._finish(work_key, "parked", reason, final="parked")

            if stage == "review":
                # The session boundary (#100): a declared gate before
                # review holds the work before the review session starts.
                # The work stays active and the lane is released; it is
                # re-admitted at this stage once the gate is decided.
                gate = self._gate_hold(work, ("review",), workspace=base["workspace"])
                if gate["outcome"] == "held":
                    return {
                        "outcome": "awaiting-gate",
                        "reason": _run_flow.gate_hold_reason("lane", gate["stage"]),
                        "waiting": gate.get("waiting") or [],
                        "final": "gated",
                    }
                if gate["outcome"] != "clear":
                    return {
                        "outcome": "parked",
                        "reason": gate.get("reason"),
                        "final": "parked",
                    }
            if stage == "implementation" and plan_spec is not None:
                # The plan boundary (#108): every implementation attempt
                # needs a live plan for this generation and the gates
                # before implement satisfied for that plan. An edit or a
                # steer that retired the plan sends the stage back to
                # plan, so a grant for another plan is never spent.
                live = self.store.live_plan(work_key, generation=work["generation"])
                if live is None or live.get("plan") is None:
                    base = {k: v for k, v in base.items() if k != "plan"}
                    stage = _plan.PLAN_ROLE
                    continue
                gate = self._gate_hold(
                    work, ("implement",), workspace=base["workspace"], plan=live
                )
                if gate["outcome"] == "held":
                    return {
                        "outcome": "awaiting-gate",
                        "reason": _run_flow.gate_hold_reason("lane", gate["stage"]),
                        "waiting": gate.get("waiting") or [],
                        "final": "gated",
                    }
                if gate["outcome"] != "clear":
                    return {
                        "outcome": "parked",
                        "reason": gate.get("reason"),
                        "final": "parked",
                    }
                base = dict(base, plan=live["plan"])
            attempt_base, attempt_kw = base, {}
            if stage == _plan.PLAN_ROLE:
                ready = self._plan_ready(work, plan_spec)
                if "final" in ready:
                    return ready
                if ready.get("plan") is not None:
                    # A live plan for the current issue content with its
                    # comment posted: nothing is re-planned.
                    base = dict(base, plan=ready["plan"])
                    stage = "implementation"
                    continue
                plan_binding = ready["binding"]
                attempt_base = {k: v for k, v in base.items() if k != "plan"}
                attempt_kw = {
                    "runtime_role": plan_spec.get("role"),
                    "skill": plan_spec.get("skill") or _plan.PLAN_SKILL,
                }
            if stage == "implementation":
                # The skipped stages are passed: an operator override
                # (#92) is used once implementation starts.
                _override.consume(
                    self.store, self.configs.get(work["repo_id"]), work_key
                )
            if stage in ("implementation", "review"):
                brief = self._findings_brief(work)
                if brief:
                    attempt_base = dict(attempt_base, findings=brief)
            result = self._run_attempt(
                work_key, attempt_base, stage, limits, **attempt_kw
            )
            if (
                stage == _plan.PLAN_ROLE
                and result["outcome"] == "blocked"
                and str(result["reason"]).startswith(
                    ("worker-start:", "worker-collect:")
                )
            ):
                # The planning session never ran or never reported: an
                # enumerated park, never the transport's free text.
                return self._finish(work_key, "parked", "plan-failed", final="parked")
            if result["outcome"] == "blocked":
                if (
                    str(result["reason"]).startswith("claim-work-")
                    and (
                        self.store.pending_steer(work_key)
                        or self.store.latest_steer(work_key)
                    )
                    is not None
                ):
                    # The scope apply re-queued the work between this
                    # pass's gate read and the durable claim — the
                    # revision owns the next dispatch; a generic
                    # 'blocked' finish would strand the applied
                    # change (F09 A2/A5).
                    steer = self.store.pending_steer(
                        work_key
                    ) or self.store.latest_steer(work_key)
                    return {
                        "outcome": "steered",
                        "reason": f"steer:{steer['steer_id']}",
                        "final": "queued",
                    }
                return self._finish(
                    work_key, "blocked", result["reason"], final="blocked"
                )
            if result["outcome"] == "fenced":
                fence = self.store.fence_state(work_key)
                if fence is None or not fence["fenced"]:
                    # Attempt-level fence — a steering checkpoint owns
                    # it (F09 A2/A4): the control path already
                    # committed the revision apply (or a still-pending
                    # row applies now — never quarantining a scope
                    # change like a cancellation). The work re-queues
                    # under the revised criteria; the replacement
                    # re-runs the fenced stage.
                    steer = self.store.pending_steer(
                        work_key
                    ) or self.store.latest_steer(work_key)
                    if steer is not None and steer["state"] == "parked":
                        # The checkpoint parked the change (A5) — the
                        # park is already the terminal state; never
                        # overwrite it with a generic quarantine.
                        return {
                            "outcome": "parked",
                            "reason": steer["reason"],
                            "final": "parked",
                        }
                    if steer is not None and steer["state"] in ("pending", "applied"):
                        if steer["state"] == "pending":
                            applied = self._apply_pending_steer(work, steer, stage)
                            if applied["outcome"] == "parked":
                                return {
                                    "outcome": "parked",
                                    "reason": applied["reason"],
                                    "final": "parked",
                                }
                        return {
                            "outcome": "steered",
                            "reason": f"steer:{steer['steer_id']}",
                            "final": "queued",
                        }
                    # No fence, no steer, still fenced — an orphan
                    # ledger kill: quarantine honestly.
                    return self._finish(
                        work_key, "quarantined", "attempt-fenced", final="parked"
                    )
                # Heartbeat sweep or cancel fenced mid-attempt — the
                # fence resolver already owns the terminal state. A
                # cancel-fence with confirmed termination lands the
                # work on ``canceled`` (terminal for the generation,
                # Task 2.7 A4); uncertainty quarantines.
                term = fence.get("termination")
                reason = fence.get("fence_reason") or "fenced"
                if str(reason).startswith("cancel"):
                    state = "canceled" if term == "confirmed" else "quarantined"
                else:
                    state = (
                        "quarantined"
                        if term in (None, "pending", "quarantined")
                        else "parked"
                    )
                return self._finish(work_key, state, reason, final="parked")
            verdict = result["verdict"]

            if stage == _plan.PLAN_ROLE:
                if verdict != "completed":
                    reason = "plan-blocked" if verdict == "blocked" else "plan-failed"
                    return self._finish(work_key, "parked", reason, final="parked")
                committed = self._commit_plan(work, result, plan_binding)
                if "final" in committed:
                    return committed
                base = dict(base, plan=committed["plan"])
                stage = "implementation"
                continue
            if stage == "implementation":
                if verdict in ("failed", "blocked"):
                    return self._finish(
                        work_key, "parked", f"implementation-{verdict}", final="parked"
                    )
                if not self._settle_fix(work, result):
                    # A rejected disposition set spends the attempt and
                    # is never reviewed: the next round (or the
                    # attempts-exhausted park) starts from the same
                    # open findings.
                    continue
                stage = "review"
                continue
            # review stage
            settled = self._settle_review(work, result)
            if settled is not None:
                return settled
            if (
                verdict == "changes-requested"
                and self.store.count_attempts(work_key, role="implementation")
                < limits.implementation_attempts
            ):
                stage = "implementation"
                continue
            if verdict in ("completed", "approved", "changes-requested"):
                if verdict != "changes-requested":
                    blocking = self.store.open_findings(
                        work_key, work["generation"], blocking=True
                    )
                    if blocking:
                        # An approving review with a critical or major
                        # finding it did not resolve never hands off.
                        return self._finish(
                            work_key,
                            "parked",
                            "open-blocking-findings",
                            final="parked",
                            detail=self._open_detail(work),
                        )
                    # Review approval is a stage boundary, not a
                    # terminal state: the publication broker, preview
                    # and approval services authorize only *active*
                    # work, so the lane hands off at queue state
                    # ``reviewed`` and the driver owns every stage
                    # after it. The work row stays ``active`` until
                    # the merge lands (or a later stage parks it).
                    self.store.set_work_state(work_key, "active", reason="reviewed")
                    self._mark_queued(work_key, "reviewed", reason="reviewed")
                    self.store.record_event(
                        "lane_finished",
                        work_key=work_key,
                        reason="reviewed",
                        detail="state=active",
                    )
                    return {
                        "outcome": "reviewed",
                        "reason": "reviewed",
                        "final": "completed",
                    }
                return self._finish(
                    work_key,
                    "parked",
                    "attempts-exhausted",
                    final="parked",
                    detail=self._open_detail(work),
                )
            return self._finish(work_key, "parked", f"review-{verdict}", final="parked")

    # -- structured review findings (#84) -------------------------------------

    def _findings_brief(self, work):
        """The open findings a fix or re-review brief carries, read from
        the durable store (never from a worker's memory)."""
        rows = self.store.open_findings(work["work_key"], work["generation"])
        return tuple(
            {
                "id": r["finding_id"],
                "severity": r["severity"],
                "category": r["category"],
                "path": r["path"],
                "line": r["line"],
                "evidence": r["evidence"],
                "status": r["status"],
                "disposition": r["disposition"],
                "commit": r["disposition_commit"],
                "test": r["disposition_test"],
                "reason": r["disposition_reason"],
            }
            for r in rows
        )

    def _open_detail(self, work):
        """A park's explanation: the open findings by id, severity and
        location, or ``None`` when nothing is open."""
        rows = self.store.open_findings(work["work_key"], work["generation"])
        return f"open findings: {_findings.summarize(rows)}" if rows else None

    def _settle_fix(self, work, result):
        """Validate a finished implementation attempt's dispositions
        against the open findings. True when there is nothing to answer
        or every open finding got a valid disposition (committed);
        False after a durable ``disposition_rejected`` denial."""
        work_key, generation = work["work_key"], work["generation"]
        open_rows = self.store.open_findings(work_key, generation)
        if not open_rows:
            return True
        try:
            fix = _findings.parse_fix(
                result.get("metadata"), {r["finding_id"] for r in open_rows}
            )
        except _findings.FindingsError as exc:
            self.store.reject_dispositions(
                work_key,
                attempt_id=result["attempt_id"],
                reason=exc.reason,
                field=exc.field,
            )
            return False
        self.store.dispose_findings(
            work_key,
            generation=generation,
            attempt_id=result["attempt_id"],
            head_sha=fix["head_sha"],
            dispositions=fix["dispositions"],
        )
        return True

    def _settle_review(self, work, result):
        """Record a finished review attempt's findings round. Returns a
        park (with ``final``) when the report cannot be trusted, else
        ``None``. A re-review after a fix must have read the fix head."""
        work_key, generation = work["work_key"], work["generation"]
        verdict = result["verdict"]
        if verdict not in ("approved", "completed", "changes-requested", "rejected"):
            # A failed or blocked review reported nothing to settle: it
            # parks review-<verdict>, never a head or findings mismatch.
            return None
        open_rows = self.store.open_findings(work_key, generation)
        try:
            report = _findings.parse_review(result.get("metadata"), verdict)
        except _findings.FindingsError as exc:
            if verdict == "rejected":
                return None  # parks review-rejected either way
            return self._finish(
                work_key,
                "parked",
                f"review-findings-invalid:{exc.reason}",
                final="parked",
            )
        if verdict == "rejected":
            if report["findings"]:
                self.store.record_review_round(
                    work_key,
                    generation=generation,
                    attempt_id=result["attempt_id"],
                    head_sha=report["reviewed_sha"],
                    findings=report["findings"],
                )
            return None
        fix_heads = {r["fix_sha"] for r in open_rows if r["status"] == "disposed"}
        if fix_heads and report["reviewed_sha"] not in fix_heads:
            return self._finish(
                work_key,
                "parked",
                "review-head-mismatch",
                final="parked",
                detail=f"reviewed {report['reviewed_sha']} but the fix "
                f"head is {sorted(fix_heads)[0]}",
            )
        open_ids = {r["finding_id"] for r in open_rows}
        if any(fid not in open_ids for fid in report["resolved"]):
            return self._finish(
                work_key,
                "parked",
                "review-findings-invalid:unknown-finding",
                final="parked",
            )
        if report["findings"] or report["resolved"] or fix_heads:
            self.store.record_review_round(
                work_key,
                generation=generation,
                attempt_id=result["attempt_id"],
                head_sha=report["reviewed_sha"],
                findings=report["findings"],
                resolved=report["resolved"],
            )
        if verdict == "changes-requested" and not self.store.open_findings(
            work_key, generation
        ):
            # Changes requested with nothing left open is not a report.
            return self._finish(
                work_key,
                "parked",
                "review-findings-invalid:empty-section",
                final="parked",
            )
        return None

    def _run_attempt(
        self, work_key, base, role, limits, *, runtime_role=None, skill=None
    ):
        """One role session: durable claim → worker start → collect →
        durable finish. The worker cannot commit — its verdict is a
        candidate recorded through ``accept_result`` before the attempt
        record closes.

        Implementation and review attempts are numbered ``<task>-aNN``
        over their own records; plan attempts (#107) ``<task>-pNN``
        over theirs, so planning never shifts implementation numbering.
        ``runtime_role`` is the ``runtime.roles`` entry whose profile
        and model a plan session runs under."""
        plans = self.store.count_attempts(work_key, role=_plan.PLAN_ROLE)
        if role == _plan.PLAN_ROLE:
            attempt_id = f"{base['task_id']}-p{plans + 1:02d}"
        else:
            n = self.store.count_attempts(work_key) - plans + 1
            attempt_id = f"{base['task_id']}-a{n:02d}"
        model = self._role_model(base["work_key"], runtime_role or role)
        ctx = DispatchContext(
            attempt_id=attempt_id,
            role=role,
            session_id=new_session_id(),
            model=model,
            runtime_role=runtime_role,
            skill=skill,
            **base,
        )
        started_epoch = self._now()
        begun = self.claim_attempt(ctx, started_epoch)
        if begun["outcome"] != "active":
            return {"outcome": "blocked", "reason": f"claim-{begun['reason']}"}
        try:
            handle = self.worker.start(ctx)
        except WorkerError as exc:
            self.store.finish_execution_attempt(
                attempt_id,
                verdict="failed",
                outcome="failed",
                active_seconds=None,
                usage=None,
                duration_s=self._now() - started_epoch,
            )
            return {"outcome": "blocked", "reason": f"worker-start:{exc}"}
        self._handles[attempt_id] = handle
        try:
            result = self.worker.collect(handle)
        except WorkerError as exc:
            result = None
            collect_error = str(exc)[:200]
        else:
            collect_error = None
        self._handles.pop(attempt_id, None)

        # The candidate result crosses the durable intake — fenced or
        # superseded attempts are rejected here even when collect
        # returned normally (A6 late output).
        if result is not None:
            accepted = self.store.accept_result(
                f"{attempt_id}-result", attempt_id, detail=result.verdict
            )
            if not accepted["accepted"]:
                self.store.emit_alert(
                    "fenced-result",
                    work_key,
                    "high",
                    detail=f"{attempt_id}: {accepted['reason']}",
                )
                # ``collect`` returned — the process provably exited,
                # so the durable record closes here: without the end
                # marker later termination scans read it as still
                # possibly running and park the next checkpoint as
                # uncertain (A5). Its reported usage stays measured
                # consumption — a denied result still spent seconds
                # the remaining budgets must retain (A2).
                self.store.end_attempt_record(
                    attempt_id,
                    outcome="fenced",
                    verdict=result.verdict,
                    duration_s=self._now() - started_epoch,
                    active_seconds=result.active_seconds,
                    usage=result.usage,
                )
                return {
                    "outcome": "fenced",
                    "reason": accepted["reason"],
                    "verdict": result.verdict,
                }
        duration = self._now() - started_epoch
        if result is None:
            self.store.finish_execution_attempt(
                attempt_id,
                verdict="failed",
                outcome="failed",
                active_seconds=None,
                usage=None,
                duration_s=duration,
            )
            return {"outcome": "blocked", "reason": f"worker-collect:{collect_error}"}
        self.store.finish_execution_attempt(
            attempt_id,
            verdict=result.verdict,
            outcome="completed",
            active_seconds=result.active_seconds,
            usage=result.usage,
            duration_s=duration,
        )
        return {
            "outcome": "completed",
            "verdict": result.verdict,
            "detail": result.detail,
            "attempt_id": attempt_id,
            "metadata": result.metadata,
        }

    def claim_attempt(self, ctx, started_epoch):
        """Durably claim ``ctx``'s attempt and write its §6.4 record.

        This is the single claim block shared by the live worker path and
        the local fixture supervisor: no worker process exists before it
        commits, and a claimed attempt is never relaunched.
        """
        return self.store.begin_execution_attempt(
            ctx.work_key,
            attempt_id=ctx.attempt_id,
            role=ctx.role,
            task_id=ctx.task_id,
            generation=ctx.generation,
            session_id=ctx.session_id,
            runtime=ctx.runtime,
            model=ctx.model,
            skills=json.dumps(ctx.skills, sort_keys=True),
            config_digest=ctx.config_digest,
            policy_digest=ctx.policy_digest,
            workspace=ctx.workspace,
            limits=json.dumps(ctx.limits, sort_keys=True),
            now_epoch=started_epoch,
        )

    def _role_model(self, work_key, role):
        work = self.store.get_work(work_key)
        effective = self.configs.get(work["repo_id"]) if work else None
        return (
            (effective or {}).get("runtime", {}).get("roles", {}).get(role, {}) or {}
        ).get("model")

    # -- the plan stage (#107) ------------------------------------------------

    @staticmethod
    def _plan_spec(effective):
        """The plan stage's effective settings when ``effective``'s flow
        runs it, else ``None`` (the default: no plan attempt, no
        comment, no remote call)."""
        if effective is None or _plan.PLAN_ROLE not in _config_flow.sequence(effective):
            return None
        return (_config_flow.flow_of(effective).get("stages") or {}).get(
            _plan.PLAN_ROLE
        ) or {}

    def _plan_skipped(self, work):
        """Whether an operator's flow override skips the plan stage for
        ``work``'s current binding now (#92,
        :func:`factory_kit.run.override.skips`)."""
        effective = self.configs.get(work["repo_id"])
        return self._plan_spec(effective) is not None and _override.skips(
            self.store, effective, work["work_key"], _plan.PLAN_ROLE
        )

    def _work_plan_spec(self, work, plan_skipped=None):
        """:meth:`_plan_spec` for one work: ``None`` also when an
        operator's flow override skips the plan (#92). Every lane site
        that asks whether a work plans goes through this, so the dispatch
        gates, the resume stage and the session loop agree.

        ``plan_skipped`` is the reading :meth:`tick` took before it held
        the dispatch gates. The plan is skipped only when that reading
        and the current one both say so: an override recorded after the
        gates were read never moves ``implement``'s gates off both the
        dispatch and the plan boundary, and one voided since runs the
        plan (its gates hold at the plan boundary)."""
        effective = self.configs.get(work["repo_id"])
        spec = self._plan_spec(effective)
        if spec is None:
            return None
        skipped = self._plan_skipped(work)
        if plan_skipped is not None:
            skipped = skipped and plan_skipped
        return None if skipped else spec

    def _plan_ready(self, work, spec):
        """Decide whether this dispatch needs a planning session.

        Returns ``{"plan": mapping}`` when the work has a live plan for
        the issue's current content and its comment is posted (posting
        it first when a previous pass could not), ``{"binding": fp}``
        when a planning session must run, or a terminal/held outcome
        (with ``final``)."""
        work_key = work["work_key"]
        if self.remote is None or self.plan_binding is None or not spec.get("role"):
            self.store.emit_alert("plan", work_key, "high", detail="plan-unavailable")
            return self._finish(work_key, "parked", "plan-unavailable", final="parked")
        try:
            binding = self.plan_binding(work)
        except Exception:  # unreadable issue: retry later
            binding = None
        if not isinstance(binding, str) or not binding:
            return self._plan_hold(work_key, "plan-binding-pending")
        live = self.store.live_plan(
            work_key, generation=work["generation"], binding_fingerprint=binding
        )
        if live is None or live.get("plan") is None:
            return {"binding": binding}
        if live.get("comment_id") is None:
            posted = self._post_plan_comment(work, live)
            if "final" in posted:
                return posted
        return {"plan": live["plan"], "binding": binding}

    def _commit_plan(self, work, result, binding):
        """Parse a finished planning session's plan, record it as the
        live plan and post its comment. Returns ``{"plan": mapping}``
        or a terminal/held outcome (with ``final``)."""
        work_key = work["work_key"]
        try:
            plan = _plan.plan_from_metadata(result.get("metadata"))
        except _plan.PlanError as exc:
            return self._finish(
                work_key, "parked", f"plan-invalid:{exc.reason}", final="parked"
            )
        recorded = self.store.record_plan(
            f"plan-{result['attempt_id']}",
            work_key=work_key,
            generation=work["generation"],
            binding_fingerprint=binding,
            plan_digest=_plan.plan_digest(plan),
            files=list(plan.files),
            plan=plan.as_dict(),
        )
        live = recorded["plan"]
        if live.get("comment_id") is None:
            posted = self._post_plan_comment(work, live)
            if "final" in posted:
                return posted
        return {"plan": plan.as_dict()}

    def _post_plan_comment(self, work, live):
        """Upsert the issue's one plan comment for the live plan ``live``
        and bind its id to the record. The marker is the same for every
        plan, so a re-plan edits the comment an earlier plan posted; the
        newest stored comment id of this work is passed as the hint. A
        remote failure holds the work for the next pass: the plan stays
        recorded and is not made again."""
        from ..publication.remote import RemoteError  # lane-local import

        work_key = work["work_key"]
        body = _plan.render_plan_comment(_plan.parse_plan(live["plan"]))
        hint = None
        for row in self.store.plan_rows(work_key):
            if row.get("comment_id"):
                hint = row["comment_id"]
        try:
            out = self.remote.upsert_issue_comment(
                work["issue"], _plan.PLAN_MARKER, body, comment_id=hint
            )
        except RemoteError:
            return self._plan_hold(work_key, "plan-comment-pending")
        comment_id = (out or {}).get("id")
        if comment_id is None or str(comment_id) == "":
            return self._plan_hold(work_key, "plan-comment-pending")
        self.store.set_plan_comment(live["plan_id"], str(comment_id))
        self.store.record_typed_event(
            "plan_comment_upserted",
            work_key=work_key,
            properties={
                "plan_id": live["plan_id"],
                "plan_digest": live["plan_digest"],
                "comment_id": str(comment_id),
                "outcome": out.get("outcome"),
            },
        )
        return {"comment_id": str(comment_id)}

    def _plan_hold(self, work_key, reason):
        """Return the work to ``pending`` with a visible queue reason so
        the next pass retries a remote step (the plan stage's, or the
        claim label read, #83); no attempt
        is spent and the work is not parked. A fence that committed
        meanwhile wins."""
        with self.store.transact() as tx:
            fence = tx.fence_state(work_key)
            if fence is not None and fence["fenced"]:
                return {
                    "outcome": "fenced",
                    "reason": fence["fence_reason"],
                    "final": "parked",
                }
            tx.set_work_state(work_key, "pending", reason=reason)
            tx.enqueue_work(work_key, tx.next_seq(), state="queued", reason=reason)
        return {"outcome": "held", "reason": reason, "final": "held"}

    # -- terminal bookkeeping -------------------------------------------------

    def _finish(self, work_key, state, reason, *, final, detail=None):
        self.store.set_work_state(work_key, state, reason=reason)
        self._mark_queued(
            work_key,
            "done" if state == "completed" else "parked",
            reason=reason,
            detail=detail,
        )
        self.store.record_event(
            "lane_finished",
            work_key=work_key,
            reason=reason,
            detail=f"state={state}" + (f"; {detail}" if detail else ""),
        )
        return {"outcome": state, "reason": reason, "final": final}

    def _block(self, work, reason, detail, blockers=None, state="blocked"):
        work_key = work["work_key"]
        self.store.set_work_state(work_key, state, reason=reason)
        self._mark_queued(
            work_key, "blocked" if state == "blocked" else "parked", reason=reason
        )
        self.store.record_event(
            "dispatch_blocked",
            work_key=work_key,
            reason=reason,
            detail=json.dumps(blockers or detail),
        )
        return {
            "outcome": "blocked",
            "reason": reason,
            "final": "blocked",
            "blockers": blockers or [],
        }

    # ------------------------------------------------------------------
    # Heartbeat + fencing (A6)
    # ------------------------------------------------------------------

    def record_heartbeat(self, attempt_id):
        """Record one worker heartbeat durably — the store is the
        liveness truth. A beat on a fenced/dead attempt is denied so a
        late worker cannot resurrect itself; the runtime forward is
        best-effort because a lost forward must never erase a real beat
        (that would fence a healthy worker)."""
        beat = self.store.heartbeat(attempt_id, self._now())
        if beat["outcome"] != "beat":
            return beat
        handle = self._handles.get(attempt_id)
        if handle is not None:
            try:
                self.worker.heartbeat(handle)
            except WorkerError:
                pass
        return beat

    def sweep(self, *, timeout_s=None):
        """Fence every active attempt that missed the heartbeat window
        (60s default — §7.3). The fence commits *before* termination is
        initiated; uncertain termination quarantines the work and keeps
        replacement ineligible (A6)."""
        timeout_s = (
            self._limits_now().heartbeat_timeout_s if timeout_s is None else timeout_s
        )
        fenced = []
        for stale in self.store.stale_active_attempts(timeout_s, self._now()):
            work_key = stale["work_key"]
            work = self.store.get_work(work_key)
            if work is None or is_local_authority(work.get("authority_key")):
                continue
            self.store.fence_work(work_key, "heartbeat-lost", work["generation"])
            handle = self._handles.pop(stale["attempt_id"], None)
            termination = "uncertain"
            if handle is not None:
                termination = self.worker.terminate(handle)
            if termination == "confirmed":
                self.store.resolve_fence(work_key, "confirmed", "termination confirmed")
                self.store.set_work_state(work_key, "parked", reason="heartbeat-lost")
                self._mark_queued(work_key, "parked", reason="heartbeat-lost")
            else:
                self.store.resolve_fence(
                    work_key,
                    "quarantined",
                    "termination unconfirmed — process/descendant state uncertain",
                )
                self.store.set_work_state(
                    work_key, "quarantined", reason="termination-uncertain"
                )
                self._mark_queued(work_key, "parked", reason="termination-uncertain")
            self.store.release_lane(self.lane_id, expected_work=work_key)
            self.store.emit_alert(
                "heartbeat",
                work_key,
                "high",
                detail=f"attempt {stale['attempt_id']} missed >{timeout_s:.0f}s",
            )
            fenced.append(
                {
                    "work_key": work_key,
                    "attempt_id": stale["attempt_id"],
                    "termination": termination,
                }
            )
        return {"fenced": fenced, "lane_recovered": self._recover_lane(timeout_s)}

    def terminate_work(
        self, work_key, *, reason="cancel", deadline_s=30.0, expected_attempts=()
    ):
        """Terminate every live worker/descendant of ``work_key`` —
        called *after* the generation fence already committed (the
        control service writes its command record and the fence in one
        transaction, so the fence is durable before this runs: A3).

        The fence acknowledgement and the process-exit outcome are
        separate persisted rows: the fence row's ``fenced`` flag is the
        ack; ``termination`` becomes ``confirmed`` only when every live
        handle reports dead inside the deadline — anything else is
        ``quarantined`` with a high-severity local/operator alert
        inside the same window (A3/A4). Work lands ``canceled``
        (terminal for the generation) or ``quarantined``; replacement
        stays denied while termination is uncertain.
        """
        deadline = self._now() + float(deadline_s)
        work = self.store.get_work(work_key)
        if work is None:
            return {"outcome": "denied", "reason": "unknown-work"}
        fence = self.store.fence_state(work_key)
        if fence is None or not fence["fenced"]:
            self.store.fence_work(work_key, reason, work["generation"])
        # Terminate every live handle owned by this work's attempts —
        # the fence already ended their ledger rows ``fenced``, so
        # liveness truth comes from the handle map + the durable
        # ``ended`` marker, not attempt state. An attempt with no live
        # handle AND no durable end was live when fenced (its process
        # may still run on the runtime side) — that is uncertain, never
        # silently confirmed.
        records = {r["attempt_id"]: r for r in self.store.attempt_record_rows(work_key)}
        outcomes = []
        for attempt_id in sorted(set(records).union(expected_attempts)):
            handle = self._handles.pop(attempt_id, None)
            if handle is None:
                ended = records.get(attempt_id, {}).get("ended")
                outcomes.append(
                    {
                        "attempt_id": attempt_id,
                        "termination": "confirmed" if ended else "uncertain",
                    }
                )
                continue
            if self._now() > deadline:
                outcomes.append({"attempt_id": attempt_id, "termination": "uncertain"})
                continue
            try:
                outcome = self.worker.terminate(handle)
            except WorkerError:
                outcome = "uncertain"
            outcomes.append({"attempt_id": attempt_id, "termination": outcome})
        uncertain = [o for o in outcomes if o["termination"] != "confirmed"]
        if uncertain:
            self.store.resolve_fence(
                work_key,
                "quarantined",
                "termination unconfirmed inside deadline — "
                "process/descendant state uncertain",
            )
            self.store.set_work_state(
                work_key, "quarantined", reason="termination-uncertain"
            )
            self._mark_queued(work_key, "parked", reason="termination-uncertain")
            self.store.emit_alert(
                "termination-uncertain",
                work_key,
                "high",
                detail=f"{len(uncertain)} attempt(s) did not confirm "
                f"exit inside {deadline_s:.0f}s",
            )
        else:
            self.store.resolve_fence(work_key, "confirmed", "worker+descendants exited")
            self.store.set_work_state(work_key, "canceled", reason=reason)
            self._mark_queued(work_key, "done", reason=reason)
        self.store.release_lane(self.lane_id, expected_work=work_key)
        self.store.record_event(
            "work_terminated",
            work_key=work_key,
            reason=reason,
            detail=json.dumps(outcomes, sort_keys=True),
        )
        return {
            "outcome": "terminated",
            "termination": "quarantined" if uncertain else "confirmed",
            "attempts": outcomes,
        }

    def steer_terminate(self, work_key, *, reason="steer", deadline_s=30.0):
        """Terminate every live handle of ``work_key``'s unfinished
        attempts — called *after* the steering checkpoint fence
        committed (the pending revision row and the attempt fences
        land in one transaction, so the fence is durable before this
        runs: F09 A2).

        The termination outcome is a separate persisted row from the
        fence: ``confirmed`` only when every unfinished attempt either
        already has a durable end or its live handle reports dead
        inside the deadline — anything else is ``uncertain`` and the
        pending steer parks (A5). Unlike ``terminate_work`` this
        touches no generation fence and no work state — the
        generation survives; only the attempt's authority ends.
        """
        deadline = self._now() + float(deadline_s)
        records = {r["attempt_id"]: r for r in self.store.attempt_record_rows(work_key)}
        outcomes = []
        for attempt_id in sorted(records):
            if records[attempt_id].get("ended"):
                continue  # finished pre-fence — not live
            handle = self._handles.pop(attempt_id, None)
            if handle is None or self._now() > deadline:
                # Live when fenced but no handle to terminate through
                # (crashed dispatch) or out of deadline — the
                # runtime-side process may still run: uncertain,
                # never silently confirmed (A5).
                outcomes.append({"attempt_id": attempt_id, "termination": "uncertain"})
                continue
            try:
                outcome = self.worker.terminate(handle)
            except WorkerError:
                outcome = "uncertain"
            if outcome == "confirmed":
                # Confirmed exit IS the durable end — close the record
                # now so the next steer (or the lane's own checkpoint
                # gate racing this one) re-scans dead evidence instead
                # of a live-looking unfinished row (A5). The ledger row
                # already ended ``fenced``, so
                # ``finish_execution_attempt`` can never close it.
                started = _iso_to_epoch(records[attempt_id].get("started"))
                self.store.end_attempt_record(
                    attempt_id,
                    outcome="terminated",
                    duration_s=max(0.0, self._now() - started) if started else None,
                )
            outcomes.append({"attempt_id": attempt_id, "termination": outcome})
        uncertain = [o for o in outcomes if o["termination"] != "confirmed"]
        if uncertain:
            self.store.emit_alert(
                "steer-terminate-uncertain",
                work_key,
                "high",
                detail=f"{len(uncertain)} attempt(s) did not confirm "
                f"exit inside {deadline_s:.0f}s",
            )
        self.store.record_event(
            "steer_terminated",
            work_key=work_key,
            reason=reason,
            detail=json.dumps(outcomes, sort_keys=True),
        )
        return {
            "outcome": "terminated",
            "termination": "quarantined" if uncertain else "confirmed",
            "attempts": outcomes,
        }

    def _apply_pending_steer(self, work, steer, stage):
        """Commit a recorded-but-unapplied scope change at this stage
        boundary (F09 A2/A5).

        Mirrors the control path's fence → terminate → apply ordering
        for the two windows the service cannot cover inline — the
        crash gap between the record+fence commit and the apply, and
        a pending row still live when the lane reaches its checkpoint.
        Every unfinished attempt must confirm exit before the
        replacement's authority issues; uncertainty parks with the
        durable reason — authority never overlaps."""
        from ..control import steering  # lane-local: avoids the

        # control→execution import cycle (control/__init__ imports the
        # service, which imports this lane)
        work_key = work["work_key"]
        term = self.steer_terminate(work_key, reason=f"steer:{steer['steer_id']}")
        effective = self.configs.get(work["repo_id"]) or {}
        with self.store.transact() as tx:
            fresh = tx.get_steer(steer["steer_id"])
            if fresh is None:
                return {
                    "outcome": "missing",
                    "steer_id": steer["steer_id"],
                    "revision": steer["revision"],
                }
            if fresh["state"] != "pending":
                # The control path applied (or parked) it between the
                # gate read and this commit — converge on the durable
                # row; one accepted change total (A1).
                budgets = json.loads(fresh["budgets"]) if fresh["budgets"] else {}
                return {
                    "outcome": fresh["state"],
                    "steer_id": fresh["steer_id"],
                    "revision": fresh["revision"],
                    "remaining": budgets.get("remaining"),
                }
            if term["termination"] != "confirmed":
                return steering.park_tx(
                    tx,
                    self.store,
                    fresh,
                    work_key,
                    reason="steer-termination-uncertain",
                )
            applied = steering.apply_tx(
                tx,
                self.store,
                fresh,
                tx.get_work(work_key) or work,
                stage=stage,
                effective=effective,
                now=self._now(),
            )
        if applied["outcome"] == "applied" and self.steer_post_apply is not None:
            self.steer_post_apply(work_key)
        return applied

    def _steered_dispatch(self, work_key, base, applied):
        """Refresh the dispatch base after a steer apply commits
        mid-pass: the apply re-queued the work ``pending``, so the
        lane re-activates it in place — the replacement runs in this
        same pass, bound to the revised criteria fingerprint and the
        revision's recorded remaining budgets (A2)."""
        self.store.activate_work(work_key)
        work = self.store.get_work(work_key)
        base = dict(base)
        base["acceptance_ref"] = (
            f"{work['authority_key']}#{work['issue']}"
            f"/criteria@{(work['context_fingerprint'] or '')[:12]}"
        )
        base["limits"] = {
            **base["limits"],
            "steer": {
                "steer_id": applied["steer_id"],
                "revision": applied["revision"],
                "remaining": applied.get("remaining"),
            },
        }
        return work, base

    def _recover_lane(self, timeout_s):
        """Free an occupant that can never resume: terminal work state,
        or a crashed dispatch (occupied past the heartbeat window with
        no live attempt). A zero-attempt occupant reverts to ``pending``
        — it provably never ran, so requeueing is honest."""
        lane = self.store.lane(self.lane_id)
        if not lane or not lane["occupied_work"]:
            return None
        work_key = lane["occupied_work"]
        work = self.store.get_work(work_key)
        if work is None:
            self.store.release_lane(self.lane_id, expected_work=work_key)
            return work_key
        if is_local_authority(work.get("authority_key")):
            return None  # run.local owns this occupant
        active = [
            r
            for r in self.store.attempt_rows()
            if r["work_key"] == work_key and r["state"] == "active"
        ]
        if active:
            return None  # liveness sweep owns it
        occupied_since = _iso_to_epoch(lane["occupied_since"])
        if self._now() - occupied_since < timeout_s:
            return None  # inside the grace window
        if work["state"] == "active":
            if self.store.pending_steer(work_key) is not None:
                # F09 crash window — the steer checkpoint owns the
                # terminal decision: revert to pending so the gate
                # applies it (or parks with the steer reason). A
                # generic lane-recovery park would strand the
                # recorded revision ``pending`` forever.
                self.store.set_work_state(work_key, "pending")
                self._mark_queued(work_key, "queued", reason="lane-recovered-steer")
            elif self._lane_attempts(work_key) == 0:
                self.store.set_work_state(work_key, "pending")
                self._mark_queued(work_key, "queued", reason="lane-recovered")
            else:
                self.store.set_work_state(
                    work_key, "parked", reason="lane-recovered-incomplete"
                )
                self._mark_queued(
                    work_key, "parked", reason="lane-recovered-incomplete"
                )
        self.store.release_lane(self.lane_id, expected_work=work_key)
        self.store.record_event(
            "lane_recovered", work_key=work_key, reason="occupant-stale"
        )
        return work_key

    def _limits_now(self):
        """Limits for the heartbeat sweep — read from the first config
        (the bound lane contract); config-less sweep falls back to the
        60s constant."""
        for eff in self.configs.values():
            return _limits.LaneLimits.from_effective(eff)
        return _limits.LaneLimits()

    # ------------------------------------------------------------------
    # Late results (A6) — the worker request that can never commit
    # ------------------------------------------------------------------

    def accept_result(self, result_id, attempt_id, detail=None):
        """Durable candidate-result intake. Accepted only for a live
        (active, unfenced) attempt; every rejection is durable evidence
        and fires the deduplicated high-severity fenced-result alert."""
        out = self.store.accept_result(result_id, attempt_id, detail=detail)
        if not out["accepted"]:
            work_key = None
            for rec in self.store.attempt_record_rows():
                if rec["attempt_id"] == attempt_id:
                    work_key = rec["work_key"]
                    break
            self.store.emit_alert(
                "fenced-result", work_key or attempt_id, "high", detail=out["reason"]
            )
        return out

    # ------------------------------------------------------------------
    # Operator retry — fresh authorization → new generation (A5)
    # ------------------------------------------------------------------

    def operator_retry(self, repo_id, issue, *, login, verified_login):
        """An operator CLI retry (``run retry``), checked by the rule
        approve/reject apply before :meth:`request_retry` runs (#119).

        ``login`` is the presented GitHub login (the CLI's ``--actor``,
        else the verified one); ``verified_login`` is the credential's
        login from ``RemotePort.actor_identity``, or ``None`` when it
        could not be read. Fails closed, before any generation is minted:

        - ``no-actor`` — an empty or malformed login;
        - ``forged-actor`` / ``not-authorized`` — the denial
          :func:`factory_kit.approval.service.operator_permit` returns
          (no verified login, one that differs from ``login``, a login
          off ``authorization.github_actors``, or one the execution
          policy does not authorize).

        Each denial is a typed ``retry_denied`` event recorded under the
        issue's latest work row. With no work row there is nothing to
        retry and nothing to scope the event by, so the denial is
        returned unrecorded (an unscoped event would survive the repo's
        history delete). An authorized login goes on to
        :meth:`request_retry`, attributed to its allowlisted spelling."""
        # Lazy: approval imports execution.
        from ..approval.service import _GITHUB_LOGIN_RE, operator_permit

        login = str(login or "").strip()
        if not _GITHUB_LOGIN_RE.match(login):
            return self._deny_retry(repo_id, issue, "no-actor", None)
        effective = self.configs.get(repo_id)
        denied = operator_permit(effective, login, verified_login)
        if denied is not None:
            return self._deny_retry(repo_id, issue, denied, f"github:{login}")
        allowlisted = next(
            str(a)
            for a in effective["authorization"]["github_actors"]
            if str(a).lower() == login.lower()
        )
        return self.request_retry(repo_id, issue, authorized_by=allowlisted)

    def _deny_retry(self, repo_id, issue, reason, actor_ref):
        reg = self._reg(repo_id)
        priors = [
            w
            for w in self.store.work_rows()
            if reg is not None
            and w["authority_key"] == reg["authority_key"]
            and w["issue"] == int(issue)
        ]
        if priors:
            latest = max(priors, key=lambda w: w["generation"])
            self.store.record_typed_event(
                "retry_denied",
                properties={
                    "issue": int(issue),
                    "reason": reason,
                    "actor_ref": actor_ref,
                },
                work_key=latest["work_key"],
            )
        return {"outcome": "denied", "reason": reason}

    def request_retry(
        self, repo_id, issue, *, authorized_by, new_effective=None, target_guard=None
    ):
        """An explicit, attributable operator retry.

        Requires the prior generation fenced with termination
        ``confirmed`` or quarantine ``resolved`` *before* new authority
        issues — otherwise another task could receive active authority
        while the old worker's state is uncertain. The new work row
        binds the fresh generation (new ``work_key``); every prior
        attempt, usage and event row under the old key stays visible.
        """
        reg = self._reg(repo_id)
        if reg is None:
            raise LaneError(f"no registration for {repo_id!r}")
        authority = reg["authority_key"]
        cur_gen = reg["active_generation"]
        # The retry attaches to the *latest* durable work row for this
        # issue — any generation. No prior row means no intake-authorized
        # work exists to retry: minting one would bypass the intake
        # gates entirely, so it is denied outright.
        priors = [
            w
            for w in self.store.work_rows()
            if w["authority_key"] == authority and w["issue"] == int(issue)
        ]
        priors.sort(key=lambda w: w["generation"])
        if not priors:
            return {"outcome": "denied", "reason": "unknown-work"}
        old = priors[-1]
        old_key = old["work_key"]
        fence = self.store.fence_state(old_key)
        if old["state"] == "active" and not (fence and fence["fenced"]):
            return {
                "outcome": "denied",
                "reason": "prior-generation-active",
                "work_key": old_key,
            }
        if fence is not None and not self.store.replacement_eligible(old_key):
            return {
                "outcome": "denied",
                "reason": "termination-uncertain",
                "work_key": old_key,
            }
        if old["state"] == "pending" and old["generation"] == cur_gen:
            return {"outcome": "already-queued", "work_key": old_key}
        effective = new_effective or self.configs.get(repo_id)
        if effective is None:
            raise LaneError(f"no effective config for {repo_id!r}")

        # Preserve the unguarded operator API's RegistrationError contract:
        # transact wraps exceptions in IntakeStoreError. Only snapshot-bound
        # requests need generation issuance inside the target check's lock.
        def authorize():
            return self.registrations.authorize_generation(
                repo_id, effective, authorized_by=authorized_by
            )

        advanced = None if target_guard else authorize()
        with self.store.transact() as tx:
            if target_guard:
                if not target_guard(tx, old_key):
                    return {"outcome": "denied", "reason": "stale-target"}
                advanced = authorize()
            new_gen = advanced["generation"]
            new_key = work_key_for(authority, issue, new_gen)
            if tx.get_work(new_key) is None:
                seq = tx.next_seq()
                task_id = f"fk-task-{seq:06d}"
                prior = self.store.get_work(old_key) or {}
                tx.insert_work(
                    new_key,
                    authority,
                    repo_id,
                    issue,
                    new_gen,
                    task_id,
                    "pending",
                    prior.get("context_fingerprint"),
                    prior.get("issue_revision"),
                    json.dumps(
                        {
                            "actor": authorized_by,
                            "via": "operator-retry",
                            "policy_digest": _schema.policy_digest(effective),
                            "supersedes": cur_gen,
                        },
                        sort_keys=True,
                    ),
                    _schema.effective_digest(effective),
                    _schema.policy_digest(effective),
                    content_fingerprint=prior.get("content_fingerprint"),
                )
                tx.bind_task(new_key, task_id)
                tx.enqueue_work(new_key, seq, state="queued", reason="retry-authorized")
                tx.record_event(
                    "generation_retried",
                    work_key=new_key,
                    config_digest=_schema.effective_digest(effective),
                    detail=f"authorized_by={authorized_by} supersedes=g{cur_gen}",
                )
        self.registrations.record_work(repo_id, new_key)
        return {
            "outcome": "retry-authorized",
            "work_key": new_key,
            "generation": new_gen,
            "authorized_by": authorized_by,
        }

    # ------------------------------------------------------------------
    # Idle audit + status (A7)
    # ------------------------------------------------------------------

    def idle_audit(self, *, window_s=_limits.IDLE_AUDIT_S, now_epoch=None):
        """The §5.1 idle proof: attempts started inside the window ==
        model calls issued inside the window (each session start is the
        model boundary). With no eligible work and no starts the audit
        records zero — never an estimated or assumed count."""
        now = self._now() if now_epoch is None else now_epoch
        starts = 0
        for ev in self.store.event_rows("attempt_started"):
            if now - _iso_to_epoch(ev["ts"]) <= window_s:
                starts += 1
        eligible = [w["work_key"] for w in self.eligible_work()]
        calls = self.worker.model_calls
        report = {
            "window_s": window_s,
            "idle": not eligible and starts == 0,
            "attempt_starts": starts,
            "model_calls": calls if calls is not None else starts,
            "eligible_work": eligible,
        }
        self.store.record_event("idle_audit", detail=json.dumps(report, sort_keys=True))
        return report

    def status(self):
        """The locally-visible lane view: occupancy, the durable queue
        with reasons, per-work budget consumption, fence state and the
        deduplicated alert trail (A1/A7)."""
        work = {}
        for row in self.store.work_rows():
            measured, unknown = self.store.work_active_seconds(row["work_key"])
            work[row["work_key"]] = {
                "state": row["state"],
                "task_id": row["task_id"],
                "generation": row["generation"],
                "issue": row["issue"],
                "repo_id": row["repo_id"],
                "linked_pr": row["linked_pr"],
                "parked_reason": row["parked_reason"],
                "attempts": self.store.count_attempts(row["work_key"]),
                "active_seconds": measured,
                "unknown_usage": unknown,
                "fence": self.store.fence_state(row["work_key"]),
                "pause": self.store.pause_info(row["work_key"]),
                "last_heartbeat_epoch": self.store.last_heartbeat(row["work_key"]),
                "queue": self.store.queue_entry(row["work_key"]),
            }
        return {
            "lane": self.store.lane(self.lane_id),
            "queue": self.store.queue_rows(),
            "work": work,
            "alerts": self.store.alert_rows(),
        }
