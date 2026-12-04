#!/usr/bin/env python3
"""The operator's per-task flow override (issue #92, epic #87).

Sometimes the operator wants one task to run outside the declared flow:
skip triage for an issue they wrote themselves, or skip the plan stage
for a throwaway prototype. Editing ``.factory-kit.yml`` would change the
flow for every task, so the run CLI grants a narrow, per-task override::

    python3 -m factory_kit.run override --repo /path --issue N \\
        --skip triage[,plan] --reason prototype|operator-authored|re-run \\
        [--actor LOGIN]

The rules, each enforced here:

- **Narrow scope.** Only the optional agent stages (``triage``,
  ``plan``) can be skipped — the stages a declared transition may
  already skip. Opt-in authorization, ``implement``, ``review``
  (independent review stays mandatory), ``verify``, ``approve``,
  ``merge``, every other kit stage and every declared gate are
  refused by name (:func:`skip_refusal`). An optional stage a gate
  holds work before is refused too (``gated-stage``), and so is
  ``plan`` when a gate before ``implement`` reads the plan: the
  reserved ``plan-approval`` gate or a diff matcher. Other gates
  before ``implement`` keep holding plan-skipped work at dispatch.
- **Same authorization as opt-in.** The actor is the credential's
  verified login and must pass
  :func:`factory_kit.approval.service.operator_permit` — the rule
  ``approve``, ``reject`` and ``retry`` apply: on
  ``authorization.github_actors`` and authorized by
  :func:`factory_kit.config.schema.is_execution_authorized`. An
  ``--actor`` other than the verified login is ``forged-actor``.
- **Bound and one-use.** An override binds the work key, its generation
  and the issue's ``context_fingerprint`` at grant time
  (:func:`applicable_override` re-checks all three at every read, and
  re-checks the stage against the current config). An issue edit (a new
  fingerprint on pending work, ``reevaluation_required`` on active work)
  or a new generation (a new work key) voids it, and the skipped stage
  runs again. When the first implementation attempt
  starts the override is ``consumed`` (:func:`consume`): it keeps
  covering its own binding, so a re-dispatch of the same work never
  runs a plan mid-flight, but it can never be granted again for that
  work.
- **Logged.** Each request is a typed event —
  ``flow_override_recorded`` or ``flow_override_denied`` — with the
  actor reference, the stages and enumerated reasons only, recorded
  under the issue's latest work row so it rides that repo's history
  export and delete. A request for an issue with no work row at all is
  refused unrecorded: an unscoped event would survive the history
  delete. ``run status`` shows the override per item.
- **Never agent-initiated.** Only :func:`request_override` writes an
  override row, and only the ``run override`` CLI calls it. Worker
  result metadata, issue bodies, comments, labels and Telegram messages
  have no path here; nothing reads a skip request from them.

While the operator and the factory share one GitHub login (#70), the
verified login proves operator presence only as far as the local ``gh``
authentication does: anyone who can run the CLI under that credential
can grant an override.
"""

from __future__ import annotations

from factory_kit.config import flow as _config_flow
from factory_kit.events import schema as _events
from factory_kit.policy import gates as _policy_gates

__all__ = [
    "OVERRIDE_REASONS",
    "OVERRIDE_STAGES",
    "applicable_override",
    "consume",
    "parse_skip",
    "request_override",
    "skip_refusal",
    "skips",
    "status_block",
]

#: The only stages an override may skip.
OVERRIDE_STAGES = _events.FLOW_OVERRIDE_STAGES

#: The enumerated reasons an operator gives.
OVERRIDE_REASONS = _events.FLOW_OVERRIDE_REASONS

#: Work states an override may be granted for.
_LIVE = ("pending", "active")


def parse_skip(text):
    """``--skip triage,plan`` → ``["triage", "plan"]`` (order kept,
    duplicates and empty items dropped). Raises :class:`ValueError` on
    an empty list."""
    out = []
    for part in str(text or "").split(","):
        name = part.strip()
        if name and name not in out:
            out.append(name)
    if not out:
        raise ValueError("--skip needs at least one stage name")
    return out


def skip_refusal(effective, stage):
    """``None`` when one task may skip ``stage`` under ``effective``,
    else the named refusal (a :data:`FLOW_OVERRIDE_DENIALS` value):

    - ``mandatory-stage`` — any stage but ``triage`` and ``plan``
      (``implement``, ``review``, ``verify``, ``approve``,
      ``merge`` and the other kit stages);
    - ``gate-not-skippable`` — the id of a declared gate, or the
      reserved ``plan-approval`` gate;
    - ``unknown-stage`` — anything else (``opt-in`` included);
    - ``stage-not-enabled`` — an optional stage this flow does not run;
    - ``gated-stage`` — a gate holds work before the stage, or, for
      ``plan``, a gate before ``implement`` reads the plan (the
      plan-approval gate or a diff matcher)."""
    gates = _config_flow.gates_of(effective) if effective else {}
    if stage not in OVERRIDE_STAGES:
        if stage in _config_flow.STAGES:
            return "mandatory-stage"
        if stage in gates or stage == _config_flow.PLAN_APPROVAL_GATE:
            return "gate-not-skippable"
        return "unknown-stage"
    if effective is None or stage not in _config_flow.sequence(effective):
        return "stage-not-enabled"
    for gate_id, gate in gates.items():
        before = gate.get("before")
        if before == stage:
            return "gated-stage"
        if stage == "plan" and before == "implement" and (
                gate_id == _config_flow.PLAN_APPROVAL_GATE or
                any(gate.get(key) for key in _policy_gates.DIFF_MATCHERS)):
            return "gated-stage"
    return None


def applicable_override(store, effective, work_key):
    """The override that covers ``work_key`` now, or ``None``.

    Re-checked at every read: the work exists, the override's
    generation and ``context_fingerprint`` equal the work row's current
    ones (a missing fingerprint never matches), and only the stages the
    current config still lets a task skip are returned — a config change
    that gates a stage takes it back."""
    if store is None or work_key is None:
        return None
    row = store.live_flow_override(work_key)
    if row is None:
        return None
    work = store.get_work(work_key)
    if work is None or work.get("generation") != row["generation"]:
        return None
    current = work.get("context_fingerprint")
    if not current or current != row["context_fingerprint"]:
        return None
    # An edit of active work leaves its fingerprint and flags the row
    # instead (IntakeService._converge): the binding is stale.
    if work.get("reevaluation_required"):
        return None
    stages = [s for s in row["stages"]
              if skip_refusal(effective, s) is None]
    if not stages:
        return None
    return dict(row, stages=stages)


def skips(store, effective, work_key, stage):
    """Whether an applicable override skips ``stage`` for the work."""
    row = applicable_override(store, effective, work_key)
    return row is not None and stage in row["stages"]


def status_block(store, effective, work_key):
    """The work's applicable override for ``run status`` (#92), or
    ``None``: its id, the stages it skips, the enumerated reason, the
    actor reference and whether it is still ``active`` or ``consumed``.
    A voided override (issue edited, new generation) shows nothing."""
    row = applicable_override(store, effective, work_key)
    if row is None:
        return None
    return {"override_id": row["override_id"],
            "skipped_stages": list(row["stages"]),
            "override_reason": row["reason"],
            "actor_ref": row["actor_ref"],
            "state": row["state"]}


def consume(store, effective, work_key):
    """Mark the work's applicable override ``consumed`` — called as its
    first implementation attempt starts, when the skipped stages are
    passed — and record ``flow_override_consumed`` once. Returns the
    override id consumed by this call, else ``None``."""
    row = applicable_override(store, effective, work_key)
    if row is None or row["state"] != "active":
        return None
    if not store.consume_flow_override(row["override_id"]):
        return None
    store.record_typed_event(
        "flow_override_consumed", work_key=work_key,
        properties={"issue": row["issue"],
                    "override_id": row["override_id"],
                    "skipped_stages": list(row["stages"])})
    return row["override_id"]


def _latest_work(store, registrations, repo_id, issue):
    reg = registrations.get(repo_id) if registrations is not None else None
    if reg is None or not reg.get("authority_key"):
        return reg, None
    rows = [w for w in store.work_rows()
            if w["authority_key"] == reg["authority_key"]
            and w["issue"] == int(issue)]
    if not rows:
        return reg, None
    return reg, max(rows, key=lambda w: w["generation"])


def request_override(store, registrations, effective, repo_id, issue, *,
                     skip, reason, login, verified_login):
    """Grant or refuse an operator's flow override for one issue's work.

    ``skip`` is the list of requested stage names, ``reason`` one of
    :data:`OVERRIDE_REASONS`, ``login`` the presented GitHub login (the
    CLI's ``--actor``, else the verified one) and ``verified_login`` the
    credential's login, or ``None`` when it could not be read. Fails
    closed, in order, with no state change:

    1. ``no-actor``, then ``forged-actor`` / ``not-authorized`` —
       :func:`factory_kit.approval.service.operator_permit`;
    2. per requested stage, :func:`skip_refusal`;
    3. ``no-work`` — no pending or active work for the issue at the
       registration's active generation; ``unbound-work`` — that work
       has no ``context_fingerprint`` to bind, or the issue was edited
       while it was active (``reevaluation_required``: its recorded
       fingerprint is stale); ``stages-passed`` — an
       implementation attempt already ran, or the work's override was
       already consumed.

    Each refusal is a ``flow_override_denied`` event under the issue's
    latest work row (returned unrecorded when there is none). A grant
    supersedes the work's unused override, if any, and records
    ``flow_override_recorded``."""
    if type(issue) is not int or issue < 1:
        raise ValueError("issue must be a positive integer")
    if reason not in OVERRIDE_REASONS:
        raise ValueError(f"reason must be one of {OVERRIDE_REASONS}")
    # Lazy: approval imports execution, whose lane imports run.flow.
    from factory_kit.approval.service import _GITHUB_LOGIN_RE, operator_permit
    reg, latest = _latest_work(store, registrations, repo_id, issue)

    def deny(why, actor_ref=None, stage=None):
        if latest is not None:
            store.record_typed_event(
                "flow_override_denied", work_key=latest["work_key"],
                properties={
                    "issue": issue, "reason": why,
                    "actor_ref": actor_ref,
                    "refused_stage": stage
                    if stage in _config_flow.STAGES else None,
                    "override_reason": reason})
        out = {"outcome": "denied", "reason": why, "issue": issue}
        if stage in _config_flow.STAGES:
            out["stage"] = stage
        return out

    login = str(login or "").strip()
    if not _GITHUB_LOGIN_RE.match(login):
        return deny("no-actor")
    denied = operator_permit(effective, login, verified_login)
    if denied is not None:
        return deny(denied, f"github:{login}")
    allowlisted = next(
        str(a) for a in effective["authorization"]["github_actors"]
        if str(a).lower() == login.lower())
    actor_ref = f"github:{allowlisted}"
    stages = list(skip or ())
    if not stages:
        raise ValueError("skip needs at least one stage name")
    for stage in stages:
        refused = skip_refusal(effective, stage)
        if refused is not None:
            out = deny(refused, actor_ref, stage)
            if stage not in _config_flow.STAGES and \
                    refused == "gate-not-skippable":
                out["gate"] = stage
            return out
    if latest is None or reg is None or \
            latest["generation"] != reg.get("active_generation") or \
            latest["state"] not in _LIVE:
        return deny("no-work", actor_ref)
    work_key = latest["work_key"]
    if not latest.get("context_fingerprint") or \
            latest.get("reevaluation_required"):
        return deny("unbound-work", actor_ref)
    live = store.live_flow_override(work_key)
    if (live is not None and live["state"] == "consumed") or \
            store.count_attempts(work_key, role="implementation") > 0:
        return deny("stages-passed", actor_ref)
    stages = [s for s in OVERRIDE_STAGES if s in stages]
    recorded = store.record_flow_override(
        work_key=work_key, repo_id=repo_id, issue=issue,
        generation=latest["generation"],
        context_fingerprint=latest["context_fingerprint"],
        stages=stages, reason=reason, actor_ref=actor_ref)
    row = recorded["override"]
    store.record_typed_event(
        "flow_override_recorded", work_key=work_key,
        properties={"issue": issue,
                    "override_id": row["override_id"],
                    "skipped_stages": list(stages),
                    "override_reason": reason,
                    "actor_ref": actor_ref,
                    "generation": latest["generation"],
                    "context_fingerprint":
                        latest["context_fingerprint"],
                    "supersedes": recorded["supersedes"]})
    return {"outcome": "recorded", "override_id": row["override_id"],
            "issue": issue, "work_key": work_key,
            "generation": latest["generation"],
            "skipped_stages": list(stages), "override_reason": reason,
            "actor_ref": actor_ref, "supersedes": recorded["supersedes"]}
