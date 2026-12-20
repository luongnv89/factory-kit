# Recipe: operations, supervision and recovery (issue #23 / Task 3.9, A2)

Operational guide for the tested single support recipe. Every mechanism
named here is implemented and exercised by the suite paths cited — no
undocumented commands are required to operate it.

## Local status and diagnostic scopes

Both status front doors — `python3 -m factory_kit.run status` and
`python3 -m factory_kit status` — are entirely local read-only
observations. They open the durable intake store read-only, read the
checkout with git probes, and do not contact GitHub or the remote, load
registration state, start Hermes or preview configuration, create state,
or run recovery. A checkout without `.factory-kit.yml` is observed with
the default flow when it is a real git checkout; write commands keep
their registration, identity, readiness and remote gates unchanged.

`factorykit doctor --scope` partitions diagnostics:

- `local` — Python, git, state-directory and manifest checks;
- `execution` — the local checks plus Hermes runtime diagnostics;
- `publication` — the local checks plus GitHub authentication
  diagnostics;
- `all` — the legacy full check set and order (the default).

These diagnostics explain missing tools or credentials. They do not
grant execution, merge or publication authority: readiness still reports
one overall verdict and `dispatch` is denied when any blocker exists.
Its `capability_blockers` field only partitions blocker codes between
execution prerequisites (Hermes runtime, models, skills, worker
profiles and transport) and publication prerequisites (GitHub/repository
protection, the verification contract, publication identity and hosted
preview publication); it is diagnostic, never an authorization.

## Supervision model — restart recovery through durable ownership

- **Authority is the durable pair**, never chat history or a second
  scheduler: the kit-owned SQLite intake store (`in.db`,
  `synchronous=FULL`, rollback journal) plus `registration.json`, under
  `~/.hermes/factory-kit/` for the `default` profile, `~/.hermes/profiles/<profile>/factory-kit/` for named profiles.
- **Recovery is the startup pass** (`RecoveryService.recover`,
  `factory_kit/recovery/service.py`): task-binding repair → pending
  publication-intent reconciliation → merge-intent reconciliation →
  attempt/fence sweep → resume/park/quarantine → recovery events.
  Exercised end-to-end by `tests/recovery/test_restart.py`,
  `test_reconcile.py` and the restore rehearsal
  `tests/recovery/test_backup_restore.py`.
- **Recovery bound:** the pass must settle inside
  `RECOVERY_DEADLINE_S = 60 s`; the report records `within_deadline`.
  Polling constants (`recovery/backoff.py`): nominal `60 s`, discovery
  bound `120 s`, remote-stale `300 s`, backoff cap `300 s` — measured
  boundedness in `docs/measurements/v1-targets.md`.

## Inbound transport — GitHub webhook intake

`factory_kit/intake/webhook.py` normalizes `issues` /
`issue_comment` events and verifies the webhook secret by HMAC. A
signature authenticates the delivery — it is **not** authorization to
execute its text (PRD F02). Execution requires the `factory-kit` opt-in
label *and* a sender inside the manifest's GitHub actor/role allowlists.
Denials persist only a redacted `work_rejected` event — never issue
bodies, signatures or secrets.

- Webhook secret is a **reference**: `env:FACTORY_KIT_WEBHOOK_SECRET`.
- Telegram bot token is a **reference**: `hermes-secrets:factory-kit/telegram-bot-token`.
- Scoped secret mechanism: secrets live in the operator environment /
  Hermes secret store; plans, reports and applied files are
  canary-scanned so a literal secret in a manifest produces a
  non-appliable plan.

## Optional direct Telegram bot adapter

The standalone Bot API adapter is opt-in and independent of the browser
chat, webhooks and the Hermes Telegram gateway. It uses long polling
against the fixed `api.telegram.org` HTTPS endpoint and shares the same
durable conversation/control threads as the dashboard. Start one process
per repository, operator mapping and fixed chat:

```sh
export FACTORYKIT_TELEGRAM_BOT_TOKEN='<bot token>'
python3 -m factory_kit.notifications.telegram_bot \
  --repo /path/to/checkout \
  --github-actor luongnv89 \
  --telegram-user 123456789 \
  --chat -1001234567890
```

Options: `--board`, `--profile` and `--state-dir` select the same
registered driver state as `factorykit run`; `--interval` and
`--poll-timeout` tune the loop; `--once` performs one locked poll;
`--lock-file` overrides the optional secondary lock at
`<state-dir>/telegram-bot.lock`; every poll also takes a mandatory
canonical nonblocking lock beside the resolved intake SQLite database,
keyed by numeric bot identity. The token is read lazily from
`FACTORYKIT_TELEGRAM_BOT_TOKEN` inside the adapter only.
It is never a command-line argument, persisted, printed, or included in
an error. Running the module is the opt-in; there is no manifest schema
change and no background enablement. Tests cover the disabled object as
a strict no-op with no token lookup or network use.

The operator mapping is explicit: `--github-actor` must already be an
allowlisted GitHub execution actor, the numeric sender must be in
`authorization.telegram_users`, and the numeric chat must both equal
`--chat` and be in `authorization.telegram_chats`. The sender must also
equal `--telegram-user`, so one process cannot attribute another
allowlisted user's commands to the mapped GitHub actor. Bots, anonymous
senders, sender-chat posts, non-integer IDs and every other user/chat
are ignored before command dispatch. Replies always go to the fixed
chat through the durable notification outbox.

Commands are private-thread commands, not a second approval channel:

- `/select <work_key>` binds the task snapshot, attempt and control
  revision for that bot/user/chat;
- `/status` reads the selected task;
- plain text replies as a thread note (or explicit follow-up on
  completed work);
- `/pause`, `/resume`, `/cancel`, `/retry` and `/steer <criteria>` run
  the existing authorized control handlers and reject a stale snapshot.

`/approve` and `/reject` deliberately do not exist here; use the
operator CLI or an approved approval channel.

Durable polling state is local and token-free: the next update offset is
in the intake store scoped to the numeric bot identity, selections are
scoped to bot/repo/user/chat, and stable receipts derived from the
numeric bot identity and update ID prevent repeated effects across
redelivery or restart. The poller holds the canonical
bot/database flock — and the optional secondary flock when
configured — for its whole polling lifetime, so overlapping pollers for
the same store and bot refuse to compete even when given different
secondary lock paths. A poll or bot-identity outage leaves the offset
unchanged and is reported as a sanitized poll failure.

Authority is fail-closed rather than cached: every authentication,
conversation transaction guard, reply and response retry re-reads the
registration store and live manifest. The re-read refreshes only
work-bookkeeping drift written by other handles sharing the store; any
other divergence from the process's own registration snapshot — a
generation advance written outside this process, registration
removal/upgrade/tombstone/pending policy, a non-ready or dispatch-denied
row, or a changed authority surface — along with a changed or unreadable
manifest denies the command and pauses retries. Response retries
re-evaluate that authority before every row, so a revocation taking effect
mid-drain stops the remaining sends. A valid retry may advance the
generation only while the latest generation remains bound to the startup
policy digest.

A definitive response-send failure keeps the legacy bounded retry
behavior. Before a direct bot response send, the outbox commits a
compare-and-swap uncertainty guard; if the process is interrupted after
the network send but before bookkeeping, the row remains terminal
`uncertain` instead of duplicating the message on restart. When
bookkeeping completes it becomes delivered, pending for a definitive
refusal, or uncertain for an ambiguous transport outcome — never retried
into a possible duplicate in the uncertain cases. Bot polling retries only
`telegram-bot-response` rows bearing its own bot identity for the fixed
chat. The default driver drain and another bot sharing that chat skip
those rows, a revoked operator/destination pauses retries until the
mapping is authorized again, and unrelated outbox traffic is never
drained.

Limitations: one repository, one mapped Telegram user/GitHub operator
pair and one chat per process; text messages only; no inline buttons,
callbacks, files, channel posts or approvals. Control effects still depend on the
repository being registered and execution-authorized, and termination or
retry semantics remain those of the existing control service and live
lane. This adapter does not replace the legacy Hermes transport, which
remains the default for existing notification flows.

## Failure, park and quarantine vocabulary

| State / reason | Meaning | Exit path |
|---|---|---|
| `parked: generation-superseded` | A new authorized generation replaced the work | Operator authorizes a new generation or removes |
| `parked: revoked-registration` | Registration-side revocation (policy/ownership change) | Re-register or remove |
| `parked: ambiguous-outcome` | Pending remote intent, no matching remote object — cannot prove what happened | Operator inspects remote, then re-recovers |
| `parked: duplicate-remote-pr` | More than one remote object claims the identity | Operator resolves the duplicates |
| `parked: attempts-exhausted` | `limits.implementation_attempts` is spent; the queue detail lists the open review findings (id, severity, `path:line`) (#84) | Operator reads the findings, then authorizes a retry or removes |
| `parked: open-blocking-findings` | A critical or major review finding is still open: the review approved without resolving it, or the approval request was denied (#84) | Operator reads the findings in the queue detail, then authorizes a retry or removes |
| `parked: review-findings-invalid:<reason>` | A changes-requested review gave no valid `structured_findings`, or resolved an id that is not open (#84) | Operator retries; the reviewer must use the closed findings shape |
| `parked: review-head-mismatch` | The review did not read the head it must bind (the fix head in the lane, the workspace head in the driver) | Operator retries |
| `quarantined` | Fenced attempt whose descendant termination is uncertain | Explicit operator `resolved` before replacement eligibility |
| `upgrading` / `parked` (migration) | Reviewed upgrade in flight / migration parked on a named conflict — dispatch denied throughout | `repair` restores the validated checkpoint; `rollback` restores the previous digests; see `upgrade-repair.md` |
| `deferred: task-binding-unpublished` | Hermes kanban association still down | Next recovery pass retries the same reserved task ID |
| `parked: claimed-elsewhere` | The issue carries the claim label and the store holds no claim of it: another agent took the issue (#83) | Settle it with the other agent; once its label is gone, authorize a retry |
| `pending`, queue reason `claim-unknown` | The issue's labels could not be read before dispatch, so the claim is unknown (#83) | None needed: the next tick reads them again; nothing dispatches or parks meanwhile |
| Readiness blockers | `missing-executable`, `unsupported-version`, `model-auth-failed`, `model-unavailable`, `skill-version-mismatch`, `conflicting-task-owner`, `base-unprotected`, `verification-contract-unmet`, `cancellation-inadequate`, `missing-transport`, `unsupported-interface`, `unsupported-runtime`, `unsupported-host`, `missing-worker-profile`, `worker-skill-unloadable`, `pages-not-configured`, `vercel-project-unlinked`, `publication-identity-unauthenticated`, `publication-identity-insufficient-permission`, `flow-base-missing`, `flow-base-invalid`, `flow-base-digest-mismatch` | Fix the named prerequisite; readiness re-runs |

## Limits and retention (manifest defaults, all enforced by tests)

| Bound | Value | Enforcer |
|---|---|---|
| Active tasks | 1 | single execution lane (`lane_state`, at-most-one active attempt) |
| Implementation attempts | 2 (initial + one fix); `limits.implementation_attempts` (1–5) bounds every fix round | attempt ledger |
| Active worker execution | 60 min per task | attempt liveness/usage records |
| Wall-clock task age | 24 h | work lifecycle sweep |
| Observation freshness | 15 min | evidence currency checks |
| Event retention | 30 days | retention sweep |
| Worker logs | 7 days | retention sweep |
| Audit | 30 days | retention sweep |
| Tombstones | until explicit registration removal | registration store |
| Merge approval expiry | 60 min | `ApprovalService` lapse checks |
| Merge smoke max age | 10 min | preview evidence check |

Disabled operations (never advertised): production deploy, package
publish, autonomous merge.

## Ambiguous publication / merge read-back (A2 troubleshooting)

`PublicationBroker.publish` commits the durable intent **before** the
remote mutation, then converges on the identity-owned remote object:

- **Crash after remote create, before link commit** → recovery finds the
  one matching remote PR by identity and *links* it — `pr-publish` is
  never re-sent (`test_existing_pr_discovered_by_identity_never_recreated`).
- **Zero or many matching remote objects** → parked `ambiguous-outcome`
  or `duplicate-remote-pr` plus an operator alert — never a guess, never
  a second mutation (`test_absent_remote_identity_parks_ambiguous`,
  `test_duplicate_remote_prs_park_and_alert`).
- **Merge intents** reconcile the same way: ambiguous commit/sha
  read-back is rechecked against the remote before any conclusion;
  authority lapses (expiry, moved head, drift) deny the merge.
- **Remote unavailable** → the pass defers honestly and retries with
  bounded backoff; intents stay `recorded`, nothing is claimed applied.
- **Hand squash merges preserve the PR body** (#246): the repository
  settings `squash_merge_commit_title=PR_TITLE` and
  `squash_merge_commit_message=PR_BODY` make GitHub default the squash
  commit to the PR title and body, so a hand merge in the UI carries
  the durable review record into git history. Kit-driven merges inherit
  the same repo default — `GhCliRemote.merge_pr` sends only
  `merge_method`+`sha` and omits `commit_title`/`commit_message`, so
  the API falls back to the same repository settings. The readiness
  reading records both (`repo_rules.squash_merge_commit_title` /
  `repo_rules.squash_merge_commit_message`) and `read_pr` surfaces the
  PR `title`/`body`.

## Flow gates — approve, reject and digest changes (#89)

A manifest can declare gates under `flow.gates` (schema 2,
`docs/decisions/declared-flow.md`). A gate holds a work in
`awaiting-gate` before its stage until one login from its `require`
list approves its request. factory-kit's own manifest gates changes under
`factory_kit/approval/**`, `factory_kit/merge/**`,
`factory_kit/intake/**`, `factory_kit/config/schema.py`,
`factory_kit/verification/**` and `.github/workflows/**` before
`merge`.

**Find the request.** The stage view lists held work under the stage
its gate is before, with its live request ids. Gate request ids start
`gate-`; merge request ids do not.

```bash
python3 -m factory_kit.run status --repo /path/to/project [--json]
```

**Approve or reject it.** The same commands decide merge requests; a
`gate-…` id goes to the gate track and any other id to the merge
approval (`tests/run/test_gate_cli.py`).

```bash
python3 -m factory_kit.run approve --repo /path/to/project \
    --request gate-<id> [--actor <login>]
python3 -m factory_kit.run reject --repo /path/to/project \
    --request gate-<id> [--actor <login>] [--reason "<text>"]
```

- The decider is the credential's verified GitHub login. An `--actor`
  that differs from it, or a login outside `authorization.github_actors`,
  is denied `forged-actor`; a login the execution policy does not
  authorize is denied `not-authorized`, and one outside the gate's
  `require` list `not-required-approver`. Exit `0` decided, `1` denied.
- An approval is one-use. Once every gate before the stage is approved,
  the grants are spent and the stage runs. A gate before `merge` never
  replaces the merge approval: the merge request is minted after the
  gates are spent and still needs its own `approve`.
- A rejection parks the work with `gate-rejected:<gate>` and is not
  asked again for the same binding. `--reason` stays in the decision
  row's detail column, which the default history export leaves out.
  To try again, authorize a new generation with
  `python3 -m factory_kit.run retry --repo /path/to/project --issue N
  [--actor <login>]`. `retry` applies the same decider rule as
  `approve`/`reject`: an unreadable credential login, an `--actor` that
  differs from it, or a login outside `authorization.github_actors` is
  denied `forged-actor`, a login the execution policy does not authorize
  `not-authorized`, and no usable login `no-actor`. Each denial is a
  typed `retry_denied` event under the issue's latest work row. Exit `0`
  retry authorized (or already queued), `1` denied.
- A request lapses when it expires (`endpoint.merge.approval_expiry_minutes`),
  when the issue is edited (a gate before `implement` or earlier), when
  a new head changes the gate's matched files, and when the policy
  changes. The work parks with `gate-lapsed:<gate>:<reason>`, and the
  stage view flags an expired request `gate-expired`
  (`tests/approval/test_gates.py`, `TestInvalidation`;
  `tests/diagnostics/test_stage_view.py`).

**What a policy digest change does.** Gates are policy: every gate
field, and the manifest's schema version, is inside `policy_digest`.
Editing them moves the digest, and no approval carries across.

- Gate and merge requests bind the `policy_digest` they were minted
  under. Under a different digest a gate request lapses with
  `policy-changed` at decide, at spend and in the sweep
  (`tests/approval/test_gates.py`, `test_a_policy_digest_change`); a
  merge request lapses with `stale-config`.
- When the registration sees the new digest without an authorization,
  it parks active work (`policy-change-unauthorized`) and records a
  pending policy (`tests/test_config_registration.py`,
  `test_reregister_with_policy_drift_is_not_silent`). While that is
  pending, no gate request is minted (`policy-changed`) and live gate
  and merge requests lapse.
- Authorize the new digest with the reviewed upgrade
  ([upgrade-repair.md](upgrade-repair.md)): `setup upgrade` with the
  new manifest, then `setup migrate --accepted-by`, then
  `setup readiness`. `migrate` binds the new digest as the next
  generation. When `setup apply` or `setup readiness` already ran on
  the changed manifest and recorded it as pending, the `migrate` that
  authorizes that same policy digest clears the pending policy, so gate
  requests mint again (#116; `tests/recipes/test_upgrade_recipe.py`,
  `TestPendingPolicyClearedByMigrate`). Work bound to the old
  generation must be re-bound, and its gates are requested again under
  the new digest. Approve those new requests; the old ids stay lapsed.
- Only `setup migrate --accepted-by` clears a pending policy, and
  only for the digest it authorizes. `run retry` never does, even when
  it binds the changed manifest on disk: a retry is not a reviewed
  upgrade (`tests/test_config_registration.py`,
  `test_retry_under_the_drifted_policy_keeps_pending`). So migrate to
  the manifest readiness saw: a pending policy recorded for one
  candidate is not cleared by migrating to another, and no CLI command
  removes it.

factory-kit's own move to schema 2 with gates (#101) is such a change:
any approval pending when it lands lapses, and the registration's
recorded digest moves at the next authorized generation.

**Plan approval (#108).** With `flow.stages.plan.approval: operator` (the
plan stage enabled), the lane runs the plan, records it, posts the plan
comment and then holds the work in `awaiting-gate`
(`gate:lane:implement`) on a request of the reserved gate
`plan-approval`. `status` marks the work `awaiting plan approval` and
lists the `gate-…` id; approve or reject it with the commands above. Any
`authorization.github_actors` login may decide it, under the same
verified-login checks. `approval: auto`, the default, asks no one.

- The approval is spent once, by the first implementation attempt; a
  review's changes-requested fix runs on the same plan without a new
  request. It is never a merge approval
  (`tests/execution/test_plan_approval.py`).
- The request is bound to the recorded plan. An issue edit or a steer
  retires it (`issue-edited`, `steered`) in the commit that retires the
  plan, and a newer plan does too (`plan-superseded`). The next dispatch
  plans again and asks again with a new request; the old id is refused.
- A rejection parks the work with `gate-rejected:plan-approval`. An
  expired request, or an approval that expires before the lane spends
  it, parks the work with `gate-lapsed:plan-approval:expired`.
- A restart keeps the hold and its request: nothing is planned or asked
  again, and an approval given before the restart starts the
  implementation once (`tests/recovery/test_restart.py`,
  `TestPlanApprovalRestart`).
- With the plan stage enabled, every gate before `implement` is checked
  at this point too, against the plan's file list instead of a diff. A
  directory entry matches the globs that could match under it, an entry
  with `*`, `?`, `[`, `]`, `{`, `}` or `,` matches every `paths` gate, and a
  `max_changed_files` gate always applies.

## Triage hold — re-confirm needs-human work (#104)

With `flow.stages.triage.enabled: true` (schema 2,
`docs/decisions/declared-flow.md`), the reconcile poll triages open
issues and stores one verdict per issue. Triage only recommends: it
never adds the opt-in label, creates no work and grants nothing.

- An opted-in issue whose stored verdict is `needs-human` is held
  before dispatch: the work stays `pending`, its queue row reads
  `queued` with reason `triage-needs-human`, and no attempt starts.
  It is a hold, not a park. `agent-ready`, `needs-info`,
  `duplicate` and no verdict dispatch as before, and with the stage
  disabled no verdict holds anything (`tests/triage/test_reconfirm.py`).
- **Re-confirm it.** The next tick then dispatches the work.

```bash
python3 -m factory_kit.run triage-confirm --repo /path/to/project \
    --issue N [--actor <login>]
```

- The decider is the credential's verified GitHub login. An `--actor`
  that differs from it (or no readable login) is denied
  `forged-actor`; a login outside `authorization.github_actors`, or
  one the execution policy does not authorize, `not-authorized`. An
  issue with no stored verdict is denied `no-verdict`, and one whose
  verdict is not `needs-human` `not-needs-human`. Each denial is a
  typed `triage_reconfirm_denied` event; a re-confirmation is a
  `triage_reconfirmed` event. Exit `0` re-confirmed (or already
  re-confirmed), `1` denied, `2` when `--issue` is not a positive
  integer.
- A re-confirmation is bound to the verdict's title/body digest. An
  edit that yields a new `needs-human` verdict holds the work again
  until it is re-confirmed.
- The lane reads the stored verdict. Between an issue edit and its
  re-triage (a pass works at most five issues), the previous verdict
  and its re-confirmation still apply.

## Issue claim label — `agent:working` (#83)

The lane mirrors its claim on the GitHub issue, so other agents and
people on the same host can see that the factory has taken it. The
convention, for any agent to honour: **an issue that carries the claim
label is being worked on — leave it until the label is gone.**

- **At dispatch.** Before a first dispatch, and before any gate, the
  lane reads the issue's labels. With the label absent it dispatches and
  adds the label through the publication broker (a `claim-label-add`
  intent recorded under actor `factory-kit`), then posts one status
  comment whose first line is `<!-- factory-kit:claim v1 -->`: the
  generation, the stage (the queue state), and the branch and PR once
  they exist. A failed label write does not stop the attempt; the claim
  pass adds it again.
- **Another agent's claim.** When the label is on the issue and the
  store holds no claim of it for that issue, the work parks
  `claimed-elsewhere`: no attempt starts, the lane is not acquired and
  no gate request is made. Ownership is per issue, so the label an
  earlier generation of the same issue set is the kit's own, not another
  agent's. The kit never removes a label it did not set: a label another
  agent adds after the dispatch read is not adopted (the add fails
  `claimed-elsewhere` and is tried again once that label is gone).
- **Unreadable labels** fail closed: the work stays `pending` with the
  queue reason `claim-unknown`, neither dispatched nor parked, and the
  next tick reads them again.
- **Release.** The claim pass runs in every recovery pass
  (`RecoveryService.recover` and `reconcile_once`). Once no pending or
  active work of the issue holds the claim (the work parked, was
  canceled, quarantined or blocked, or merged), it removes the label (a
  `claim-label-remove` intent) and edits the status comment to say the
  issue is released. Up to one reconcile interval passes between the
  park and the removal. A crash between a label write and its record is
  settled on the next pass by reading the label.
- **Failures** mark the claim intent `failed` and raise one
  deduplicated low alert (`claim-label`, or `claim-status` for the
  comment). They never park work.
- **Configuration.** `endpoint.claim.label` (default `agent:working`,
  at most 50 characters, never the opt-in label or a triage label) and
  `endpoint.claim.status_comment` (default `true`; `false` posts no
  comment). Left out, the effective config and its digests are
  unchanged. The claim label is a kit label, so adding or removing it
  never retires a plan.

Tests: `tests/recovery/test_claim_label.py` (dispatch, park, cancel,
merge, foreign claim, crash and restart faults) and
`tests/publication/test_intents.py` (`TestClaimLabelOperations`).

## Operator flow override — skip triage or plan for one task (#92)

To run one task outside the declared flow, for example an issue you
wrote yourself (skip `triage`) or a throwaway prototype (skip `plan`),
grant a per-task override instead of editing `.factory-kit.yml`:

```bash
python3 -m factory_kit.run override --repo /path/to/project --issue N \
    --skip triage[,plan] --reason prototype|operator-authored|re-run \
    [--actor <login>]
```

- Only `triage` and `plan` can be skipped, and only while the flow
  runs them. `implement`, `review`, `verify`, `approve`, `merge`, the
  other kit stages and every declared gate id are refused by name
  (`mandatory-stage`, `gate-not-skippable`). A stage a gate holds work
  before is refused `gated-stage`, and so is `plan` when a gate before
  `implement` reads the plan (`approval: operator` or a diff matcher).
  Other gates before `implement` still hold the plan-skipped work at
  dispatch.
- The actor is the credential's verified GitHub login, checked by the
  same rule as `approve`, `reject` and `retry`. With no `--actor` and no
  readable login the request is `no-actor`. An `--actor` that differs
  from the verified login, or one given when no login can be read, is
  `forged-actor`; a login off `authorization.github_actors` too; one
  the execution policy does not authorize is `not-authorized`.
- The override binds the issue's current work (key, generation and
  `context_fingerprint`). An issue edit or a new generation voids it
  and the skipped stage runs. It is consumed when the first
  implementation attempt starts and cannot be granted again for that
  work (`stages-passed`); an unused one is superseded by a new grant.
  Work that is not `pending` or `active` at the active generation is
  refused `no-work`.
- Every grant and denial is a typed event (`flow_override_recorded`,
  `flow_override_denied`) with closed values only; `run status` shows
  the override on the item. Exit `0` recorded, `1` denied, `2` usage
  (a missing flag, an empty `--skip`, a `--reason` outside the set),
  `4` unable.
- Only this command creates an override. Worker results, issue text,
  comments, labels and Telegram messages never do.
- While the operator and the factory share one GitHub login (#70), the
  verified login proves operator presence only as far as the local `gh`
  authentication does: anyone who can run the CLI under that credential
  can grant an override.

## Live cadence — `hermes cron` runs `tick` (#72)

The live driver runs as a `hermes cron` job, not as a long-lived
`watch` process: Hermes owns the cadence (no second scheduler), and the
job keeps running when the shell that created it is gone. Each run is
one `python3 -m factory_kit.run tick`, which takes the run lock on
`<state-dir>/run.lock`, runs the recovery pass and one driver pass, and
exits. `watch` stays a foreground tool for smoke checks and debugging;
do not leave it running beside the job.

The job runs `tools/hermes/factory-kit-tick.sh`. It writes nothing to
stdout, so the `--no-agent` job delivers nothing on success. The tick's
output, plus a `start` and an `exit <code>` line per run, goes to the
log file. The wrapper appends and never rotates it, so rotate or trim it
yourself. The tick's exit code passes through. A non-zero exit also
writes one line naming the code and the log to stderr, which Hermes
records with the failed run. A missing required setting exits `2`, and
an unusable checkout or log exits `4`, before any tick runs. Tested by
`tests/run/test_cron_wrapper.py`.

### Setup

Hermes only runs scripts under `~/.hermes/scripts/`, so copy the
wrapper there rather than symlinking it, and put its settings in
`factory-kit-tick.env` next to it. The wrapper sources that file when it
exists:

```bash
mkdir -p ~/.hermes/scripts
cp tools/hermes/factory-kit-tick.sh ~/.hermes/scripts/
cat > ~/.hermes/scripts/factory-kit-tick.env <<'EOF'
FACTORY_KIT_CHECKOUT=/path/to/factory-kit
FACTORY_KIT_REPO=/path/to/project
FACTORY_KIT_PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin
EOF
```

| Setting | Meaning | Default |
|---|---|---|
| `FACTORY_KIT_CHECKOUT` | factory-kit source checkout the tick runs from | required |
| `FACTORY_KIT_REPO` | project repository passed as `--repo` | required |
| `FACTORY_KIT_PATH` | `PATH` for the tick; it must find `python3`, `git`, `gh`, `hermes` and the preview CLI | the gateway's `PATH`, which can be minimal under launchd |
| `FACTORY_KIT_PYTHON` | interpreter | `python3` on that `PATH` |
| `FACTORY_KIT_STATE_DIR` | `--state-dir` | unset: `--profile` decides |
| `FACTORY_KIT_PROFILE` | `--profile` | unset: the CLI's `default` |
| `FACTORY_KIT_TICK_LOG` | log file | `$HOME/.hermes/logs/factory-kit-tick.log` |

Then create the job:

```bash
hermes cron create 'every 1m' --name factory-kit-tick \
    --script factory-kit-tick.sh --no-agent --deliver local
```

One minute matches the reconciliation cadence (`NOMINAL_INTERVAL_S = 60`
in `factory_kit/recovery/backoff.py`); a tick that lands before the
durable watermark is due reports the reconciliation `not-due`
(`RecoveryService.tick`).
`--deliver local` sends failure notices nowhere either. Add
`--failure-deliver <target>` to be told about failed runs, and expect a
`driver-already-running` refusal to arrive as one. Without it, failed
runs show only in `hermes cron list`, `hermes cron runs` and the log.
Hermes runs `.sh` scripts with bash, so the wrapper needs no
`--interpreter`, and it changes into `FACTORY_KIT_CHECKOUT` itself, so
`--workdir` is not needed either.

### Script timeout — size it above the longest tick

Hermes kills a cron script's whole process tree when it outlives the
script timeout, which is global, not per job: `HERMES_CRON_SCRIPT_TIMEOUT`
in the gateway's environment, else `cron.script_timeout_seconds` in the
Hermes config (read at each run), else 3600 s. A tick killed during a
lane session stops writing heartbeats; the next tick's recovery pass
fences the attempt after `HEARTBEAT_TIMEOUT_S = 60` s and, with no live
handle to terminate it, quarantines the work (`termination-uncertain`),
which needs an operator.

A tick dispatches at most one work item, but that dispatch runs its
role sessions back to back: plan when the stage is enabled, then
implementation and review, with a fix attempt while
`limits.implementation_attempts` allows. `limits.active_worker_minutes`
caps the worker time the runtime reports across those sessions, yet a
single session may wait up to `active_worker_minutes` × 60 + 600 s
before it times out (`HermesKanbanWorker.collect`). With the defaults
that is 4200 s for one session, already above Hermes's 3600 s default, and
a dispatch that runs several sessions needs a multiple of it. Set the
timeout above the longest dispatch you expect, plus margin for the
post-lane stages:

```bash
hermes config get cron.script_timeout_seconds
hermes config set cron.script_timeout_seconds <seconds>
```

### Overlapping runs

A long lane session does not stack ticks. Hermes skips a fire while the
same job's previous run is still in flight. Any other driver — a manual
`tick` or `watch`, or a second job on the same state directory — meets
the run lock: the later `tick` exits `1` with
`✗ driver-already-running: another driver holds <state-dir>/run.lock`
before it builds anything, and the wrapper passes that `1` through.
Tested by `tests/run/test_driver.py` (`TestRunLock`) and
`tests/run/test_cron_wrapper.py`.

### Inspection

```bash
hermes cron list                     # the job, its id, schedule and last state
hermes cron runs --limit 20 <job_id> # recent runs and their outcomes
hermes cron status                   # the cron scheduler's state
hermes cron doctor                   # Hermes's cron checks
tail -f ~/.hermes/logs/factory-kit-tick.log
python3 -m factory_kit.run status --repo /path/to/project
```

`run status` is read-only and never takes the run lock, so it is safe
while a tick runs.

### Pause, resume and removal

```bash
hermes cron pause <job_id>
hermes cron resume <job_id>
```

Pausing stops new fires and leaves a running tick alone. Pause the job
before running `watch` or a manual `tick` by hand.

To remove the job, pause it first and wait for the running tick to end,
when the log's last line is `exit <code>`. Then remove the job and the
copied files:

```bash
hermes cron remove <job_id>
rm ~/.hermes/scripts/factory-kit-tick.sh ~/.hermes/scripts/factory-kit-tick.env
```

`hermes cron remove` on a job with a run in flight stops that run, and
so does `hermes cron cancel <job_id>`. Both kill the tick's process
tree, and a lane session in it ends in quarantine, as a script timeout
does.

## Troubleshooting quick table

| Symptom | Check | Honest outcome |
|---|---|---|
| Setup seems ignored | `status` → registration `readiness.verdict` | `pending` until readiness passes |
| Dispatch denied after upgrade | `status` → migration `stage`, registration `readiness.verdict` | `pending`/`restored`/`parked` until `setup_checked` re-passes; a parked migration names its conflict |
| Readiness exit 1 | `blocker_codes` + `outcomes[]` | named blocker, `dispatch: denied` |
| Nothing dispatched after restart | `recovery_completed` events, `work.parked_reason` | resumed / parked / quarantined is explicit |
| Duplicate PRs on the remote | `duplicate-remote-pr` alert | parked; resolve remote, re-recover |
| Telegram silent | `notification_outbox` pending rows | outbox is durable; delivery retries are bounded |
| Approval never consumed | `approval_requests.state` + `reason` | expired/invalidated rows stay auditable |
| Work parked `claimed-elsewhere` | the issue's labels: another agent's claim label (`agent:working` by default) is on it | the kit leaves the label alone; once the other agent removes it, authorize a retry |
| Work stays `pending` with queue reason `triage-needs-human` | the issue's triage verdict is `needs-human` | `triage-confirm --issue N` by an authorized login; the next tick dispatches |
| Work sits in `awaiting-gate` | `status` → held work and its `gate-…` request ids | approve or reject each request; the merge approval follows |
| Work shows `awaiting plan approval` | the plan comment on the issue and the `plan-approval` request id in `status` | approve or reject the request; an issue edit asks again for the new plan |
| Work parked `gate-lapsed:<gate>:policy-changed` | the manifest's policy digest moved | `setup upgrade`, `setup migrate`, then `setup readiness`; approve the new gate request |
| Cron tick run fails with exit 1 | the tick log's last lines | `driver-already-running`: another driver holds the run lock — stop the manual `watch`/`tick`; any other refusal names its reason |
| Work quarantined `termination-uncertain` after a long session | the tick log ends without an `exit` line; `hermes cron runs` shows a timeout or cancel | the cron script timeout killed the tick — raise `cron.script_timeout_seconds` above the longest tick; the quarantined work needs the explicit operator `resolved` in the vocabulary table above |
| Cron job runs but nothing in the log | the failed run in `hermes cron runs <job_id>`; Hermes records a failed script's exit code and stderr | exit `2`: a missing setting in `factory-kit-tick.env`; exit `4`: unusable checkout or log path |
