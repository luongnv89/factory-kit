# Decision record: declared flow in `.factory-kit.yml` (issue #88, epic #87)

- **Status:** Accepted — implemented on `feat/88-flow-declared-stages-transitions-and`
- **Scope:** manifest schema v2 `flow:` group (stages, order,
  transitions, gates), the 1 → 2 migration, the driver's stage sequence
  and transition routing.
- **Evidence:** `tests/test_config_flow.py` (v1 compatibility, migration,
  the invalid-flow table, policy digest, the event kind);
  `tests/run/test_flow.py` (driver sequence, routing, classifier
  failures, target-stage preconditions); the existing driver walkthroughs
  unchanged. Gates (#98): `tests/test_config_flow.py` (gate rejections,
  the five example gates, digests), `tests/policy/test_globs.py`,
  `tests/policy/test_gate_matchers.py`. This repository's own gates
  (#101): `tests/test_config_flow.py` (`OwnManifestGates`,
  `ReferenceGateKeys`). Extends (#91): `tests/test_config_flow_extends.py`
  (pins, the merge table, base errors, digests, the reference example),
  `tests/test_setup_flow.py` (`FlowBaseSetupTests`),
  `tests/run/test_driver.py` (`TestBuildRefusals`),
  `tests/test_setup_upgrade.py` (`TestFlowBaseRepin`),
  `tests/publication/test_remote.py` (`TestReadFileAt`).

## Problem

The factory's flow was fixed in Python. `ExecutionLane` ran
implementation then review and handed off at the `reviewed` queue state;
`Driver._stages` then ran head → review record → publish → verify →
preview → approval → merge, and `_POST_LANE_STATES` hard-coded the
hand-off states. The flow could not be reviewed as policy, every new
stage (#81 triage, #82 plan) meant another driver branch, and there was
no place to declare a transition rule or a gate other than the merge
approval.

## Decision: an optional `flow:` group in schema v2

`factory_kit: 2` manifests may declare `flow:`. An absent `flow:` —
and every v1 manifest — runs `schema.DEFAULT_FLOW`, which is exactly
today's lane:

```yaml
factory_kit: 2
flow:
  order: [triage, plan, implement, review, publish, verify, preview, approve, merge]
  stages:
    triage:
      enabled: false          # #81
      role: triage
      skill: issue-triage
    plan:
      enabled: false          # #82
      role: implementation
      skill: issue-analysis
    implement:
      role: implementation
      skill: issue-resolver
    review:
      role: review
      skill: issue-pr-review
  transitions:
    skip-plan-when-small:
      from: triage
      to: implement
      when: "Is the issue small, unambiguous and limited to one module? (yes/no)"
  gates: {}                   # declared gates: see Gates (#98)
```

### Two kinds of stage

| Stage | Kind | Can be disabled | Can be skipped |
|-------|------|-----------------|----------------|
| `triage` | agent | yes (default: disabled, #81) | yes |
| `plan` | agent | yes (default: disabled, #82) | yes |
| `implement` | agent | no (mandatory) | no |
| `review` | agent | no (mandatory) | no |
| `publish` | kit | no | no |
| `verify` | kit | no (mandatory) | no |
| `preview` | kit | no — use `endpoint.preview.provider: none` | no |
| `approve` | kit | no (mandatory) | no |
| `merge` | kit | no (mandatory) | no |

- **Agent stages** bind a role from `runtime.roles` and may name an entry
  skill from `skills.approved`. `implement` runs under the
  `implementation` role and `review` under `review`: the lane, the
  attempt records and the driver's independent-review lookup key on
  those names, and rebinding them would let one model review its own
  work. Bindings are checked for *enabled* stages only, so a disabled
  optional stage may already name the role its implementation will use.
  The lane still pins every approved skill for its attempts; a stage's
  `skill` is reviewed, validated policy that #81/#82 consume.
- **Kit stages** are deterministic kit code. They keep their fixed
  relative order, take no role or skill, and cannot be disabled.
- **Order.** `order` must list every non-optional stage once, in the
  prerequisite order above; optional stages may be left out (= disabled)
  and must come before `implement`.
- **Optional-stage implementations.** Enabling `plan` fails while its
  implementation is absent (#82). `triage` is registered (#104): when
  enabled it is the precondition check over the stored verdict and
  starts no worker attempt of its own. Tests stub an implementation
  through `config.flow.registered_stage`.
- **Permission-prose backstop (#105).** While `triage` is enabled, the
  intake regex filter no longer has the last word on an issue body. The
  triage pass runs it too: a matched rule forces the verdict to
  `needs-human`, whatever the engine answered, and the rule name (never
  the matched text) is stored on the verdict, carried on its event and
  shown in the comment. Intake accepts a hit only once that verdict is
  stored for the issue's current title and body, and denies it
  `permission-prose` until then. The #104 hold then keeps the work back
  until an operator runs `triage-confirm`. With triage disabled, intake
  denies every hit as before, and the reconcile poll raises an
  `intake-permission-prose` operator alert naming the issue and the rule
  (#69). The descriptive-word rules `bypass` and `disable-gates` ignore
  fenced code blocks and blockquotes; the grant rules do not.

- **Operator flow override (#92).** The only way off the declared flow
  for one task is `run override --skip triage[,plan]`
  (`factory_kit.run.override`). It skips only the optional stages, never
  a gated one, is authorized like `approve` (the verified login on
  `authorization.github_actors`), binds the work key, generation and
  `context_fingerprint`, and is logged as typed events. The lane reads
  it at the triage hold (`run.flow.triage_hold`) and at every plan
  boundary; nothing an agent, an issue or a label writes can create one.

### Transitions route; they never authorize

A transition is `{from, to, when}` under a rule id. It may only jump
over optional stages: a rule whose span contains any other stage fails
validation, so authorization, verification, approval binding and merge
are never expressible as skippable.

`when:` is a closed yes/no question (≤ 300 characters) for a classifier
port. `run.flow.TransitionRouter`:

1. asks the classifier and parses the answer strictly — `yes`/`no`,
   case and one trailing period forgiven;
2. records a typed `flow_transition_decided` event with the stage, the
   rule id, the closed answer (`yes`/`no`/`unknown`), the route
   (`skip`/`full`), the target stage, the classifier reference and,
   for `unknown`, the cause — never the question, the issue text or any
   model free text;
3. on a classifier error, timeout or unparseable answer takes the full,
   non-skipping path;
4. checks the target stage's deterministic preconditions from durable
   rows and typed values — execution opted in and authorization
   evidence on the work, its generation active and not fenced, a triage
   verdict that is not `needs-human`, and the work live (`pending` or
   `active`) — and on failure refuses with
   `flow-refused:<stage>:<reason>` before any attempt starts. Live work
   is parked with that reason; work that is missing or not live
   (blocked, parked, quarantined, canceled, completed) is refused
   without being re-parked, so its state and queue row are unchanged.
   The triage verdict is read from the stored verdict row, and a
   `needs-human` one that no operator re-confirmed (#104) is a hold,
   not a park: work about to be dispatched stays `pending` with queue
   reason `triage-needs-human` (outcome `held`).

The `when:` text is configuration, not instructions; the classifier's
input is untrusted issue text and gets the same handling as #81.

### Flow is policy

`flow` is in `precedence.FACTORY_OWNED` and in the effective config, so
it is inside `policy_digest`/`effective_digest`: changing a stage, the
order, a transition or its question rekeys contracts like any other
policy change.

**Digest stability.** A flow equal to `DEFAULT_FLOW` is left out of the
digests. It is the flow every config ran before schema v2 made it
explicit, so existing registrations, bound work and approvals keep their
digests across this kit upgrade (the same rule as
`endpoint.merge.approval_channels`). Any declared deviation from the
default is inside both digests.

### Migration through the existing contract

`SUPPORTED_SCHEMA_VERSIONS` is `(1, 2)` and `migrations.MIGRATIONS[(1, 2)]`
is a pure transform that only bumps `factory_kit` — a v2 manifest
without `flow:` runs the default flow, so behaviour and effective flow
are unchanged. `factory-setup upgrade` lists each recorded hop as a
`schema-migrated` entry in the plan's `migration_steps`; a same-schema
re-pin has none, so those plans are unchanged. `factory-setup` still
writes schema 1 manifests. A v1 manifest that declares `flow:` fails
with the path named.

### Driver reads the flow

The driver derives its stage sequence (`run.flow.driver_stages`) and
its hand-off queue states (`run.flow.post_lane_states`) from the
effective flow; `_POST_LANE_STATES` and the inline (a)–(g) sequence are
gone. Each stage is a handler (`_stage_review`, `_stage_publish`, …)
that stays idempotent and driven by durable rows. The head read is a
preamble, not a stage; `triage`, `plan` and `implement` stay with the
lane. Under the default flow the driver, no-preview and endpoint
walkthroughs produce the same stage records as the previous driver:
the same stage, outcome, status and reason sequence across 295 records
in 53 ticks (identifiers, SHAs and URLs not compared).

**Out-of-plan files (#109).** When the flow runs the plan stage and the
work has a live plan for its generation, `_stage_review` compares the
files changed from the base branch's merge base to the reviewed head
with the plan's entries (`factory_kit.execution.plan.out_of_plan`). An
entry covers a changed file when it is the same path, a glob from
`factory_kit.policy.globs` that matches it, or a directory the file is
under. An entry with `[` or `{` matches only itself. The diff lists
renames as two files (`--no-renames`), so each side is checked on its
own, and a deleted file counts under its old path. Each file no entry
covers adds the finding `out-of-plan: <path>` to the review record.
These findings come before the reviewer's, so a long reviewer list
cannot push them out, and both share the 20-finding, 300-character
caps. Each is also recorded as a structured finding (#84), category
`scope`, severity `minor`, at the reviewed head, so the approval request
lists it. They are reported only and hold or park nothing. Whether they
gate the merge is policy for #85 or for a gate (#89). With the stage
disabled, no live plan (including one an edit or a steer invalidated),
or a diff the driver cannot read, the findings are the reviewer's only.

## Gates (#98)

`flow.gates` is a named map of gates. #98 is part 1 of #89: it
validates declared gates, puts them in the effective flow and decides
which ones apply to a change. #99 (part 2) adds the durable approval
track (*Gate approvals* below). #100 (part 3) adds the driver and lane
hooks that enforce a gate (*Gate holds* below).

```yaml
  gates:
    schema-changes:
      paths: ["migrations/**", "**/schema*"]
      before: implement        # needs the plan stage (#82)
      require: [luongnv89]
    security-areas:
      paths: ["factory_kit/approval/**", "factory_kit/merge/**", "factory_kit/intake/**"]
      before: merge
      require: [luongnv89]
    large-change:
      max_changed_lines: 400
      before: merge
      require: [luongnv89]
    design-needed:
      labels: [needs-design]
      before: plan
      require: [luongnv89]
    risky-by-classifier:
      when: "Does the change alter the 'approve' or 'merge' behaviour? (yes/no)"
      before: merge
      require: [luongnv89]
```

These five gates validate only with the plan stage enabled, which waits
for #82. Globs that start with `*` must be quoted: yamlmini rejects a
bare scalar starting with `*` as an alias.

### Schema

| Key | Value |
|-----|-------|
| `paths` | non-empty list of globs (syntax below) |
| `labels` | non-empty list of label names |
| `max_changed_lines` | positive integer; applies above it |
| `max_changed_files` | positive integer; applies above it |
| `when` | closed yes/no question, at most 300 characters |
| `before` | required: the stage the gate holds work before |
| `require` | required: non-empty list of logins from `authorization.github_actors` |

A gate id follows the transition rule-id pattern (lowercase letters,
digits, `-` and `_`). Any other key fails at
`flow.gates.<id>.<key>`. A gate needs at least one matcher (`paths`,
`labels`, `max_changed_lines`, `max_changed_files`) or a `when:`.

### The stage a gate names always runs

- `before` must name a stage that is in `flow.order`, enabled, and
  skipped by no declared transition (a transition from a disabled stage
  counts). With only `triage` and `plan` able to be disabled or
  skipped, no classifier answer can route work around a gate.
- The diff matchers (`paths`, `max_changed_lines`,
  `max_changed_files`) fail before `triage` or `plan`: no changed
  files exist yet. Before `implement` they need the plan stage enabled,
  in the order and skipped by no transition, because there they read
  the approved plan's file list (#82), not the files implement later
  touches. A sensitive path should also carry a gate before `merge`.

### Approvers

`require` logins are checked against `authorization.github_actors`
ignoring case, like the approval allowlist. The effective gate stores
each login in its `github_actors` spelling, the exact value
`schema.is_execution_authorized` compares, and drops duplicates that
differ only in case, so a spelling-only edit does not rekey the digest.
A login that matches two `github_actors` entries differing only in
case fails as ambiguous. Any one `require` login approves the gate's
request; a gate needs one approval, not one from each login.

### Effective shape and digest

Each declared gate appears in `effective["flow"]["gates"]` with every
key: `paths: []`, `labels: []`, `max_changed_lines: null`,
`max_changed_files: null` and `when: null` when absent, plus `before`
and `require`. The gates are inside `policy_digest` and
`effective_digest`, so editing any field rekeys both; the digests use
canonical JSON with sorted keys, so declaration order does not. With no
gates declared, `gates` stays `{}` and every existing digest is
unchanged.

### Evaluation can only add a gate

`factory_kit.policy.gates.required_gates(gates, facts, answers)` returns
the sorted ids of the gates that apply; callers filter by `before`. It
is pure, does no I/O and imports nothing from `factory_kit.config` or
`factory_kit.run`.

- The matchers are alternatives: one match applies the gate. `paths`
  matches when any changed file matches any glob, and `labels` when
  the issue carries any listed label, ignoring case (GitHub label names
  are unique ignoring case). A threshold applies strictly above its
  limit; at the limit is not a match.
- A deterministic match applies the gate whatever the classifier
  answers. A `when:` gate applies unless its answer is an explicit
  "no" (whitespace, case and one trailing period forgiven, as in
  `run.flow.parse_answer`). "yes", "unknown", an unparseable or
  non-string answer, an error and a missing answer all apply it (fail
  closed).
- In `GateFacts` an unknown fact is `None`, and it matches every
  matcher that reads it. `listing_complete` (default false) is the
  collector's promise that `changed_files` lists every changed file;
  only then can `paths` answer "no match". Collectors list both sides
  of a rename. `max_changed_files` uses the larger of
  `changed_file_count` and the distinct paths of a complete listing.
  An explicit empty diff, `GateFacts(changed_files=(),
  listing_complete=True, labels=(), changed_lines=0)`, matches no
  matcher. Malformed facts raise instead of reading as "no match".
- Labels can only add a gate, never satisfy one, because anyone with
  triage rights can set a label. The module has no satisfy, waive or
  remove function.
- The merge approval is not a gate. `approve` and `merge` can never
  be disabled, left out of the order or skipped, so no gate
  configuration, fact or answer removes it.

### Gate approvals (#99)

A gate's approval is its own durable track, `factory_kit.approval.gates.GateService`
over the `gate_requests` and `gate_decisions` tables. It is never a row
in `approval_requests`: `ApprovalService.consume_tx`, `MergeService.merge`,
`evaluate_merge_guard` and the approve stage read every live row there
as merge authority, so a gate grant must be one no merge path can find.
Gate request ids start `gate-`.

- **Binding.** A request binds the work key, generation, gate id and
  `policy_digest`. A gate before `implement` or an earlier stage also
  binds the issue's `context_fingerprint` (there is no diff yet); any
  other gate binds the head SHA and its matched file set. One request
  per (work, gate) is live at a time. With the plan stage enabled
  (#108), the gates before `implement` are held after the plan, before
  every implementation attempt, and their requests also bind the live
  plan's `plan_id`, `plan_digest` and binding fingerprint. Such a
  request stands only while that plan is live: the `context_fingerprint`
  compare is skipped, and an edit, a steer or a newer plan retires it.
- **Lapses.** `gate_invalidated` names one of: `matched-files-changed`
  (a new head whose matched set differs, or cannot be proven the same
  because the listing was incomplete; a new head with the same set
  keeps the gate), `issue-edited`, `policy-changed`, `expired` (after
  `endpoint.merge.approval_expiry_minutes`), and the work going away:
  `work-missing`, `work-terminal`, `fenced`, `stale-generation`. A
  plan-bound request (#108) also lapses with `steered` or
  `plan-superseded` when its plan stops being the live plan.
  They are rechecked at decide, at consume and by the sweep. A
  head-bound grant is spent only with the current head's facts.
- **Deciders.** `run approve`/`reject --request gate-…` goes to the gate
  track; any other id goes to the merge approval as before. The checks
  are the merge operator channel's (verified login, `forged-actor`,
  `authorization.github_actors`, `is_execution_authorized`), then the
  login must be in the gate's `require` (`not-required-approver`).
  `endpoint.merge.approval_channels` is not consulted: it lists the
  channels for merge decisions, and the operator CLI is the only gate
  channel.
- **Events.** Minting is `gate_required`, every decision and denial is
  `gate_decided`. Each carries enumerated reasons only; a rejection's
  `--reason` text stays in the decision row's `detail` column, which
  the default history export leaves out.
- A rejected gate is not re-requested for the same binding.

### Glob syntax

`factory_kit.policy.globs` is the kit's one path matcher; #85's
`review.path_rules` reuses it (`factory_kit.policy.review_rules`), so a
review rule's `paths` take the same syntax as a gate's. Paths are
repo-relative POSIX paths, as `git diff --name-only` prints them.

- `**` as a whole segment matches zero or more directories:
  `**/schema*` matches `schema.py` and `a/b/schema.py`, `a/**/b`
  matches `a/b`. A trailing `dir/**` matches everything under `dir`
  but not `dir` itself.
- `*` matches any run of characters within one segment and `?` one
  character. Neither crosses `/`, and both match a leading dot.
- Everything else is literal, and matching is case-sensitive on every
  platform. `fnmatch` is not used: its `*` crosses `/` and it folds
  case on some platforms.
- Validation rejects an empty pattern, a leading or trailing `/`, an
  empty, `.` or `..` segment, `**` inside a segment (`a**b`),
  character classes, braces and backslashes.

## Gate holds (#100)

Before a gated stage starts, `GateService.hold` evaluates the gates
before it and either clears the stage, holds the work or parks it.

- **Where.** The lane checks gates before `triage`, `plan` and
  `implement` at dispatch, before the lane is acquired, and gates before
  `review` at the session boundary, before the review session. The
  driver checks gates before each of its stages. Gates before `merge`
  are also checked before the approve stage, so the merge request is
  minted only after every merge gate is consumed. The merge approval
  stays the last human decision and is always required.
- **Hold.** A waiting gate moves the queue row to `awaiting-gate`, with
  reason `gate:<lane|driver>:<stage>` and the request ids as its detail.
  The work state does not change (`pending` before dispatch, `active`
  after). The lane skips held work until no request awaits a decision.
  The driver drives only its own holds.
- **Reuse.** A live request is reused, so a repeated pass or a restart
  mints no second request and records no second `gate_required`. A grant
  consumed under the same binding counts as satisfied and is never asked
  for again. A gate with a live request stays applied whatever a later
  classifier answer says.
- **Park.** A rejected request parks the work with
  `gate-rejected:<gate>`. A lapsed request (expired, issue edited, policy
  changed, matched files changed) parks it with
  `gate-lapsed:<gate>:<reason>`. A request that cannot be minted parks it
  with `gate-denied:<gate>:<reason>`.
- **Facts.** The driver reads the issue labels and the diff from the base
  branch's merge base to the head. Any fact it cannot read stays unknown,
  so its matcher matches. The live CLI builds the driver without a
  classifier, so every `when:` gate applies.
- **Restart and status.** Recovery resumes `awaiting-gate` work in place.
  The stage view lists held work under the stage its gate is before, with
  its live request ids. A gate request past its expiry is flagged
  `gate-expired`.

## This repository's gates (#101)

Part 4 of #89. factory-kit's own `.factory-kit.yml` is `factory_kit: 2`
and declares one gate:

```yaml
flow:
  gates:
    security-areas:
      paths: ["factory_kit/approval/**", "factory_kit/merge/**", "factory_kit/intake/**", "factory_kit/config/schema.py"]
      before: merge
      require: [luongnv89]
```

#79 later added `factory_kit/verification/**` and `.github/workflows/**`
to these paths, so changes to the verification gate, the test guard
included, and to CI wait for the same approval.

- **One gate, before `merge`.** A change under the approval, merge or
  intake packages, or to the manifest schema, waits for `luongnv89` to
  approve one gate request. One gate keeps it to one request per change,
  however many of the four areas it touches. The gate is before `merge`
  because a `paths` gate before `implement` needs the plan stage (#82),
  which does not exist yet and would fail validation.
- **It is enforced as it lands.** The holds (#100) are on main, so the
  first change to these paths after this one waits in `awaiting-gate`
  before `merge`.
- **The policy digest moved.** Going from schema 1 to 2 and adding the
  gate changed this repository's `policy_digest`. Approvals bound to the
  old digest lapse (`policy-changed`), and the registration holds work
  until the new digest is authorized as its next generation. Run
  `setup upgrade` and `setup migrate` before `setup readiness`; the
  operator steps and a known limitation are in
  `docs/recipes/operations.md` (*Flow gates*).
- **The reference manifest documents every key.**
  `docs/examples/reference.factory-kit.yml` describes `paths`, `labels`,
  `max_changed_lines`, `max_changed_files`, `when`, `before` and
  `require`, and its commented schema-2 example uses each one. The
  documentation is comments only, so the reference digests stay pinned.

### Gate semantics, in one place

- **Gates stack; they never substitute.** Each applying gate needs its
  own approval, and a work waits until every gate before its stage is
  approved. A gate grant lives in `gate_requests`, which no merge path
  reads, so approving a gate before `merge` never satisfies the merge
  approval. The merge request is minted only after every merge gate is
  consumed, and the merge approval is still required
  (`tests/run/test_driver.py`,
  `test_gate_holds_before_merge_and_the_merge_approval_stays`;
  `tests/approval/test_gate_isolation.py`).
- **Semantic gates only add.** A `when:` gate applies unless its
  classifier answers an explicit "no"; an error, an unclear answer or no
  classifier at all applies it. No answer can remove a deterministic
  gate or the merge approval.
- **Labels only add.** A `labels` matcher can add a gate but never
  satisfy one, because anyone with triage rights can set an issue label.
  Only a login in the gate's `require` list, verified by the remote, can
  approve it.

### One GitHub login unless `publication` is declared (#70)

Without a `publication` group, the operator and the factory share one
GitHub login, so a gate is the operator approving their own factory's
work. The verified-login and `require` checks prove that a listed
operator decided, not that someone other than the account that
published the change reviewed it. This is documented, not worked
around: no second account is faked and no check is relaxed.

Declaring `publication` (#144, #146; see the addendum in
`credential-mechanism.md`) separates the two. Every kit write then runs
under the machine account, and its login may not match any
`authorization.github_actors` entry, so it can never satisfy a
`require` login. A gate approval then comes from a different account
than the one that published the change. What stays the same:

- Gates are still decided only through the operator CLI (`run approve`/
  `reject` under the operator's own gh login). The `github-review`
  channel (#147) is for the merge approval only.
- Vercel preview deploys still use the provider's credential. GitHub
  Pages preview pushes run under the publication identity like every
  other kit write (#156).
- This repository's own `.factory-kit.yml` does not declare
  `publication` yet, so its gates still have the one-login limitation.

## Extends (#91)

Every managed repo used to carry its own copy of the same stages,
transitions and gates, and copies drift. `flow.extends` names one
reviewed base flow; the repo declares only what differs:

```yaml
factory_kit: 2
flow:
  extends:
    source: "luongnv89/factory-flows:flows/idd-default.flow.yml"
    revision: "<40-hex commit sha>"
    digest: "sha256:<64-hex sha256 of the base file>"
  drop:                       # a block map (no non-empty inline maps)
    gates: [large-change]
  stages:
    plan:
      enabled: true           # local override
  gates:
    security-areas:           # local addition
      paths: ["src/auth/**"]
      before: merge
      require: [luongnv89]
```

### Pinning

A base is policy imported from outside the repo, so it is pinned like an
approved skill, and every value is checked before anything is read or
fetched, each failure naming its path:

- `source` is required, `owner/repo:path`. The path stays inside that
  repository: a `.` or `..` segment fails.
- `revision` is a full 40-hex lowercase commit SHA. A branch, a tag or a
  short SHA can move, so each fails (`skills.approved`'s pin check is
  not reused: it also accepts semver).
- `digest` is `sha256:<64 hex>` of the base file's bytes.

### Fetched at setup, verified at every load

`factory-setup` `plan`, `readiness` and `upgrade` fetch the base through
the remote port (`RemotePort.read_file_at`, one `gh api` contents read
at the pinned commit) into `<state-dir>/flows/<sha256(source)>/<revision>.yml`.
Only bytes that hash to the digest are cached. `--state-dir` defaults
to the `--registrations` folder, else the profile state directory, which
is also `factory-run`'s default. The cache is never pruned, so the
previous revision still loads after a rollback.

Every load — setup, upgrade, migrate (and the rollback checkpoint it
captures) and the driver — reads only that cache, through the `flow_base` reader `schema.validate` takes,
and re-hashes the bytes against the digest. Nothing at tick time
fetches. A manifest with `extends` and no reader fails closed.
When the rest of the manifest is valid, an unusable base raises
`FlowBaseError` with one of three codes:

| Code | Cause |
|------|-------|
| `flow-base-missing` | no cache entry (or the fetch failed) |
| `flow-base-digest-mismatch` | cached or fetched bytes do not hash to the digest; a mismatching fetch is never cached |
| `flow-base-invalid` | the base does not parse, declares more than `flow:`, itself extends or drops, or fails flow validation |

`factory-setup readiness` reports the code as a named not-ready blocker,
records `setup_checked` and takes an existing registration out of
ready; it registers nothing. The driver refuses to tick with the same
code before any remote call.

### One level, reference-only

A base file declares only `flow:`, without `extends` or `drop`, so there
are no chains or cycles. The base is validated on its own against this
manifest's `runtime.roles`, `skills.approved` and
`authorization.github_actors`: a base that names a role, skill or
approver the repo does not have fails as `flow-base-invalid`, naming the
path. `authorization`, `skills.approved` and `runtime.roles` stay local;
a base cannot widen them.

### Merge rules

The merge is a pure function (`flow_extends.merge_flow`), and the merged
flow then goes through the same `validate_flow` as any declared flow,
gates included.

- Stages merge by name, key by key: a local key replaces the base
  key's value. A local triage `questions` map therefore replaces the
  base's map as a whole.
- Transitions and gates merge by id: a local entry replaces the base
  entry with the same id. Adding stages, transitions or gates is free.
- A local `order` replaces the base order.
- The merge never deletes. A base gate is removed only by listing it
  under `flow.drop.gates`, and a stage the base enables is disabled only
  by listing it under `flow.drop.stages`. A stage the base leaves out
  keeps its default, so a default-on stage counts as enabled by the
  base. A local `enabled: false` on such a stage without `drop` fails at
  `flow.stages.<name>.enabled`, and a `drop` entry for a gate the base
  does not declare, or a stage it neither declares nor enables by
  default, fails at its index. Mandatory
  stages still cannot be disabled. `drop` without `extends` fails.

So weakening a shared flow always shows in the repo's own review.

### Digest and upgrade

The effective flow is the resolved one, plus
`"extends": {source, revision, digest}`. The provenance keeps the flow
in `policy_digest`/`effective_digest` even when the resolved stages
equal the default, so bumping only the revision rekeys contracts.
Manifests without `extends` digest exactly as before.

`factory-setup upgrade` fetches the bases of the installed and the
candidate manifest; `inspect_upgrade` itself never fetches, and a base
missing from the cache is a `flow-base` conflict. When the pins differ,
the plan's `migration_steps` gain a `flow-base-repinned` step with the
old and new pins and a unified diff of the two resolved flows, which
`upgrade_digest` binds. The secret-canary scans of the plan and upgrade
mask only the validated revision and digest values; any other hex blob
still trips them.

`extends` stays in schema 2: no new migration hop.

## yamlmini

`factory_kit/config/yamlmini.py` forbids lists of mappings, so stages,
transitions and gates are named maps plus an `order` list. The one
extension this group needed is the empty inline map `{}` (`gates: {}`);
non-empty inline maps stay unsupported. No dependency was added — the
kit stays stdlib-only.

## Not in this change

- The triage and plan stages themselves — #81, #82. Until the plan
  stage exists, a `paths` gate can only sit before `review` or a later
  stage.
- A factory GitHub identity separate from the operator's — #70. It
  landed later as the `publication` group (#144–#147); see "One GitHub
  login unless `publication` is declared" above.
