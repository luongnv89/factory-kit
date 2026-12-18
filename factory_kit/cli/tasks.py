"""The read-only task-board projection of ``factorykit serve`` (issue #216).

The projection joins the durable work rows, the stage projection, the
latest attempt record and the current event trail. Its output is a
display-only allowlist: shortened local task identities, positive hosted
issue numbers, fixed state/reason/activity labels, validated links and
normalized UTC timestamps. Free text, session identifiers, models,
transcripts, workspaces recorded by workers and input descriptions never
cross this boundary.
"""

from __future__ import annotations

import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from factory_kit.config import flow as _flow
from factory_kit.config import schema as _schema
from factory_kit.diagnostics.views import DONE_BUCKETS, HELD_BUCKETS, stage_view
from factory_kit.execution.limits import HEARTBEAT_TIMEOUT_S
from factory_kit.execution.local import safe_name
from factory_kit.run import flow as _run_flow

__all__ = ["task_view"]

_LOCAL_TASK_RE = re.compile(r"^local:[0-9a-f]{64}$")
_LOCAL_WORK_KEY_RE = re.compile(r"local:[0-9a-f]{64}#-[1-9][0-9]*:g[1-9][0-9]*")
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

_EVENT_LABELS = {
    "approval_decided": "approval decided",
    "approval_invalidated": "approval invalidated",
    "attempt_finished": "attempt ended",
    "attempt_started": "attempt started",
    "dispatch_blocked": "dispatch blocked",
    "control_recorded": "operator control recorded",
    "delivery_deduplicated": "duplicate delivery ignored",
    "disposition_rejected": "finding disposition rejected",
    "finding_closed": "finding closed",
    "finding_disposed": "finding disposition recorded",
    "finding_recorded": "finding recorded",
    "finding_reopened": "finding reopened",
    "flow_override_consumed": "flow override consumed",
    "flow_override_denied": "flow override denied",
    "flow_override_recorded": "flow override recorded",
    "evidence_checked": "checks observed",
    "flow_transition_decided": "flow decision recorded",
    "gate_decided": "gate decided",
    "gate_invalidated": "gate invalidated",
    "gate_required": "gate required",
    "lane_finished": "lane finished",
    "lane_recovered": "lane recovered",
    "merge_denied": "merge denied",
    "merge_intent_recorded": "merge intent recorded",
    "merge_observed": "merge observed",
    "lane_scored": "lane score recorded",
    "notification_delivered": "notification delivered",
    "notification_failed": "notification failed",
    "operator_effort_recorded": "operator effort recorded",
    "participant_agreement_recorded": "participant agreement recorded",
    "participant_agreement_revoked": "participant agreement revoked",
    "pilot_admission_denied": "pilot admission denied",
    "pilot_consent_recorded": "pilot consent recorded",
    "pilot_consent_revoked": "pilot consent revoked",
    "pilot_obligations_recorded": "pilot obligations recorded",
    "pilot_observation_recorded": "pilot observation recorded",
    "plan_comment_upserted": "plan comment updated",
    "plan_invalidated": "plan invalidated",
    "plan_recorded": "plan recorded",
    "preview_failed": "preview failed",
    "preview_verified": "preview verified",
    "publication_intent_applied": "publication applied",
    "publication_intent_recorded": "publication recorded",
    "publication_intent_reopened": "publication reopened",
    "review_recorded": "review recorded",
    "review_rejected": "review rejected",
    "recovery_completed": "recovery completed",
    "result_rejected": "worker result rejected",
    "retry_denied": "retry denied",
    "setup_applied": "setup applied",
    "setup_checked": "setup checked",
    "setup_removed": "setup removed",
    "triage_comment_upserted": "triage comment updated",
    "triage_reconfirm_denied": "triage reconfirmation denied",
    "triage_reconfirmed": "triage reconfirmed",
    "triage_verdict_recorded": "triage verdict recorded",
    "work_accepted": "work accepted",
    "work_fenced": "work fenced",
    "work_parked": "work parked",
    "work_paused": "work paused",
    "work_quarantined": "work quarantined",
    "work_reconciled": "work reconciled",
    "work_rejected": "work rejected",
    "work_resumed": "work resumed",
    "work_updated": "work updated",
}

_REASON_LABELS = {
    "accepted-pending": "acceptance is pending",
    "approval-rejected": "approval was rejected",
    "associator-unavailable": "task association is unavailable",
    "attempt-claimed": "an attempt is already claimed",
    "attempt-orphaned": "the attempt is orphaned",
    "attempts-exhausted": "attempt budget is exhausted",
    "awaiting-gate": "a gate decision is required",
    "bad-revision": "the source revision changed",
    "budget-exhausted": "execution budget is exhausted",
    "cancel": "cancellation was requested",
    "cancel-handle-missing": "cancellation state is incomplete",
    "cancel-unconfirmed": "cancellation is unconfirmed",
    "checkpoint-restore": "a checkpoint restore is required",
    "claimed-elsewhere": "the task is claimed elsewhere",
    "config-drift": "configuration changed",
    "config-unavailable": "configuration is unavailable",
    "contract-changed": "the verification contract changed",
    "deploy-ambiguous": "deployment state is ambiguous",
    "dispatch-not-started": "dispatch did not start",
    "execute-not-requested": "execution was not requested",
    "expired-claim": "the execution claim expired",
    "fenced": "the generation is fenced",
    "finish-denied": "the attempt finish was not accepted",
    "forged-replay": "a replayed decision was rejected",
    "generation-superseded": "a newer generation superseded this one",
    "heartbeat-lost": "the worker heartbeat was lost",
    "heartbeat-stale": "the worker heartbeat is stale",
    "independent-review-missing": "independent review is missing",
    "lane-error": "the execution lane failed",
    "lane-occupied": "the execution lane is occupied",
    "launch-uncertain": "the worker launch is uncertain",
    "local-data-invalid": "local task data is invalid",
    "local-pending": "local execution is pending",
    "missing-exit-receipt": "the worker exit receipt is missing",
    "missing-session-handle": "the worker session handle is missing",
    "no-linked-pr": "no pull request is linked",
    "no-work": "the work no longer exists",
    "noncancel-fence-pending": "termination fencing is pending",
    "occupant-stale": "the lane occupant is stale",
    "operation-not-granted": "the operation is not granted",
    "operator-resume": "an operator resumed the work",
    "operator-retry": "an operator retry is pending",
    "pause-boundary": "the work paused at a boundary",
    "paused": "the work is paused",
    "post-lane-boundary": "the work is past the execution lane",
    "pr-draft": "the pull request is a draft",
    "pr-not-found": "the pull request was not found",
    "preview-ambiguous": "the preview state is ambiguous",
    "recovery-interrupted": "recovery was interrupted",
    "remote-error": "the remote observation failed",
    "remote-irreconcilable": "remote state cannot be reconciled",
    "restart-recovered": "a restart was recovered",
    "result-rejected": "the worker result was rejected",
    "review-rejected": "review rejected the work",
    "review-verdict-missing": "the review verdict is missing",
    "reviewed-upgrade": "an upgrade review is pending",
    "revoked-registration": "the registration was revoked",
    "scope-steered": "the task scope was steered",
    "steer": "steering was requested",
    "steer-applied": "steering was applied",
    "steer-termination-uncertain": "steering termination is uncertain",
    "superseded": "the row was superseded",
    "task-binding": "the task binding is incomplete",
    "task-binding-unpublished": "the task binding is unpublished",
    "triage-needs-human": "triage needs a human decision",
    "termination-uncertain": "worker termination is uncertain",
    "verification-contract-missing": "the verification contract is missing",
    "verification-not-current": "verification is not current",
    "worker-lock-unreadable": "the worker lock is unreadable",
    "workspace-invalid": "the workspace is invalid",
    "workspace-unavailable": "the workspace is unavailable",
}

_DONE = set(DONE_BUCKETS)
_HELD = set(HELD_BUCKETS)
_ACTIVE_QUEUE_STATES = {"dispatched", "reviewed", "awaiting-approval"}


def _utc_text(value) -> str | None:
    """Normalize one ISO timestamp to UTC seconds with a ``Z`` suffix."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    return parsed.isoformat(timespec="seconds").replace("+00:00", "Z")


def _epoch_text(epoch: float) -> str:
    return (
        datetime.fromtimestamp(epoch, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _positive_int(value) -> int | None:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isdigit():
        try:
            number = int(value)
        except ValueError:
            return None
        return number if number > 0 else None
    return None


def _identity(work, effective):
    """The hosted display identity only when the work strictly matches the
    effective repository authority; otherwise ``None`` (fail closed)."""
    if not isinstance(effective, dict):
        return None
    identity = effective.get("identity")
    if not isinstance(identity, dict):
        return None
    repo_id = identity.get("repo_id")
    owner = identity.get("owner")
    name = identity.get("name")
    if not all(isinstance(v, str) and v for v in (repo_id, owner, name)):
        return None
    if work.get("repo_id") != repo_id:
        return None
    try:
        if work.get("authority_key") != _schema.authority_key(identity):
            return None
    except KeyError, TypeError:
        return None
    if not _OWNER_RE.fullmatch(owner) or not _REPO_RE.fullmatch(name):
        return None
    if name in (".", "..") or ".." in name:
        return None
    return {"owner": owner, "name": name}


def _checks_link(work, effective):
    identity = _identity(work, effective)
    number = _positive_int(work.get("linked_pr"))
    if identity is None or number is None:
        return None
    return (
        "https://github.com/"
        + identity["owner"]
        + "/"
        + identity["name"]
        + "/pull/"
        + str(number)
        + "/checks"
    )


def _display(work) -> tuple[str, str]:
    """The safe display identity and board kind; never a raw free-form id."""
    task_id = work.get("task_id")
    if isinstance(task_id, str) and _LOCAL_TASK_RE.fullmatch(task_id):
        return "local:" + task_id.split(":", 1)[1][:12], "local"
    issue = _positive_int(work.get("issue"))
    if issue is not None:
        return f"#{issue}", "hosted"
    return "unknown", "unknown"


def _worktree_ref(state_dir, work) -> str | None:
    """The relative local worktree path when the exact expected directory
    exists; worker-recorded workspace strings are deliberately ignored."""
    task_id = work.get("task_id")
    if not isinstance(task_id, str) or not _LOCAL_TASK_RE.fullmatch(task_id):
        return None
    work_key = work.get("work_key")
    if not isinstance(work_key, str) or not _LOCAL_WORK_KEY_RE.fullmatch(work_key):
        return None
    segments = (safe_name(work_key), safe_name(task_id))
    if any(segment in ("", ".", "..") for segment in segments):
        return None
    relative = Path("local") / "workspaces" / segments[0] / segments[1]
    current = Path(state_dir)
    try:
        for segment in relative.parts:
            current = current / segment
            if os.path.islink(current):
                return None
        if not current.is_dir():
            return None
        marker = current / ".git"
        if os.path.islink(marker) or not marker.is_file():
            return None
    except OSError:
        return None
    return relative.as_posix()


def _latest_attempts(rows) -> dict:
    latest: dict[str, tuple[tuple[str, int], dict]] = {}
    for index, row in enumerate(rows):
        key = row.get("work_key")
        if not isinstance(key, str):
            continue
        ordering = (str(row.get("started") or ""), index)
        if key not in latest or ordering >= latest[key][0]:
            latest[key] = (ordering, row)
    return {key: row for key, (ordering, row) in latest.items()}


def _harness(record) -> str:
    runtime = (record or {}).get("runtime")
    if runtime == "local-fixture":
        return "local-fixture"
    if runtime == "hermes-kanban":
        return "Hermes"
    return "unknown"


def _state_label(work, item) -> str:
    """The board's closed state vocabulary. Held and done buckets win over
    every transient queue/attempt signal."""
    work_state = work.get("state")
    stage = item.get("stage")
    queue_state = item.get("queue_state")
    if work_state in _DONE or stage in _DONE:
        return "terminal"
    if work_state in _HELD or stage in _HELD:
        return "blocked"
    if (
        item.get("awaiting_plan_approval")
        or item.get("gate_requests")
        or queue_state in (_run_flow.GATE_STATE, "awaiting-approval")
        or stage == "approve"
    ):
        return "awaiting approval"
    if queue_state in ("blocked", "parked", "quarantined"):
        return "blocked"
    if work_state == "active" or queue_state in _ACTIVE_QUEUE_STATES:
        return "active"
    return "queued"


def _heartbeat(record, state: str, now: float):
    epoch = (record or {}).get("heartbeat_epoch")
    value = math.nan
    if isinstance(epoch, (int, float)) and not isinstance(epoch, bool):
        value = float(epoch)
    elif isinstance(epoch, str):
        try:
            value = float(epoch)
        except ValueError:
            pass
    if not math.isfinite(value) or value > now:
        return {"at": None, "freshness": "unknown"}
    try:
        at = _epoch_text(value)
    except OverflowError, OSError, ValueError:
        return {"at": None, "freshness": "unknown"}
    if state != "active" or (record or {}).get("ended"):
        return {"at": at, "freshness": "historical"}
    freshness = "fresh"
    if now - value > HEARTBEAT_TIMEOUT_S:
        freshness = "stale"
    return {"at": at, "freshness": freshness}


def _reason_label(reason) -> str | None:
    if reason in _REASON_LABELS:
        return _REASON_LABELS[reason]
    if isinstance(reason, str):
        if reason.startswith("lane-occupied:"):
            return "the execution lane is occupied"
        if reason.startswith("budget-exhausted:"):
            return "execution budget is exhausted"
        if reason.startswith("dispatch-blocked:"):
            return "a pre-dispatch requirement is unmet"
        if reason.startswith("preview-failed:"):
            return "the preview deployment failed"
    return None


def _blocked_reason(item, state: str) -> str | None:
    if state != "blocked":
        return None
    return (
        _reason_label(item.get("state_reason"))
        or _reason_label(item.get("queue_reason"))
        or "unknown"
    )


def _activities(events) -> list[dict]:
    chosen = []
    for event in sorted(
        (e for e in events if e.get("kind") in _EVENT_LABELS),
        key=lambda e: int(e.get("seq") or 0),
        reverse=True,
    ):
        at = _utc_text(event.get("ts"))
        if at is None:
            continue
        chosen.append({"label": _EVENT_LABELS[event["kind"]], "at": at})
        if len(chosen) == 6:
            break
    return chosen


def task_view(store, effective, state_dir, *, now, reference=None) -> dict:
    """The safe task-board rows for the dashboard.

    This is a pure read projection over an already open read-only store:
    no remote client, git invocation, execution driver, recovery pass or
    write. Hosted freshness comes only from the durable reconciliation
    watermark; a missing or unreadable watermark labels hosted data
    ``unknown`` without affecting local rows.
    """
    now = float(now)
    stage_payload = stage_view(store, effective, now=now)
    works = {
        w.get("work_key"): w
        for w in store.work_rows()
        if isinstance(w.get("work_key"), str)
    }
    attempts = _latest_attempts(store.attempt_record_rows())
    events_by_work: dict[str, list[dict]] = {}
    for event in store.current_events():
        key = event.get("work_key")
        if isinstance(key, str):
            events_by_work.setdefault(key, []).append(event)

    items = []
    for group in stage_payload.get("stages", []):
        for item in group.get("items", []):
            key = item.get("work_key")
            if key in works:
                items.append((key, item))

    rows = []
    hosted_present = False
    allowed_stages = set(_flow.sequence(effective)) | _HELD | _DONE
    for key, item in items:
        work = works[key]
        record = attempts.get(key)
        display, kind = _display(work)
        hosted_present = hosted_present or kind == "hosted"
        stage = item.get("stage")
        if stage not in allowed_stages:
            stage = "unknown"
        state = _state_label(work, item)
        generation = _positive_int(work.get("generation"))
        rows.append(
            {
                "display": display,
                "generation": generation,
                "kind": kind,
                "stage": stage,
                "state": state,
                "harness": _harness(record),
                "heartbeat": _heartbeat(record, state, now),
                "blocked_reason": _blocked_reason(item, state),
                "links": {
                    "checks": _checks_link(work, effective)
                    if kind == "hosted"
                    else None,
                    "worktree": _worktree_ref(state_dir, work)
                    if kind == "local"
                    else None,
                },
                "activity": _activities(events_by_work.get(key, [])),
            }
        )
        if reference and work.get("repo_id") == effective.get("identity", {}).get(
            "repo_id"
        ):
            rows[-1]["target"] = reference(key)

    hosted = "unknown"
    if hosted_present:
        remote_state = (stage_payload.get("remote") or {}).get("remote_state")
        if remote_state in ("fresh", "stale"):
            hosted = remote_state
    return {"version": 1, "hosted": hosted, "tasks": rows}
