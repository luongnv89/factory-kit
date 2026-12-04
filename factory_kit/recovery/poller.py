#!/usr/bin/env python3
"""Issue observation port — the GitHub read seam for periodic
reconciliation (issue #13 / Task 2.8, PRD §3.2 F06, §5.1).

The reconciler never reads chat history and never invents a scheduler:
``hermes cron`` (per the boundary map) calls the pass, and this port is
the only way GitHub issue state enters it. Two implementations ship:

- :class:`GhIssuePoller` — thin ``gh`` adapter: ``issue list`` for the
  open-issue set (dropped-webhook discovery, A4) and ``issue view`` for
  the targeted re-observation of known work (revoked-permission and
  closed-issue discovery, A4/A6), plus the issue timeline for who
  applied the opt-in label. Read-only — it carries no mutation verb, so
  a reconciliation pass can never become a remote effect.
- :class:`ScriptedIssueSource` — the deterministic fixture: in-memory
  issue rows plus injectable faults (outage, rate-limit with retry
  guidance) so the backoff/stale criteria test honestly.

Each observed issue normalizes into the same envelope shape the webhook
adapter produces, so the intake decision pipeline cannot tell the
channels apart — that is exactly what "webhook, polling and restart
agree" requires (F02/F06).

The reconciliation sender is the actor of the latest ``labeled`` event
for the opt-in label (#68) — the polling analogue of a webhook's
``sender`` — and never the issue author. When that actor cannot be read
or no such event exists, the observation carries an empty sender and
``sender_unavailable``, and intake denies it ``label-actor-unavailable``.
"""

from __future__ import annotations

import json as _json
import subprocess

from factory_kit.publication.remote import (
    RemoteError,
    _retry_after_hint,
)

__all__ = [
    "GhIssuePoller",
    "ScriptedIssueSource",
    "issue_observation",
    "select_label_actor",
]

# The row key both sources fill with the opt-in label's actor: a login,
# or None when the timeline was unreadable or holds no usable event.
LABEL_ACTOR = "label_actor"


def select_label_actor(events, label):
    """The login that applied ``label`` most recently, from the issue's
    ``labeled`` events (oldest first, as GitHub orders the timeline), or
    ``None``. The label name matches exactly, as intake compares the
    opt-in label. The latest matching event decides alone: when its
    actor is missing, an earlier labeler is not the one who opted in
    now, so the answer is ``None`` rather than that earlier actor."""
    latest = None
    for event in events:
        if isinstance(event, dict) and event.get("label") == label:
            latest = event
    actor = latest.get("actor") if latest is not None else None
    return actor if isinstance(actor, str) and actor else None


def _with_label_actor(row, label, read_events):
    """Attach the opt-in label's actor to a polled row carrying the
    label. Rows without it are denied before any actor check, so they
    pay for no timeline read. An unreadable timeline is this issue's
    problem only: it records None instead of failing the whole pass."""
    names = [l.get("name") for l in row.get("labels") or []
             if isinstance(l, dict)]
    if label not in names:
        return row
    try:
        events = read_events(row.get("number"))
    except RemoteError:
        row[LABEL_ACTOR] = None
    else:
        row[LABEL_ACTOR] = select_label_actor(events, label)
    return row


def issue_observation(repo_id, full_name, issue, *, delivery_id):
    """Shape one polled issue row into the fields the reconciliation
    channel consumes — a closed observation reaches intake as the
    ``closed`` action so the revocation path lands (A4)."""
    labels = [l.get("name", "") for l in (issue.get("labels") or [])
              if isinstance(l, dict)]
    state = str(issue.get("state") or "").lower()
    # Who applied the opt-in label, never the author: the author did
    # not necessarily opt in (#68).
    sender = issue.get(LABEL_ACTOR) or ""
    return {
        "delivery_id": delivery_id,
        "channel": "reconciliation",
        "repo_id": repo_id,
        "repository": full_name,
        "issue": issue.get("number"),
        # A closed observation is the revocation path; anything else is
        # the reconcile-as-edited path (current labels decide).
        "action": "closed" if state == "closed" else "reconcile",
        "sender": sender,
        "sender_unavailable": not sender,
        "labels": labels,
        "issue_title": issue.get("title") or "",
        "issue_body": issue.get("body") or "",
        "issue_revision": issue.get("updated_at")
        or issue.get("updatedAt") or "",
    }


class GhIssuePoller:
    """Read-only GitHub issue source over the scoped ``gh`` credential.

    Same discipline as :class:`GhCliRemote`: one subprocess per call,
    arguments built from validated fields, and no retry loop — the
    reconciler owns scheduling/backoff so this port stays honest about
    what one observation attempt did.
    """

    def __init__(self, repo_id, full_name, *, opt_in_label="factory-kit",
                 gh_bin="gh", timeout_s=60):
        self.repo_id = repo_id
        self.full_name = full_name
        self.opt_in_label = opt_in_label
        self.gh_bin = gh_bin
        self.timeout_s = timeout_s

    def _exec(self, argv):
        try:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=self.timeout_s, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RemoteError(f"{argv[0]} timed out: {exc}") from exc
        except OSError as exc:
            raise RemoteError(f"{argv[0]}: {exc}") from exc
        if proc.returncode != 0:
            raise RemoteError(
                f"{' '.join(argv[:2])} exited {proc.returncode}: "
                f"{proc.stderr.strip()[:200]}",
                retry_after=_retry_after_hint(proc.stderr))
        return proc.stdout

    def _run(self, argv):
        stdout = self._exec(argv)
        try:
            return _json.loads(stdout or "{}")
        except ValueError as exc:
            raise RemoteError(
                f"{argv[0]} unparsable output: {exc}") from exc

    def poll_issues(self, *, limit=200) -> list:
        """The current open-issue set — the dropped-webhook discovery
        read. One observation per issue; intake decides eligibility from
        the *current* label set, so a label removed since the webhook
        is seen revoked rather than skipped."""
        out = self._run([self.gh_bin, "issue", "list",
                         "--repo", self.full_name,
                         "--state", "open", "--limit", str(int(limit)),
                         "--json",
                         "number,title,body,labels,updatedAt,author"])
        return [_with_label_actor(row, self.opt_in_label,
                                  self._labeled_events)
                for row in (out if isinstance(out, list) else [])
                if isinstance(row, dict)]

    def observe_issue(self, number) -> dict | None:
        """Targeted re-observation of one known issue — state, labels
        and revision *now*. ``None`` when the issue does not exist —
        a clean answer, distinct from an unreachable remote (which
        raises)."""
        out = self._run([self.gh_bin, "issue", "view", str(number),
                         "--repo", self.full_name,
                         "--json",
                         ("number,title,body,labels,state,updatedAt,"
                          "author")])
        if not isinstance(out, dict) or out.get("number") is None:
            return None
        out["state"] = str(out.get("state") or "").lower()
        return _with_label_actor(out, self.opt_in_label,
                                 self._labeled_events)

    def _labeled_events(self, number):
        """Every ``labeled`` event on the issue as ``{"label", "actor",
        "created_at"}``, oldest first — paginated, one compact JSON
        object per output line. jq only projects; which label counts is
        :func:`select_label_actor`'s decision, in Python."""
        stdout = self._exec([
            self.gh_bin, "api",
            f"repos/{self.full_name}/issues/{int(number)}/timeline",
            "--paginate",
            "--jq", '.[] | select(.event == "labeled") | '
                    "{label: .label.name, actor: .actor.login, "
                    "created_at: .created_at} | @json"])
        events = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = _json.loads(line)
            except ValueError as exc:
                raise RemoteError("issue timeline unparsable") from exc
            if not isinstance(event, dict):
                raise RemoteError("issue timeline unparsable")
            events.append(event)
        return events


class ScriptedIssueSource:
    """Deterministic fixture issue source — the poller analogue for
    tests. ``issues`` maps ``{number: row}`` where a row carries
    ``title``, ``body``, ``labels`` (list of ``{"name": …}`` or plain
    strings), ``state`` (``open``/``closed``), ``updated_at``,
    ``author`` (``{"login": …}`` or a string) and ``timeline`` — the
    issue's ``labeled`` events, oldest first, each ``{"label", "actor",
    "created_at"}``. The label actor comes only from ``timeline``: a row
    without one has no actor, whoever its author is.

    ``faults`` injects failures per verb: ``"poll"`` / ``"observe"`` /
    ``"timeline"`` (every issue) or ``("timeline", number)`` (one issue) →
    ``"down"`` (unreachable), ``"raise"``, or ``{"kind": "rate-limit",
    "retry_after": N}``. A callable fault is invoked per call so a test
    can fail N times then recover — connectivity flapping is scripted,
    never random.
    """

    def __init__(self, repo_id, full_name, *, issues=None, faults=None,
                 opt_in_label="factory-kit"):
        self.repo_id = repo_id
        self.full_name = full_name
        self.opt_in_label = opt_in_label
        self.issues = dict(issues or {})
        self.faults = dict(faults or {})
        self.calls = []

    @staticmethod
    def _row(number, row):
        labels = [{"name": l} if isinstance(l, str) else l
                  for l in row.get("labels") or []]
        author = row.get("author")
        if isinstance(author, str):
            author = {"login": author}
        return {"number": number, "title": row.get("title") or "",
                "body": row.get("body") or "",
                "labels": labels,
                "state": str(row.get("state") or "open").lower(),
                "updated_at": row.get("updated_at") or "",
                "author": author or {"login": ""}}

    def _fault(self, op):
        fault = self.faults.get(op)
        if callable(fault):
            fault = fault()
        if isinstance(fault, dict):
            if fault.get("kind") == "rate-limit":
                raise RemoteError(
                    f"{op} rate-limited",
                    retry_after=fault.get("retry_after"))
            fault = fault.get("kind")
        if fault in ("down", "raise"):
            raise RemoteError(f"{op}: remote unreachable")
        return fault

    def poll_issues(self, *, limit=200) -> list:
        self.calls.append("poll")
        self._fault("poll")
        rows = [self._row(n, r) for n, r in sorted(self.issues.items())
                if str(r.get("state") or "open").lower() == "open"]
        return [_with_label_actor(row, self.opt_in_label,
                                  self._labeled_events)
                for row in rows[: int(limit)]]

    def observe_issue(self, number) -> dict | None:
        self.calls.append(("observe", number))
        self._fault("observe")
        row = self.issues.get(int(number))
        if row is None:
            return None
        return _with_label_actor(self._row(int(number), row),
                                 self.opt_in_label, self._labeled_events)

    def _labeled_events(self, number):
        self._fault(("timeline", number))
        self._fault("timeline")
        row = self.issues.get(int(number)) or {}
        return [dict(e) for e in row.get("timeline") or []]
