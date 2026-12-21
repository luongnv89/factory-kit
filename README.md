<h1>
  <a href="https://github.com/luongnv89/factory-kit#gh-dark-mode-only"><img src="https://raw.githubusercontent.com/luongnv89/factory-kit/main/assets/logo/logo-full.svg" alt="factory-kit" width="375"></a>
  <a href="https://github.com/luongnv89/factory-kit#gh-light-mode-only"><img src="https://raw.githubusercontent.com/luongnv89/factory-kit/main/assets/logo/logo-black.svg" alt="factory-kit" width="375"></a>
</h1>

[![CI](https://github.com/luongnv89/factory-kit/actions/workflows/ci.yml/badge.svg)](https://github.com/luongnv89/factory-kit/actions/workflows/ci.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/luongnv89/factory-kit/blob/main/LICENSE)

For maintainers who run Hermes: label a GitHub issue `factory-kit`, and agents implement and review it; the pull request merges only after you approve.

For local observation from a trusted source checkout, start with [local setup](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/agent-setup.md#local-observation-only--copy-paste-this-prompt-first). Git is enough alongside Python; you do not need a Hermes account or hosted access. Existing operators: [check state ownership and migration readiness](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/agent-setup.md#migration-and-release-readiness) before changing a registration.

## Install

Use a virtual environment with Python 3.14 or later, and install the CLI from PyPI:

```bash
pip install factorykit
```

Only betas have been released so far, so `pip` picks the newest one without `--pre`. PyPI still serves 0.2.0b1; to run 0.2.0b2 or the latest `main`, install from the checkout:

```bash
git clone https://github.com/luongnv89/factory-kit.git && cd factory-kit
python3 -m pip install .
factorykit --version
```

Every `python3` command in this README needs Python 3.14 or later; where `python3` is older, use `python3.14` or the virtual environment's `python`. To run without installing, stay in the checkout and replace `factorykit` with `python3 -m factory_kit`. See the [CLI reference](https://github.com/luongnv89/factory-kit/blob/main/docs/cli.md) for commands, options and exit codes.

The live hosted driver also requires git, the GitHub CLI and [Hermes](https://github.com/NousResearch/hermes-agent) 0.21.5 or later, which runs the `hermes cron` cadence and the default `hermes-kanban` workers. With `runtime.name: vibe`, the [Mistral Vibe CLI](https://github.com/mistralai/mistral-vibe) 3.2.0 or later runs the workers instead; `factorykit discover-harnesses` shows which of the two this machine has.

## Quick start

Inspect a project and write its reviewable setup plan from a candidate manifest (copy [`docs/examples/template.factory-kit.yml`](https://github.com/luongnv89/factory-kit/blob/main/docs/examples/template.factory-kit.yml) and fill in its `<...>` placeholders):

```bash
factorykit setup plan --repo /path/to/project \
    --manifest /path/to/candidate.factory-kit.yml --out plan.json
```

Review `plan.json` before applying it. Exit code `0` means the plan can be applied, and `1` means its `conflicts[]` list names what blocks it. Either way, the project is unchanged.

### Let a coding agent set it up

From the project you want to set up, give your coding agent this prompt:

```text
Set up this project for hosted factory-kit automation. Follow the hosted
section of
https://raw.githubusercontent.com/luongnv89/factory-kit/main/docs/recipes/agent-setup.md
step by step, and stop at every operator stop it lists.
```

The [agent setup recipe](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/agent-setup.md) works for a new or an existing project. The agent installs the kit, adds the CI and required checks the project lacks, picks a worker runtime the machine has with `factorykit discover-harnesses`, drafts `.factory-kit.yml` from the project's own facts, runs plan, apply and readiness, and finishes with the `hermes cron` driver. It stops for your decision before anything that publishes or grants authority: creating the repository, accepting the plan, changing branch protection and starting the factory.

[Set up a repository](https://github.com/luongnv89/factory-kit/#set-up-a-repository) · [Run the driver](https://github.com/luongnv89/factory-kit/#run-the-driver) · [Configuration](https://github.com/luongnv89/factory-kit/#configuration) · [Beta guide](https://github.com/luongnv89/factory-kit/blob/main/docs/beta-testing.md) · [Changelog](https://github.com/luongnv89/factory-kit/blob/main/CHANGELOG.md)

## Features

- Nothing merges without you: each merge needs a one-use approval bound to the verified head.
- Setup changes nothing in your repository until you accept a reviewed plan; CI stays byte-for-byte.
- No work starts until readiness passes; each missing prerequisite is a named blocker.
- See every work item's stage, age, attempts and why it is stuck, with `run status`.
- Watch the flow in a private loopback dashboard with `factorykit serve`; it is read-only unless you pass `--interactive`.
- Run the workers on Hermes Kanban or the Mistral Vibe CLI; `factorykit discover-harnesses` shows which ones this machine has.
- Approval requests reach Telegram (optional) with the PR link, head SHA and approve command.
- Pull requests that delete tests, add skips or lower assertion counts fail `Test guard`.

## How it works

```mermaid
graph LR
  A["Issue labeled factory-kit"] --> B["Intake"]
  B --> C["Implement<br/>(Hermes worker)"]
  C --> D["Review<br/>(Hermes worker)"]
  D --> E["Publish branch and PR"]
  E --> F["Required checks"]
  F --> G["Preview and smoke test<br/>(optional)"]
  G --> H["One-use approval request"]
  H -->|you approve| I["Guarded squash merge"]
```

Each `tick` reconciles with GitHub, drives in-flight work forward, and dispatches at most one new issue when nothing is in flight. Hermes Kanban workers (or Mistral Vibe CLI processes, with `runtime.name: vibe`) run the implementation and review roles with the IDD skills `issue-resolver` and `issue-pr-review`; factory-kit owns intake, publication, approval and merge. A schema-2 manifest can add triage and plan stages and approval gates in its `flow:` group, and [docs/ARCHITECTURE.md](https://github.com/luongnv89/factory-kit/blob/main/docs/ARCHITECTURE.md) maps each package.

## Usage

### Set up a repository

Review `plan.json`, accept it under your operator identity, then run readiness live against the project's GitHub repository:

```bash
python3 -m factory_kit.setup apply --repo /path/to/project \
    --plan plan.json --accepted-by <operator> \
    --state ~/.hermes/factory-kit/setup-state.json \
    --registrations ~/.hermes/factory-kit/registrations.json
```

```bash
python3 -m factory_kit.setup readiness --repo /path/to/project \
    --repo-name <owner>/<name> \
    --state ~/.hermes/factory-kit/setup-state.json \
    --registrations ~/.hermes/factory-kit/registrations.json
```

Apply reports `outcome: applied` and writes only the planned `.factory-kit.yml` into the project. Readiness exits `0` with `verdict: ready` and `dispatch: allowed`; otherwise it exits `1`, keeps dispatch denied and names each blocker, such as `missing-executable` or `base-unprotected`. Pass `--repo-name` every time: without it, readiness probes the `origin` of the current directory, which is the factory-kit checkout.

The [installation recipe](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/installation.md) covers each step and every blocker. The [`factory-setup` agent skill](https://github.com/luongnv89/factory-kit/blob/main/skills/factory-setup/SKILL.md) runs the same steps from a coding agent and stops for your acceptance before each write.

### Run the driver

Run one bounded pass, then check where work is:

```bash
python3 -m factory_kit.run tick --repo /path/to/project
python3 -m factory_kit.run status --repo /path/to/project
```

`tick` exits after one pass. `status` prints work grouped by flow stage, with each item's age, attempts, last event and state reason, then the stuck items; it is read-only, so it is safe beside a running driver.

In production, a `hermes cron` job runs `tick` once a minute through `tools/hermes/factory-kit-tick.sh` ([live cadence setup](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/operations.md#live-cadence--hermes-cron-runs-tick-72)). Pause that job before a foreground `watch` pass, or one of them exits `driver-already-running`.

### Approve or reject a merge

When a work item reaches `awaiting-approval`, take the request id from `status`, look at the PR and its preview, then decide:

```bash
python3 -m factory_kit.run approve --repo /path/to/project --request <id>
```

Exit `0` records the decision, and the next pass merges after rechecking expiry, head, checks, smoke age and config. Exit `1` names the denial, such as `channel-not-enabled`. `reject` takes the same `--request` plus an optional `--reason`, and `retry --issue <N>` lets a later pass dispatch parked work again.

The template enables this channel with `endpoint.merge.approval_channels: [operator-cli]`. The CLI trusts the local host: any process running as your user there can approve, so read the [trust caveat](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/live-driver.md#trust-caveat-the-operator-cli-trusts-the-local-host) first. With a declared `publication` identity, an approving GitHub PR review can decide instead ([`github-review` channel](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/live-driver.md#approving-with-a-github-pr-review)).

### Check a pull request's tests

Fail a pull request that deletes tests, adds skip or focus markers, or lowers a test file's assertion count:

```bash
python3 -m factory_kit.verification.testguard --base <base-sha> --head <head-sha>
```

It prints a JSON verdict on stdout and one line per finding on stderr, and exits `1` when it finds one:

```text
test-guard: tests/test_calc.py: assertions-lowered (3->2)
```

CI runs it as the required `Test guard` check ([test guard recipe](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/test-guard.md)). The [security scanning recipe](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/security-scanning.md) adds the `Gitleaks`, `Semgrep` and `OSV-Scanner` checks.

### Command reference

`python3 -m factory_kit.setup <subcommand>`; `--profile <name>` before the subcommand selects the state directory:

| Subcommand | What it does |
|---|---|
| `plan` | Inspect a repository and emit the reviewable additive plan (read-only) |
| `apply` | Apply an accepted plan (additive, idempotent) |
| `readiness` | Run substantive readiness and record `setup_checked` |
| `status` | Print the setup ledger |
| `uninstall` | Emit the reviewable removal plan (read-only) |
| `remove` | Apply an accepted removal plan (fenced, ownership-aware) |
| `upgrade` | Emit the reviewable versioned upgrade plan (read-only) |
| `migrate` | Apply an accepted upgrade plan as a fenced, staged migration |
| `repair` | Restore an interrupted migration to its validated checkpoint, or park it on a named conflict |
| `rollback` | Restore the previous validated registration and configuration |

`python3 -m factory_kit.run <subcommand>`; `--profile <name>` or `--state-dir <dir>` before the subcommand selects the state directory:

| Subcommand | What it does |
|---|---|
| `tick` | One bounded pass |
| `watch` | `tick` on an interval: `--interval` (default 30 seconds), `--max-passes`, `--until-idle` |
| `status` | Work per stage, age, attempts, last event and stuck items; `--json` adds the per-work blocks |
| `approve` | Operator decision on a merge or gate request (`--request`) |
| `reject` | Operator rejection (`--request`, optional `--reason`) |
| `retry` | Operator-authorized retry of a parked issue (`--issue`) |
| `triage-confirm` | Re-confirm an opted-in issue whose triage verdict is needs-human, so it dispatches |
| `override` | Skip the optional triage or plan stage for one issue's current work (`--skip`, `--reason`) |

Setup exits `0` on success, `1` on a refused verdict, `2` on a usage error, `3` on invalid input and `4` when it cannot complete. The driver exits `0`, `1` (refused or denied) or `2` (usage error); only `override` also exits `4`. [operations.md](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/operations.md) covers `triage-confirm`, `override`, park reasons and recovery.

## Configuration

Each project keeps its settings in `.factory-kit.yml` at its root, which `setup apply` writes from the accepted plan. Start from [docs/examples/template.factory-kit.yml](https://github.com/luongnv89/factory-kit/blob/main/docs/examples/template.factory-kit.yml) and replace every `<...>` placeholder; [docs/examples/reference.factory-kit.yml](https://github.com/luongnv89/factory-kit/blob/main/docs/examples/reference.factory-kit.yml) annotates every field.

| Group | Controls | Template default |
|---|---|---|
| `identity` | Repository node ID (`repo_id`, the only authority key), owner and name | placeholders |
| `registration` | Registration owner | placeholder |
| `authorization` | Opt-in switch and the GitHub actors, Telegram users and chats allowed to act | deny all: `execution_opt_in: false`, empty Telegram lists |
| `runtime` | Worker runtime (`hermes-kanban` or `vibe`), implementation and review models, allowed tools | model placeholders |
| `skills` | Pinned skill revisions | `issue-resolver: 0.20.0`, `issue-pr-review: 2.8.0` |
| `verification` | Acceptance commands and required check contexts | your CI job plus `Gitleaks`, `Semgrep`, `OSV-Scanner` |
| `limits` | Active tasks, implementation attempts, worker minutes, wall-clock hours | `1`, `2`, `60`, `24` |
| `evidence` | Freshness, retention and redacted export | 15-minute freshness, 30-day event retention |
| `secrets` | Secret references, never values | `webhook_signing_key: "env:FACTORY_KIT_WEBHOOK_SECRET"` |
| `endpoint` | Preview provider, merge method, approval expiry and channels, disabled operations | no preview, squash, 60 minutes, `operator-cli`; autonomous merge, production deploy and package publish disabled |
| `flow` (schema 2) | Optional triage and plan stages, transitions, gates, a reviewed base flow | absent: the default lane |
| `review` | Optional per-path review rules and security notes | absent |
| `publication` | Optional GitHub account or App the factory publishes as | absent |

Editing a policy field such as `authorization` or `endpoint.merge.approval_channels` moves the policy digest: pending approval requests lapse, and the registration needs `setup upgrade`, `setup migrate` and `setup readiness` again ([what a digest change does](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/operations.md#flow-gates--approve-reject-and-digest-changes-89)).

An existing state store is used in place: `~/.hermes/factory-kit/` for the default profile (`setup-state.json`, `registrations.json`, `intake.db` and the driver's `run.lock`) and `~/.hermes/profiles/<profile>/factory-kit/` for a named one. Without one, each Git checkout gets its own state under `$XDG_STATE_HOME/factory-kit/checkouts/`, and `--state-dir` picks a directory explicitly ([state storage](https://github.com/luongnv89/factory-kit/blob/main/docs/cli.md#state-storage)). Secrets stay references: `env:` names an environment variable, and Telegram messages go through `hermes send`, so factory-kit never reads the bot token. The cron wrapper reads `FACTORY_KIT_CHECKOUT`, `FACTORY_KIT_REPO` and its optional settings from `~/.hermes/scripts/factory-kit-tick.env` ([settings](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/operations.md#setup)).

## Installation options

The CLI package contains `factory_kit`, not the repository's scripts, skills or examples. Keep the checkout for the tested driver walkthrough and cron wrapper. To check the CLI directly from the checkout:

```bash
python3 -m factory_kit setup --help
python3 -m factory_kit run --help
```

| Component | Tested pin |
|---|---|
| Python | 3.14.7, standard library only |
| git | 2.55.0 |
| GitHub CLI | 2.100.0, logged in as the scoped assignee (`gh auth status`) |
| Hermes | 0.21.5 or later, with the `hermes-kanban` profile worker |
| Host | macOS 27.0.0 arm64; readiness also accepts Linux |

Combinations outside the [support matrix](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/support-matrix.md) are unsupported. The [beta testing guide](https://github.com/luongnv89/factory-kit/blob/main/docs/beta-testing.md) covers the tested setup, a one-pass driver walkthrough and the known limitations, and the [changelog](https://github.com/luongnv89/factory-kit/blob/main/CHANGELOG.md) lists what changed.

**Upgrade.** To move a set-up repository to a new manifest or kit version, run `setup upgrade`, review its plan, then run `setup migrate` and `setup readiness`. `repair` and `rollback` recover an interrupted or unwanted migration ([upgrade recipe](https://github.com/luongnv89/factory-kit/blob/main/docs/recipes/upgrade-repair.md)).

**Uninstall.** Write the removal plan for a project and review it:

```bash
python3 -m factory_kit.setup uninstall --repo /path/to/project \
    --out removal.json --state ~/.hermes/factory-kit/setup-state.json \
    --registrations ~/.hermes/factory-kit/registrations.json
```

Then apply it with an explicit history choice, `retain`, `export` or `delete` (there is no default):

```bash
python3 -m factory_kit.setup remove --repo /path/to/project \
    --plan removal.json --history retain --accepted-by <operator> \
    --state ~/.hermes/factory-kit/setup-state.json \
    --registrations ~/.hermes/factory-kit/registrations.json
```

`remove` stops intake first and deletes only files the ownership ledger owns, so your edits and CI survive.

## FAQ

**Can I install it with `pip` or `hermes plugins install`?** Yes: `pip install factorykit` installs the CLI from PyPI. `hermes plugins install` is not supported.

**Can factory-kit merge without me?** No. Autonomous merge, GitHub auto-merge, production deploys and package publishing are disabled, and every merge needs a one-use approval bound to the verified head.

**Does setup change my CI?** No. The default plan checksums your existing workflows and proposes no edits, and branch protection keeps enforcing your required checks.

**Do I need Telegram?** No. Telegram notices are optional: without an allowlisted chat nothing is sent, and approvals go through the operator CLI or a GitHub PR review.

**Do I need Hermes?** Not for local observation: `factorykit init --local` and `factorykit serve` need only Git and Python. The hosted factory runs on the `hermes cron` cadence, and its workers run on Hermes (`runtime.name: hermes-kanban`) or on the Mistral Vibe CLI 3.2.0 or later (`runtime.name: vibe`). `factorykit discover-harnesses` lists the runtimes installed on the machine and proposes one.

**Is it ready for production?** No. `0.2.0b2` is a beta that runs one task at a time for one repository per operator host, and the internal v1.0 gate is recorded as no-go pending an owner decision.

## Contributing

Branching, commit and pull request rules are in [CONTRIBUTING.md](https://github.com/luongnv89/factory-kit/blob/main/CONTRIBUTING.md). Install the git hooks once per clone:

```bash
pre-commit install && pre-commit install --hook-type pre-push
```

Run the whole suite (about 5 minutes):

```bash
python3 -m unittest discover -s tests
```

Pull requests must pass `Unit tests`, `Test guard`, `Gitleaks`, `Semgrep` and `OSV-Scanner`; [docs/DEVELOPMENT.md](https://github.com/luongnv89/factory-kit/blob/main/docs/DEVELOPMENT.md) covers single-module runs, lint, type checks and the end-to-end CLI check. Report bugs as [GitHub issues](https://github.com/luongnv89/factory-kit/issues) with the version, command, expected and observed behavior, and redacted logs. Report vulnerabilities privately, as [SECURITY.md](https://github.com/luongnv89/factory-kit/blob/main/SECURITY.md) describes.

## License

[MIT](https://github.com/luongnv89/factory-kit/blob/main/LICENSE)

## Project records

The original README's status record, document index, planned next step and origin note, kept as written.

<details>
<summary>Project status: sprint record through issue #34</summary>

The Sprint-1 spike (issues #2–#5) is complete: the tested recipe, Hermes
boundary map, endpoint walkthrough and fault evidence live under
`tools/probes/`, `tests/fixtures/` and `docs/spike/`, with decision records
in `docs/decisions/`. Sprint 2 has started: the validated configuration and
registration contract (issue #6 / Task 2.1) now ships as the
`factory_kit.config` package — `.factory-kit.yml` schema validation,
`.gitissue.yml` ownership precedence, and durable registration records
with generation fencing. Reviewed additive setup and substantive
readiness (issue #7 / Task 2.2) now ship as the `factory_kit.setup`
package — read-only inspection producing an operator-accepted plan,
idempotent apply that preserves developer work byte-for-byte, and a
readiness gate that names blockers rather than trusting executable
presence. Reviewed ownership-aware removal (issue #19 / Task 3.5, F08)
ships alongside it in `factory_kit.setup.remove`: `python3 -m
factory_kit.setup uninstall` emits an operator-reviewable removal plan
from the recorded ownership ledger, and `python3 -m factory_kit.setup
remove --plan <file> --history retain|export|delete --accepted-by
<operator>` applies it — intake stops first, the active-generation
fence commits before termination, user edits and shared infrastructure
survive, provider outages leave a visible cleanup-pending backlog, and
the registration ends as an identity tombstone. Versioned upgrade,
repair and rollback (issue #26 / Task 4.2, F10) extend the same
contract: `python3 -m factory_kit.setup upgrade` emits a reviewable
compatibility-checked plan; `migrate` applies it across durable stage
boundaries — intake fence first, then a checkpoint of every owned byte
and the registration digests, then owned-file writes, a new authorized
generation, re-validation and dependency/skill provenance pinning —
leaving dispatch denied until substantive readiness re-passes;
`repair` restores the validated checkpoint or parks on a named
conflict after any interruption; `rollback` restores the previous
validated registration/configuration byte-for-byte. The packaged support
recipe (issue #23 / Task 3.9) lives in `docs/recipes/` — tested
installation/removal commands, operations and recovery vocabulary, the
backup/restore rehearsal and the tested-only support matrix — exercised
end-to-end by `tests/recipes/` and `tests/recovery/test_backup_restore.py`.
The internal v1.0 evidence gate (issue #24 / Task 3.10) is assembled in
`docs/evidence/v1.0-gate.md` — every Must-feature criterion and
GATE-M01–M08 traced to reproducible evidence — and the owner acceptance
record in `docs/decisions/v1.0-acceptance.md`. The audit reports
**NO-GO pending owner decision**: GATE-M02 stays closed on the
outstanding live endpoint legs (`base-unprotected` — verified live —
`vercel-linkage`, `kanban-live-write`; `telegram-adapter-live` cleared
2026-12-05, `docs/evidence/telegram-live-leg.md`) and Q9
acceptance is still pending; no gate was waived for schedule. The
external-pilot consent and workload-trust admission gate (issue #28 /
Task 4.4) ships in `factory_kit.privacy`: the durable obligations
record that must exist before any participant consent, per-participant
consent + supported workload/trust classification with durable
revocation that blocks collection and aggregate export, hostile
boundary probes (`python3 -m factory_kit.privacy.boundary`) that deny
external code without demonstrated filesystem/network/privileged-write
and credential-scope isolation — a worktree, prompt rule or branch
protection is never evidence — and consent-aware aggregate exports in
`diagnostics/report.py`, per `docs/pilot/consent-admission.md`. The
external-pilot observation study (issue #29 / Task 4.5) ships as
`tools/probes/external_pilot.py`: three simulated distinct-environment
installations of the pinned walkthrough as real `python3 -m
factory_kit.setup` legs, gated per participant by the consent gate,
recorded on a minimized `pilot_observation_recorded` trail, with
weekly repeat-use reports classified honestly and live-observation
prerequisites named — per `docs/measurements/external-study.md` and
`docs/pilot/observations.md`. The usefulness evaluation (issue #30 /
Task 4.6) aggregates every proposed internal/external target through
`tools/probes/pilot_evaluation.py` — a read-only cross-check over the
recorded archives that re-derives each cell, names missing data and
takeover exclusions, and audits that no positive claim survives
incomplete or failed evidence — per
`docs/measurements/pilot-evaluation.md`. The recorded disposition is
**narrow/consolidate** on measured reasons (7/10 merge-ready, 1/2
repeat use, amortized overhead erasing the intervention saving, one
author takeover), pending owner confirmation — `continue` stays the
owner's act; see `docs/decisions/continue-narrow-stop.md`. The
conditional v1.1 release package (issue #31 / Task 4.7) ships
recipe-scoped under `release-withheld` — evidence and support recipes
reviewable, expansion claims not made — per
`docs/releases/v1.1/release-checklist.md`. The F13 optional-harness
admission assessment (issue #32 / Task 5.1, GATE-E04) then audits the
pilot evidence plus the single documented candidate
(`codex-cli 0.160.0` via `hermes codex-runtime`) through
`tools/probes/harness_admission.py` and records **admission-deferred**:
the narrow pilot outcome, the failed repeat-use target, the
burden-erasing maintenance cost, insufficient documented demand and
the candidate's unproven/no-go lifecycle integration each independently
gate expansion — task 5.2 stays deferred with no adapter code
executed until the owner explicitly adopts; see
`docs/adapters/admission-assessment.md` and
`docs/decisions/f13-admission.md`. The task-5.2 admission
precondition itself (issue #33) is executable:
`tools/probes/adapter_precondition.py` re-derives the gate fail-closed
— adoption recorded in the F13 record naming the assessed singleton,
confirmed continue, proven candidate-lane hooks and a grounded ≤3-day
bound — and records **precondition `unmet`, authorization
`blocked`**: no adapter code is built or authorized until the owner
acts; see `docs/adapters/adapter-precondition.md`. The F14 future-scope
record and policy/design checklists (issue #34 / Task 5.3) document the
§8.4 GATE-E01–E04 gates fail-closed — autonomous merge, additional
preview providers, external-contributor input classes, production
promotion and parallel projects each stay deferred pending a separate
future PRD, explicit owner adoption and independent evidence; see
`docs/future/f14-gates.md` and `docs/decisions/future-scope.md`.

</details>

<details>
<summary>Documents: product, evidence and decision records</summary>

- [Product idea and original design discussion](https://github.com/luongnv89/factory-kit/blob/main/idea.md)
- [Validation and competitive assessment](https://github.com/luongnv89/factory-kit/blob/main/validate.md)
- [Product requirements and acceptance criteria](https://github.com/luongnv89/factory-kit/blob/main/prd.md)
- [Development task plan](https://github.com/luongnv89/factory-kit/blob/main/tasks.md)
- [Spike evidence and boundary map](https://github.com/luongnv89/factory-kit/tree/main/docs/spike/)
- [Fault-matrix evidence](https://github.com/luongnv89/factory-kit/blob/main/docs/evidence/fault-matrix.md)
- [Internal v1.0 evidence gate](https://github.com/luongnv89/factory-kit/blob/main/docs/evidence/v1.0-gate.md) — requirement-to-evidence audit, 7/8 gates open (M02 closed)
- [v1.0 acceptance record](https://github.com/luongnv89/factory-kit/blob/main/docs/decisions/v1.0-acceptance.md) — no-go pending owner decision
- [§5.1 measured local targets](https://github.com/luongnv89/factory-kit/blob/main/docs/measurements/v1-targets.md)
- [§1.4 dogfood cohort comparison](https://github.com/luongnv89/factory-kit/blob/main/docs/measurements/dogfood-comparison.md) — scripted two-project cohort rehearsal, named live-run blockers
- [External-pilot study](https://github.com/luongnv89/factory-kit/blob/main/docs/measurements/external-study.md) — scripted three-environment install + repeat-use rehearsal under the consent gate, named live-observation blockers
- [Usefulness evaluation](https://github.com/luongnv89/factory-kit/blob/main/docs/measurements/pilot-evaluation.md) — cross-checked evidence table over the recorded archives; narrow/consolidate disposition
- [Continue/narrow/stop record](https://github.com/luongnv89/factory-kit/blob/main/docs/decisions/continue-narrow-stop.md) — measured recommendation pending owner confirmation
- [Tested support recipe](https://github.com/luongnv89/factory-kit/tree/main/docs/recipes/) — installation, operations, backup/restore, upgrade/repair/rollback, security scanning, support matrix
- [Pilot consent and workload-trust admission](https://github.com/luongnv89/factory-kit/blob/main/docs/pilot/consent-admission.md) — obligations record, consent gate, boundary probes, named blockers
- [External-pilot observations](https://github.com/luongnv89/factory-kit/blob/main/docs/pilot/observations.md) — per-participant minimized evidence log
- [v1.1 release package](https://github.com/luongnv89/factory-kit/tree/main/docs/releases/v1.1/) — conditional evidence + onboarding + release checklist; `release-withheld`, recipe-scoped
- [F13 harness admission assessment](https://github.com/luongnv89/factory-kit/blob/main/docs/adapters/admission-assessment.md) — GATE-E04 audit over pilot evidence + the single documented candidate; `admission-deferred`
- [F13 admission record](https://github.com/luongnv89/factory-kit/blob/main/docs/decisions/f13-admission.md) — deferred pending owner act; task 5.2 stays gated
- [Task-5.2 admission precondition](https://github.com/luongnv89/factory-kit/blob/main/docs/adapters/adapter-precondition.md) — fail-closed gate on the recorded adoption; `unmet`, implementation `blocked`
- [F14 future policy and design gates](https://github.com/luongnv89/factory-kit/blob/main/docs/future/f14-gates.md) — GATE-E01–E04 admission/design checklists; every capability `deferred`, fail-closed
- [F14 deferred-scope record](https://github.com/luongnv89/factory-kit/blob/main/docs/decisions/future-scope.md) — standing prerequisites, capability register, re-entry conditions; pending owner confirmation
- [Decision records](https://github.com/luongnv89/factory-kit/tree/main/docs/decisions/)
- [Canonical manifest example](https://github.com/luongnv89/factory-kit/blob/main/docs/examples/reference.factory-kit.yml)
- [Default manifest template](https://github.com/luongnv89/factory-kit/blob/main/docs/examples/template.factory-kit.yml) — the file a new `.factory-kit.yml` starts from; requires the security-scanner checks (#80)
- [Reference diagram](https://github.com/luongnv89/factory-kit/blob/main/assets/warp-ai-factory-reference.jpg)

The PRD records the latest scope decisions. The idea and validation retain earlier proposals and recommendations for context.

</details>

<details>
<summary>Next step</summary>

Run the bounded integration spike described in [PRD release planning](https://github.com/luongnv89/factory-kit/blob/main/prd.md#8-release-planning). Prove supported Hermes lifecycle integration, durable recovery, preview evidence and guarded human-approved merge before expanding implementation.

</details>

<details>
<summary>Origin</summary>

The [factory-kit idea](https://github.com/luongnv89/factory-kit/blob/main/idea.md), related documents and reference image were copied from `ideas/2026_10_04_factory_kit` at commit `3db4b26ece720b6b5f37e7456a6d27ab59ae1522`. Related-idea links require access to the private ideas repository.

</details>
