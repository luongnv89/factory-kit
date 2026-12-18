# Recipe: the live driver, end to end (#73)

How to run one repository's factory from the operator host with
`python3 -m factory_kit.run`: start the driver, watch where work is,
approve or reject merges from the operator CLI, and retry parked work.
The approval path described here ran live in the 2026-10-06 dogfood run
([support matrix → Exercised live](support-matrix.md#exercised-live--dogfood-run-2026-10-06)).
The `hermes cron` cadence and the gate, triage and override commands were
added after that run and are tested by the suite only.

- **Scope:** one repository, one operator host, one `hermes-kanban`
  runtime, one active task (`limits.active_tasks: 1`).
- **Before you start:** the repository is set up and ready —
  [installation.md](installation.md) steps 1–3 end with
  `verdict: ready` and `dispatch: allowed`. Run every command from the
  factory-kit source checkout.
- **Exit codes** (`tick`, `watch`, `status`, `approve`, `reject`,
  `retry`): `0` ok · `1` refused or denied, including every refusal in
  section 1 (a missing, invalid or unreadable manifest exits `1`) ·
  `2` usage error · `3` checkout-state ownership error. Only
  `override` also exits `4` (unable: the store refused the write).

## 1 — What the driver checks before it runs

The execution and write subcommands load `<repo>/.factory-kit.yml` and
the registration, then refuse by name, before they open the store or
dispatch anything, when a prerequisite is missing. `status` is the
exception: it is an entirely local observation and performs none of the
remote, registration, runtime or preview checks. The manifest and
registration checks are local; the identity check and the Pages check
call GitHub:

| Refusal | Cause |
|---|---|
| `manifest-missing`, `manifest-invalid`, `manifest-unreadable` | `.factory-kit.yml` is absent, fails schema validation, or cannot be read or parsed |
| `flow-base-missing`, `flow-base-digest-mismatch`, `flow-base-invalid` | the manifest's `flow.extends` base is not in setup's cache, does not match its pinned digest, or is not a valid flow; the driver never fetches it (re-run setup) |
| `registration-not-enabled` | readiness has not passed for this repository |
| `identity-unreadable` | the repository identity could not be read from GitHub |
| `identity-mismatch` | the remote serves a different repository node id than `identity.repo_id` |
| `missing-worker-profile` | a role's Hermes profile directory does not exist |
| `pages-not-configured` | `github-pages` provider, but Pages does not serve `gh-pages` at `/` ([github-pages-preview.md](github-pages-preview.md)) |
| `vercel-project-unlinked` | `vercel` provider, but `.vercel/project.json` lacks `projectId`/`orgId` |
| `unsupported-harness` | The default or a role lacks a registered harness or required capability, or roles select different workers. Check [harness selection](harness-selection.md); the live driver shares one Hermes worker. |
| `driver-already-running` | `tick`/`watch` only, checked first: another driver holds `<state-dir>/run.lock` |
| `local-lane-occupied` | A [local task](local-tasks.md) owns the main lane. Reconcile with `python3 -m factory_kit.run.local tick --repo PATH`; an uncertain cancellation keeps the lane quarantined. |
| `checkout-state-error` | checkout state ownership is ambiguous or unsafe (for example legacy state plus an independent binding, a corrupt binding, or broken `.git` metadata); choose the owner and pass `--state-dir` explicitly |
| `status-state-unreadable` | `status` only: the durable intake store cannot be opened or read cleanly; no repair or schema write is attempted |

`--profile <name>` and `--state-dir <dir>` choose the state directory
(`--state-dir` wins). Without an explicit directory, an existing legacy
profile store stays in place and a fresh git checkout uses the independent
XDG store bound in its git common directory. They go **before** the
subcommand: `python3 -m factory_kit.run --profile fk tick --repo …`.

## 2 — Drive the lane: `tick` and `watch`

```bash
python3 -m factory_kit.run tick --repo /path/to/project [--board <slug>] [--json]
python3 -m factory_kit.run watch --repo /path/to/project [--board <slug>] \
    [--interval 30] [--max-passes N] [--until-idle] [--json]
```

One pass (`Driver.tick`):

1. sweeps lane fences, approval and gate expiry, and preview TTLs;
2. runs the recovery cadence (reconciliation with GitHub);
3. pauses, with a log line, while the remote is not freshly reconciled;
4. drives every work item already past the lane through its post-lane
   stages: review record bound to the exact head → publication of the
   branch and PR → wait for the required checks to register, then
   verification → preview and smoke → one-use approval request →
   guarded squash merge with an expected-head recheck;
5. only when nothing is in flight, dispatches at most one opted-in
   issue to the lane (implementation, then review) and drives it straight
   into step 4.

`tick` runs one pass and exits. `watch` repeats it every `--interval`
seconds until `--max-passes` or, with `--until-idle`, until a pass finds
nothing to do. Both hold the run lock for their whole life, so never run
two.

**Cadence.** In production, `hermes cron` runs `tick` once a minute
through `tools/hermes/factory-kit-tick.sh`; setup, script timeout,
inspection and removal are in
[operations.md → Live cadence](operations.md#live-cadence--hermes-cron-runs-tick-72).
Keep `watch` for foreground checks, and pause the cron job before you
run it.

## 3 — See where work is: `status`

```bash
python3 -m factory_kit.run status --repo /path/to/project [--json]
```

Plain text grouped by flow stage: each work item's age in the stage,
attempts, last event and state reason, then the stuck items. Held work
lists its live request ids. `--json` adds the per-work blocks. `status`
is read-only and entirely local: it never takes the run lock, builds an
execution driver, contacts GitHub, inspects registration or runs recovery,
so it is safe beside a running driver.

## 4 — Approvals from the operator CLI

When a work item reaches `awaiting-approval`, the driver has minted a
one-use merge request bound to the verified head, base, preview and
smoke evidence, and the config digests. It expires after
`endpoint.merge.approval_expiry_minutes` (default 60). Take the request
id from `status`, look at the PR and the preview, then decide:

```bash
python3 -m factory_kit.run approve --repo /path/to/project --request <id> [--actor <login>]
python3 -m factory_kit.run reject  --repo /path/to/project --request <id> [--actor <login>] [--reason "<text>"]
```

The next driver pass consumes an approval and merges, after rechecking
expiry, head, checks, smoke age (`endpoint.merge.max_smoke_age_minutes`)
and config. A stale smoke gets a re-smoke and a fresh request, not a
merge. `approve`/`reject` run as a second process beside the driver and
never run recovery. Exit `0` decided, `1` denied. A `gate-…` id goes to
the flow-gate track instead
([operations.md → Flow gates](operations.md#flow-gates--approve-reject-and-digest-changes-89)).

**Enable the channel.** The manifest must list it:

```yaml
endpoint:
  merge:
    approval_channels: [operator-cli]
```

Without the key, the channel set is `[telegram]` and every CLI decision
is denied `channel-not-enabled`. The channel set is part of the policy
digest, so adding the key goes through the reviewed setup upgrade.

**Who may decide.** The decider is the GitHub login of the `gh`
credential on the host (`gh api user`). The service denies, in order:

| Denial | Cause |
|---|---|
| `no-actor` | no usable login: the credential is unreadable, or the login is malformed |
| `unknown-request` | the id names no request; a dead or mistyped id never resolves to the live one |
| `channel-not-enabled` | `operator-cli` is not in `approval_channels` |
| `forged-actor` | `--actor` differs from the credential's login, or the login is not in `authorization.github_actors` |
| `not-authorized` | the execution policy does not authorize the login |

Each decision is recorded as actor `github:<login>` and channel
`cli:<hostname>`. A grant lapses (`actor-revoked`) if the login stops
being authorized or the channel is removed before the merge.

### Trust caveat: the operator CLI trusts the local host

The CLI proves which GitHub account's credential is on the host, not
which person typed the command. **Any process running as the operator's
user on the operator host can run `approve`**: a worker session, a
script, or anyone with a shell there. `--actor` only allows naming the
credential's own login, so it adds no second factor. The `cli:<hostname>`
reference is the host's own `gethostname()`, recorded for audit; nothing
verifies it.

So use the channel only where the operator host is trusted as much as
the merge itself:

- keep `authorization.github_actors` to the operators who may merge;
- do not run untrusted agents or scripts as the operator's user on that
  host;
- prefer the `telegram` channel when the decision must come from a
  person on another device.

The channel is opt-in per manifest. The dogfood run used it with both
Telegram allowlists empty (deny-all), so the CLI was the only approval
path. The same local-trust model covers `github-pages` preview builds,
which run the repository's build commands on this host
([github-pages-preview.md](github-pages-preview.md#trust)).

### Approving with a GitHub PR review

When the manifest declares a `publication` identity, the factory opens
PRs as its own login, so an operator can approve the PR on GitHub. List
the channel:

```yaml
endpoint:
  merge:
    approval_channels: [operator-cli, github-review]
```

Validation refuses `github-review` without the `publication` group.
While a request is awaiting, each driver pass reads the PR's reviews.
Only each reviewer's latest review counts: a later changes-requested or
dismissed review withdraws an approval, and a comment-only review changes
nothing. Each standing approval goes to the approval service. An accepted
review approves the request, and the merge runs in the same pass. A
failed review read decides nothing for that pass. With the channel off or
no publication identity, the driver reads no reviews.

The service denies, in order:

| Denial | Cause |
|---|---|
| `malformed-review` | the review lacks a numeric id, a valid login, a commit or a zoned timestamp |
| `unknown-request` | the id names no request |
| `channel-not-enabled` | `github-review` is not in `approval_channels` |
| `no-publication-identity` | the manifest declares no `publication` group |
| `self-review` | the reviewer is the publication login |
| `forged-actor` | the reviewer is not in `authorization.github_actors` |
| `not-authorized` | the execution policy does not authorize the login |
| `review-not-approved` | the review's state is not `APPROVED` |
| `review-reused` | the review already approved a request; a review approves one request only |
| `review-wrong-head` | the review is on another commit than the request's head |
| `review-before-request` | the review was submitted before the request was issued, or in the same second, since GitHub times reviews to the second |

Each decision is recorded as actor `github:<login>` (the
`authorization.github_actors` spelling) and channel
`github-review:<review id>`. A review is recorded once per request, so
re-reading it on later passes adds no rows. The grant does not need
`operator-cli`. It lapses (`actor-revoked`) if the channel or the
publication identity is removed, or the reviewer stops being authorized,
before the merge. A review dismissed after the grant is not re-read: the
grant stands until it lapses or expires. The request's issue time comes
from the host clock, so clock skew against GitHub moves the
before-request check.

## 5 — Retry parked work: `retry`

```bash
python3 -m factory_kit.run retry --repo /path/to/project --issue <N> [--actor <login>]
```

Authorizes a new generation for the issue, so a later pass can dispatch
it again, for example after a rejection parked the work. It uses the same
decider rule as `approve`. Exit `0` means `retry-authorized` or
`already-queued`. Every denial exits `1`; when the issue has a work row,
the denial is also recorded as a `retry_denied` event.

The other operator commands are covered in
[operations.md](operations.md): `triage-confirm` (#104) and
`override` (#92).

## 6 — A full cycle, as run on 2026-10-06

1. The operator labels an issue `factory-kit` (an allowlisted actor).
2. A driver pass reconciles the issue, dispatches it to the
   implementation role, then to review.
3. Later passes publish the PR, wait for the required checks, publish a
   preview of the exact head and smoke it, and mint the merge request.
4. The operator runs `status`, opens the PR and the preview URL, and runs
   `approve --request <id>`.
5. The next pass merges with `--squash` against the expected head,
   removes the preview and closes the work.

Evidence for each step, per PR: the PR body names the publication intent
and the work key; the `gh-pages` history shows the preview publish and
removal commits ([support matrix](support-matrix.md#exercised-live--dogfood-run-2026-10-06)).
