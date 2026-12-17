"""Read-only local observation of factory work.

This module is the shared status projection used by both status front
doors. It reads durable rows and the local git worktrees only: no remote
API, no registration lookup, no execution-runtime probe, and no state is
created or written.
"""

from __future__ import annotations

import subprocess

from factory_kit.durable.store import _iso_to_epoch
from factory_kit.run import override as _run_override


def git_read(cwd, *argv, git_bin="git"):
    """Read-only worktree probe; ``None`` when it cannot answer —
    callers classify, never guess a head."""
    if not cwd:
        return None
    try:
        proc = subprocess.run(
            [git_bin, "-C", str(cwd), *argv],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def work_status(repo, store, effective, *, git, now):
    """One block per known work — durable state and local git only."""
    blocks = []
    for work in store.work_rows():
        work_key = work["work_key"]
        queued = store.queue_entry(work_key)
        records = store.attempt_record_rows(work_key)
        impl = [r for r in records if r["role"] == "implementation"]
        rev = [r for r in records if r["role"] == "review"]
        workspace = records[-1].get("workspace") if records else None
        head = git(workspace, "rev-parse", "HEAD")
        evidence = store.latest_evidence(work_key)
        preview = store.latest_preview(work_key) or {}
        live = store.live_approval_request(work_key) or {}
        requests = store.approval_request_rows(work_key) if not live else []
        last = requests[-1] if requests else {}
        smoke_age = (round(now - _iso_to_epoch(preview.get("observed_at")))
                     if preview.get("state") == "verified" else None)
        merge_rows = store.merge_intent_rows(work_key)
        last_merge = merge_rows[-1] if merge_rows else None
        blocks.append({
            "issue": work.get("issue"),
            "work_key": work_key,
            "state": work.get("state"),
            "state_reason": work.get("parked_reason"),
            "queue_state": (queued or {}).get("state"),
            "queue_reason": (queued or {}).get("reason"),
            "attempts": {"implementation": len(impl),
                         "review": len(rev)},
            "head_sha": head,
            "linked_pr": work.get("linked_pr"),
            "verification": {
                "status": (evidence or {}).get("status"),
                "reason": (evidence or {}).get("reason"),
            },
            "preview": {
                "state": preview.get("state", "none"),
                "url": preview.get("url"),
                "smoke_age_s": smoke_age,
            },
            "approval": {
                "request_id": live.get("request_id"),
                "state": live.get("state") or last.get("state") or "none",
                "expires_epoch": live.get("expires_epoch"),
            },
            "merge": {
                "state": (last_merge or {}).get("state"),
                "merge_sha": (last_merge or {}).get("merge_sha"),
            },
            "flow_override": _run_override.status_block(
                store, effective, work_key),
        })
    return {"repo": repo, "work": blocks}
