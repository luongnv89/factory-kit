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

**Backstop (#105).** The pass also runs the intake regex filter
(:func:`factory_kit.intake.envelope.permission_prose_reason`) over the
body. A matched rule name forces ``needs-human`` whatever the engine
answered (:func:`~.routing.route`), is stored on the verdict row, carried
on the ``triage_verdict_recorded`` event and shown in the comment —
the rule name only, never the matched text. A stored verdict whose
backstop differs from the current one is triaged again. Intake accepts a
regex hit only once such a ``needs-human`` verdict is stored for the
issue's current title/body, so the #104 hold below keeps it back.

Triage only recommends: it never adds the opt-in label (the port refuses
it), creates no work row and grants nothing. Its events carry closed
values only, under a per-repo ``triage:<authority_key>#<issue>``
delivery id so history export and delete scope them.

Re-confirmation (#104) is the operator's authority, not triage's. While
the stage is enabled, an opted-in issue whose stored verdict is
``needs-human`` is held before dispatch (:func:`factory_kit.run.flow.triage_hold`)
until :meth:`TriageService.reconfirm` records a re-confirmation by a
verified, authorized login for that verdict's title/body digest. An
edit that yields a new ``needs-human`` verdict has a new digest and
needs a new re-confirmation. Re-confirming calls no remote, writes no
label, creates no work row and records no authorization evidence.
"""

from __future__ import annotations

from factory_kit.config.flow import flow_of
from factory_kit.config.schema import is_execution_authorized
from factory_kit.durable.store import IntakeStoreError
from factory_kit.intake.envelope import permission_prose_reason
from factory_kit.publication.remote import LabelRefused, RemoteError

from . import routing
from .engine import EnginePending, TriageSubject
from .questions import DEFAULT_ENGINE, DEFAULT_LABELS, DEFAULT_QUESTIONS
from .render import MARKER, render_comment
from .routing import TriageAnswers, content_digest, route

__all__ = ["DEFAULT_MAX_PER_PASS", "TriageService", "triage_stage"]

#: The only verdict that holds an opted-in issue (#104).
NEEDS_HUMAN = "needs-human"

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
        backstop = permission_prose_reason(issue.get("body"))
        row = self.store.triage_verdict(repo_id, number)
        # Current: recorded for this title/body and with this backstop. A
        # row recorded before the backstop existed (#105) is triaged
        # again, so a regex hit is never left on an older verdict.
        current = row is not None and row["issue_digest"] == digest and \
            row.get("backstop") == backstop
        if current and row.get("comment_digest") == digest:
            report["unchanged"] += 1
            return
        if context["budget"] <= 0:
            report["deferred"].append(number)
            return
        # Every issue that needs work spends the pass budget — an engine
        # round or a write retry — so a remote that keeps refusing the
        # writes never turns one pass into a write per open issue.
        context["budget"] -= 1
        if current:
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
            verdict = route(answers, backstop=backstop)
            row = self.store.record_triage_verdict(
                authority_key=context["authority_key"], repo_id=repo_id,
                issue=number, issue_digest=digest, answers=answers,
                verdict=verdict, engine_ref=context["engine_ref"],
                backstop=backstop)
            props = routing.event_properties(
                issue=number, answers=answers, verdict=verdict,
                engine_ref=context["engine_ref"], issue_digest=digest,
                backstop=backstop)
            props["cause"] = cause
            self.store.record_typed_event(
                "triage_verdict_recorded", properties=props,
                delivery_id=self.store.triage_delivery_id(
                    context["authority_key"], number))
            outcome = "triaged"
        label = stage["labels"][verdict]
        body = render_comment(answers, verdict=verdict,
                              questions=stage["questions"],
                              labels=stage["labels"], backstop=backstop)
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

    # ------------------------------------------------------------------ #

    def reconfirm(self, repo_id, issue, *, login, verified_login):
        """Re-confirm an opted-in issue whose stored verdict is
        ``needs-human``, so the lane may dispatch it (#104).

        ``login`` is the presented GitHub login (the CLI's ``--actor``,
        else the verified one); ``verified_login`` is the credential's
        login from ``RemotePort.actor_identity``, or ``None`` when it
        could not be read. Fails closed, in order:

        - ``registration-inactive`` — no active registration (returned
          only: there is no authority key to record an event under);
        - ``no-actor`` — an empty or malformed login;
        - ``forged-actor`` — no verified login, or one that differs from
          ``login`` (ignoring case);
        - ``not-authorized`` — ``login`` is not on
          ``authorization.github_actors`` or the execution policy does
          not authorize it;
        - ``no-verdict`` / ``not-needs-human`` — nothing to re-confirm.

        Each denial but the first records a typed
        ``triage_reconfirm_denied`` event. Success records the
        re-confirmation, bound to the stored verdict's ``issue_digest``,
        and a ``triage_reconfirmed`` event; re-confirming the same digest
        again returns ``already-reconfirmed`` and records nothing."""
        if type(issue) is not int or issue < 1:
            raise ValueError("issue must be a positive integer")
        reg = self.registrations.get(repo_id)
        if reg is None or reg.get("tombstone") or \
                not reg.get("authority_key"):
            return {"outcome": "denied", "reason": "registration-inactive",
                    "issue": issue}
        authority_key = reg["authority_key"]
        row = self.store.triage_verdict(repo_id, issue)
        login = str(login or "").strip()
        # Lazy: approval imports execution, whose lane imports run.flow,
        # and the driver there imports this module.
        from factory_kit.approval.service import _GITHUB_LOGIN_RE
        if not _GITHUB_LOGIN_RE.match(login):
            return self._deny(authority_key, issue, "no-actor", None, row)
        actor_ref = f"github:{login}"
        if not verified_login or \
                login.lower() != str(verified_login).strip().lower():
            return self._deny(authority_key, issue, "forged-actor",
                              actor_ref, row)
        effective = self.configs.get(repo_id) or {}
        allowlisted = next(
            (str(a) for a in (effective.get("authorization") or {})
             .get("github_actors") or () if str(a).lower() == login.lower()),
            None)
        if allowlisted is None or not is_execution_authorized(
                effective, github_actor=allowlisted):
            return self._deny(authority_key, issue, "not-authorized",
                              actor_ref, row)
        if row is None:
            return self._deny(authority_key, issue, "no-verdict",
                              actor_ref, row)
        if row["verdict"] != NEEDS_HUMAN:
            return self._deny(authority_key, issue, "not-needs-human",
                              actor_ref, row)
        actor_ref = f"github:{allowlisted}"
        rec = self.store.record_triage_reconfirmation(
            authority_key=authority_key, repo_id=repo_id, issue=issue,
            issue_digest=row["issue_digest"], actor_ref=actor_ref)
        if rec["created"]:
            self.store.record_typed_event(
                "triage_reconfirmed",
                properties={"issue": issue,
                            "issue_digest": row["issue_digest"],
                            "verdict": row["verdict"],
                            "actor_ref": actor_ref},
                delivery_id=self.store.triage_delivery_id(authority_key,
                                                          issue))
        return {"outcome": "reconfirmed" if rec["created"]
                else "already-reconfirmed",
                "issue": issue, "issue_digest": row["issue_digest"],
                "actor_ref": rec["actor_ref"]}

    def _deny(self, authority_key, issue, reason, actor_ref, row):
        self.store.record_typed_event(
            "triage_reconfirm_denied",
            properties={"issue": issue, "reason": reason,
                        "actor_ref": actor_ref,
                        "issue_digest": row["issue_digest"] if row else None,
                        "verdict": row["verdict"] if row else None},
            delivery_id=self.store.triage_delivery_id(authority_key, issue))
        return {"outcome": "denied", "reason": reason, "issue": issue}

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
