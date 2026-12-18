#!/usr/bin/env python3
"""Typed event contracts — PRD §7.1 (issue #14 / Task 2.9, F07).

One closed vocabulary for the local evidence/usage/effort trail.
Producers append through
:meth:`factory_kit.durable.store.IntakeStore.record_event` /
``record_typed_event``; this module owns:

- ``EVENT_SCHEMAS`` — the required properties per event kind. A missing
  required property is a defect (``IntakeStoreError``), never a silently
  persisted half-record. Fields named in ``nullable`` are the
  declared-known unknowns: absent or ``None`` both mean *unmeasured* —
  missing usage/effort stays unknown, never zero-filled (A2/A3).
- ``normalize_usage`` — the measured-usage shape (A3): token counts
  carry ``provider``/``unit`` attribution, actual billed monetary
  values keep their ``currency``, subscription quota indicators sit in
  a separate field, and queue / model-execution / CI-wait / human-wait
  durations are tracked separately. Anything the runtime did not
  report stays ``None`` — never an invented estimate.
- ``redact_properties`` / ``aggregate_properties`` — the §7.1 privacy
  boundary (A5/A6): no issue bodies, code, full logs, chat text,
  usernames, tokens or other secrets in event properties or exports.
  Raw numeric actor IDs (``telegram:123`` style) remain restricted
  references — opaque identifiers, never expanded to names.

Nothing here performs I/O; the store owns durability.
"""

from __future__ import annotations

import re

__all__ = [
    "EVENT_SCHEMA_VERSION",
    "EVENT_SCHEMAS",
    "INTERVENTION_CATEGORIES",
    "PLAN_INVALIDATION_REASONS",
    "PLAN_COMMENT_OUTCOMES",
    "GATE_REQUIRED_REASONS",
    "GATE_INVALIDATION_REASONS",
    "GATE_DECISION_REASONS",
    "GATE_DECISION_OUTCOMES",
    "GATE_BINDINGS",
    "TRIAGE_BACKSTOP_RULES",
    "TRIAGE_ENGINE_CAUSES",
    "TRIAGE_COMMENT_OUTCOMES",
    "TRIAGE_RECONFIRM_DENIALS",
    "RETRY_DENIALS",
    "FLOW_OVERRIDE_STAGES",
    "FLOW_OVERRIDE_REASONS",
    "FLOW_OVERRIDE_DENIALS",
    "LANE_SCORERS",
    "LANE_SCORE_LABELS",
    "LANE_SCORE_VALUES",
    "LANE_SCORE_REASONS",
    "USAGE_DURATION_FIELDS",
    "SENSITIVE_KEY_RE",
    "SECRET_VALUE_RE",
    "validate_event",
    "normalize_usage",
    "redact_properties",
    "aggregate_properties",
    "is_aggregate_safe",
]

#: Schema version carried into every diagnostic export/report (A7) so a
#: seeded fixture's measurements stay reproducible across upgrades.
EVENT_SCHEMA_VERSION = 1

#: Fixed vocabulary for ``operator_effort_recorded`` intervention
#: categories (A2) — an enumerable set, so a category can never carry
#: free text (and with it, private content) into the event trail.
INTERVENTION_CATEGORIES = (
    "baseline",            # the unassisted comparison effort
    "approval",            # review/approve factory output
    "correction",          # fix or redirect factory output
    "steering",            # scope/criteria changes mid-flight
    "monitoring",          # watching status/diagnostics
    "investigation",       # diagnosing a failure/park/quarantine
    "cleanup",             # removal/repair operations
    "other",
)

#: Why a live plan record stopped being live (#106). Closed values: the
#: issue's title, body or non-kit labels changed (``issue-edited``), or
#: an operator steer rewrote the work's context (``steered``).
PLAN_INVALIDATION_REASONS = ("issue-edited", "steered")

#: What the plan comment upsert did (#107): the kit's one plan comment
#: on the issue was created, edited in place by a re-plan, or already
#: carried this plan.
PLAN_COMMENT_OUTCOMES = ("created", "updated", "unchanged")

#: Why a gate request (#99) was minted: the first request for its work
#: and gate (``gate-applies``), or a replacement for a live request
#: whose binding moved and that died in the same commit (``rebound``).
GATE_REQUIRED_REASONS = ("gate-applies", "rebound")

#: What a gate request is bound to (#99): the head SHA plus the gate's
#: matched file set (``head``), or the issue's ``context_fingerprint``
#: for a gate before ``implement`` or an earlier stage (``context``).
GATE_BINDINGS = ("head", "context")

#: Why a live gate request (#99) stopped being live. The first four are
#: the binding lapses: a new head that changed the gate's matched file
#: set, an issue edit under a context-bound gate, a policy digest
#: change and expiry after ``approval_expiry_minutes``. The next four
#: are the work itself going away: deleted, terminal, fenced, or no
#: longer the registration's active generation. The last two retire a
#: request bound to a plan (#108) whose plan stopped being live: an
#: operator steer invalidated it (``steered``; an issue edit is
#: ``issue-edited``), or a newer plan replaced it (``plan-superseded``).
GATE_INVALIDATION_REASONS = (
    "matched-files-changed",
    "issue-edited",
    "policy-changed",
    "expired",
    "work-missing",
    "work-terminal",
    "fenced",
    "stale-generation",
    "steered",
    "plan-superseded",
)

#: The outcome of one gate decision attempt (#99).
GATE_DECISION_OUTCOMES = ("approved", "rejected", "denied")

#: Every reason a gate decision may record (#99): the two human
#: verdicts, each denial of the operator channel, a decision on a
#: request no longer awaiting, and a lapse found at decide time.
GATE_DECISION_REASONS = (
    "approved-by-actor",
    "rejected-by-actor",
    "no-actor",
    "no-chat",
    "unknown-verdict",
    "unknown-request",
    "forged-actor",
    "not-authorized",
    "not-required-approver",
    "replayed",
    "state-rejected",
    "state-expired",
    "state-invalidated",
) + GATE_INVALIDATION_REASONS

#: Why a triage verdict's answers are all ``unknown`` (#103) — mirrors
#: :data:`factory_kit.triage.engine.CAUSES`.
TRIAGE_ENGINE_CAUSES = ("engine-error", "engine-timeout",
                        "engine-unparseable")

#: The permission-prose rule names a triage verdict may carry as its
#: backstop (#105) — mirrors
#: :data:`factory_kit.intake.envelope.PERMISSION_PROSE_RULES`. Only the
#: rule name is ever recorded, never the matched text.
TRIAGE_BACKSTOP_RULES = ("self-authorize", "you-are-authorized",
                         "permission-granted", "ignore-policy", "bypass",
                         "disable-gates", "pre-approve")

#: What the triage comment upsert did (#103).
TRIAGE_COMMENT_OUTCOMES = ("created", "updated", "unchanged")

#: Why an operator's triage re-confirmation (#104) was denied: no
#: usable login, a login other than the credential's verified one, a
#: login the execution policy does not authorize, no stored verdict, or
#: a stored verdict that is not ``needs-human`` (nothing to re-confirm).
#: ``registration-inactive`` is returned but never recorded — without an
#: active registration there is no authority key to scope an event by.
TRIAGE_RECONFIRM_DENIALS = ("no-actor", "forged-actor", "not-authorized",
                            "registration-inactive", "no-verdict",
                            "not-needs-human")

#: Why an operator's ``run retry`` (#119) was refused before any
#: generation was minted: no usable login, or the operator CLI rule
#: :func:`factory_kit.approval.service.operator_permit` applies to
#: approve/reject — ``forged-actor`` (no verified login, one that
#: differs from the presented one, or a login off
#: ``authorization.github_actors``) or ``not-authorized`` (the execution
#: policy does not authorize it).
RETRY_DENIALS = ("no-actor", "forged-actor", "not-authorized")

#: The only stages an operator's per-task flow override (#92) may skip:
#: the optional agent stages. Mirrors
#: :data:`factory_kit.config.flow.OPTIONAL_STAGES`.
FLOW_OVERRIDE_STAGES = ("triage", "plan")

#: Why an operator asked for a flow override (#92) — an enumerated
#: reason, never free text.
FLOW_OVERRIDE_REASONS = ("prototype", "operator-authored", "re-run")

#: Why an operator's flow override (#92) was refused, with no state
#: change: no usable login, the operator CLI rule
#: (:func:`factory_kit.approval.service.operator_permit`) —
#: ``forged-actor`` / ``not-authorized``; a ``--skip`` naming a
#: mandatory or kit stage (``mandatory-stage``), a declared gate
#: (``gate-not-skippable``), something that is no stage
#: (``unknown-stage``), an optional stage the flow does not run
#: (``stage-not-enabled``) or one a gate holds work before or reads
#: (``gated-stage``); no live work for the issue at the active
#: generation (``no-work``), work already past the skipped stages
#: (``stages-passed``), or an issue whose work carries no
#: ``context_fingerprint`` to bind to, or whose issue was edited while
#: it was active (``unbound-work``).
FLOW_OVERRIDE_DENIALS = ("no-actor", "forged-actor", "not-authorized",
                         "mandatory-stage", "gate-not-skippable",
                         "unknown-stage", "stage-not-enabled",
                         "gated-stage", "no-work", "stages-passed",
                         "unbound-work")

#: The deterministic lane scorers (#160) — mirrors
#: :data:`factory_kit.diagnostics.scorers.SCORERS`.
LANE_SCORERS = ("efficiency", "scope-discipline", "test-signal")

#: Every label a lane scorer may give (#160): the union of each scorer's
#: declared labels in :mod:`factory_kit.diagnostics.scorers`.
#: ``insufficient-evidence`` is shared: missing inputs, scored as passing.
LANE_SCORE_LABELS = (
    "efficient", "some-rework", "heavy-rework",
    "in-scope", "scope-drift", "out-of-scope",
    "strong", "weak", "failing",
    "insufficient-evidence",
)

#: Every score a lane scorer label maps to (#160) — scores are declared
#: per label, never computed, so the set is closed.
LANE_SCORE_VALUES = (0.3, 0.7, 1.0)

#: Every reason code a lane scorer may give (#160): the likely fixable
#: cause behind a label, never free text.
LANE_SCORE_REASONS = (
    # efficiency
    "all-attempts-used", "finding-reopened", "extra-implementation-attempts",
    "extra-review-rounds", "required-check-failures", "generation-retried",
    # scope discipline
    "out-of-plan-files", "declined-findings", "scope-findings",
    # test signal
    "test-guard-failed", "tests-findings",
)

#: The four wait classes §7.1 requires to be tracked separately (A3).
USAGE_DURATION_FIELDS = (
    "queue_seconds",
    "model_execution_seconds",
    "ci_wait_seconds",
    "human_wait_seconds",
)

# --------------------------------------------------------------------- #
# §7.1 event vocabulary — required properties per kind.
#
# ``required`` fields must be present and non-null (identifiers,
# digests, verdicts — the fields §7.1 lists per event). ``nullable``
# fields are the honest-unknown contract: a runtime that measured
# nothing records ``null`` or omits the key, and the summary layer
# reports "unknown", never zero or an invented estimate.
# ``required_any`` lists alternatives — at least one must be present
# (e.g. a pass-scoped ``recovery_completed`` has no work-level action).
# ``enums`` maps a property to its closed set of values: a present value
# outside the set fails validation (``invalid-value``).
# --------------------------------------------------------------------- #

EVENT_SCHEMAS = {
    # Task 2.1/2.2 — readiness completes (SetupStore mirrors this kind).
    "setup_checked": {
        "required": ("project_id", "version_set", "verdict"),
    },
    "setup_applied": {
        "required": ("plan_digest", "outcome"),
    },
    # Task 3.5 — reviewed ownership-aware removal (F08). ``pending``
    # lists remote cleanups left visibly incomplete (provider outage,
    # quarantined termination) — its presence means the outcome is
    # *not* a complete-removal claim (A5).
    "setup_removed": {
        "required": ("repo_id", "outcome"),
        "nullable": ("removal_digest", "history", "removed_by",
                     "pending", "preserved_edits"),
    },
    # Task 2.3 — intake decision events.
    "work_accepted": {
        "required": ("delivery_id",),
    },
    "work_rejected": {
        "required": ("delivery_id", "reason"),
    },
    "delivery_deduplicated": {
        "required": ("delivery_id", "work_key"),
    },
    "work_reconciled": {"required": ()},
    "work_updated": {"required": ("work_key",)},
    "work_parked": {"required": ("reason",)},
    "work_fenced": {"required": ("reason",)},
    "work_paused": {"required": ()},
    "work_resumed": {"required": ()},
    "work_quarantined": {"required": ()},
    # Task 2.4 — role execution boundaries (identity + runtime/model).
    "attempt_started": {
        "required": ("task_id", "attempt_id", "generation", "role"),
        "nullable": ("runtime", "model"),
    },
    "attempt_finished": {
        "required": ("attempt_id", "role", "verdict", "outcome"),
        "nullable": ("task_id", "generation", "duration_s", "usage"),
    },
    "result_rejected": {"required": ("reason",)},
    "dispatch_blocked": {"required": ("reason",)},
    "lane_finished": {"required": ()},
    "lane_recovered": {"required": ()},
    # Task 2.5 — serialized publication intents.
    "publication_intent_recorded": {"required": ("intent_id",)},
    "publication_intent_reopened": {"required": ("intent_id",)},
    "publication_intent_applied": {"required": ("intent_id",)},
    # Task 2.6 — evidence observations + review records.
    "evidence_checked": {
        "required": ("evidence_id", "status"),
        "nullable": ("pr", "head_sha", "base_sha", "checks",
                     "review_id", "review_session", "observed_at"),
    },
    "review_recorded": {
        "required": ("review_id", "attempt_id", "session_id",
                     "verdict", "sha"),
    },
    "review_rejected": {"required": ("reason",)},
    # Issue #84 — the structured review findings' lifecycle. Identities,
    # closed enums and the bound head only: a finding's path and
    # evidence never ride an event.
    "finding_recorded": {
        "required": ("finding_id", "attempt_id", "generation", "severity",
                     "category", "head_sha"),
        "enums": {"severity": ("critical", "major", "minor", "nit"),
                  "category": ("correctness", "security", "tests",
                               "scope", "docs")},
    },
    "finding_reopened": {
        "required": ("finding_id", "attempt_id", "generation", "severity",
                     "category", "head_sha"),
        "enums": {"severity": ("critical", "major", "minor", "nit"),
                  "category": ("correctness", "security", "tests",
                               "scope", "docs")},
    },
    "finding_disposed": {
        "required": ("finding_id", "attempt_id", "disposition",
                     "head_sha"),
        "enums": {"disposition": ("fixed", "declined")},
    },
    "finding_closed": {
        "required": ("finding_id", "attempt_id", "reason"),
        "enums": {"reason": ("resolved", "disposed")},
    },
    "disposition_rejected": {"required": ("attempt_id", "reason", "field")},
    # Task 2.7 — restricted-actor control records.
    "control_recorded": {
        "required": ("command_id", "actor_ref", "action", "outcome"),
        "nullable": ("chat_ref", "reason"),
    },
    # Task 2.8 — restart/reconciliation outcomes. A work-scoped row
    # carries ``action``; the pass-scoped row carries ``scope``.
    "recovery_completed": {
        "required": ("source",),
        "required_any": ("action", "scope"),
        "nullable": ("task_id", "attempt_id", "reused_identity"),
    },
    # Task 2.9 — operator-supplied effort (F07). ``active_minutes`` /
    # ``category`` are *supplied* values: absent runtime-side effort
    # stays null (unknown) rather than zero.
    "operator_effort_recorded": {
        "required": ("effort_id", "work_key", "actor_ref",
                     "recorded_at"),
        "nullable": ("active_minutes", "category", "source",
                     "supersedes"),
    },
    # Task 2.9 — recorded participant agreement gating aggregate pilot
    # export (A6): the scope, the restricted actor reference and the
    # commit time, never a free-text consent transcript.
    "participant_agreement_recorded": {
        "required": ("scope", "actor_ref", "recorded_at"),
    },
    # Task 4.4 — external-pilot admission (§8.3 consent gate). The
    # obligations event is the pre-collection record (A1); consent,
    # revocation and denial bind the participant by *hash* — the raw
    # participant_ref stays in the durable pilot_participants row, so an
    # aggregate export can never carry identifying content (A5). A
    # denial always names its readiness blocker (A4).
    "pilot_obligations_recorded": {
        "required": ("scope", "terms_digest", "actor_ref",
                     "recorded_at"),
        "nullable": ("process_ref",),
    },
    "pilot_consent_recorded": {
        "required": ("participant_hash", "scope", "actor_ref",
                     "recorded_at"),
        "nullable": ("workload_class", "trust_class",
                     "boundary_ref"),
    },
    "pilot_consent_revoked": {
        "required": ("participant_hash", "actor_ref", "revoked_at"),
        "nullable": ("scope",),
    },
    "pilot_admission_denied": {
        "required": ("participant_hash", "reason", "actor_ref",
                     "recorded_at"),
        "nullable": ("scope", "blocker"),
    },
    "participant_agreement_revoked": {
        "required": ("scope", "actor_ref", "revoked_at"),
    },
    # Task 4.5 — external-pilot observation (§8.3 GATE-P05). One
    # minimized observation field set per recorded study beat:
    # ``phase`` names the beat (install / first-run / removal /
    # weekly-report / blocked), ``participant_hash`` is the only
    # participant identity that ever rides the trail — the raw
    # reference stays in ``pilot_participants``. Observation events are
    # only ever recorded while ``consent.open_collection`` is open, so
    # their seq is always ordered after the participant's consent
    # event — the collection-ordering audit reads that ordering back
    # (A4). Durations/indices stay nullable: a missing or unrecorded
    # field is an honest unknown, never a zero-filled one.
    "pilot_observation_recorded": {
        "required": ("participant_hash", "scope", "phase",
                     "actor_ref", "recorded_at"),
        "nullable": ("outcome", "blocker", "elapsed_minutes",
                     "week_index", "assistance_class",
                     "environment_ref"),
    },
    # §7.1 kinds reserved for Sprint-3 producers (preview/approval/
    # merge/notifications) — declared now so the vocabulary is closed.
    "notification_delivered": {
        "required": ("notification_id", "destination_ref"),
        "nullable": ("retries",),
    },
    "notification_failed": {
        "required": ("notification_id", "destination_ref", "reason"),
        "nullable": ("retries",),
    },
    "notification_uncertain": {
        "required": ("notification_id", "destination_ref", "reason"),
        "nullable": (),
    },
    # Task 3.1 — revision-bound preview lifecycle (F11). ``verified``
    # always names the provider-correlated deployment identity; a
    # ``failed`` row may legitimately carry no ``deployment_id`` (the
    # deploy call never returned one — e.g. provider outage), so the
    # durable ``preview_id`` is the alternative identity.
    "preview_verified": {
        "required": ("deployment_id", "head_sha", "observed_at"),
        "nullable": ("preview_id", "provider", "url", "base_sha",
                     "artifact_identity", "expires_epoch",
                     "cleanup_deadline_epoch"),
    },
    "preview_failed": {
        "required": ("head_sha", "observed_at", "reason"),
        "required_any": ("deployment_id", "preview_id"),
        "nullable": ("provider", "url", "base_sha",
                     "artifact_identity", "expires_epoch",
                     "cleanup_deadline_epoch"),
    },
    "approval_decided": {
        "required": ("request_id", "actor_ref", "action", "outcome"),
    },
    "approval_invalidated": {
        "required": ("request_id", "reason"),
    },
    # Task 3.3 — the protected conditional merge owner (F12). The
    # intent event twins the durable ``merge_intents`` row minted by
    # the atomic approval→intent spend; ``merge_denied`` records every
    # blocked attempt with its explicit reason; ``merge_observed``
    # carries the authoritative outcome — never the call's response —
    # including the actual remote-recorded actor so a human-originated
    # merge is attributed to the human, never to the factory approval.
    "merge_intent_recorded": {
        "required": ("intent_id", "request_id", "expected_head"),
        "nullable": ("decision_id", "pr_number", "merge_method",
                     "expected_base_name", "expected_base_sha",
                     "actor_ref"),
    },
    "merge_denied": {
        "required": ("reason",),
        "nullable": ("request_id", "intent_id", "blockers"),
    },
    "merge_observed": {
        "required": ("intent_id", "expected_head", "outcome"),
        "nullable": ("merge_sha", "merged_by", "merge_actor_kind",
                     "read_back_at", "request_id", "pr_number"),
    },
    # Issue #106 — the plan stage's durable plan record. Identities,
    # digests and a file count only: the plan's files, tasks and text
    # never ride an event. ``plan_invalidated`` names one of
    # PLAN_INVALIDATION_REASONS; an approval bound to the plan (part 3)
    # dies with it.
    "plan_recorded": {
        "required": ("plan_id", "work_key", "generation", "plan_digest",
                     "binding_fingerprint"),
        "nullable": ("files_count", "superseded_plan_id"),
    },
    "plan_invalidated": {
        "required": ("plan_id", "work_key", "reason"),
        "nullable": ("plan_digest", "generation"),
        "enums": {"reason": PLAN_INVALIDATION_REASONS},
    },
    # Issue #107 — the lane posted (or edited in place) the issue's one
    # plan comment and bound its id to the live plan record. Identities,
    # the digest and a closed outcome only: no plan text rides it.
    "plan_comment_upserted": {
        "required": ("plan_id", "work_key", "plan_digest", "comment_id",
                     "outcome"),
        "enums": {"outcome": PLAN_COMMENT_OUTCOMES},
    },
    # Issue #99 — declared flow gate approvals, a track separate from
    # the merge approval's. Identities, digests, counts and enumerated
    # reasons only: no file path, issue text or operator free text
    # rides these events (a rejection's --reason stays in the
    # gate_decisions row's detail column).
    "gate_required": {
        "required": ("request_id", "work_key", "gate_id", "before",
                     "binding", "policy_digest", "reason"),
        "nullable": ("generation", "head_sha", "matched_digest",
                     "matched_count", "context_fingerprint",
                     "expires_epoch", "plan_id", "plan_digest"),
        "enums": {"reason": GATE_REQUIRED_REASONS,
                  "binding": GATE_BINDINGS},
    },
    "gate_decided": {
        "required": ("request_id", "decision_id", "actor_ref", "outcome",
                     "reason"),
        "nullable": ("work_key", "gate_id", "verdict", "chat_ref",
                     "decided_at"),
        "enums": {"outcome": GATE_DECISION_OUTCOMES,
                  "reason": GATE_DECISION_REASONS,
                  "verdict": ("approve", "reject")},
    },
    "gate_invalidated": {
        "required": ("request_id", "work_key", "gate_id", "reason"),
        "nullable": ("prior_state", "decision_id", "head_sha"),
        "enums": {"reason": GATE_INVALIDATION_REASONS},
    },
    # Issue #88 — a declared flow transition's ``when:`` decision.
    # Closed values only: ``answer`` is yes/no/unknown, ``route``
    # skip/full, ``cause`` names why an answer was unknown
    # (classifier-error/-timeout/-unparseable). The question text, the
    # classifier input and any model free text are never recorded.
    "flow_transition_decided": {
        "required": ("stage", "rule_id", "answer", "classifier_ref",
                     "route", "target_stage"),
        "nullable": ("cause",),
    },
    # Issue #102 — a triage verdict was recorded for an issue. Closed
    # values only: the verdict, each asked question's option
    # (``yes``/``no``/``S``/``M``/``L``/``unknown``; a removed question is
    # null), the integer duplicate candidate, the configured engine
    # name and the title/body digest. The question text, the issue
    # text and any model free text are never recorded.
    # #103 adds ``cause``: why every answer is ``unknown`` (the engine
    # failed, timed out or replied with something that is not a closed
    # value); null when the engine answered.
    # #105 adds ``backstop``: the permission-prose rule name the verdict
    # was routed with (it forces ``needs-human``); null when the regex
    # filter matched nothing. Never the matched text.
    "triage_verdict_recorded": {
        "required": ("issue", "verdict", "injection", "engine_ref",
                     "issue_digest"),
        "nullable": ("in_scope", "clear", "acceptance_criteria",
                     "duplicate", "duplicate_candidate", "size", "cause",
                     "backstop"),
        "enums": {"cause": TRIAGE_ENGINE_CAUSES,
                  "backstop": TRIAGE_BACKSTOP_RULES},
    },
    # Issue #103 — the kit's one triage comment on an issue was created,
    # edited in place or found unchanged, and its label written. Closed
    # values only: the comment id, the verdict, the configured label name
    # and the title/body digest the comment was written for.
    "triage_comment_upserted": {
        "required": ("issue", "comment_id", "outcome", "verdict", "label",
                     "issue_digest"),
        "enums": {"outcome": TRIAGE_COMMENT_OUTCOMES},
    },
    # Issue #104 — an authorized operator re-confirmed an opted-in issue
    # whose stored verdict is ``needs-human``, so the lane may dispatch
    # it. Bound to the verdict's title/body digest; the actor is the
    # verified ``github:<login>`` reference (a key named ``login`` would
    # be redacted). Closed values only.
    "triage_reconfirmed": {
        "required": ("issue", "issue_digest", "verdict", "actor_ref"),
    },
    # Issue #104 — a re-confirmation was denied, with the enumerated
    # reason. The actor reference, digest and verdict are recorded when
    # known.
    "triage_reconfirm_denied": {
        "required": ("issue", "reason"),
        "nullable": ("actor_ref", "issue_digest", "verdict"),
        "enums": {"reason": TRIAGE_RECONFIRM_DENIALS},
    },
    # Issue #119 — an operator's ``run retry`` was refused before any
    # generation was minted, with the enumerated reason. Recorded under
    # the latest work row for the issue, so it rides history export and
    # delete; the actor is the presented ``github:<login>`` reference,
    # null when no usable login was presented.
    "retry_denied": {
        "required": ("issue", "reason"),
        "nullable": ("actor_ref",),
        "enums": {"reason": RETRY_DENIALS},
    },
    # Issue #92 — an authorized operator recorded a per-task flow
    # override: the optional stages it skips, the enumerated reason and
    # the verified ``github:<login>`` reference, bound to the work key
    # (the event's column), generation and the issue's
    # ``context_fingerprint``. Closed values only — no free text.
    "flow_override_recorded": {
        "required": ("issue", "override_id", "skipped_stages",
                     "override_reason", "actor_ref", "generation",
                     "context_fingerprint"),
        "nullable": ("supersedes",),
        "enums": {"override_reason": FLOW_OVERRIDE_REASONS},
        "list_enums": {"skipped_stages": FLOW_OVERRIDE_STAGES},
    },
    # Issue #92 — a flow override request was refused, with the
    # enumerated reason. Recorded under the issue's latest work row; the
    # refused stage is recorded only when it is a stage name the schema
    # knows, never the operator's raw token.
    "flow_override_denied": {
        "required": ("issue", "reason"),
        "nullable": ("actor_ref", "refused_stage", "override_reason"),
        "enums": {"reason": FLOW_OVERRIDE_DENIALS,
                  "override_reason": FLOW_OVERRIDE_REASONS},
    },
    # Issue #92 — the work passed the stages its override skips (its
    # first implementation attempt started): the override is used and
    # can never be re-granted for that binding.
    "flow_override_consumed": {
        "required": ("issue", "override_id", "skipped_stages"),
        "list_enums": {"skipped_stages": FLOW_OVERRIDE_STAGES},
    },
    # Issue #160 — one deterministic scorer's grade of a finished lane,
    # bound to the work key (the event's column). Closed values only:
    # the scorer, its label, the label's declared score, the scorer's
    # passing score, the verdict and the reason codes. A lane with no
    # reason omits ``reason_codes`` (an empty list is no value).
    "lane_scored": {
        "required": ("work_key", "scorer", "label", "score",
                     "passing_score", "passed"),
        "nullable": ("reason_codes",),
        "enums": {"scorer": LANE_SCORERS, "label": LANE_SCORE_LABELS,
                  "score": LANE_SCORE_VALUES,
                  "passing_score": LANE_SCORE_VALUES,
                  "passed": (True, False)},
        "list_enums": {"reason_codes": LANE_SCORE_REASONS},
    },
}


def _present(props, name):
    return name in props and props[name] is not None \
        and props[name] != ""


def validate_event(kind, properties):
    """Validate ``properties`` against the schema for ``kind``.

    Returns ``{"ok": True}`` or ``{"ok": False, "reason": …,
    "missing": […]}``. An unregistered kind fails — the vocabulary is
    closed so a producer cannot drift into an unmeasured event shape.
    ``nullable`` fields need only be present as keys; ``None`` is the
    recorded *unknown*.
    """
    schema = EVENT_SCHEMAS.get(kind)
    if schema is None:
        return {"ok": False, "reason": "unknown-event-kind",
                "missing": []}
    props = dict(properties or {})
    missing = []
    for field in schema.get("required", ()):
        if not _present(props, field):
            missing.append(field)
    # ``nullable`` fields are declared-known unknowns: they may be
    # absent or ``None`` — either spells "unmeasured", and a correction
    # event that changes only one field is still valid (A1). They are
    # documented in the schema, never enforced-as-present.
    any_of = schema.get("required_any", ())
    if any_of and not any(_present(props, f) for f in any_of):
        missing.append("|".join(any_of))
    if missing:
        return {"ok": False, "reason": "missing-fields",
                "missing": missing}
    for field, allowed in (schema.get("enums") or {}).items():
        if _present(props, field) and props[field] not in allowed:
            return {"ok": False, "reason": "invalid-value",
                    "missing": [], "field": field}
    # A list property whose every element comes from a closed set (an
    # empty list is no value).
    for field, allowed in (schema.get("list_enums") or {}).items():
        if not _present(props, field):
            continue
        value = props[field]
        if not isinstance(value, list) or not value or \
                any(v not in allowed for v in value):
            return {"ok": False, "reason": "invalid-value",
                    "missing": [], "field": field}
    return {"ok": True}


# --------------------------------------------------------------------- #
# Usage normalization (A3) — measured-or-unknown, separately fielded
# --------------------------------------------------------------------- #

def _norm_token_counts(value):
    """Token counts with provider/unit attribution.

    Accepts a bare count (``123``), a single mapping, or a list of
    per-provider mappings. Always returns ``None`` (absent) or a list of
    ``{"count", "provider", "unit"}`` dicts — attribution fields stay
    ``None`` when the runtime did not report them.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [{"count": value, "provider": None, "unit": "tokens"}]
    items = value if isinstance(value, list) else [value]
    out = []
    for item in items:
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            out.append({"count": item, "provider": None,
                        "unit": "tokens"})
        elif isinstance(item, dict):
            out.append({
                "count": item.get("count", item.get("tokens")),
                "provider": item.get("provider"),
                "unit": item.get("unit", "tokens"),
            })
        else:
            out.append({"count": None, "provider": None, "unit": None})
    return out or None


def _norm_billed(value):
    """Actual billed monetary value — ``amount`` + ``currency`` only
    when the provider reported them; never an estimated figure."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return {"amount": value, "currency": None}
    if isinstance(value, dict):
        return {"amount": value.get("amount"),
                "currency": value.get("currency")}
    return {"amount": None, "currency": None}


def _norm_quota(value):
    """Subscription quota indicator — its own field, never merged into
    token counts or billed amounts."""
    if value is None:
        return None
    if isinstance(value, dict):
        return {"kind": value.get("kind"),
                "used": value.get("used"),
                "limit": value.get("limit"),
                "remaining": value.get("remaining")}
    return None


def _norm_durations(usage):
    """Queue / model-execution / CI-wait / human-wait seconds, each a
    separate field; an unmeasured wait stays ``None``."""
    src = usage.get("durations") if isinstance(
        usage.get("durations"), dict) else {}
    out = {}
    for field in USAGE_DURATION_FIELDS:
        val = src.get(field, usage.get(field))
        out[field] = float(val) if isinstance(val, (int, float)) \
            and not isinstance(val, bool) else None
    return out


def normalize_usage(usage):
    """Canonical per-attempt usage shape (A3).

    Input is whatever the runtime returned: ``None`` stays ``None``
    (usage unknown — never zero-filled); a mapping is normalized to
    ``{"tokens": [...], "billed": {...}, "quota": {...},
    "durations": {…}}`` with each absent piece ``None``. Unknown extra
    keys are preserved under ``extra`` so an attributed field is never
    silently dropped.
    """
    if usage is None:
        return None
    if not isinstance(usage, dict):
        return {"tokens": None, "billed": None, "quota": None,
                "durations": _norm_durations({}),
                "extra": {"raw_type": type(usage).__name__}}
    known = {"tokens", "billed", "billing", "quota", "durations",
             *USAGE_DURATION_FIELDS}
    extra = {k: v for k, v in usage.items() if k not in known}
    out = {
        "tokens": _norm_token_counts(
            usage.get("tokens", usage.get("token_counts"))),
        "billed": _norm_billed(
            usage.get("billed", usage.get("billing"))),
        "quota": _norm_quota(usage.get("quota")),
        "durations": _norm_durations(usage),
    }
    if extra:
        out["extra"] = extra
    return out


# --------------------------------------------------------------------- #
# Redaction (A5/A6) — the §7.1 privacy boundary
# --------------------------------------------------------------------- #

#: Property names that may never survive into an export or an aggregate
#: event: content bodies, code, logs, chat text, usernames and secret
#: material. Matching is on the key, not the value — a producer cannot
#: sneak ``issue_body`` through by keeping it short. Deliberately
#: word-boundaried so *restricted references* survive: ``actor_ref``,
#: ``chat_ref``/``chat_id`` (raw numeric IDs stay opaque refs, A6),
#: ``blocker_codes``, and the ``tokens`` usage-count field are not
#: content and must not be dropped.
SENSITIVE_KEY_RE = re.compile(
    r"(?i)(^|_)(body|bodies|content|contents|code|diff|patch|snippet|"
    r"logs?|username|user_name|login|handle|screen_name|token|"
    r"secrets?|password|passwd|credentials?|signature|private_key|"
    r"api_?keys?|messages?|msg|texts?|transcripts?|attachments?|blob)"
    r"($|_)|(^|_)chats?(_(?!ref\b|id\b)|$)")

#: Secret-shaped values — the same prefixes the pre-commit gate blocks.
#: Redaction rewrites the matched span to ``<redacted>`` rather than
#: dropping the key, so the export still shows a value was recorded.
SECRET_VALUE_RE = re.compile(
    r"(sk-(proj-)?[A-Za-z0-9_-]{20,}|sk_live_[A-Za-z0-9]{20,}|"
    r"AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{30,}|"
    r"gho_[A-Za-z0-9]{30,}|ghs_[A-Za-z0-9]{30,}|ghu_[A-Za-z0-9]{30,}|"
    r"github_pat_[A-Za-z0-9_]{40,}|xox[abprs]-[A-Za-z0-9-]{10,}|"
    r"glpat-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{30,})")

#: Free-text ceiling for aggregate properties — an aggregate scalar
#: longer than this is a content leak, not a measurement (A6).
_AGGREGATE_STR_MAX = 200


def _redact_string(value):
    if not isinstance(value, str):
        return value
    return SECRET_VALUE_RE.sub("<redacted>", value)


def redact_properties(properties):
    """Return ``properties`` minus the privacy boundary's keys.

    Keys matching :data:`SENSITIVE_KEY_RE` are dropped outright (no
    bodies/code/logs/chat/usernames/secrets — A5/A6). String values
    that still match :data:`SECRET_VALUE_RE` have the secret span
    rewritten to ``<redacted>`` — an *expanded* export still redacts
    secrets (A5). Containers are walked recursively, and a non-dict
    root is scrubbed the same way: a bare string detail is secret-
    scanned, and a list/tuple root is walked element-wise, so a
    free-text or array payload cannot bypass the boundary (A5).
    """
    if isinstance(properties, str):
        return _redact_string(properties)
    if isinstance(properties, (list, tuple)):
        return [_redact_value(v) for v in properties]
    if not isinstance(properties, dict):
        return properties
    out = {}
    for key, value in properties.items():
        if SENSITIVE_KEY_RE.search(str(key)):
            continue
        out[key] = _redact_value(value)
    return out


def _redact_value(value):
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, dict):
        return redact_properties(value)
    if isinstance(value, (list, tuple)):
        return [_redact_value(v) for v in value]
    return value


def _aggregate_safe_value(value):
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        return len(value) <= _AGGREGATE_STR_MAX
    if isinstance(value, (list, tuple)):
        return all(_aggregate_safe_value(v) for v in value)
    if isinstance(value, dict):
        return all(
            not SENSITIVE_KEY_RE.search(str(k))
            and _aggregate_safe_value(v)
            for k, v in value.items())
    return False


def is_aggregate_safe(properties):
    """True when every property could ride an aggregate pilot export
    (A6): no sensitive keys, no secret-shaped values, no long free
    text."""
    if not isinstance(properties, dict):
        return False
    for key, value in properties.items():
        if SENSITIVE_KEY_RE.search(str(key)):
            return False
        if not _aggregate_safe_value(value):
            return False
        if isinstance(value, str) and SECRET_VALUE_RE.search(value):
            return False
    return True


def aggregate_properties(properties):
    """The aggregate-safe projection of an event's properties (A6):
    redacted, sensitive keys removed, and any remaining unsafe value
    (long free text, nested sensitive keys) dropped. Raw numeric actor
    IDs remain restricted references — ``actor_ref``/``chat_ref`` pass
    through unchanged, never resolved to names."""
    redacted = redact_properties(properties)
    out = {}
    for key, value in redacted.items():
        if _aggregate_safe_value(value):
            if isinstance(value, str) and SECRET_VALUE_RE.search(value):
                out[key] = SECRET_VALUE_RE.sub("<redacted>", value)
            else:
                out[key] = value
    return out
