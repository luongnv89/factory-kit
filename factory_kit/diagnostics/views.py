#!/usr/bin/env python3
"""Operator-facing status/operations views — PRD §7.2 (issue #18 /
Task 3.4, F07 A2/A3/A6).

Two read-only projections over the durable store, plus their text
renderers:

- :func:`status_view` — the per-work view: everything
  :func:`factory_kit.diagnostics.report.work_status` already answers
  (task/attempt/generation, explicit state/blocker, revision, PR/
  check/review/preview references, elapsed worker time, remaining
  limits) *plus* the Task-3.4 additions — durable queue age, the last
  heartbeat, the reconciliation watermark (last attempt/success, remote
  freshness, consecutive failures) and the notification outbox tallies
  for the work.
- :func:`stage_view` — the flow view (issue #90): every work grouped
  by the stage it sits at, in the effective flow's order, with its age
  in that stage, attempts against the limit, the last event and the
  deterministic *stuck* rules; :func:`render_stage_text` is what
  ``python3 -m factory_kit.run status`` prints.
- :func:`operations_view` — the installation-level view:
  :func:`~factory_kit.diagnostics.report.diagnostic_report` (attempts,
  completion rate, intervention minutes, usage durations) plus the same
  remote-observation block and fleet-wide notification tallies.

Freshness is *labelled, never hidden*: a ``remote.stale`` flag and the
``remote_state`` word come straight from the durable reconciliation
watermark — a stale observation is shown *as* stale rather than
silently omitted — and every unmeasured field stays ``None``
(``unknown``), never zero or an estimate (A2). The renderers emit plain
text only: stable identifiers, explicit state words and links, no color
or emoji anywhere — every line survives a screen reader verbatim (A3).
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone

from factory_kit.config import flow as _flow
from factory_kit.config import schema as _config_schema
from factory_kit.diagnostics import report as _report
from factory_kit.durable.store import IntakeStoreError
from factory_kit.run import flow as _run_flow
from factory_kit.run import override as _run_override

__all__ = [
    "HELD_BUCKETS",
    "DONE_BUCKETS",
    "STUCK_RULES",
    "status_extras",
    "status_view",
    "stage_view",
    "operations_view",
    "redact",
    "remote_banner",
    "watermark_since_iso",
    "render_status_text",
    "render_stage_text",
    "render_operations_text",
]


def _iso_to_epoch(ts):
    return _report._iso_to_epoch(ts)


# --------------------------------------------------------------------- #
# Shared extras — one computation both the view layer and the Telegram
# status handler consume, so the two surfaces can never disagree (A2).
# --------------------------------------------------------------------- #

def status_extras(store, work_key, *, now=None):
    """The Task-3.4 fields A2 adds to the per-work status surface.

    ``queue_age_seconds`` — time since the durable queue entry was
    stamped (``work_queue.enqueued_at``); ``None`` when the work is not
    queued/parked. ``remote`` — the reconciliation watermark:
    ``remote_state`` is the durable freshness word (``fresh`` /
    ``stale`` / ``unknown``) and ``stale`` is the explicit label an
    observation carries while the remote is past the stale threshold.
    ``notifications`` — outbox tallies for this work plus the last
    terminal failure reason, so a delivery failure is visible wherever
    the work is inspected (A1/A6).
    """
    now = time.time() if now is None else float(now)
    queue = store.queue_entry(work_key)
    queue_age = None
    if queue is not None and queue.get("enqueued_at"):
        queue_age = max(0.0, now - _iso_to_epoch(queue["enqueued_at"]))
    watermark = store.reconcile_watermark()
    remote = None
    if watermark is not None:
        remote = {
            "remote_state": watermark["remote_state"],
            "stale": watermark["remote_state"] == "stale",
            "stale_since_epoch": watermark["stale_since_epoch"],
            "last_attempt_epoch": watermark["last_attempt_epoch"],
            "last_success_epoch": watermark["last_success_epoch"],
            "consecutive_failures": watermark["consecutive_failures"],
        }
    notifications = store.notification_counts(work_key)
    failed = store.notification_rows(work_key, state="failed")
    notifications["last_failure_reason"] = \
        failed[-1].get("last_error") if failed else None
    return {"queue_age_seconds": queue_age,
            "queue_state": queue["state"] if queue else None,
            "queue_reason": queue["reason"] if queue else None,
            "remote": remote,
            "notifications": notifications}


def status_view(store, work_key, *, now=None):
    """The complete A2 per-work view: the work_status projection merged
    with :func:`status_extras`. Unknown stays ``None`` — labelled, never
    invented."""
    status = _report.work_status(store, work_key, now=now)
    status.update(status_extras(store, work_key, now=now))
    return status


def operations_view(store, *, now=None, setup_store=None):
    """The A2 installation-level view: the §7.2 report (installation
    attempts, completion rate, intervention minutes, separately fielded
    durations, alert/notification tallies) plus remote-observation
    freshness and pending notification count — the operator's "is the
    loop healthy" read."""
    report = _report.diagnostic_report(store, setup_store=setup_store)
    watermark = store.reconcile_watermark()
    report["remote"] = None if watermark is None else {
        "remote_state": watermark["remote_state"],
        "stale": watermark["remote_state"] == "stale",
        "stale_since_epoch": watermark["stale_since_epoch"],
        "last_attempt_epoch": watermark["last_attempt_epoch"],
        "last_success_epoch": watermark["last_success_epoch"],
        "consecutive_failures": watermark["consecutive_failures"],
    }
    counts = store.notification_counts()
    counts["total"] = sum(counts.values())
    report["notification_outbox"] = counts
    return report


# --------------------------------------------------------------------- #
# Stage view — where each work sits in the declared flow (issue #90)
# --------------------------------------------------------------------- #

#: Buckets after the flow's stages, in display order: work held out of
#: the flow, then finished work.
HELD_BUCKETS = ("paused", "parked", "quarantined", "blocked")
DONE_BUCKETS = ("completed", "canceled")

#: Every stuck rule, in the order an item lists them.
STUCK_RULES = ("parked", "quarantined", "approval-expired",
               "gate-expired", "checks-overdue", "no-recent-event")

#: The default check grace — ``Driver.check_grace_s`` defaults to it, and
#: :func:`stage_view` uses it when the caller has no driver to ask.
DEFAULT_CHECK_GRACE_S = 900.0

#: The attempt role that runs each lane-owned agent stage
#: (``factory_kit.config.flow.STAGE_ROLES`` inverted), plus the plan
#: stage's own ledger role (#107): a plan attempt shows under ``plan``.
_ROLE_STAGE = {role: stage for stage, role in _flow.STAGE_ROLES.items()}
_ROLE_STAGE["plan"] = "plan"

#: Post-lane stages the driver runs, by flow name — the stages a
#: ``reviewed``/``awaiting-approval`` work walks through.
_DRIVER_STAGES = ("review", "publish", "verify", "preview", "approve",
                  "merge")

#: Queue states at which the lane hands work to the driver, and the
#: state a declared gate holds work in (#100). Held work is placed by
#: its hold (:func:`_gate_stage`), under the stage the gate is before.
_POST_LANE_QUEUE = ("reviewed", "awaiting-approval",
                    _run_flow.GATE_STATE)

#: The pr-publish intent's operation name (the check-grace anchor).
_PR_PUBLISH = "pr-publish"


def redact(text):
    """``text`` with every secret canary from the manifest schema's
    table (``schema.SECRET_CANARY_RES``) rewritten to ``[redacted]``;
    ``None`` stays ``None``."""
    if text is None:
        return None
    text = str(text)
    for pattern in _config_schema.SECRET_CANARY_RES:
        text = pattern.sub("[redacted]", text)
    return text


def watermark_since_iso(wm):
    """Best-effort ISO timestamp for ``remote <state> since <iso>`` —
    the stale-episode anchor when one exists, else the last attempt,
    else the row's own update time."""
    wm = wm or {}
    epoch = wm.get("stale_since_epoch") or wm.get("last_attempt_epoch")
    if epoch is not None:
        return datetime.fromtimestamp(
            float(epoch), timezone.utc).isoformat(timespec="seconds")
    return str(wm.get("updated_at") or "unknown")


def remote_banner(wm):
    """The line the driver logs while the reconciliation watermark is
    not ``fresh`` — ``None`` when it is. A missing watermark (no
    reconciliation has run yet) is not fresh."""
    state = (wm or {}).get("remote_state")
    if state == "fresh":
        return None
    return (f"remote {state or 'unknown'} since "
            f"{watermark_since_iso(wm)} — evidence stages paused until "
            f"reconciliation succeeds")


def _epoch(ts):
    """ISO stamp → epoch, or ``None`` when absent or unparseable — an
    unmeasured age stays unknown, never zero or infinite."""
    if ts is None or ts == "":
        return None
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except (ValueError, TypeError):
        return None


def _age(now, epoch):
    return None if epoch is None else max(0.0, now - epoch)


def _first_pr_publish(store, work_key):
    """Epoch of the earliest pr-publish intent — the driver's check
    grace clock (``Driver._checks_ready``); ``None`` when absent."""
    stamps = [_epoch(i.get("created_at"))
              for i in store.intent_rows(work_key)
              if i.get("operation") == _PR_PUBLISH]
    stamps = [s for s in stamps if s is not None]
    return min(stamps) if stamps else None


def _post_lane_stage(store, effective, work, records, stages):
    """``(stage, entered_epoch)`` for work the lane handed to the
    driver: the first driver stage, in flow order, whose durable
    outcome is not yet recorded. Each stage is entered when the one
    before it finished."""
    work_key = work["work_key"]
    reviews = [r for r in records if r["role"] == "review" and
               r.get("ended")]
    entered = _epoch(reviews[-1]["ended"]) if reviews else None
    current = None
    for stage in stages:
        if stage not in _DRIVER_STAGES:
            continue
        current = stage
        if stage == "review":
            rec = store.latest_review(work_key)
            if rec is None:
                return stage, entered
            entered = _epoch(rec.get("recorded_at"))
        elif stage == "publish":
            if not work.get("linked_pr"):
                return stage, entered
            entered = _first_pr_publish(store, work_key)
        elif stage == "verify":
            ev = store.latest_evidence(work_key)
            if ev is None or ev.get("status") != "verified":
                return stage, entered
            entered = _epoch(ev.get("observed_at"))
        elif stage == "preview":
            if _config_schema.preview_required(effective):
                rec = store.latest_preview(work_key)
                if rec is None or rec.get("state") != "verified":
                    return stage, entered
                entered = _epoch(rec.get("observed_at"))
        elif stage == "approve":
            live = store.live_approval_request(work_key)
            if live is None or live.get("state") != "approved":
                return stage, entered
            entered = _epoch(live.get("updated_at"))
        else:                         # merge — left only by completing
            return stage, entered
    return current, entered


def _gate_stage(store, effective, work, queue, records, stages):
    """``(stage, entered_epoch)`` for work a declared gate holds: the
    stage the gate is before (from the queue reason), entered when its
    earliest live request was issued. A hold whose stage cannot be read
    is placed as the driver's other post-lane work is."""
    owner, stage = _run_flow.gate_hold(queue)
    rows = store.gate_request_rows(work["work_key"])
    live = [r for r in rows if r["state"] in store.GATE_LIVE_STATES]
    stamps = [_epoch(r.get("issued_at")) for r in (live or rows[-1:])]
    stamps = [s for s in stamps if s is not None]
    entered = min(stamps) if stamps else _epoch(queue.get("enqueued_at"))
    if stage is None:
        if owner == "driver":
            return _post_lane_stage(store, effective, work, records,
                                    stages)
        stage = stages[0] if stages else None
    return stage, entered


def _locate(store, effective, work, queue, records, stages):
    """``(bucket, entered_epoch)`` — the stage (or held/done bucket)
    the work sits at and when it got there, from durable rows only."""
    state = work.get("state")
    if state in HELD_BUCKETS + DONE_BUCKETS and state != "paused":
        return state, _epoch(work.get("updated_at"))
    queue_state = (queue or {}).get("state")
    pause = store.pause_info(work["work_key"])
    if pause.get("pause_state") == "paused" or queue_state == "paused":
        entered = _epoch(pause.get("updated_at"))
        if entered is None:
            entered = _epoch(work.get("updated_at"))
        return "paused", entered
    open_attempts = [r for r in records if not r.get("ended")]
    first = stages[0] if stages else None
    if open_attempts:
        row = open_attempts[-1]
        return (_ROLE_STAGE.get(row["role"], first),
                _epoch(row.get("started")))
    if queue_state == _run_flow.GATE_STATE:
        return _gate_stage(store, effective, work, queue, records, stages)
    if queue_state in _POST_LANE_QUEUE:
        return _post_lane_stage(store, effective, work, records, stages)
    ended = [r for r in records if r.get("ended")]
    if ended:
        last = ended[-1]
        if last["role"] == "implementation" and \
                queue_state == "dispatched" and "review" in stages:
            return "review", _epoch(last["ended"])
        # A retry re-queued after a finished attempt.
        return first, _epoch(last["ended"])
    if queue is not None:
        return first, _epoch(queue.get("enqueued_at"))
    return first, _epoch(work.get("created_at"))


def _gate_expired(store, work_key, now):
    """Whether a gate holding the work has a request past its expiry:
    the latest request of some gate expired, or is still live after
    ``expires_epoch`` (before the sweep retires it)."""
    latest = {}
    for row in store.gate_request_rows(work_key):
        latest[row["gate_id"]] = row
    for row in latest.values():
        if row["state"] == "expired":
            return True
        expires = row.get("expires_epoch")
        if row["state"] in store.GATE_LIVE_STATES and \
                expires is not None and now > float(expires):
            return True
    return False


def _stuck(store, work, stage, last_event_age, *, now, check_grace_s,
           freshness_s, queue=None):
    """The stuck rules this work trips, in :data:`STUCK_RULES` order.
    A rule whose input was never measured does not fire — unknown is
    shown as unknown, never as stuck or as zero."""
    reasons = []
    state = work.get("state")
    if state == "parked":
        reasons.append("parked")
    if state == "quarantined":
        reasons.append("quarantined")
    if stage == "approve":
        rows = store.approval_request_rows(work["work_key"])
        last = rows[-1] if rows else None
        if last is not None:
            expires = last.get("expires_epoch")
            if last.get("state") == "expired" or (
                    last.get("state") == "awaiting" and
                    expires is not None and now > float(expires)):
                reasons.append("approval-expired")
    if (queue or {}).get("state") == _run_flow.GATE_STATE and \
            _gate_expired(store, work["work_key"], now):
        reasons.append("gate-expired")
    if stage == "verify":
        since = _first_pr_publish(store, work["work_key"])
        if since is not None and now - since > check_grace_s:
            reasons.append("checks-overdue")
    if state == "active" and last_event_age is not None and \
            last_event_age > freshness_s:
        reasons.append("no-recent-event")
    return reasons


def stage_view(store, effective, *, now,
               check_grace_s=DEFAULT_CHECK_GRACE_S):
    """Every work grouped by the stage it sits at, in flow order.

    A pure projection: it reads durable rows and the effective config,
    takes the clock as ``now``, and writes nothing. Buckets are the
    enabled stages of the effective flow (``effective["flow"]``, the
    default flow when absent) in order, then :data:`HELD_BUCKETS` and
    :data:`DONE_BUCKETS`. Each item carries the issue and work key,
    its stage and age in stage, attempts per role against
    ``limits.implementation_attempts``, the last event's kind and age,
    the state reason (redacted), the live gate request ids of work held
    in ``awaiting-gate`` (``awaiting_plan_approval`` when one of them is
    the reserved ``plan-approval`` gate's, undecided, #108), the
    operator flow override that applies to it (``flow_override``, #92;
    ``None`` when none does) and the stuck rules it trips:

    - ``parked`` / ``quarantined`` — the work state itself;
    - ``approval-expired`` — at the approve stage with its latest
      request expired, or awaiting past its expiry;
    - ``gate-expired`` — held in ``awaiting-gate`` (#100) with a gate
      request expired, or still live past its expiry;
    - ``checks-overdue`` — at the verify stage longer than
      ``check_grace_s`` since the pr-publish intent (the driver's
      grace clock);
    - ``no-recent-event`` — active with no event for longer than
      ``evidence.observation_freshness_minutes``.

    ``banner`` is the driver's pause line when the reconciliation
    watermark is not ``fresh``. Unmeasured values stay ``None``.
    """
    now = float(now)
    stages = list(_flow.sequence(effective))
    limits = dict(_config_schema.DEFAULT_LIMITS)
    limits.update((effective or {}).get("limits") or {})
    evidence = dict(_config_schema.DEFAULT_EVIDENCE)
    evidence.update((effective or {}).get("evidence") or {})
    impl_limit = limits.get("implementation_attempts")
    freshness_min = evidence.get("observation_freshness_minutes")
    freshness_s = float(freshness_min) * 60.0
    check_grace_s = float(check_grace_s)

    last_events = {}
    for ev in store.current_events():
        key = ev.get("work_key")
        if key and (key not in last_events or
                    ev["seq"] > last_events[key]["seq"]):
            last_events[key] = ev
    records_by_work = {}
    for row in store.attempt_record_rows():
        records_by_work.setdefault(row["work_key"], []).append(row)

    buckets = {name: [] for name in
               stages + list(HELD_BUCKETS) + list(DONE_BUCKETS)}
    stuck = []
    works = sorted(store.work_rows(),
                   key=lambda w: (int(w.get("issue") or 0),
                                  w["work_key"]))
    for work in works:
        work_key = work["work_key"]
        queue = store.queue_entry(work_key)
        records = records_by_work.get(work_key, [])
        stage, entered = _locate(store, effective, work, queue, records,
                                 stages)
        last = last_events.get(work_key)
        last_event = None
        last_age = None
        if last is not None:
            last_age = _age(now, _epoch(last.get("ts")))
            last_event = {"kind": last.get("kind"), "age_s": last_age}
        reasons = _stuck(store, work, stage, last_age, now=now,
                         check_grace_s=check_grace_s,
                         freshness_s=freshness_s, queue=queue)
        live_gates = store.live_gate_requests(work_key) \
            if (queue or {}).get("state") == _run_flow.GATE_STATE else []
        item = {
            "issue": work.get("issue"),
            "work_key": work_key,
            "stage": stage,
            "state": work.get("state"),
            "state_reason": redact(work.get("parked_reason") or
                                   (queue or {}).get("reason")),
            "queue_state": (queue or {}).get("state"),
            "gate_requests": [
                r["request_id"] for r in live_gates],
            "awaiting_plan_approval": any(
                r["gate_id"] == _flow.PLAN_APPROVAL_GATE and
                r["state"] == "awaiting" for r in live_gates),
            "age_in_stage_s": _age(now, entered),
            "attempts": {
                "implementation": {
                    "used": sum(1 for r in records
                                if r["role"] == "implementation"),
                    "limit": impl_limit},
                "review": {
                    "used": sum(1 for r in records
                                if r["role"] == "review"),
                    "limit": None},
            },
            "last_event": last_event,
            "stuck": reasons,
            "flow_override": _run_override.status_block(
                store, effective, work_key),
        }
        buckets.setdefault(stage, []).append(item)
        if reasons:
            stuck.append({"issue": item["issue"], "work_key": work_key,
                          "stage": stage, "reasons": reasons})

    try:
        wm = store.reconcile_watermark()
    except (sqlite3.Error, IntakeStoreError):
        wm = None
    watermark_valid = True
    if wm is not None:
        try:
            watermark_since_iso(wm)
        except (OverflowError, OSError, TypeError, ValueError):
            wm = None
            watermark_valid = False
    remote = None
    if wm is not None:
        remote = {"remote_state": wm.get("remote_state"),
                  "since": watermark_since_iso(wm),
                  "last_success_epoch": wm.get("last_success_epoch")}
    return {
        "now_epoch": now,
        "flow": stages,
        "banner": remote_banner(wm) if watermark_valid else None,
        "remote": remote,
        "rules": {"implementation_attempts": impl_limit,
                  "observation_freshness_minutes": freshness_min,
                  "check_grace_s": check_grace_s},
        "stages": [{"stage": name, "count": len(items), "items": items}
                   for name, items in buckets.items()],
        "stuck": stuck,
    }


# --------------------------------------------------------------------- #
# Text renderers — plain text, explicit words, links only (A3)
# --------------------------------------------------------------------- #

def _fmt_age(seconds):
    """Age in whole seconds/minutes — plain words, no symbols."""
    if seconds is None:
        return "unknown"
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h"


def _fmt_epoch(epoch):
    """Epoch → ISO seconds; ``None`` renders as the explicit word
    ``unknown`` — a never-observed remote is labelled, not hidden."""
    if epoch is None:
        return "unknown"
    from datetime import datetime, timezone
    return datetime.fromtimestamp(
        float(epoch), tz=timezone.utc).isoformat(timespec="seconds")


def render_status_text(view):
    """Render :func:`status_view` as the Telegram-accessible status text:
    the existing concise summary plus queue age, remote-observation
    freshness and notification failures — all explicit words (A2/A3)."""
    lines = [_report.telegram_summary(view)]
    if view.get("queue_state"):
        lines.append(
            f"Queue: {view['queue_state']} for "
            f"{_fmt_age(view.get('queue_age_seconds'))}"
            + (f" ({view.get('queue_reason')})"
               if view.get("queue_reason") else "") + ".")
    remote = view.get("remote") or {}
    if remote:
        state = remote.get("remote_state") or "unknown"
        stale_note = " STALE" if remote.get("stale") else ""
        lines.append(
            f"Remote observation: {state}{stale_note}; last success "
            f"{_fmt_epoch(remote.get('last_success_epoch'))}; "
            f"consecutive failures "
            f"{remote.get('consecutive_failures', 0)}.")
    else:
        lines.append("Remote observation: unknown - no reconciliation "
                     "has completed.")
    notes = view.get("notifications") or {}
    line = (f"Notifications: {notes.get('pending', 0)} pending, "
            f"{notes.get('failed', 0)} failed, "
            f"{notes.get('delivered', 0)} delivered.")
    if notes.get("last_failure_reason"):
        line += f" Last failure: {notes['last_failure_reason']}."
    lines.append(line)
    return "\n".join(lines)


def _fmt_attempts(attempts):
    impl = attempts.get("implementation") or {}
    rev = attempts.get("review") or {}
    limit = impl.get("limit")
    return (f"implementation {impl.get('used', 0)}/"
            f"{limit if limit is not None else 'unknown'}, "
            f"review {rev.get('used', 0)}")


def _fmt_item(item):
    last = item.get("last_event")
    if last is None:
        last_text = "unknown"
    elif last.get("age_s") is None:
        last_text = f"{last.get('kind')}, age unknown"
    else:
        last_text = f"{last.get('kind')} {_fmt_age(last['age_s'])} ago"
    line = (f"  #{item.get('issue')} {item.get('work_key')}: "
            f"{item.get('state')}, in stage "
            f"{_fmt_age(item.get('age_in_stage_s'))}; attempts "
            f"{_fmt_attempts(item.get('attempts') or {})}; last event "
            f"{last_text}; reason {item.get('state_reason') or 'none'}")
    if item.get("awaiting_plan_approval"):
        line += "; awaiting plan approval"
    if item.get("gate_requests"):
        line += f"; gate requests {', '.join(item['gate_requests'])}"
    override = item.get("flow_override")
    if override:
        line += (f"; operator override skips "
                 f"{', '.join(override.get('skipped_stages') or [])} "
                 f"({override.get('override_reason')}, "
                 f"{override.get('state')})")
    if item.get("stuck"):
        line += f"; STUCK: {', '.join(item['stuck'])}"
    return line + "."


def render_stage_text(view):
    """Render :func:`stage_view` as the ``run status`` text: the
    watermark banner first when the remote is not fresh, then one block
    per flow stage in flow order (empty stages say ``none``), the held
    and finished buckets that hold work, and the stuck list. Plain
    words only — no color, no emoji — and every line passes through
    :func:`redact`."""
    lines = []
    if view.get("banner"):
        lines.append(view["banner"])
    groups = view.get("stages") or []
    total = sum(g.get("count", 0) for g in groups)
    stuck = view.get("stuck") or []
    flow = view.get("flow") or []
    lines.append(f"FACTORY STATUS: {total} work, {len(stuck)} stuck. "
                 f"Flow: {', '.join(flow) or 'none'}.")
    for group in groups:
        items = group.get("items") or []
        if group.get("stage") not in flow and not items:
            continue
        lines.append(f"Stage {group.get('stage')}: "
                     f"{len(items) if items else 'none'}")
        lines.extend(_fmt_item(item) for item in items)
    if stuck:
        lines.append(f"Stuck: {len(stuck)}")
        lines.extend(f"  #{s.get('issue')} {s.get('work_key')} at "
                     f"{s.get('stage')}: {', '.join(s.get('reasons'))}."
                     for s in stuck)
    else:
        lines.append("Stuck: none")
    return "\n".join(redact(line) for line in lines)


def render_operations_text(view):
    """Render :func:`operations_view` as the accessible operations
    summary — installation counts, rates, minutes and the remote/
    notification health lines (A2/A3)."""
    work = view.get("work") or {}
    outcomes = view.get("outcomes") or {}
    rates = view.get("rates") or {}
    install = view.get("installation") or {}
    effort = view.get("effort") or {}
    usage = view.get("usage") or {}
    notes = view.get("notification_outbox") or {}
    remote = view.get("remote") or {}

    def _rate(v):
        return f"{v * 100:.0f}%" if isinstance(v, (int, float)) \
            else "unknown"

    lines = [
        "OPERATIONS SUMMARY.",
        f"Work: {work.get('total', 0)} total "
        f"({', '.join(f'{k} {v}' for k, v in sorted(
            work.get('by_state', {}).items())) or 'none'}); "
        f"outcomes: completed {outcomes.get('completed', 0)}, "
        f"blocked {outcomes.get('blocked', 0)}, "
        f"failed {outcomes.get('failed', 0)}, "
        f"canceled {outcomes.get('canceled', 0)}, "
        f"in progress {outcomes.get('in_progress', 0)}.",
        f"Completion rate {_rate(rates.get('completion_rate'))}; "
        f"terminal rate {_rate(rates.get('terminal_rate'))}.",
        f"Installation: attempts "
        f"{install.get('attempts')
            if install.get('attempts') is not None else 'unknown'}, "
        f"applied "
        f"{install.get('applied')
            if install.get('applied') is not None else 'unknown'}.",
        f"Effort: baseline "
        f"{effort.get('baseline_minutes')}m, intervention "
        f"{effort.get('intervention_minutes')}m "
        f"({effort.get('unknown_records', 0)} records unknown).",
        f"Usage: {usage.get('attempts', 0)} attempts, "
        f"{usage.get('unknown_usage', 0)} unknown usage.",
        f"Notifications: {notes.get('pending', 0)} pending, "
        f"{notes.get('failed', 0)} failed, "
        f"{notes.get('delivered', 0)} delivered.",
    ]
    if remote:
        lines.append(
            f"Remote observation: "
            f"{remote.get('remote_state') or 'unknown'}"
            + (" STALE" if remote.get("stale") else "")
            + "; last success "
            + f"{_fmt_epoch(remote.get('last_success_epoch'))}.")
    else:
        lines.append("Remote observation: unknown - no reconciliation "
                     "has completed.")
    return "\n".join(lines)
