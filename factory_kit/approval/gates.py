#!/usr/bin/env python3
"""Declared flow gate approvals (#99, part 2 of #89).

A gate under ``flow.gates.<id>`` (#98) names the logins that must
approve (``require``) before a stage (``before``) when a change matches
it. :class:`GateService` owns the durable approval track behind that:
it mints the one-use request, decides it from the operator CLI and
spends it once. :meth:`GateService.hold` is what the driver and the
lane call before a gated stage (#100, part 3 of #89).

**A track of its own.** ``ApprovalService.consume_tx``,
``MergeService.merge``, ``evaluate_merge_guard`` and the driver's
approve stage all treat every live ``approval_requests`` row as merge
authority, and ``one_live_approval_per_work`` allows one live merge
request per work. So a gate request lives in ``gate_requests`` and
``gate_decisions`` only, under its own ``gate-`` id: no merge path can
look it up, and approving a gate never writes ``approval_requests``.

**Binding.** A request binds the work key, generation, gate id and the
effective ``policy_digest``, plus one of:

- ``head``: the head SHA and the gate's matched file set
  (:func:`factory_kit.policy.gates.matched_files`), for a gate before a
  stage after ``implement``. A new head whose matched set is the same
  keeps the request; a different set (or one that cannot be proven
  the same, because a listing was incomplete) retires it.
- ``context``: the issue's ``context_fingerprint``, for a gate before
  ``implement`` or an earlier stage, where there is no diff yet. An
  issue edit retires it.

**Plan binding** (#108). A request the lane mints after the plan stage
recorded a plan (the reserved ``plan-approval`` gate of
``flow.stages.plan.approval: operator``, and every declared gate before
``implement``) is ``context``-bound and also binds that plan's
``plan_id``, ``plan_digest`` and binding fingerprint. It stands only
while that plan is the work's live plan: the work's
``context_fingerprint`` is not compared (the kit's own plan comment
bumps the issue revision), and a plan invalidated by an edit or a steer,
or superseded by a newer plan, retires it (in the same commit, by the
store, and here as a lapse). A grant is satisfied, consumed or matched
for the same plan only, so a re-plan always asks again.

A request expires after ``endpoint.merge.approval_expiry_minutes``.

**Lapses** (:data:`~factory_kit.events.schema.GATE_INVALIDATION_REASONS`)
are rechecked at decide, at consume and by :meth:`GateService.sweep`;
:meth:`GateService.recheck` takes a new head's facts.

**Who decides.** Only the operator CLI channel: the verified GitHub
login, through the same identity and permit checks as the merge
approval's operator channel
(:func:`~factory_kit.approval.service.operator_refs`,
:func:`~factory_kit.approval.service.operator_permit`), and then only a
login in the gate's ``require`` list. The merge approval's
``endpoint.merge.approval_channels`` is not consulted: it names the
channels for *merge* decisions, and the operator CLI is the one
channel gates have. Every decision and every denial is a typed
``gate_decided`` event with an enumerated reason; minting is a
``gate_required`` event.
"""

from __future__ import annotations

import hashlib
import json as _json
import time
import uuid

from factory_kit.approval.service import (
    DECISION_VERDICTS,
    _iso,
    operator_permit,
    operator_refs,
)
from factory_kit.config import flow as _flow
from factory_kit.config import schema
from factory_kit.durable.store import _utcnow
from factory_kit.events import schema as _events_schema
from factory_kit.execution.limits import TERMINAL_WORK_STATES
from factory_kit.policy import gates as _gates

__all__ = ["GateService", "GATE_REQUEST_PREFIX", "CONTEXT_BOUND_STAGES",
           "GATE_PARK_REASONS"]

#: Every gate request id starts with this, so an id is never mistaken
#: for a merge request (``apr-``) by a person reading it.
GATE_REQUEST_PREFIX = "gate-"

#: Stages before which there is no diff to bind: a gate before one of
#: them binds the issue's ``context_fingerprint`` instead of a head.
CONTEXT_BOUND_STAGES = ("triage", "plan", "implement")

#: The reasons a gate hold (#100) parks work with, each followed by
#: ``:<gate id>``: the latest request was rejected (``gate-rejected``),
#: lapsed (``gate-lapsed``, then ``:<reason>`` from
#: :data:`~factory_kit.events.schema.GATE_INVALIDATION_REASONS`), or
#: could not be minted or spent (``gate-denied``, then the
#: :meth:`GateService.request_gate` or ``consume_tx`` denial).
GATE_PARK_REASONS = ("gate-rejected", "gate-lapsed", "gate-denied")


def _files_digest(files):
    """SHA-256 over the sorted, de-duplicated matched set; ``None``
    (an unknown set) stays ``None``."""
    if files is None:
        return None
    return hashlib.sha256(_json.dumps(
        sorted(set(files)), separators=(",", ":")).encode()).hexdigest()


def _bound_to(row, plan):
    """Whether gate request ``row`` is bound to ``plan`` (a plan row):
    the same plan id and digest. A request minted with no plan never
    is."""
    return row.get("plan_id") is not None and \
        row.get("plan_id") == plan["plan_id"] and \
        row.get("plan_digest") == plan["plan_digest"]


def _matched(gate, changed_files, listing_complete):
    """The gate's matched files for a head, or ``None`` when the
    collector did not vouch for a complete listing (unknown)."""
    if changed_files is None or listing_complete is not True:
        return None
    return list(_gates.matched_files(gate, changed_files))


class GateService:
    """The durable one-use gate approval boundary (#99).

    - ``store``: :class:`IntakeStore`; every request, decision and
      lapse commits its row and typed event in one transaction.
    - ``registrations``: :class:`RegistrationStore`, for the active
      generation; ``None`` skips that check.
    - ``configs``: ``{repo_id: effective}``; gates, ``require`` and the
      expiry are read from the current effective config, never cached.
    - ``now``: injectable epoch clock.
    - ``alert_sink``: optional operator sink, as for
      :class:`ApprovalService`; the durable alert row commits first.
    """

    def __init__(self, store, registrations, configs, *, now=None,
                 alert_sink=None):
        self.store = store
        self.registrations = registrations
        self.configs = dict(configs)
        self._now = now or time.time
        self._alerts = alert_sink

    # ------------------------------------------------------------------ #
    # minting
    # ------------------------------------------------------------------ #

    def request_gate(self, work_key, gate_id, *, head_sha=None,
                     changed_files=None, listing_complete=False,
                     plan=None):
        """Mint the one-use request for ``gate_id`` on ``work_key``.

        A head-bound gate needs ``head_sha``; ``changed_files`` with
        ``listing_complete=True`` fixes its matched set (otherwise the
        set is unknown, and any later head retires the request). A
        context-bound gate binds the work's ``context_fingerprint``, and
        with ``plan`` (the live plan row, #108) that plan too: a live
        request bound to another plan, or to none, is retired
        (``plan-superseded`` unless it lapsed otherwise) and replaced,
        and a request minted after one for another plan is ``rebound``.

        Outcomes: ``requested`` (row and ``gate_required`` event
        committed), ``converged`` (the live request still holds for
        these facts and is returned, never a second grant) and
        ``denied`` (``unknown-work``, ``unregistered-authority``,
        ``unknown-gate``, ``head-required``, ``context-unknown``,
        ``work-not-active``, ``fenced``, ``stale-generation``: no
        registration record, or its active generation is not the
        work's, ``policy-changed``: the registration has a pending
        policy, ``gate-rejected``: the latest request for this binding
        was rejected, and nothing re-prompts it). A registration denial
        mints nothing: a request it would mint would lapse at once."""
        work = self.store.get_work(work_key)
        if work is None:
            return {"outcome": "denied", "reason": "unknown-work"}
        effective = self.configs.get(work["repo_id"])
        if effective is None:
            return {"outcome": "denied",
                    "reason": "unregistered-authority"}
        gate = self._gate(effective, gate_id)
        if gate is None:
            return {"outcome": "denied", "reason": "unknown-gate"}
        before = gate["before"]
        binding = "context" if before in CONTEXT_BOUND_STAGES else "head"
        matched = None
        if binding == "head":
            if not head_sha:
                return {"outcome": "denied", "reason": "head-required"}
            matched = _matched(gate, changed_files, listing_complete)
        merge = (effective.get("endpoint") or {}).get("merge") or {}
        expiry_minutes = float(merge.get(
            "approval_expiry_minutes",
            schema.DEFAULT_ENDPOINT["approval_expiry_minutes"]))
        policy = schema.policy_digest(effective)
        now = self._now()
        request_id = f"{GATE_REQUEST_PREFIX}{uuid.uuid4().hex[:12]}"
        head = {"head_sha": head_sha, "changed_files": changed_files,
                "listing_complete": listing_complete}

        with self.store.transact() as tx:
            work = tx.get_work(work_key)
            if work is None:
                return {"outcome": "denied", "reason": "unknown-work"}
            fence = tx.fence_state(work_key)
            if fence is not None and fence["fenced"]:
                return {"outcome": "denied", "reason": "fenced"}
            if work.get("state") in TERMINAL_WORK_STATES:
                return {"outcome": "denied", "reason": "work-not-active"}
            if self.registrations is not None:
                record = self.registrations.get(work["repo_id"])
                if record is None or record.get("active_generation") \
                        != work["generation"]:
                    return {"outcome": "denied",
                            "reason": "stale-generation"}
                if record.get("pending_policy"):
                    return {"outcome": "denied",
                            "reason": "policy-changed"}
            context = work.get("context_fingerprint")
            if binding == "context" and not context:
                return {"outcome": "denied", "reason": "context-unknown"}
            reason = "gate-applies"
            live = tx.live_gate_request(work_key, gate_id)
            if live is not None:
                lapse = self._lapse_reason(tx, live, work, effective, now,
                                           head=head)
                if lapse is None and plan is not None and \
                        not _bound_to(live, plan):
                    lapse = "plan-superseded"
                if lapse is None:
                    return {"outcome": "converged",
                            "request_id": live["request_id"],
                            "work_key": work_key, "gate_id": gate_id,
                            "request": live}
                tx.invalidate_gate_tx(
                    live, lapse,
                    state="expired" if lapse == "expired" else
                    "invalidated")
                reason = "rebound"
            else:
                rows = tx.gate_request_rows(work_key, gate_id)
                last = rows[-1] if rows else None
                if last is not None and last["state"] == "rejected" and \
                        self._same_binding(last, policy, head_sha,
                                           _files_digest(matched),
                                           context, plan=plan):
                    return {"outcome": "denied", "reason": "gate-rejected",
                            "request_id": last["request_id"]}
                if plan is not None and last is not None and \
                        not _bound_to(last, plan):
                    reason = "rebound"
            tx.insert_gate_request(
                request_id, work_key=work_key,
                generation=work["generation"],
                authority_key=work.get("authority_key"),
                repo_id=work.get("repo_id"), gate_id=gate_id,
                before_stage=before, binding=binding,
                policy_digest=policy,
                head_sha=head_sha if binding == "head" else None,
                matched_files=matched,
                matched_digest=_files_digest(matched),
                context_fingerprint=context if binding == "context"
                else None,
                issued_at=_utcnow(),
                expires_epoch=now + expiry_minutes * 60.0,
                reason=reason,
                plan_id=plan["plan_id"] if plan is not None else None,
                plan_digest=plan["plan_digest"] if plan is not None
                else None,
                plan_binding_fingerprint=plan["binding_fingerprint"]
                if plan is not None else None)
        row = self.store.get_gate_request(request_id)
        return {"outcome": "requested", "request_id": request_id,
                "work_key": work_key, "gate_id": gate_id,
                "reason": reason, "request": row,
                "expires_iso": _iso(row["expires_epoch"])}

    # ------------------------------------------------------------------ #
    # deciding — the operator CLI channel
    # ------------------------------------------------------------------ #

    def decide_operator(self, *, request_id, github_login,
                        verified_login, verdict, host=None,
                        received_at=None, detail=None):
        """Commit one typed decision on a gate request from the operator
        CLI.

        Denials, in order: ``no-chat``/``no-actor`` (the channel refs),
        ``unknown-verdict``, ``unknown-request`` (only a ``gate_requests``
        id resolves — a merge request id is unknown here),
        ``work-missing``, ``forged-actor``/``not-authorized`` (the
        shared operator permit), ``replayed``/``state-*`` (the request
        is no longer awaiting), a lapse (the request dies in the same
        commit), then ``not-required-approver`` (a login outside the
        gate's ``require``). ``detail`` (the operator's rejection
        text) is kept on the decision row only, never on an event."""
        received = received_at or _utcnow()
        decided_at = _utcnow()
        now = self._now()
        decision_id = f"gdec-{uuid.uuid4().hex[:12]}"
        refs = operator_refs(github_login, host)
        actor, chat, login = refs["actor"], refs["chat"], refs["login"]
        ctx = {"decision_id": decision_id, "actor": actor or "-",
               "chat": chat or "-", "verdict": verdict,
               "received": received, "decided_at": decided_at,
               "detail": detail}

        with self.store.transact() as tx:
            # Resolved first, so even a channel denial on a real request
            # carries its work key and joins the repo's history.
            req = tx.get_gate_request(request_id) if request_id else None
            if refs["reason"] is not None:
                return self._deny_tx(tx, ctx, req, refs["reason"],
                                     presented=request_id)
            if verdict not in DECISION_VERDICTS:
                return self._deny_tx(tx, ctx, req, "unknown-verdict",
                                     presented=request_id)
            if req is None:
                return self._deny_tx(tx, ctx, None, "unknown-request",
                                     presented=request_id)
            work = tx.get_work(req["work_key"])
            if work is None:
                tx.invalidate_gate_tx(req, "work-missing")
                return self._deny_tx(tx, ctx, req, "work-missing")
            effective = self.configs.get(work["repo_id"])
            denied = operator_permit(effective, login, verified_login)
            if denied is not None:
                return self._deny_tx(tx, ctx, req, denied)
            state = req["state"]
            if state in ("approved", "consumed"):
                return self._deny_tx(tx, ctx, req, "replayed")
            if state != "awaiting":
                return self._deny_tx(tx, ctx, req, f"state-{state}")
            lapse = self._lapse_reason(tx, req, work, effective, now)
            if lapse is not None:
                tx.invalidate_gate_tx(
                    req, lapse,
                    state="expired" if lapse == "expired" else
                    "invalidated")
                return self._deny_tx(tx, ctx, req, lapse)
            gate = self._gate(effective, req["gate_id"]) or {}
            required = {str(r).lower() for r in gate.get("require") or ()}
            if login.lower() not in required:
                return self._deny_tx(tx, ctx, req,
                                     "not-required-approver")
            new_state = "approved" if verdict == "approve" else "rejected"
            if not tx.transition_gate_request(
                    req["request_id"], expect=("awaiting",),
                    state=new_state, decision_id=decision_id,
                    actor_ref=actor):
                return self._deny_tx(tx, ctx, req, "replayed")
            reason = "approved-by-actor" if verdict == "approve" \
                else "rejected-by-actor"
            tx.insert_gate_decision(
                decision_id, request_id=req["request_id"],
                work_key=req["work_key"], gate_id=req["gate_id"],
                actor_ref=actor, chat_ref=chat, verdict=verdict,
                outcome=new_state, reason=reason,
                state="accepted" if verdict == "approve" else "recorded",
                received_at=received, decided_at=decided_at,
                detail=detail)
            return {"outcome": new_state, "reason": reason,
                    "request_id": req["request_id"],
                    "decision_id": decision_id,
                    "work_key": req["work_key"],
                    "gate_id": req["gate_id"],
                    "expires_epoch": req["expires_epoch"],
                    "expires_iso": _iso(req["expires_epoch"])}

    def _deny_tx(self, tx, ctx, req, reason, *, presented=None):
        """Persist one denied gate decision attempt and its event."""
        tx.insert_gate_decision(
            ctx["decision_id"],
            request_id=req["request_id"] if req else (presented or "-"),
            work_key=req["work_key"] if req else None,
            gate_id=req["gate_id"] if req else None,
            actor_ref=ctx["actor"], chat_ref=ctx["chat"],
            verdict=ctx["verdict"]
            if ctx["verdict"] in DECISION_VERDICTS else None,
            outcome="denied", reason=reason, state="recorded",
            received_at=ctx["received"], decided_at=ctx["decided_at"],
            detail=ctx["detail"])
        return {"outcome": "denied", "reason": reason,
                "decision_id": ctx["decision_id"],
                "request_id": req["request_id"] if req else presented}

    # ------------------------------------------------------------------ #
    # one-use consumption
    # ------------------------------------------------------------------ #

    def consume(self, request_id, **head):
        """:meth:`consume_tx` in its own commit."""
        with self.store.transact() as tx:
            return self.consume_tx(tx, request_id, **head)

    def consume_tx(self, tx, request_id, *, head_sha=None,
                   changed_files=None, listing_complete=False,
                   now_epoch=None):
        """Spend an approved gate grant once, inside the caller's
        commit: ``approved`` → ``consumed`` under a conditional update,
        so a second consume is refused (``replayed``). Every lapse is
        rechecked first. A head-bound grant needs the current head's
        facts (``head_sha``, plus ``changed_files`` with
        ``listing_complete``), so a changed matched set is caught here
        too: without ``head_sha`` it is refused (``head-required``)
        and left approved, never spent unchecked."""
        req = tx.get_gate_request(request_id)
        if req is None:
            return {"outcome": "denied", "reason": "unknown-request"}
        if req["state"] == "consumed":
            return {"outcome": "denied", "reason": "replayed",
                    "consumed_seq": req.get("consumed_seq")}
        if req["state"] != "approved":
            return {"outcome": "denied",
                    "reason": f"state-{req['state']}"}
        if req["binding"] == "head" and not head_sha:
            return {"outcome": "denied", "reason": "head-required"}
        now = self._now() if now_epoch is None else now_epoch
        work = tx.get_work(req["work_key"])
        effective = self.configs.get(work["repo_id"]) if work else None
        lapse = self._lapse_reason(
            tx, req, work, effective, now,
            head={"head_sha": head_sha, "changed_files": changed_files,
                  "listing_complete": listing_complete})
        if lapse is not None:
            tx.invalidate_gate_tx(
                req, lapse,
                state="expired" if lapse == "expired" else "invalidated")
            return {"outcome": "denied", "reason": lapse}
        seq = tx.next_seq()
        if not tx.transition_gate_request(
                request_id, expect=("approved",), state="consumed",
                consumed_seq=seq):
            return {"outcome": "denied", "reason": "replayed"}
        if req.get("decision_id"):
            tx.set_gate_decision_state(req["decision_id"], "consumed")
        return {"outcome": "consumed", "request_id": request_id,
                "decision_id": req.get("decision_id"),
                "consumed_seq": seq, "work_key": req["work_key"],
                "gate_id": req["gate_id"], "binding": req["binding"],
                "head_sha": req["head_sha"],
                "context_fingerprint": req["context_fingerprint"],
                "actor_ref": req["actor_ref"]}

    # ------------------------------------------------------------------ #
    # holding work before a stage (#100)
    # ------------------------------------------------------------------ #

    def hold(self, work_key, stages, *, facts=None, answers=None,
             head_sha=None, changed_files=None, listing_complete=False,
             plan=None):
        """Whether ``work_key`` may start the next of ``stages`` (#100).

        ``stages`` names the stages about to start: the lane passes
        ``triage``, ``plan`` and ``implement`` at dispatch and
        ``review`` at the session boundary, the driver one stage at a
        time. The declared gates before any of them are evaluated with
        :func:`factory_kit.policy.gates.required_gates` over ``facts``
        (a :class:`~factory_kit.policy.gates.GateFacts`; ``None`` is every
        fact unknown, so every matcher matches) and the classifier
        ``answers`` (none: every ``when:`` gate applies). Each applying
        gate, in id order, is one of:

        - satisfied — its latest request was consumed under the binding
          it would mint now (same policy, and same context, or same head
          or matched set). A spent grant is never re-prompted, so the
          driver can walk the same stage on every pass;
        - approved — the live request is approved, and is spent below;
        - waiting — the live request awaits a decision, or one is minted
          through :meth:`request_gate`. A live request is reused
          (``converged``), so a repeat hold mints nothing and records no
          second ``gate_required`` event;
        - a park — the live or latest request lapsed
          (``gate-lapsed:<id>:<reason>``, the live one retired here) or
          was rejected (``gate-rejected:<id>``), or minting was denied
          (``gate-denied:<id>:<reason>``).

        A gate with a live request applies whatever ``facts`` and
        ``answers`` say now: evaluation only adds gates.

        ``plan`` (the work's live plan row, #108) is given by the lane's
        hold after the plan stage: every request is then minted bound
        to it, and a request bound to another plan, or to none, counts
        for nothing here: it is neither spent, satisfied nor parked on,
        and :meth:`request_gate` replaces it with one for this plan.

        Outcomes: ``clear`` (nothing applies, or every applying gate is
        satisfied: approved grants are consumed here, in one commit),
        ``held`` (a gate waits; nothing is consumed while one waits;
        ``stage`` is the earliest waiting gate's ``before`` in flow
        order), ``parked`` (with ``reason``) and ``refused`` (the work
        row is missing). This method writes gate rows only; the caller
        moves the work and its queue row."""
        result = {"outcome": "clear", "applying": [], "waiting": [],
                  "consumed": [], "satisfied": [], "stage": None,
                  "reason": None}
        work = self.store.get_work(work_key)
        if work is None:
            return dict(result, outcome="refused", reason="unknown-work")
        effective = self.configs.get(work["repo_id"])
        declared = _flow.gates_of(effective) \
            if effective is not None else {}
        wanted = tuple(stages)
        gates = {gate_id: gate for gate_id, gate in declared.items()
                 if gate.get("before") in wanted}
        if not gates:
            return result
        if facts is None:
            facts = _gates.GateFacts()
        applying = set(_gates.required_gates(gates, facts,
                                             answers or {}))
        # Add-only across passes: a gate with a live request stays
        # applied until that request is decided or lapses, so a later
        # classifier "no" or a changed fact never lets the stage start
        # past an undecided request.
        applying.update(gate_id for gate_id in gates
                        if self.store.live_gate_request(work_key, gate_id)
                        is not None)
        applying = tuple(sorted(applying))
        result["applying"] = list(applying)
        if not applying:
            return result
        policy = schema.policy_digest(effective)
        head = {"head_sha": head_sha, "changed_files": changed_files,
                "listing_complete": listing_complete}
        approved = []
        for gate_id in applying:
            gate = gates[gate_id]
            live = self.store.live_gate_request(work_key, gate_id)
            if plan is not None and live is not None and \
                    not _bound_to(live, plan):
                live = None             # request_gate rebinds it
            if live is not None:
                lapse = self._retire_if_lapsed(live, head)
                if lapse is not None:
                    return dict(result, outcome="parked",
                                reason=f"gate-lapsed:{gate_id}:{lapse}")
            if live is not None and live["state"] == "approved":
                approved.append(live)
                continue
            if live is None:
                rows = self.store.gate_request_rows(work_key, gate_id)
                last = rows[-1] if rows else None
                if plan is not None and last is not None and \
                        not _bound_to(last, plan):
                    last = None         # another plan's says nothing
                if last is not None and last["state"] == "consumed" and \
                        self._same_binding(
                            last, policy, head_sha,
                            _files_digest(_matched(
                                gate, changed_files, listing_complete)),
                            work.get("context_fingerprint"), plan=plan):
                    result["satisfied"].append(gate_id)
                    continue
                if last is not None and \
                        last["state"] in ("expired", "invalidated"):
                    return dict(result, outcome="parked",
                                reason=f"gate-lapsed:{gate_id}:"
                                       f"{last.get('reason')}")
            out = self.request_gate(work_key, gate_id, plan=plan, **head)
            if out["outcome"] in ("requested", "converged"):
                result["waiting"].append(
                    {"gate_id": gate_id, "request_id": out["request_id"],
                     "before": gate["before"],
                     "minted": out["outcome"] == "requested"})
            elif out.get("reason") == "gate-rejected":
                return dict(result, outcome="parked",
                            reason=f"gate-rejected:{gate_id}")
            else:
                return dict(result, outcome="parked",
                            reason=f"gate-denied:{gate_id}:"
                                   f"{out.get('reason')}")
        if result["waiting"]:
            order = list(_flow.flow_of(effective).get("order") or ())
            befores = [w["before"] for w in result["waiting"]]
            befores.sort(key=lambda s: order.index(s)
                         if s in order else len(order))
            return dict(result, outcome="held", stage=befores[0])
        if approved:
            with self.store.transact() as tx:
                for req in approved:
                    out = self.consume_tx(tx, req["request_id"], **head)
                    if out["outcome"] == "consumed":
                        result["consumed"].append(req["request_id"])
                        continue
                    reason = out.get("reason")
                    prefix = "gate-lapsed" if reason in \
                        _events_schema.GATE_INVALIDATION_REASONS \
                        else "gate-denied"
                    return dict(result, outcome="parked",
                                reason=f"{prefix}:{req['gate_id']}:"
                                       f"{reason}")
        return result

    def _retire_if_lapsed(self, req, head):
        """Retire a live request whose binding no longer stands, with
        its enumerated reason, and return the reason (else ``None``).
        A hold parks on it, as on a swept lapse, instead of minting a
        replacement the way :meth:`request_gate` rebinds."""
        now = self._now()
        with self.store.transact() as tx:
            fresh = tx.get_gate_request(req["request_id"])
            if fresh is None or fresh["state"] not in tx.GATE_LIVE_STATES:
                return None
            work = tx.get_work(fresh["work_key"])
            effective = self.configs.get(work["repo_id"]) if work else None
            lapse = self._lapse_reason(tx, fresh, work, effective, now,
                                       head=head)
            if lapse is not None:
                tx.invalidate_gate_tx(
                    fresh, lapse,
                    state="expired" if lapse == "expired" else
                    "invalidated")
        return lapse

    # ------------------------------------------------------------------ #
    # lapses — recheck and sweep
    # ------------------------------------------------------------------ #

    def recheck(self, work_key, *, head_sha=None, changed_files=None,
                listing_complete=False):
        """Recheck every live gate request of ``work_key``, with a new
        head's facts when given, and retire each that lapsed. Returns
        ``{"invalidated": [{request_id, gate_id, reason}], "kept": [...]}``."""
        now = self._now()
        head = {"head_sha": head_sha, "changed_files": changed_files,
                "listing_complete": listing_complete}
        report = {"invalidated": [], "kept": []}
        with self.store.transact() as tx:
            work = tx.get_work(work_key)
            effective = self.configs.get(work["repo_id"]) if work else None
            for req in tx.live_gate_requests(work_key):
                lapse = self._lapse_reason(tx, req, work, effective, now,
                                           head=head)
                if lapse is None:
                    report["kept"].append(req["request_id"])
                    continue
                tx.invalidate_gate_tx(
                    req, lapse,
                    state="expired" if lapse == "expired" else
                    "invalidated")
                report["invalidated"].append(
                    {"request_id": req["request_id"],
                     "gate_id": req["gate_id"], "reason": lapse})
        for hit in report["invalidated"]:
            self._alert("gate-invalidated", work_key, "medium",
                        f"{hit['request_id']}: {hit['reason']}")
        return report

    def sweep(self):
        """Recheck every live gate request (no head facts: expiry,
        policy, issue edits and the work's own state). Each retirement
        commits on its own, so one bad row never wedges the pass."""
        now = self._now()
        report = {"expired": [], "invalidated": [], "kept": [],
                  "errors": []}
        for req in self.store.live_gate_requests():
            try:
                with self.store.transact() as tx:
                    fresh = tx.get_gate_request(req["request_id"])
                    if fresh is None or \
                            fresh["state"] not in tx.GATE_LIVE_STATES:
                        continue
                    work = tx.get_work(fresh["work_key"])
                    effective = self.configs.get(work["repo_id"]) \
                        if work else None
                    lapse = self._lapse_reason(tx, fresh, work,
                                               effective, now)
                    if lapse is None:
                        report["kept"].append(fresh["request_id"])
                        continue
                    tx.invalidate_gate_tx(
                        fresh, lapse,
                        state="expired" if lapse == "expired" else
                        "invalidated")
                    hit = {"request_id": fresh["request_id"],
                           "work_key": fresh["work_key"],
                           "gate_id": fresh["gate_id"], "reason": lapse}
                    report["expired" if lapse == "expired"
                           else "invalidated"].append(hit)
            except Exception as exc:          # surfaced, never dropped
                report["errors"].append(
                    {"request_id": req["request_id"],
                     "error": type(exc).__name__})
        for hit in report["invalidated"] + report["expired"]:
            self._alert("gate-invalidated", hit["work_key"], "medium",
                        f"{hit['request_id']}: {hit['reason']}")
        return report

    def _lapse_reason(self, tx, req, work, effective, now, *, head=None):
        """The first reason the request no longer stands, or ``None``.
        ``head`` (``head_sha``, ``changed_files``, ``listing_complete``)
        is a new head's facts; without a head SHA the matched set is
        not rechecked."""
        if now > float(req["expires_epoch"]):
            return "expired"
        if work is None:
            return "work-missing"
        fence = tx.fence_state(req["work_key"])
        if fence is not None and fence["fenced"]:
            return "fenced"
        if work.get("state") in TERMINAL_WORK_STATES:
            return "work-terminal"
        if work.get("generation") != req["generation"]:
            return "stale-generation"
        if self.registrations is not None:
            record = self.registrations.get(work["repo_id"])
            if record is None or \
                    record.get("active_generation") != work["generation"]:
                return "stale-generation"
            if record.get("pending_policy"):
                return "policy-changed"
        if effective is None or \
                schema.policy_digest(effective) != req["policy_digest"]:
            return "policy-changed"
        gate = self._gate(effective, req["gate_id"])
        if gate is None:
            return "policy-changed"
        if req.get("plan_id") is not None:
            return self._plan_lapse(tx, req, work)
        if req["binding"] == "context":
            if work.get("context_fingerprint") != \
                    req["context_fingerprint"]:
                return "issue-edited"
            return None
        head_sha = (head or {}).get("head_sha")
        if head_sha and head_sha != req["head_sha"]:
            now_digest = _files_digest(_matched(
                gate, head.get("changed_files"),
                head.get("listing_complete")))
            if now_digest is None or req["matched_digest"] is None or \
                    now_digest != req["matched_digest"]:
                return "matched-files-changed"
        return None

    # ------------------------------------------------------------------ #
    # status
    # ------------------------------------------------------------------ #

    def status(self, work_key):
        """Each gate's position for ``work_key``: its live (or latest)
        request, its decisions and whether an unexpired approved grant
        exists. ``merge_authorized`` is always ``False``: a gate grant
        never authorizes a merge."""
        now = self._now()
        gates = {}
        for row in self.store.gate_request_rows(work_key):
            gates.setdefault(row["gate_id"], []).append(row)
        out = {}
        for gate_id, rows in gates.items():
            live = next((r for r in reversed(rows)
                         if r["state"] in self.store.GATE_LIVE_STATES),
                        None)
            last = live or rows[-1]
            out[gate_id] = {
                "state": last["state"],
                "request_id": last["request_id"],
                "live_request": live,
                "approved": bool(
                    live is not None and live["state"] == "approved" and
                    now <= float(live["expires_epoch"])),
                "decisions": self.store.gate_decision_rows(
                    request_id=last["request_id"]),
            }
        return {"work_key": work_key, "gates": out,
                "merge_authorized": False}

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #

    @staticmethod
    def _plan_lapse(tx, req, work):
        """A plan-bound request (#108) stands while its plan is the
        work's live plan; otherwise the reason that plan stopped being
        live: the edit or steer that invalidated it, else
        ``plan-superseded``."""
        live = tx.live_plan(req["work_key"], generation=work["generation"])
        if live is not None and _bound_to(req, live):
            return None
        old = tx.get_plan(req["plan_id"])
        if old is not None and old["state"] == "invalidated" and \
                old.get("reason") in \
                _events_schema.GATE_INVALIDATION_REASONS:
            return old["reason"]
        return "plan-superseded"

    @staticmethod
    def _gate(effective, gate_id):
        return _flow.gates_of(effective).get(gate_id)

    @staticmethod
    def _same_binding(row, policy, head_sha, matched_digest, context,
                      plan=None):
        if row["policy_digest"] != policy:
            return False
        if plan is not None:
            return _bound_to(row, plan)
        if row["binding"] == "context":
            return row["context_fingerprint"] == context
        if row["head_sha"] == head_sha:
            return True
        return matched_digest is not None and \
            row["matched_digest"] == matched_digest

    def _alert(self, kind, identity, severity, detail=None):
        """Persist the deduplicated alert row, then best-effort push."""
        result = self.store.emit_alert(kind, identity, severity, detail)
        sink = self._alerts
        try:
            payload = {"kind": kind, "identity": identity,
                       "severity": severity, "detail": detail,
                       "outcome": result["outcome"]}
            if callable(sink):
                sink(payload)
            elif sink is not None:
                sink.append(payload)
        except Exception:
            pass            # the durable row is already committed
        return result
