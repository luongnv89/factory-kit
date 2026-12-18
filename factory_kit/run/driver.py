#!/usr/bin/env python3
"""The live driver — one bounded pass over the whole factory loop.

The kit's services (intake → lane → publication broker → verification →
preview → approval → merge → recovery) were composed only inside tests;
this module wires them over the real ports and drives the post-lane
stages the lane deliberately does not own. The stage sequence is the
effective config's declared flow (``effective["flow"]``, #88 — the
default flow is the sequence below). The lane hands off at the
``reviewed`` queue boundary with the work still ``active``; from there
every stage is idempotent and driven by durable rows, so a crashed
driver resumes exactly where the durable state says it stopped:

  (a) read the bound workspace + head SHA,
  (b) record the independent review against the exact head,
  (c) publish branch + PR through the serialized broker,
  (d) verify the linked PR head + checks (pending checks wait,
      completed failures park),
  (e) deploy + smoke the immutable preview,
  (f) request the one-use human approval,
  (g) merge only through the guarded merge owner; a smoke-age denial
      re-smokes the deployment and requires a *fresh* approval (F12).

Declared gates (#100): before each driver stage the flow's gates for
that stage are evaluated (:meth:`GateService.hold`); a waiting gate holds
the work in the ``awaiting-gate`` queue state and the stage does not
start. The gates before ``merge`` are evaluated before the approve stage
too, so the merge request is minted only after every merge gate is
consumed and the merge approval stays the last human decision.

Ordering rule: post-lane stages run before any new dispatch —
``lane.tick(max_dispatch=1)`` runs only when nothing is in post-lane
flight, so a second opted-in issue can never interleave with an
in-flight one.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from types import SimpleNamespace

from factory_kit.approval import ApprovalService, GateService
from factory_kit.approval.service import binding_checks
from factory_kit.config import flow as _config_flow
from factory_kit.config import schema
from factory_kit.diagnostics import scorers as _scorers
from factory_kit.diagnostics import views as _views
from factory_kit.durable.store import _iso_to_epoch
from factory_kit.execution import ExecutionLane
from factory_kit.execution import findings as _findings
from factory_kit.execution.local import is_local_authority
from factory_kit.execution import plan as _plan
from factory_kit.execution.harness import WorkspaceValidator
from factory_kit.execution.worker import WorkerError
from factory_kit.intake import service as intake_service
from factory_kit.merge import MergeService
from factory_kit.notifications import format as _ntf_format
from factory_kit.notifications.outbox import NotificationService
from factory_kit.policy import gates as _policy_gates
from factory_kit.preview import PreviewService
from factory_kit.publication import (
    OPERATION_BRANCH_PUBLISH,
    OPERATION_PR_PUBLISH,
    PublicationBroker,
)
from factory_kit.publication.remote import RemoteError
from factory_kit.recovery import RecoveryService
from factory_kit.recovery.poller import issue_observation
from factory_kit.run import flow as _run_flow
from factory_kit.run import observation as _observation
from factory_kit.triage import engine as _triage_engine
from factory_kit.triage.service import TriageService, triage_stage
from factory_kit.verification import VerificationService
from factory_kit.verification.contract import (
    contract_digest,
    contract_from_effective,
    evaluate_checks,
)

#: Merge-gate denials whose cause is stale preview evidence — the
#: documented F12 recovery is re-observe the smoke, invalidate the
#: bound grant, and mint a fresh request.
_RESMOKE_REASONS = ("smoke-stale", "smoke-failed", "smoke-unobserved")

#: Verification statuses that mean "retry next tick" — a pending CI
#: run or an unreachable remote is never a park (the remote answered
#: fine, or could not answer at all: both retry).
_WAIT_STATUSES = ("blocked", "unknown")


def _gates_before(effective, stages):
    """The flow's gates (:func:`flow.gates_of`: ``flow.gates`` and the
    reserved plan approval, #108) whose ``before`` is one of ``stages``,
    by id."""
    declared = _config_flow.gates_of(effective)
    return {
        gate_id: gate
        for gate_id, gate in declared.items()
        if gate.get("before") in stages
    }


def _label_names(labels):
    """Issue label names from an observation (``{"name": …}`` rows or
    plain strings); ``None`` (unknown) when absent or malformed."""
    if not isinstance(labels, (list, tuple)):
        return None
    names = []
    for label in labels:
        name = label.get("name") if isinstance(label, dict) else label
        if not isinstance(name, str):
            return None
        names.append(name)
    return names


def _null_transport(dest, text):
    """The no-op notification transport — the operator CLI is the
    channel here; durable outbox rows still commit (§7.1) but nothing
    is pushed anywhere."""
    return None


def _err_tail(exc):
    """A diagnosable one-line cause for operator logs — the message's
    first 200 characters with every secret canary from the manifest
    schema's table rewritten to ``[redacted]`` (logs never carry
    secrets; redact before truncating so a boundary can never split a
    canary and leak its prefix)."""
    text = str(exc)
    for pattern in schema.SECRET_CANARY_RES:
        text = pattern.sub("[redacted]", text)
    return text[:200]


def _standing_approvals(reviews):
    """Each reviewer's standing approval on a PR, oldest first (#147).
    A reviewer's latest review counts, by submission time then id, so a
    later changes-requested or dismissed review withdraws an earlier
    approval. A ``COMMENTED`` review is skipped: on GitHub it leaves
    the reviewer's verdict as it was. Rows with no numeric id, login or
    commit are dropped; the approval service records any other
    malformed review once per request."""
    latest = {}
    for review in reviews or ():
        if (
            not isinstance(review, dict)
            or not str(review.get("id") or "").isdigit()
            or not review.get("login")
            or not review.get("commit_id")
        ):
            continue
        if str(review.get("state") or "").upper() == "COMMENTED":
            continue
        at = _iso_to_epoch(review.get("submitted_at"))
        if at == float("-inf"):
            continue
        key = str(review["login"]).casefold()
        rank = (at, int(review["id"]))
        if key not in latest or rank > latest[key][0]:
            latest[key] = (rank, review)
    return [
        review
        for rank, review in sorted(latest.values(), key=lambda e: e[0])
        if str(review.get("state") or "").upper() == "APPROVED"
    ]


def _plan_binding_reader(issue_source, intake):
    """The lane's ``plan_binding`` seam (#107): observe the issue and
    fingerprint it the way intake does for every delivery, so a plan
    the lane records is not retired by the next unchanged observation.
    ``None`` when the issue no longer resolves."""

    def read(work):
        issue = issue_source.observe_issue(work["issue"])
        if issue is None:
            return None
        return intake.plan_binding(
            issue_observation(
                work["repo_id"],
                issue_source.full_name,
                issue,
                delivery_id=f"plan-binding-{work['work_key']}",
            )
        )

    return read


def compose(
    *,
    store,
    registrations,
    effective,
    worker,
    remote,
    preview_port,
    issue_source,
    workspace_root,
    readings=None,
    signing_secret=None,
    opt_in_label="factory-kit",
    transport=None,
    alert_sink=None,
    now=None,
    triage_engine=None,
):
    """The ``World._build_services`` composition over the supplied
    ports — the single place services wire so tests and the CLI build
    identical objects. The operator and publication identities stay
    separate (#144, #146): ``remote`` carries the declared publication
    identity when the manifest names one, and only that login is a
    factory actor — the intake loop guard drops its events, while an
    operator login never is one, so operator opt-ins still count. With no
    publication identity declared, ``factory_actors`` stays empty.

    The triage pass (#103) rides the recovery service's open-issue poll
    with the engine ``flow.stages.triage.engine`` selects
    (``triage_engine`` overrides it for tests). It does nothing while
    the stage is disabled; enabled, its configured labels join the
    intake's kit labels so the kit's own triage label never retires a
    plan.

    The lane's plan stage (#107) posts its comment through ``remote``
    and reads the issue's plan binding through ``issue_source``, with
    the intake's own :meth:`IntakeService.plan_binding` — the same kit
    labels — so the binding a plan is recorded under is the one intake
    later compares an observation against.

    The lane claims each issue it dispatches (#83) through the broker,
    and the claim label is a kit label too."""
    now = now or time.time
    cfgs = {effective["identity"]["repo_id"]: effective}
    stage = triage_stage(effective)
    kit_labels = tuple(stage["labels"].values()) if stage.get("enabled") is True else ()
    # The claim label (#83) is the kit's too: adding it at dispatch must
    # not retire the plan as issue-edited.
    kit_labels += (schema.claim_settings(effective)["label"],)
    intake = intake_service.IntakeService(
        store,
        registrations,
        cfgs,
        signing_secret=signing_secret,
        opt_in_label=opt_in_label,
        factory_actors=schema.factory_actors(effective),
        kit_labels=kit_labels,
    )
    approval = ApprovalService(
        store, registrations, cfgs, now=now, alert_sink=alert_sink
    )
    # Declared flow gates (#99): their own approval track, never a
    # merge approval. The lane holds work before its stages (dispatch
    # and the review session) and the driver before its own (#100).
    gates = GateService(store, registrations, cfgs, now=now, alert_sink=alert_sink)
    verifier = VerificationService(store, now=now, approval=approval)
    preview = PreviewService(
        store, preview_port, registrations, cfgs, now=now, approval=approval
    )
    lane = ExecutionLane(
        store,
        registrations,
        cfgs,
        worker=worker,
        workspace_root=workspace_root,
        readings=readings,
        now=now,
        gates=gates,
        remote=remote,
    )
    if issue_source is not None:
        lane.plan_binding = _plan_binding_reader(issue_source, intake)
    merge = MergeService(
        store, remote, approval, registrations, cfgs, now=now, alert_sink=alert_sink
    )
    notifier = NotificationService(
        store, transport or _null_transport, configs=cfgs, now=now
    )
    broker = PublicationBroker(
        store, remote, registrations, effective, clock=now, alert_sink=alert_sink
    )
    lane.claims = broker
    triage = TriageService(
        store,
        registrations,
        cfgs,
        remote=remote,
        engine=triage_engine
        if triage_engine is not None
        else _triage_engine.engine_for(effective, worker=worker, clock=now),
    )
    recovery = RecoveryService(
        store,
        registrations,
        cfgs,
        intake=intake,
        lane=lane,
        broker=broker,
        verification=verifier,
        preview=preview,
        merge=merge,
        issue_source=issue_source,
        remote=remote,
        now=now,
        alert_sink=alert_sink,
        notifier=notifier,
        triage=triage,
    )
    return SimpleNamespace(
        intake=intake,
        approval=approval,
        gates=gates,
        verifier=verifier,
        preview=preview,
        lane=lane,
        merge=merge,
        notifier=notifier,
        broker=broker,
        recovery=recovery,
        triage=triage,
    )


class Driver:
    """The stage orchestrator over a composed service set.

    - ``store``/``registrations``/``configs`` — the same durable rows
      every service rechecks.
    - ``services`` — the :func:`compose` namespace.
    - ``worker`` — the lifecycle worker port the lane dispatches.
    - ``results``/``cleanup`` — the explicitly registered optional
      providers: ``results.result_for`` re-reads finished attempts and
      ``cleanup.cleanup_workspace`` runs only after a merged read-back.
      They default to ``worker`` for legacy direct construction.
    - ``remote`` — the remote port for verification reads and the
      publish actor identity.
    - ``git_bin``/``runner`` — the read-only worktree probes.
    - ``classifier`` — the optional classifier port that answers a
      declared transition's or gate's ``when:`` question
      (:meth:`route`, :meth:`_gate`). Without one every ``when:`` gate
      applies (fail closed); the live CLI builds the driver without
      one.

    The stage sequence and the hand-off queue states come from the
    effective flow (:mod:`factory_kit.run.flow`), read once here.
    """

    def __init__(
        self,
        repo,
        *,
        store,
        registrations,
        effective,
        services,
        worker,
        remote,
        base_branch="main",
        git_bin="git",
        check_grace_s=_views.DEFAULT_CHECK_GRACE_S,
        now=None,
        log=None,
        classifier=None,
        results=None,
        cleanup=None,
    ):
        self.repo = os.path.abspath(repo)
        self.store = store
        self.registrations = registrations
        self.effective = effective
        self.services = services
        self.worker = worker
        self.results = worker if results is None else results
        self.cleanup = worker if cleanup is None else cleanup
        self.remote = remote
        self.base_branch = base_branch
        self.git_bin = git_bin
        self.check_grace_s = check_grace_s
        self._now = now or time.time
        self._log = log or (lambda msg: None)
        self.classifier = classifier
        # The declared flow: the driver's stages in order and the queue
        # states that hand work to it.
        self._driver_stages = _run_flow.driver_stages(effective)
        self._post_lane_states = _run_flow.post_lane_states(effective)
        # Lane progress rides the driver's logger when the worker port
        # exposes the ``log`` seam (HermesKanbanWorker does; fixture
        # ports may not).
        if getattr(self.worker, "log", self._log) is None:
            try:
                self.worker.log = self._log
            except AttributeError:
                pass
        # The lane's gate holds (#100) read the same facts the driver's
        # do (labels, the workspace diff and the classifier) through this
        # seam; a lane built without a driver reads every fact as
        # unknown, so every gate applies.
        lane = getattr(self.services, "lane", None)
        if lane is not None and hasattr(lane, "gate_inputs"):
            lane.gate_inputs = self._lane_gate_inputs

    # ------------------------------------------------------------------ #
    # one pass
    # ------------------------------------------------------------------ #

    def tick(self):
        """One bounded pass: sweep durable fences/expiry, run the
        recovery cadence, drive every in-flight post-lane work, then —
        only when nothing is in flight — dispatch at most one lane
        item and immediately drive the work it reviewed. Every pass —
        the paused-on-a-stale-remote one included — ends with the park
        notification sweep (#86) and the lane score sweep (#160)."""
        report = self._pass()
        report["parks"] = self._notify_parks(report=report)
        report["scored"] = self._score_lanes(report)
        return report

    def _score_lanes(self, report):
        """Record the deterministic scores (#160) of every lane that
        reached a scored state and has none yet — one ``lane_scored``
        event per scorer, once. Returns the work keys scored; a failure
        is logged and reported, never raised."""
        try:
            return _scorers.record_terminal_lane_scores(self.store)
        except Exception as exc:
            report["errors"].append(
                {
                    "stage": "lane-scores",
                    "error": type(exc).__name__,
                    "detail": _err_tail(exc),
                }
            )
            self._log(
                f"lane score sweep failed: {type(exc).__name__}: {_err_tail(exc)}"
            )
            return []

    def _pass(self):
        """The body of :meth:`tick` before the park sweep."""
        report = {
            "recovery": None,
            "lane": None,
            "notifications": [],
            "stages": {},
            "errors": [],
        }
        self.services.lane.sweep()
        self.services.approval.sweep()
        gates = getattr(self.services, "gates", None)
        if gates is not None:
            gates.sweep()
        self.services.preview.sweep()
        # The restart-safe outbox drain (#86): pending rows left by a
        # crash or a transport outage retry here, on their durable
        # schedule — never from memory.
        notifier = getattr(self.services, "notifier", None)
        if notifier is not None:
            try:
                report["notifications"] = notifier.flush()
            except Exception as exc:
                report["errors"].append(
                    {
                        "stage": "notifications",
                        "error": type(exc).__name__,
                        "detail": _err_tail(exc),
                    }
                )
                self._log(
                    f"notification drain failed: {type(exc).__name__}: {_err_tail(exc)}"
                )
        try:
            report["recovery"] = self.services.recovery.tick()
        except Exception as exc:
            report["errors"].append(
                {
                    "stage": "recovery",
                    "error": type(exc).__name__,
                    "detail": _err_tail(exc),
                }
            )
            self._log(f"recovery tick failed: {type(exc).__name__}: {_err_tail(exc)}")

        # The reconciliation watermark gates every post-lane stage and
        # the lane dispatch: while the remote is not provably fresh a
        # stage can still succeed on a reachable API — but the next
        # reconcile marks the evidence it minted stale and invalidates
        # any request bound to it (the verify → request → invalidate
        # flap seen live). Pause until a pass observes the remote.
        banner = _views.remote_banner(self.store.reconcile_watermark())
        if banner is not None:
            self._log(banner)
            return report

        in_flight = self._post_lane_rows()
        for row in in_flight:
            self._drive(row["work_key"], report)

        if not in_flight:
            try:
                report["lane"] = self.services.lane.tick(max_dispatch=1)
            except Exception as exc:
                report["errors"].append(
                    {
                        "stage": "lane",
                        "error": type(exc).__name__,
                        "detail": _err_tail(exc),
                    }
                )
                report["lane"] = None
            for gated in (report["lane"] or {}).get("gated", []):
                # A lane hold's fresh request: the operator needs its
                # id to decide it (#100).
                for waiting in gated.get("waiting") or []:
                    if waiting.get("minted"):
                        self._present_gate(gated["work_key"], waiting)
            for work_key in (report["lane"] or {}).get("dispatched", []):
                queued = self.store.queue_entry(work_key)
                if self._driver_owned(queued):
                    self._drive(work_key, report)
        return report

    def _driver_owned(self, queued):
        """Whether the driver drives work at this queue row: a hand-off
        state, or an ``awaiting-gate`` hold the driver owns (the lane
        re-admits its own holds)."""
        if queued is None or queued["state"] not in self._post_lane_states:
            return False
        hold = _run_flow.gate_hold(queued)
        return hold is None or hold[0] == "driver"

    def _post_lane_rows(self):
        """Active work parked at a post-lane durable boundary."""
        out = []
        for row in self.store.queue_rows():
            if not self._driver_owned(row):
                continue
            work = self.store.get_work(row["work_key"])
            if (
                work is not None
                and work["state"] == "active"
                and not is_local_authority(work.get("authority_key"))
            ):
                out.append(row)
        return out

    # ------------------------------------------------------------------ #
    # the post-lane stages — idempotent, durable-row driven
    # ------------------------------------------------------------------ #

    def route(self, work_key, from_stage, subject=None, *, triage_verdict=None):
        """Route work out of ``from_stage`` through the flow's declared
        transitions (:class:`factory_kit.run.flow.TransitionRouter`).

        The classifier answer only chooses the path; the target stage's
        deterministic preconditions are checked against the durable
        rows, and a refusal parks live work before any attempt starts
        (missing or non-live work is refused without being re-parked).
        The triage precondition reads the issue's stored verdict (#104);
        ``triage_verdict`` can only add a ``needs-human`` block, and a
        triage hold returns ``held`` with the work left ``pending``."""
        router = _run_flow.TransitionRouter(
            self.store,
            self.registrations,
            self.effective,
            classifier=self.classifier,
            park=self._park,
            log=self._log,
        )
        return router.route(
            work_key, from_stage, subject, triage_verdict=triage_verdict
        )

    def _drive(self, work_key, report):
        work = self.store.get_work(work_key)
        if (
            work is None
            or work["state"] != "active"
            or is_local_authority(work.get("authority_key"))
        ):
            return
        stages = report["stages"].setdefault(work_key, [])
        try:
            self._stages(work, stages)
        except Exception as exc:
            # A stage that cannot commit/report surfaces in the tick
            # report — the durable rows decide the next pass.
            tail = _err_tail(exc)
            stages.append(
                {"stage": "error", "error": type(exc).__name__, "detail": tail}
            )
            report["errors"].append(
                {"work_key": work_key, "error": type(exc).__name__, "detail": tail}
            )
            self._log(f"{work_key}: stage error {type(exc).__name__}: {tail}")

    def _stages(self, work, stages):
        """Run the driver's stages of the effective flow, in order.

        The head read is a preamble, not a flow stage. Each stage
        handler appends its records and returns ``True`` to continue
        or ``False`` when the work waits or parked; the durable rows
        decide where the next pass resumes."""
        work_key = work["work_key"]

        # (a) — the bound workspace + its exact head.
        records = self.store.attempt_record_rows(work_key)
        workspace = records[-1].get("workspace") if records else None
        if workspace and isinstance(self.cleanup, WorkspaceValidator):
            try:
                head, branch = self.cleanup.validate_workspace(workspace, work=work)
            except WorkerError:
                head = branch = None
        else:
            head = self._git(workspace, "rev-parse", "HEAD")
            branch = self._git(workspace, "rev-parse", "--abbrev-ref", "HEAD")
        if not head:
            self._park(
                work_key, "head-unreadable", "no readable head in the bound workspace"
            )
            stages.append(
                {"stage": "head", "outcome": "parked", "reason": "head-unreadable"}
            )
            return
        stages.append({"stage": "head", "head_sha": head, "branch": branch})
        ctx = {
            "work_key": work_key,
            "work": work,
            "records": records,
            "workspace": workspace,
            "head": head,
            "branch": branch,
            "live": None,
        }
        for name in self._driver_stages:
            if not self._gate(ctx, name, stages):
                return
            if not getattr(self, f"_stage_{name}")(ctx, stages):
                return

    # ------------------------------------------------------------------ #
    # declared gates (#100)
    # ------------------------------------------------------------------ #

    def _gate(self, ctx, stage, stages):
        """Hold the work before ``stage`` while a declared gate waits.

        Returns ``True`` when the stage may start. A waiting gate moves
        the queue row to ``awaiting-gate`` (``gate:driver:<stage>``) and
        the stage does not start; a rejected or lapsed gate parks the
        work with its enumerated reason. Before the approve stage the
        gates before ``merge`` are evaluated as well: the merge request
        is minted only after each is consumed, and the merge stage
        re-reads them (a consumed grant is satisfied, never
        re-prompted), so a gate never stands in for the merge approval
        (parent AC7)."""
        held = (stage, "merge") if stage == "approve" else (stage,)
        gates = _gates_before(self.effective, held)
        if not gates:
            return True
        inputs = ctx.get("gate_inputs")
        if inputs is None:
            inputs = ctx["gate_inputs"] = self._head_gate_inputs(
                ctx["work"], ctx["workspace"], ctx["head"]
            )
        out = self.services.gates.hold(
            ctx["work_key"],
            held,
            answers=self._gate_answers(ctx["work"], gates),
            **inputs,
        )
        return self._apply_hold(ctx["work_key"], stage, out, stages, held=held)

    def _apply_hold(self, work_key, stage, out, stages, *, held=()):
        """Write the driver side of a gate hold outcome."""
        outcome = out["outcome"]
        queued = self.store.queue_entry(work_key)
        record = {
            "stage": f"gate:{stage}",
            "outcome": outcome,
            "gates": out.get("applying") or [],
        }
        if outcome == "clear":
            hold = _run_flow.gate_hold(queued)
            if (
                hold is not None
                and hold[0] == "driver"
                and (hold[1] is None or hold[1] in held)
            ):
                # This stage's hold is over (a hold before a later
                # stage stays): back to the hand-off state the stage
                # view and recovery read.
                restore = (
                    "awaiting-approval"
                    if self.store.live_approval_request(work_key)
                    else "reviewed"
                )
                with self.store.transact() as tx:
                    tx.enqueue_work(
                        work_key, tx.next_seq(), state=restore, reason="gate-cleared"
                    )
            if out.get("applying"):
                record["consumed"] = out.get("consumed") or []
                stages.append(record)
            return True
        if outcome == "held":
            reason = _run_flow.gate_hold_reason("driver", out["stage"])
            request_ids = ",".join(w["request_id"] for w in out["waiting"])
            if (
                queued is None
                or queued["state"] != _run_flow.GATE_STATE
                or queued["reason"] != reason
                or queued["detail"] != request_ids
            ):
                with self.store.transact() as tx:
                    tx.enqueue_work(
                        work_key,
                        tx.next_seq(),
                        state=_run_flow.GATE_STATE,
                        reason=reason,
                        detail=request_ids,
                    )
            record["request_ids"] = [w["request_id"] for w in out["waiting"]]
            stages.append(record)
            for waiting in out["waiting"]:
                if waiting.get("minted"):
                    self._present_gate(work_key, waiting)
            return False
        if outcome == "parked":
            work = self.store.get_work(work_key)
            if work is not None and work.get("state") in _run_flow.LIVE_STATES:
                self._park(
                    work_key,
                    out["reason"],
                    f"a declared gate before {stage!r} did not pass",
                )
            record["reason"] = out["reason"]
        stages.append(record)
        return False

    def _present_gate(self, work_key, waiting):
        """The operator lines for a freshly minted gate request."""
        rid = waiting["request_id"]
        self._log(
            f"{work_key}: gate {waiting['gate_id']!r} holds the "
            f"work before {waiting['before']!r} (request {rid})"
        )
        self._log(
            f"  approve: python3 -m factory_kit.run approve "
            f"--repo {self.repo} --request {rid}"
        )
        self._log(
            f"  reject:  python3 -m factory_kit.run reject "
            f"--repo {self.repo} --request {rid}"
        )

    def _gate_answers(self, work, gates):
        """Classifier answers to the gates' ``when:`` questions. With no
        classifier there are none, so every ``when:`` gate applies; a
        classifier error is no answer, which applies the gate too."""
        if self.classifier is None:
            return {}
        answers, subject = {}, None
        for gate_id in sorted(gates):
            question = gates[gate_id].get("when")
            if not question:
                continue
            if subject is None:
                subject = self._gate_subject(work)
            try:
                answers[gate_id] = self.classifier.classify(question, subject)
            except Exception as exc:  # noqa: BLE001 — the gate applies
                self._log(f"gate classifier error: {type(exc).__name__}")
        return answers

    def _gate_subject(self, work):
        """The untrusted classifier input: the issue's title and body,
        handed to the port only and never recorded."""
        try:
            info = self._issue_info(work.get("issue")) or {}
        except Exception:
            info = {}
        return "\n\n".join(str(info.get(k) or "") for k in ("title", "body")).strip()

    def _issue_labels(self, work):
        """The issue's current label names, or ``None`` (unknown, so
        every labels matcher matches) when they cannot be read."""
        try:
            info = self._issue_info(work.get("issue"))
        except Exception:
            return None
        return _label_names((info or {}).get("labels"))

    def _head_gate_inputs(self, work, workspace, head):
        """Gate facts for a head: the issue labels and the change from
        the base branch to ``head`` in the bound workspace. A diff that
        cannot be read leaves the files and counts unknown, never an
        empty listing."""
        labels = self._issue_labels(work)
        listing = self._diff_listing(workspace, head)
        files = lines = None
        if listing is not None:
            files, lines = listing
        try:
            facts = _policy_gates.GateFacts(
                changed_files=files,
                listing_complete=files is not None,
                labels=labels,
                changed_lines=lines,
                changed_file_count=len(set(files)) if files is not None else None,
            )
        except (TypeError, ValueError):
            files = None
            facts = _policy_gates.GateFacts()
        return {
            "facts": facts,
            "head_sha": head,
            "changed_files": files,
            "listing_complete": files is not None,
        }

    def _lane_gate_inputs(self, work, stages, workspace=None):
        """The lane's gate facts (``ExecutionLane.gate_inputs``): labels
        before dispatch (no change exists yet), and the workspace head
        and diff at the review session boundary."""
        answers = self._gate_answers(work, _gates_before(self.effective, stages))
        head = self._git(workspace, "rev-parse", "HEAD") if "review" in stages else None
        if head:
            inputs = self._head_gate_inputs(work, workspace, head)
        else:
            inputs = {"facts": _policy_gates.GateFacts(labels=self._issue_labels(work))}
        return dict(inputs, answers=answers)

    def _diff_listing(self, workspace, head):
        """``(files, lines)`` changed from the base branch's merge base
        to ``head`` (``lines`` is ``None`` when a binary file has no
        line count), or ``None`` when it cannot be read."""
        if not workspace or not head:
            return None
        base = None
        for ref in (f"origin/{self.base_branch}", self.base_branch):
            base = self._git(workspace, "merge-base", head, ref)
            if base:
                break
        if not base:
            return None
        raw = self._git_raw(
            workspace, "diff", "--numstat", "-z", "--no-renames", base, head
        )
        if raw is None:
            return None
        files, lines = [], 0
        for entry in raw.split("\0"):
            if not entry:
                continue
            parts = entry.split("\t", 2)
            if len(parts) != 3 or not parts[2]:
                return None
            added, deleted, path = parts
            files.append(path)
            if added == "-" or deleted == "-":
                lines = None
            elif lines is not None:
                try:
                    lines += int(added) + int(deleted)
                except ValueError:
                    return None
        return files, lines

    def _stage_review(self, ctx, stages):
        """(b) — the independent review record bound to this head."""
        work_key, head = ctx["work_key"], ctx["head"]
        if self.store.latest_review(work_key, head) is not None:
            stages.append({"stage": "review", "outcome": "current"})
            return True
        review_rows = [
            r for r in ctx["records"] if r["role"] == "review" and r.get("ended")
        ]
        if not review_rows:
            self._park(
                work_key,
                "review-attempt-missing",
                "queue says reviewed but no finished review attempt exists",
            )
            stages.append({"stage": "review", "outcome": "parked"})
            return False
        row = review_rows[-1]
        info = self.results.result_for(row["attempt_id"])
        if info is None:
            # The runtime could not resolve the task — transient
            # unavailability waits for the next tick; durable
            # state is untouched.
            stages.append(
                {"stage": "review", "outcome": "waiting", "reason": "result-unresolved"}
            )
            return False
        metadata = info.get("metadata") or {}
        reviewed_sha = metadata.get("reviewed_sha") or info.get("observed_head")
        if reviewed_sha and str(reviewed_sha) != head:
            self._park(
                work_key,
                "review-head-mismatch",
                f"reviewed {reviewed_sha} but workspace head is {head}",
            )
            stages.append(
                {
                    "stage": "review",
                    "outcome": "parked",
                    "reason": "review-head-mismatch",
                }
            )
            return False
        result = info.get("result")
        verdict = metadata.get("verdict") or getattr(result, "verdict", None)
        if verdict not in ("approved", "changes-requested", "rejected"):
            # A review result without a verdict is not evidence —
            # park rather than guess approval.
            self._park(
                work_key,
                "review-verdict-missing",
                "the review attempt ended without a metadata verdict",
            )
            stages.append(
                {
                    "stage": "review",
                    "outcome": "parked",
                    "reason": "review-verdict-missing",
                }
            )
            return False
        # Out-of-plan files (#109) go first so the reviewer's own list
        # cannot push them past the cap; both share the 20 x 300 caps.
        out_of_plan = self._out_of_plan_paths(ctx["work"], ctx["workspace"], head)
        findings = [
            str(f)[:300]
            for f in (
                [_plan.OUT_OF_PLAN_FINDING.format(path=path) for path in out_of_plan]
                + list(metadata.get("findings") or [])
            )
        ][:20]
        artifacts = []
        if info.get("kanban_task_id"):
            artifacts.append({"kind": "kanban-task", "ref": info["kanban_task_id"]})
        # Written before the review record: once that commits the stage
        # reads as current and never comes back for these (idempotent).
        self._record_out_of_plan(ctx["work"], row["attempt_id"], head, out_of_plan)
        out = self.services.verifier.record_review(
            work_key,
            attempt_id=row["attempt_id"],
            session_id=row["session_id"],
            sha=head,
            verdict=verdict,
            model=row.get("model"),
            findings=findings,
            artifacts=artifacts or None,
        )
        if out.get("outcome") != "recorded":
            self._park(
                work_key,
                f"review-record:{out.get('reason')}",
                "independent review could not be recorded",
            )
            stages.append(
                {"stage": "review", "outcome": "parked", "reason": out.get("reason")}
            )
            return False
        stages.append(
            {
                "stage": "review",
                "outcome": "recorded",
                "review_id": out.get("review_id"),
            }
        )
        self._log(f"review recorded for {work_key} (verdict {verdict})")
        return True

    def _record_out_of_plan(self, work, attempt_id, head, paths):
        """The out-of-plan files as structured findings (#84): category
        ``scope``, severity ``minor`` — reported to the operator, never
        a block. The id derives from the path, so a replay writes
        nothing twice. The path comes from git, not a reviewer: it is
        bounded and stripped of control characters, never parsed."""
        if not paths:
            return
        rows = []
        for path in paths[: _findings.MAX_FINDINGS]:
            digest = hashlib.sha256(path.encode("utf-8")).hexdigest()
            rows.append(
                {
                    "id": f"oop-{digest[:12]}",
                    "severity": "minor",
                    "category": "scope",
                    "path": _plan._CONTROL_RE.sub("?", path)[: _plan.MAX_PATH_CHARS],
                    "line": None,
                    "evidence": "changed file outside the plan's file list",
                }
            )
        self.store.record_scope_findings(
            work["work_key"],
            generation=work["generation"],
            attempt_id=attempt_id,
            head_sha=head,
            findings=rows,
        )

    def _out_of_plan_paths(self, work, workspace, head):
        """Each file changed at ``head`` that no entry of the live plan
        matches (#109); each is an ``out-of-plan: <path>`` finding. None
        when the flow has no plan stage, the work has no live plan for
        its generation, or the diff cannot be read: the review record
        is then exactly the reviewer's. Reported only, never a hold."""
        if self.effective is None or _plan.PLAN_ROLE not in _config_flow.sequence(
            self.effective
        ):
            return []
        live = self.store.live_plan(work["work_key"], generation=work.get("generation"))
        if live is None or live.get("plan") is None:
            return []
        listing = self._diff_listing(workspace, head)
        if listing is None:
            return []
        try:
            paths = _plan.out_of_plan(listing[0], live.get("files") or ())
        except (TypeError, ValueError):
            return []
        return paths

    def _stage_publish(self, ctx, stages):
        """(c) — publish branch + PR through the serialized broker."""
        work = self.store.get_work(ctx["work_key"])
        ctx["work"] = work
        if not work.get("linked_pr"):
            return self._publish(work, ctx["head"], ctx["branch"], stages)
        stages.append(
            {"stage": "publish", "outcome": "linked", "pr": work["linked_pr"]}
        )
        return True

    def _stage_verify(self, ctx, stages):
        """(d) — verify the linked PR's exact head + checks.

        Race guard: GitHub registers check-runs asynchronously after
        the push — a ``required-check-missing`` seconds after publish
        is CI that has not started yet, not a failure. Verify only
        once every required context has a completed run, any required
        context completed with a disallowed conclusion, or the
        ``check_grace_s`` window since the pr-publish intent elapsed;
        otherwise wait without writing an evidence row (a premature
        ``failed`` row would park the work on a lie).

        A live request (awaiting or approved) that already binds this
        head on verified evidence skips verify() while the required
        check runs on the head still match that evidence (#74): an
        identical observation would only add a row and GitHub reads.
        A required run that changed falls through to verify(), which
        records it and voids the request. Head/base drift reaches the
        request through the recovery reconcile, which marks the
        evidence stale."""
        work_key, head = ctx["work_key"], ctx["head"]
        if self._bound_by_live_request(work_key, head):
            stages.append(
                {
                    "stage": "verify",
                    "status": "verified",
                    "reason": "bound-by-live-request",
                }
            )
            return True
        if not self._checks_ready(work_key, head, stages):
            return False
        ev = self.services.verifier.verify(
            work_key, head, remote=self.remote, effective=self.effective
        )
        status = ev.get("status")
        stages.append({"stage": "verify", "status": status, "reason": ev.get("reason")})
        if status == "verified":
            return True
        if status in _WAIT_STATUSES:
            reason = str(ev.get("reason") or "")
            if status == "blocked" and reason.startswith("pr-not-open"):
                # A closed/merged PR is terminal — park, never wait.
                self._park(
                    work_key,
                    f"verification-failed:{reason}",
                    "the linked PR left the open state",
                )
                return False
            # Pending checks / unreachable remote — wait, never park.
            self._log(
                f"{work_key}: verification {status} ({ev.get('reason')}) — waiting"
            )
            return False
        self._park(
            work_key,
            f"verification-failed:{ev.get('reason')}",
            "the verification gate failed closed",
        )
        return False

    def _stage_preview(self, ctx, stages):
        """(e) — the immutable preview behind the verified head; a
        declared ``provider: none`` contract has nothing to deploy."""
        work_key, head = ctx["work_key"], ctx["head"]
        preview_status = self.services.preview.status(work_key)
        if not schema.preview_required(self.effective):
            stages.append(
                {
                    "stage": "preview",
                    "outcome": "not-applicable",
                    "reason": "provider-none",
                }
            )
        elif not (
            preview_status.get("approval_ready")
            and preview_status.get("head_sha") == head
        ):
            dep = self.services.preview.deploy_preview(work_key, head_sha=head)
            stages.append(
                {
                    "stage": "preview",
                    "outcome": dep.get("outcome"),
                    "reason": dep.get("reason"),
                    "url": dep.get("url"),
                }
            )
            if dep.get("outcome") not in ("verified", "converged"):
                return False
            if dep.get("url"):
                self._log(f"{work_key}: preview {dep['url']}")
        else:
            stages.append(
                {
                    "stage": "preview",
                    "outcome": "verified",
                    "url": preview_status.get("url"),
                }
            )
        return True

    def _stage_approve(self, ctx, stages):
        """(f) — the one-use human approval request."""
        work_key, work = ctx["work_key"], ctx["work"]
        approval_status = self.services.approval.status(work_key)
        live = approval_status.get("live_request")
        if live is None or live["state"] not in ("awaiting", "approved"):
            req = self._request_approval(work_key)
            stages.append(
                {
                    "stage": "approval",
                    "outcome": req.get("outcome"),
                    "request_id": req.get("request_id"),
                }
            )
            if req.get("outcome") not in ("requested", "converged"):
                return False
            self._present_approval(work, req)
            live = self.store.get_approval_request(req["request_id"])
            if live is None:
                return False
        if live["state"] == "awaiting":
            stages.append(
                {
                    "stage": "approval",
                    "outcome": "awaiting",
                    "request_id": live["request_id"],
                }
            )
            smoke_deadline = self._smoke_deadline(work_key)
            if smoke_deadline is not None and self._now() >= smoke_deadline:
                # The smoke evidence has already aged past
                # max_smoke_age — this request can no longer merge, so
                # re-keying it loses nothing, and a verified re-smoke
                # pushes the deadline a full window out (at most once
                # per smoke window). Only an ``awaiting`` request may
                # be re-keyed: an ``approved`` grant is the operator's
                # and is never touched here. Re-observe the deployment:
                # the fresh smoke rewrites the preview digest, this
                # request dies preview-moved, and a fresh one is minted
                # + presented.
                re = self.services.preview.resmoke(work_key)
                stages.append(
                    {
                        "stage": "resmoke",
                        "outcome": re.get("outcome"),
                        "reason": re.get("reason"),
                    }
                )
                if re.get("outcome") == "verified":
                    req = self._request_approval(work_key)
                    stages.append(
                        {
                            "stage": "approval",
                            "outcome": req.get("outcome"),
                            "request_id": req.get("request_id"),
                            "fresh": True,
                        }
                    )
                    if req.get("outcome") in ("requested", "converged"):
                        self._log(
                            f"{work_key}: smoke evidence "
                            f"expiring — re-smoked the preview "
                            f"and requested a fresh approval"
                        )
                        self._present_approval(work, req)
            current = self.store.live_approval_request(work_key)
            if (
                current is not None
                and current["state"] == "awaiting"
                and self._github_review_offered()
            ):
                approved = self._approve_from_reviews(work, current, stages)
                if approved is not None:
                    ctx["live"] = approved
                    return True
            # Every awaiting tick, not only a fresh mint (#86): a crash
            # between the request commit and the send still yields the
            # message — the outbox rows make it once per chat.
            if current is not None and current["state"] == "awaiting":
                self._notify_approval(work, current["request_id"])
            return False
        ctx["live"] = live
        return True

    def _github_review_offered(self):
        """The github-review approval channel (#147) is offered only when
        the manifest enables it and declares a publication identity —
        otherwise no PR review is ever read."""
        return (
            "github-review" in schema.approval_channels(self.effective)
            and schema.publication_identity(self.effective) is not None
        )

    def _approve_from_reviews(self, work, request, stages):
        """Hand each standing approving review on the request's PR to
        the approval service (#147); the first one it accepts approves
        the request. Returns the approved request row, or ``None``.
        Any failure, a GitHub read included, decides nothing this tick:
        it is logged and the request keeps awaiting."""
        work_key = work["work_key"]
        try:
            reviews = self.remote.read_pr_reviews(request["pr_number"])
            for review in _standing_approvals(reviews):
                out = self.services.approval.decide_github_review(
                    request_id=request["request_id"], review=review
                )
                if out.get("outcome") == "approved":
                    stages.append(
                        {
                            "stage": "approval",
                            "outcome": "approved",
                            "channel": "github-review",
                            "request_id": request["request_id"],
                        }
                    )
                    self._log(
                        f"{work_key}: approved by GitHub review "
                        f"{review['id']} from {review['login']}"
                    )
                    return self.store.get_approval_request(request["request_id"])
                if out.get("outcome") == "denied":
                    self._log(
                        f"{work_key}: GitHub review {review['id']} "
                        f"denied {out.get('reason')}"
                    )
        except Exception as exc:
            self._log(
                f"{work_key}: GitHub reviews not read "
                f"({type(exc).__name__}: {_err_tail(exc)})"
            )
        return None

    def _stage_merge(self, ctx, stages):
        """(g) — the guarded merge owner; a smoke-age denial re-smokes
        the deployment and requires a *fresh* approval (F12)."""
        work_key, work = ctx["work_key"], ctx["work"]
        workspace, live = ctx["workspace"], ctx["live"]
        if live is None:
            # The approve stage always runs first in a valid flow; a
            # merge with no approved request is never attempted.
            return False
        out = self.services.merge.merge(work_key, request_id=live["request_id"])
        stages.append(
            {
                "stage": "merge",
                "outcome": out.get("outcome"),
                "reason": out.get("reason"),
                "merge_sha": out.get("merge_sha"),
            }
        )
        if out.get("outcome") == "merged":
            self.services.preview.terminate(work_key, reason="merged")
            if workspace:
                try:
                    self.cleanup.cleanup_workspace(
                        workspace, work=ctx["work"], head=ctx["head"]
                    )
                except Exception:
                    pass  # cleanup best-effort post-merge
            self._log(f"{work_key}: merged {out.get('merge_sha')}")
            return True
        if out.get("outcome") == "denied" and out.get("reason") in _RESMOKE_REASONS:
            # F12: the smoke evidence aged out — re-observe the live
            # deployment (rewrites the preview evidence + voids the
            # bound grant), then mint a fresh request. The merge is
            # never retried under the dead evidence.
            re = self.services.preview.resmoke(work_key)
            stages.append(
                {
                    "stage": "resmoke",
                    "outcome": re.get("outcome"),
                    "reason": re.get("reason"),
                }
            )
            if re.get("outcome") == "verified":
                req = self._request_approval(work_key)
                stages.append(
                    {
                        "stage": "approval",
                        "outcome": req.get("outcome"),
                        "request_id": req.get("request_id"),
                        "fresh": True,
                    }
                )
                if req.get("outcome") in ("requested", "converged"):
                    self._present_approval(work, req)
        elif out.get("outcome") == "denied":
            self._log(f"{work_key}: merge denied {out.get('reason')}")
        elif out.get("outcome") == "parked":
            self._log(f"{work_key}: merge outcome parked — {out.get('reason')}")
        return False

    def _request_approval(self, work_key):
        """``ApprovalService.request_approval`` plus the park message
        when the approval service parked the work itself on open
        blocking findings (#84, #86)."""
        req = self.services.approval.request_approval(work_key)
        if (
            req.get("outcome") == "denied"
            and req.get("reason") == "open-blocking-findings"
        ):
            self._notify_parks([work_key])
        return req

    def _bound_by_live_request(self, work_key, head):
        """Whether a live awaiting/approved approval request binds
        ``head``, the latest evidence is still verified there, and the
        required check runs read now equal the ones it bound. Any
        doubt (unreadable checks, no contract) answers ``False`` so
        verify() runs as before."""
        live = (self.services.approval.status(work_key) or {}).get("live_request")
        if live is None or live.get("state") not in ("awaiting", "approved"):
            return False
        if not head or live.get("head_sha") != head:
            return False
        ev = self.store.latest_evidence(work_key)
        if ev is None or ev.get("status") != "verified" or ev.get("head_sha") != head:
            return False
        contract = contract_from_effective(self.effective)
        if contract is None or ev.get("contract_digest") != contract_digest(contract):
            return False  # verify() records contract-changed
        try:
            runs = self.remote.check_runs(head)
        except RemoteError:
            return False
        try:
            bound = json.loads(ev.get("checks") or "null")
        except ValueError:
            return False
        now = evaluate_checks(runs, contract)["checks"]
        return binding_checks(now) == binding_checks(bound)

    def _checks_ready(self, work_key, head, stages):
        """Whether verify() may run now. Required contexts are the
        contract's; the grace clock starts at the pr-publish intent's
        commit timestamp, never at a poll — restart-safe."""
        contract = contract_from_effective(self.effective)
        contexts = list(contract.contexts) if contract else []
        if not contexts:
            return True  # verify() reports its own gate
        try:
            runs = self.remote.check_runs(head)
        except RemoteError as exc:
            stages.append(
                {"stage": "verify", "status": "waiting", "reason": "remote-unavailable"}
            )
            self._log(
                f"{work_key}: waiting for checks (remote unavailable: {_err_tail(exc)})"
            )
            return False
        by_name = {}
        for run in runs or []:
            if run.get("name"):
                by_name[run["name"]] = run
        registered = sum(1 for c in contexts if c in by_name)
        completed = sum(
            1 for c in contexts if by_name.get(c, {}).get("status") == "completed"
        )
        failed = any(
            by_name[c].get("status") == "completed"
            and by_name[c].get("conclusion") not in contract.conclusions
            for c in contexts
            if c in by_name
        )
        if completed == len(contexts) or failed:
            return True
        committed = None
        for intent in self.store.intent_rows(work_key):
            if intent.get("operation") == OPERATION_PR_PUBLISH:
                ts = _iso_to_epoch(intent.get("created_at"))
                if committed is None or ts < committed:
                    committed = ts
        if committed is not None and self._now() - committed > self.check_grace_s:
            return True  # grace elapsed — verify records it
        stages.append(
            {
                "stage": "verify",
                "status": "waiting",
                "reason": "checks-pending",
                "registered": registered,
                "completed": completed,
            }
        )
        self._log(
            f"{work_key}: waiting for checks "
            f"({registered}/{len(contexts)} registered, "
            f"{completed} completed)"
        )
        return False

    def _publish(self, work, head, branch, stages):
        """branch-publish then pr-publish through the broker — the
        only remote-effect path. Anything but applied/converged leaves
        the durable outcome the broker committed."""
        work_key = work["work_key"]
        repo_id = work["repo_id"]
        ident = self.effective.get("identity") or {}
        full_name = f"{ident.get('owner')}/{ident.get('name')}"
        try:
            actor = (self.remote.actor_identity() or {}).get("login")
        except Exception as exc:
            actor = None
            self._log(
                f"{work_key}: actor identity unreadable "
                f"({type(exc).__name__}: {_err_tail(exc)})"
            )
        if not actor:
            stages.append(
                {"stage": "publish", "outcome": "waiting", "reason": "actor-unresolved"}
            )
            return False
        # The broker's permit check is the manifest's bare-login
        # allowlist — ``github:<login>`` is the *decision* ref shape,
        # not the publication actor ref.
        actor_ref = str(actor)
        base = self.base_branch
        try:
            issue_info = self._issue_info(work.get("issue"))
        except Exception:
            issue_info = None
        title = f"{(issue_info or {}).get('title') or work_key} (#{work.get('issue')})"
        repository = {"repo_id": repo_id, "full_name": full_name}
        out = self.services.broker.publish(
            work_key,
            {
                "operation": OPERATION_BRANCH_PUBLISH,
                "target": branch,
                "base": base,
                "title": title,
                "repository": repository,
                "expected_revision": head,
                "actor_ref": actor_ref,
                "claim_expires_epoch": self._now() + 600,
            },
        )
        stages.append(
            {
                "stage": "publish-branch",
                "outcome": out.get("outcome"),
                "reason": out.get("reason"),
            }
        )
        if out.get("outcome") not in ("applied", "converged"):
            return False
        out = self.services.broker.publish(
            work_key,
            {
                "operation": OPERATION_PR_PUBLISH,
                "target": branch,
                "base": base,
                "title": title,
                "repository": repository,
                "expected_revision": head,
                "actor_ref": actor_ref,
                "claim_expires_epoch": self._now() + 600,
            },
        )
        stages.append(
            {
                "stage": "publish-pr",
                "outcome": out.get("outcome"),
                "reason": out.get("reason"),
            }
        )
        if out.get("outcome") in ("applied", "converged"):
            pr = (self.store.get_work(work_key) or {}).get("linked_pr")
            if pr:
                self._log(f"{work_key}: PR #{pr} published+linked")
            return True
        return False

    def _issue_info(self, issue):
        """The issue's current title for the PR subject — an
        authoritative re-observation, never the stale intake body."""
        source = getattr(self.services.recovery, "issue_source", None)
        if source is None:
            return None
        return source.observe_issue(issue)

    def _smoke_deadline(self, work_key):
        """Epoch when the preview's smoke observation ages out under
        ``endpoint.merge.max_smoke_age_minutes`` — ``None`` while no
        observation exists, so the caller has no deadline to race."""
        observed = (self.services.preview.status(work_key) or {}).get("observed_at")
        if not observed:
            return None
        merge_cfg = (self.effective.get("endpoint") or {}).get("merge") or {}
        max_age_s = (
            float(
                merge_cfg.get(
                    "max_smoke_age_minutes",
                    schema.DEFAULT_ENDPOINT["max_smoke_age_minutes"],
                )
            )
            * 60.0
        )
        return _iso_to_epoch(observed) + max_age_s

    def _present_approval(self, work, req):
        """Render the committed request — the full presentation plus
        the exact approve/reject commands the operator runs. The
        approve-before line names the earlier of the request expiry
        and the smoke-evidence deadline so an operator never approves
        into already-dead evidence."""
        presentation = req.get("presentation") or {}
        self._log(
            presentation.get("text") or f"approval requested: {req['request_id']}"
        )
        expires = presentation.get("expires_epoch")
        if expires is None:
            row = (
                self.store.get_approval_request(req.get("request_id"))
                if req.get("request_id")
                else None
            )
            expires = (row or {}).get("expires_epoch")
        smoke_deadline = self._smoke_deadline(work["work_key"])
        before = min(
            [t for t in (expires, smoke_deadline) if t is not None], default=None
        )
        if before is not None:
            self._log(
                f"  approve before {time.strftime('%H:%M:%S UTC', time.gmtime(before))}"
            )
        self._log(
            f"  approve: python3 -m factory_kit.run approve "
            f"--repo {self.repo} --request {req['request_id']}"
        )
        self._log(
            f"  reject:  python3 -m factory_kit.run reject "
            f"--repo {self.repo} --request {req['request_id']}"
        )
        if self._github_review_offered():
            head = presentation.get("head_sha") or "the verified head"
            self._log(
                f"  or approve the PR on GitHub at head {head} as "
                f"an allowlisted operator"
            )
        self._notify_approval(work, req["request_id"])

    def _notify_approval(self, work, request_id):
        """One ready-to-approve message per allowlisted chat for an
        awaiting request (#86). Skips before any remote read when every
        chat already has its outbox row; every failure is logged and
        never breaks the stage."""
        notifier = getattr(self.services, "notifier", None)
        if notifier is None or not request_id:
            return None
        key = dict(kind="approval-requested", key=request_id, severity="info")
        try:
            if _ntf_format.already_sent(self.store, self.effective, **key):
                return None
            row = self.store.get_approval_request(request_id)
            if row is None or row.get("state") != "awaiting":
                return None
            body = self._approval_body(work, row)
            return _ntf_format.fan_out(
                notifier, self.effective, body=body, work_key=work["work_key"], **key
            )
        except Exception as exc:
            self._log(
                f"{work.get('work_key')}: approval notification "
                f"failed: {type(exc).__name__}: {_err_tail(exc)}"
            )
            return None

    def _approval_body(self, work, row):
        """The approval message from the committed request row."""
        work_key = work["work_key"]
        issue = work.get("issue")
        presentation = self.services.approval._presentation(row, work)
        try:
            title = (self._issue_info(issue) or {}).get("title")
        except Exception:
            title = None
        summary = []
        if title:
            summary.append(f"Resolves #{issue}: {title}")
        records = self.store.attempt_record_rows(work_key)
        workspace = records[-1].get("workspace") if records else None
        if row.get("base_sha") and row.get("head_sha"):
            stat = self._git(
                workspace,
                "diff",
                "--shortstat",
                f"{row['base_sha']}...{row['head_sha']}",
            )
            if stat:
                summary.append(f"Diff: {stat}")
        evidence = self.store.latest_evidence(work_key) or {}
        checks = evidence.get("checks")
        if isinstance(checks, str):
            try:
                checks = json.loads(checks)
            except ValueError:
                checks = None
        checks = binding_checks(checks) if isinstance(checks, list) else []
        review = self.store.latest_review(work_key) or {}
        findings = [
            f for f in presentation.get("findings") or [] if f.get("status") == "open"
        ]
        expires = presentation.get("expires_epoch")
        expires_in = (
            round((float(expires) - self._now()) / 60.0)
            if expires is not None
            else None
        )
        request_id = row["request_id"]
        return _ntf_format.approval_message(
            repository=presentation.get("repository"),
            pr_number=row.get("pr_number"),
            pr_url=row.get("pr_url"),
            pr_title=f"{title} (#{issue})" if title else f"issue #{issue}",
            summary_lines=summary,
            head_sha=row.get("head_sha"),
            checks=checks,
            preview_url=presentation.get("preview_url"),
            review_verdict=review.get("verdict") or "unknown",
            findings=findings,
            expires_iso=presentation.get("expires_iso"),
            expires_in_min=expires_in,
            approve_command=f"python3 -m factory_kit.run approve "
            f"--repo {self.repo} --request {request_id}",
            reject_command=f"python3 -m factory_kit.run reject "
            f"--repo {self.repo} --request {request_id}",
            github_review=self._github_review_offered(),
        )

    def _notify_parks(self, work_keys=None, *, report=None):
        """The one park-notification path (#86): every parked work of
        this repo — whichever service parked it (lane, approval, gates,
        preview, verification, steering, intake, recovery or the driver
        itself) — gets one message per allowlisted chat for its current
        park, carrying the durable reason and the next action. The
        outbox key names the park's durable sequence, so a park already
        sent (by an earlier sweep, a restarted driver or the recovery
        service) is skipped before any message is built, and a later
        re-park is a new message. The full sweep skips a park older than
        :data:`~factory_kit.notifications.format.PARK_NOTICE_WINDOW_S`
        on the injected clock, so allowlisting a chat never pages every
        historical park; ``work_keys`` narrows the sweep to the parks a
        stage just committed, which are fresh by construction and skip
        that check. Returns the work keys it notified; a failure is
        logged (and reported), never raised."""
        notifier = getattr(self.services, "notifier", None)
        if notifier is None or self.effective is None:
            return []
        notified = []
        try:
            repo_id = (self.effective.get("identity") or {}).get("repo_id")
            wanted = set(work_keys) if work_keys is not None else None
            parked = [
                w
                for w in self.store.work_rows()
                if w.get("state") == "parked"
                and (wanted is None or w["work_key"] in wanted)
                and (repo_id is None or w.get("repo_id") == repo_id)
            ]
            if not parked:
                return []
            # One read of the park events per sweep, indexed by work:
            # the latest work_parked event of each.
            latest = {}
            for e in self.store.event_rows("work_parked"):
                wk = e.get("work_key")
                if wk and (wk not in latest or e["seq"] > latest[wk]["seq"]):
                    latest[wk] = e
            now = float(self._now())
        except Exception as exc:
            self._park_notify_failed(None, exc, report)
            return []
        for work in parked:
            work_key = work["work_key"]
            try:
                event = latest.get(work_key)
                queued = self.store.queue_entry(work_key) or {}
                seq = event["seq"] if event else queued.get("enqueued_seq")
                if wanted is None and not self._park_is_recent(
                    work, event, queued, now
                ):
                    continue
                missing = _ntf_format.park_missing_destinations(
                    self.store, self.effective, work_key, seq
                )
                if not missing:
                    continue
                reason, detail = self._park_facts(work, event or {}, queued)
                _ntf_format.push_park(
                    notifier,
                    self.store,
                    self.effective,
                    work_key=work_key,
                    reason=reason,
                    detail=detail,
                    severity="medium",
                    repo=self.repo,
                    park_seq=seq,
                    destinations=missing,
                )
                notified.append(work_key)
            except Exception as exc:
                self._park_notify_failed(work_key, exc, report)
        return notified

    @staticmethod
    def _park_is_recent(work, event, queued, now):
        """Whether the park's durable stamp — its ``work_parked`` event,
        else the queue row's ``enqueued_at``, else the work's
        ``updated_at`` — lies within the notice window of ``now``. An
        absent or unreadable stamp is not recent (fails closed)."""
        stamp = (
            (event or {}).get("ts")
            if event
            else (queued.get("enqueued_at") or work.get("updated_at"))
        )
        return now - _iso_to_epoch(stamp) <= _ntf_format.PARK_NOTICE_WINDOW_S

    @staticmethod
    def _park_facts(work, event, queued):
        """The durable reason and detail of ``work``'s current park:
        its ``work_parked`` event, else the work and queue rows."""
        reason = (
            event.get("reason")
            or work.get("parked_reason")
            or queued.get("reason")
            or "parked"
        )
        detail = event.get("detail")
        if (
            not detail
            and queued.get("state") == "parked"
            and queued.get("reason") == reason
        ):
            detail = queued.get("detail")
        return reason, detail

    def _park_notify_failed(self, work_key, exc, report):
        if report is not None:
            report["errors"].append(
                {
                    "stage": "park-notifications",
                    "work_key": work_key,
                    "error": type(exc).__name__,
                    "detail": _err_tail(exc),
                }
            )
        self._log(
            f"{work_key or 'parks'}: park notification failed: "
            f"{type(exc).__name__}: {_err_tail(exc)}"
        )

    def _park(self, work_key, reason, detail):
        with self.store.transact() as tx:
            tx.set_work_state(work_key, "parked", reason=reason)
            tx.enqueue_work(work_key, tx.next_seq(), state="parked", reason=reason)
            tx.record_event(
                "work_parked", work_key=work_key, reason=reason, detail=detail
            )
        self._log(f"{work_key}: parked — {reason}")
        self._notify_parks([work_key])

    def _git_raw(self, cwd, *argv):
        """``_git`` that keeps the output as it is (an empty diff is
        ``""``, not ``None``); ``None`` only when git cannot answer."""
        if not cwd:
            return None
        try:
            proc = subprocess.run(
                [self.git_bin, "-C", str(cwd), *argv],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout

    def _git(self, cwd, *argv):
        """Read-only worktree probe; ``None`` when it cannot answer —
        callers classify, never guess a head."""
        return _observation.git_read(cwd, *argv, git_bin=self.git_bin)

    # ------------------------------------------------------------------ #
    # status surface
    # ------------------------------------------------------------------ #

    def stage_view(self):
        """The flow view ``run status`` prints — every work grouped by
        stage with age, attempts, last event and the stuck rules
        (:func:`factory_kit.diagnostics.views.stage_view`). Pure: it
        reads durable rows at the driver's clock and writes nothing."""
        return _views.stage_view(
            self.store,
            self.effective,
            now=self._now(),
            check_grace_s=self.check_grace_s,
        )

    def status(self):
        """One block per known work — durable state and local git only."""
        return _observation.work_status(
            self.repo, self.store, self.effective, git=self._git, now=self._now()
        )
