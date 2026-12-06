#!/usr/bin/env python3
"""Operator message formatting and per-chat fan-out (issue #86).

Two message shapes leave the outbox through the live transport:

- :func:`approval_message` — one ready-to-approve message per approval
  request: the PR, a short summary, the exact head SHA, the required
  checks, the preview, the review verdict with its open findings, the
  expiry and the exact approve/reject CLI commands.
- :func:`park_message` — one message per park with the durable reason
  and the next action (:func:`next_action_for`).

Every untrusted field (issue title, summary, finding location, park
detail) is collapsed to one bounded line before it is placed, so it can
neither forge a line of its own (``Approve: …``) nor push the real
commands past the length cap; the assembled text then passes through
:func:`factory_kit.notifications.outbox.sanitize_body`, which the outbox
applies again before it persists or sends.

:func:`fan_out` sends one notification per allowlisted chat. The
destination is folded into the outbox identity (``<key>@telegram:<id>``)
so the outbox's ``(kind, identity, severity)`` dedup holds *per chat*:
a repeat — or a restarted driver — never sends a second copy, and a
failed chat retries without re-sending to the chats that got it.
"""

from __future__ import annotations

import re

from .outbox import sanitize_body

__all__ = [
    "PARK_NOTICE_WINDOW_S",
    "allowlisted_destinations",
    "already_sent",
    "approval_message",
    "fan_out",
    "next_action_for",
    "park_key",
    "park_message",
    "park_missing_destinations",
    "park_sent",
    "park_sequence",
    "push_park",
]

#: Per-field ceiling for untrusted text inside a message.
_FIELD_CHARS = 200
#: Finding lines shown in an approval message; the rest are counted.
_MAX_FINDING_LINES = 5

_WS_RE = re.compile(r"\s+")


def _one_line(value, limit=_FIELD_CHARS):
    """``value`` as one bounded line: every whitespace run (newlines
    included) becomes one space, and anything past ``limit`` is cut
    with an ellipsis."""
    text = _WS_RE.sub(" ", str(value if value is not None else "")).strip()
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


def allowlisted_destinations(effective):
    """``["telegram:<id>", …]`` for every
    ``authorization.telegram_chats`` entry — order kept, duplicates
    dropped. Non-integer entries are skipped: only a numeric chat ID is
    a destination (CFG02)."""
    chats = ((effective or {}).get("authorization") or {}).get(
        "telegram_chats") or []
    out = []
    for chat in chats:
        if isinstance(chat, bool) or not isinstance(chat, int):
            continue
        dest = f"telegram:{chat}"
        if dest not in out:
            out.append(dest)
    return out


def _identity(key, dest):
    return f"{key}@{dest}"


def fan_out(notifier, effective, *, kind, key, severity, body,
            work_key, destinations=None):
    """Notify every allowlisted chat once — or, with ``destinations``,
    only those of them. Returns one outcome dict per destination
    (``{"destination_ref": …, "outcome": …}``); a per-chat exception is
    reported as ``{"outcome": "error"}`` and never stops the other
    chats."""
    results = []
    allowed = allowlisted_destinations(effective)
    if destinations is not None:
        allowed = [d for d in allowed if d in set(destinations)]
    for dest in allowed:
        try:
            out = dict(notifier.notify(
                kind, _identity(key, dest), severity,
                destination_ref=dest, body=body, work_key=work_key))
        except Exception as exc:  # noqa: BLE001 — one chat never stops
            # the others; the caller counts the error.
            out = {"outcome": "error", "error": type(exc).__name__}
        out["destination_ref"] = dest
        results.append(out)
    return results


def already_sent(store, effective, *, kind, key, severity):
    """Whether every allowlisted chat already has an outbox row for this
    signal — lets a caller skip rebuilding the message each tick. With
    no allowlisted chat there is nothing to send, so ``True``."""
    for dest in allowlisted_destinations(effective):
        if store.find_notification(kind, _identity(key, dest),
                                   severity) is None:
            return False
    return True


def _checks_line(checks):
    parts = []
    for check in checks or []:
        if isinstance(check, dict):
            name = check.get("name")
            result = check.get("conclusion") or check.get("status")
        else:
            name, result = check, None
        if not name:
            continue
        parts.append(f"{_one_line(name, 80)}="
                     f"{_one_line(result or 'unknown', 40)}")
    if not parts:
        return "Required checks: none recorded"
    return "Required checks: " + ", ".join(parts)


def _finding_line(f):
    """id, severity/category and location only — evidence text is a
    reviewer's output and never rides a message."""
    where = _one_line(f.get("path") or "-", 120)
    if f.get("line"):
        where += f":{_one_line(f.get('line'), 12)}"
    return (f"- {_one_line(f.get('id'), 40)} "
            f"[{_one_line(f.get('severity'), 20)}/"
            f"{_one_line(f.get('category'), 30)}] {where}")


def approval_message(*, repository, pr_number, pr_url, pr_title,
                     summary_lines, head_sha, checks, preview_url,
                     review_verdict, findings, expires_iso,
                     expires_in_min, approve_command, reject_command,
                     github_review=False):
    """The one ready-to-approve message for an approval request.
    ``github_review`` adds the GitHub PR review route when that
    approval channel is offered (#147)."""
    findings = list(findings or [])
    lines = [
        f"Ready to approve: {_one_line(repository, 100)} PR "
        f"#{_one_line(pr_number, 12)} - {_one_line(pr_title)}",
        _one_line(pr_url, 300),
    ]
    lines.extend(_one_line(s) for s in (summary_lines or [])[:3]
                 if _one_line(s))
    lines.append(f"Head: {_one_line(head_sha, 64)}")
    lines.append(_checks_line(checks))
    lines.append(f"Preview: {_one_line(preview_url, 300)}"
                 if preview_url else "Preview: no preview")
    lines.append(f"Review: {_one_line(review_verdict or 'unknown', 40)};"
                 f" open findings: {len(findings)}")
    lines.extend(_finding_line(f) for f in findings[:_MAX_FINDING_LINES])
    if len(findings) > _MAX_FINDING_LINES:
        lines.append(f"- … and {len(findings) - _MAX_FINDING_LINES} more")
    expiry = f"Expires: {_one_line(expires_iso, 40)}"
    if expires_in_min is not None:
        expiry += f" (~{_one_line(expires_in_min, 12)}m)"
    lines.append(expiry)
    lines.append(f"Approve: {_one_line(approve_command, 400)}")
    lines.append(f"Reject: {_one_line(reject_command, 400)}")
    if github_review:
        lines.append(f"Or approve the PR on GitHub at head "
                     f"{_one_line(head_sha, 64)} as an allowlisted "
                     f"operator.")
    lines.append("Approve or reject from the operator CLI; chat replies "
                 "are not read.")
    return sanitize_body("\n".join(lines))


def park_message(*, repository, issue, work_key, reason, detail,
                 next_action):
    """The one message for a park: what parked, why, what to do."""
    lines = [
        f"Parked: {_one_line(repository, 100)} issue "
        f"#{_one_line(issue, 12)} ({_one_line(work_key, 120)})",
        f"Reason: {_one_line(reason, 120)}",
    ]
    if detail and _one_line(detail):
        lines.append(f"Detail: {_one_line(detail, 400)}")
    lines.append(f"Next: {_one_line(next_action, 600)}")
    return sanitize_body("\n".join(lines))


def push_park(notifier, store, effective, *, work_key, reason,
              detail=None, severity="medium", repo=None, park_seq=None,
              destinations=None):
    """Fan the one park message for ``work_key``'s current park out to
    every allowlisted chat (kind ``work-parked``). The key carries the
    durable sequence of the park's ``work_parked`` event (every park
    path records exactly one), so each park sends once per chat — a
    repeat for the same park dedups, a later re-park is a new message.
    The queue row's ``enqueued_seq`` cannot serve: an upsert keeps it.
    A caller that already read the events passes ``park_seq``; one
    that sends a missed park passes the chats still without it as
    ``destinations``."""
    if park_seq is None:
        park_seq = park_sequence(store, work_key)
    work = store.get_work(work_key) or {}
    ident = (effective or {}).get("identity") or {}
    issue = work.get("issue")
    body = park_message(
        repository=f"{ident.get('owner')}/{ident.get('name')}",
        issue=issue, work_key=work_key, reason=reason, detail=detail,
        next_action=next_action_for(reason, repo=repo, issue=issue))
    return fan_out(notifier, effective, kind="work-parked",
                   key=park_key(work_key, park_seq),
                   severity=severity, body=body, work_key=work_key,
                   destinations=destinations)


def park_sequence(store, work_key, events=None):
    """The durable sequence that names ``work_key``'s current park: its
    latest ``work_parked`` event, else (a park path that records no
    event) the queue row's ``enqueued_seq``."""
    if events is None:
        events = store.event_rows("work_parked")
    seqs = [e["seq"] for e in events if e.get("work_key") == work_key]
    return max(seqs) if seqs else \
        (store.queue_entry(work_key) or {}).get("enqueued_seq")


#: The driver's park sweep notifies only a park this recent (seconds,
#: on the driver's clock): allowlisting a chat must not page every
#: historical park. The direct park paths are fresh and unaffected.
PARK_NOTICE_WINDOW_S = 24 * 3600

#: Severities a park message is enqueued under: the driver's parks are
#: ``medium``, the recovery service's can be ``high``. The outbox
#: dedup includes severity, so "already sent" checks each.
PARK_SEVERITIES = ("medium", "high", "critical", "low", "info")


def park_missing_destinations(store, effective, work_key, park_seq):
    """The allowlisted chats with no outbox row for this park under any
    severity — the sweep sends a missed park to these only, never a
    second copy to a chat another path (the recovery service at
    ``high``) already reached."""
    key = park_key(work_key, park_seq)
    return [dest for dest in allowlisted_destinations(effective)
            if not any(store.find_notification(
                "work-parked", _identity(key, dest), sev) is not None
                for sev in PARK_SEVERITIES)]


def park_sent(store, effective, work_key, park_seq):
    """Whether every allowlisted chat already has an outbox row for this
    park, under any severity."""
    return not park_missing_destinations(store, effective, work_key,
                                         park_seq)


def park_key(work_key, park_seq):
    """The outbox key of one park's message (per chat: ``@<dest>``)."""
    return f"park:{work_key}:{park_seq}"


def next_action_for(reason, *, repo=None, issue=None):
    """The operator's next step for a park reason, ending with the exact
    CLI to run."""
    reason = str(reason or "")
    repo_arg = repo or "<checkout>"
    issue_arg = issue if issue is not None else "<n>"
    retry = (f"python3 -m factory_kit.run retry --repo {repo_arg}"
             f" --issue {issue_arg}")
    status = f"python3 -m factory_kit.run status --repo {repo_arg}"
    if reason == "open-blocking-findings":
        step = "Fix the open blocking findings on the branch, then retry"
    elif reason.startswith("review-"):
        step = "Inspect the review record, then retry"
    elif reason == "head-unreadable":
        step = "Check the bound workspace (its git head is unreadable)," \
            " then retry"
    else:
        step = "Inspect the work's status, resolve the cause, then retry"
    return f"{step}: {retry} (status: {status})"
