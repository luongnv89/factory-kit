#!/usr/bin/env python3
"""The advisory triage pass (issue #103, part 2 of #81).

Runs before opt-in, from the reconcile poll of open issues
(:meth:`factory_kit.recovery.service.RecoveryService.reconcile_once`
step a), which already holds each issue's title, body and labels and sees
new and edited issues on every pass. There is no intake hook.

For each open issue, only when ``flow.stages.triage.enabled``:

1. **Skip** when the stored verdict and the comment were both written for
   the issue's current title/body digest. The digest leaves labels,
   comments and the revision out, so the kit's own comment or label
   write never re-triggers triage.
2. **Ask** the engine (:mod:`.engine`) when there is no verdict for the
   current digest — a new issue or an edited one. The answers are closed
   values (engine failures are ``unknown``); :func:`~.routing.route`
   maps them to one verdict, which is stored on the issue's one verdict
   row. At most ``max_per_pass`` issues are worked per pass (asked, or
   their writes retried), so a first enablement over a large backlog, or
   a remote that keeps refusing writes, spreads across passes.
3. **Write** the comment (:func:`~.render.render_comment`) through
   :meth:`~factory_kit.publication.remote.RemotePort.upsert_issue_comment`
   — edited in place, created once — and the verdict's configured label
   through :meth:`~factory_kit.publication.remote.RemotePort.write_triage_labels`,
   removing the other configured triage labels. Then the comment id and
   the digest it was written for are stored on the verdict row. A
   failed write leaves that digest unset, so the next pass writes again
   from the stored answers without asking the engine a second time.

Triage only recommends: it never adds the opt-in label (the port refuses
it), creates no work row and grants nothing. Its events carry closed
values only, under a per-repo ``triage:<authority_key>#<issue>``
delivery id so history export and delete scope them.
"""

from __future__ import annotations

from factory_kit.config.flow import flow_of
from factory_kit.durable.store import IntakeStoreError
from factory_kit.publication.remote import LabelRefused, RemoteError

from . import routing
from .engine import EnginePending, TriageSubject
from .questions import DEFAULT_ENGINE, DEFAULT_LABELS, DEFAULT_QUESTIONS
from .render import MARKER, render_comment
from .routing import TriageAnswers, content_digest, route

__all__ = ["DEFAULT_MAX_PER_PASS", "TriageService", "triage_stage"]

#: Issues worked per pass — engine rounds plus comment/label write
#: retries — the bound on how long one reconcile pass spends on triage.
DEFAULT_MAX_PER_PASS = 5


def triage_stage(effective):
    """The effective ``flow.stages.triage`` settings of a config — a
    copy, with the #102 defaults filled in for a flow stored before
    those keys existed."""
    stage = dict((flow_of(effective).get("stages") or {})
                 .get("triage") or {})
    stage.setdefault("enabled", False)
    stage.setdefault("questions", dict(DEFAULT_QUESTIONS))
    stage["labels"] = {**DEFAULT_LABELS, **(stage.get("labels") or {})}
    stage.setdefault("engine", DEFAULT_ENGINE)
    return stage


def _label_names(labels):
    out = []
    for label in labels or ():
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name:
            out.append(name)
    return out


class TriageService:
    """Triage open issues and keep one comment per issue current.

    - ``store`` — :class:`IntakeStore`: the verdict row and the events.
    - ``registrations`` — the active registration supplies the
      ``authority_key`` a verdict is scoped by; an unregistered or
      removed repo is never triaged.
    - ``configs`` — ``{repo_id: effective}``; ``flow.stages.triage``
      decides whether the pass runs and supplies questions, labels and
      the engine name.
    - ``remote`` — the :class:`RemotePort` the comment and label go
      through.
    - ``engine`` — the :class:`~.engine.TriageEngine`
      (:func:`~.engine.engine_for` builds the configured one).
    """

    def __init__(self, store, registrations, configs, *, remote, engine,
                 max_per_pass=DEFAULT_MAX_PER_PASS):
        self.store = store
        self.registrations = registrations
        self.configs = dict(configs)
        self.remote = remote
        self.engine = engine
        self.max_per_pass = int(max_per_pass)

    def enabled(self, repo_id):
        """Whether ``flow.stages.triage`` is enabled for ``repo_id``."""
        effective = self.configs.get(repo_id)
        if effective is None:
            return False
        return triage_stage(effective).get("enabled") is True

    def run_pass(self, repo_id, issues):
        """Triage the polled open ``issues`` of ``repo_id``. Returns
        ``None`` when triage is disabled — then nothing ran: no engine
        call, no store write, no remote call. Otherwise a report of what
        each issue got."""
        if not self.enabled(repo_id):
            return None
        report = {"triaged": [], "synced": [], "unchanged": 0,
                  "pending": [], "deferred": [], "errors": []}
        reg = self.registrations.get(repo_id)
        if reg is None or reg.get("tombstone") or \
                not reg.get("authority_key"):
            report["skipped"] = "registration-inactive"
            return report
        effective = self.configs[repo_id]
        identity = effective.get("identity") or {}
        context = {
            "repo_id": repo_id,
            "authority_key": reg["authority_key"],
            "repository": f"{identity.get('owner')}/{identity.get('name')}",
            "stage": triage_stage(effective),
            "engine_ref": getattr(self.engine, "name", None)
            or triage_stage(effective).get("engine"),
            "budget": self.max_per_pass,
        }
        rows = sorted((i for i in issues or ()
                       if isinstance(i, dict) and
                       str(i.get("state") or "open").lower() == "open"),
                      key=lambda i: int(i.get("number") or 0))
        for issue in rows:
            try:
                number = int(issue.get("number"))
            except (TypeError, ValueError):
                continue
            if number < 1:
                continue
            try:
                self._triage_issue(context, number, issue, report)
            except (RemoteError, LabelRefused, IntakeStoreError) as exc:
                report["errors"].append(
                    {"issue": number, "error": type(exc).__name__})
        return report

    # ------------------------------------------------------------------ #

    def _triage_issue(self, context, number, issue, report):
        repo_id = context["repo_id"]
        stage = context["stage"]
        digest = content_digest(issue.get("title"), issue.get("body"))
        row = self.store.triage_verdict(repo_id, number)
        if row is not None and row["issue_digest"] == digest and \
                row.get("comment_digest") == digest:
            report["unchanged"] += 1
            return
        if context["budget"] <= 0:
            report["deferred"].append(number)
            return
        # Every issue that needs work spends the pass budget — an engine
        # round or a write retry — so a remote that keeps refusing the
        # writes never turns one pass into a write per open issue.
        context["budget"] -= 1
        if row is not None and row["issue_digest"] == digest:
            # The verdict is current but its comment or label never
            # landed: write them from the stored answers, no engine call.
            answers = TriageAnswers.parse(row["answers"])
            verdict = row["verdict"]
            outcome = "synced"
        else:
            subject = TriageSubject(
                repository=context["repository"], issue=number,
                title=str(issue.get("title") or ""),
                body=str(issue.get("body") or ""), issue_digest=digest)
            try:
                answers, cause = self.engine.answer_with_cause(
                    stage["questions"], subject)
            except EnginePending:
                report["pending"].append(number)
                return
            verdict = route(answers)
            row = self.store.record_triage_verdict(
                authority_key=context["authority_key"], repo_id=repo_id,
                issue=number, issue_digest=digest, answers=answers,
                verdict=verdict, engine_ref=context["engine_ref"])
            props = routing.event_properties(
                issue=number, answers=answers, verdict=verdict,
                engine_ref=context["engine_ref"], issue_digest=digest)
            props["cause"] = cause
            self.store.record_typed_event(
                "triage_verdict_recorded", properties=props,
                delivery_id=self.store.triage_delivery_id(
                    context["authority_key"], number))
            outcome = "triaged"
        label = stage["labels"][verdict]
        body = render_comment(answers, verdict=verdict,
                              questions=stage["questions"],
                              labels=stage["labels"])
        written = self.remote.upsert_issue_comment(
            number, MARKER, body, comment_id=row.get("comment_id"))
        self._write_label(number, label, stage["labels"],
                          _label_names(issue.get("labels")))
        self.store.set_triage_comment(repo_id, number, written["id"],
                                      comment_digest=digest)
        self.store.record_typed_event(
            "triage_comment_upserted",
            properties={"issue": number, "comment_id": str(written["id"]),
                        "outcome": written["outcome"], "verdict": verdict,
                        "label": label, "issue_digest": digest},
            delivery_id=self.store.triage_delivery_id(
                context["authority_key"], number))
        report[outcome].append({"issue": number, "verdict": verdict,
                                "comment": written["outcome"]})

    def _write_label(self, number, label, labels, current):
        """Apply the verdict's label and remove the other configured
        triage labels the issue carries. Nothing is sent when the issue
        already shows exactly that."""
        configured = list(dict.fromkeys(labels.values()))
        have = {c.casefold() for c in current}
        add = [] if label.casefold() in have else [label]
        remove = [c for c in configured
                  if c.casefold() != label.casefold()
                  and c.casefold() in have]
        if add or remove:
            self.remote.write_triage_labels(number, add=add, remove=remove,
                                            allowed=configured)
