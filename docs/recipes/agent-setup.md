# Recipe: set up a project with a coding agent

This recipe is for a coding agent (Claude Code, Codex, Hermes or similar)
working **in the project to be set up**, not in this repository. Point the
agent here, and it can take a new or existing project to factory-kit
readiness: labelled GitHub issues go through implementation, review,
required checks and a guarded merge that waits for the operator's
approval. The agent does every step it is allowed to and stops at each
operator decision.

## Local observation only — copy-paste this prompt first

Use this prompt when the operator wants to look at a Git checkout locally
without enrolling it, creating an account artifact, or enabling execution:

```text
Prepare local factory-kit observation for this project only. Use only the
instructions in this prompt and a factory-kit source or installation already
trusted on this machine. Use Git only: create no account, make no network or
hosted-service call, write no manifest, database or project file yourself,
and enable no execution. Use an installed factorykit command you already
trust; if none exists, use `python3 -P -m factory_kit` (Python 3.14 or
later; use `python3.14` if `python3` is older) with `PYTHONPATH`
pointed at a trusted local factory-kit source checkout outside the target
project. In both commands substitute that trusted launcher for `factorykit`
if needed. Run `factorykit init --local --repo <project>` (adding `--profile`
or `--state-dir` only when I explicitly supplied them). Run `factorykit serve`
with the exact arguments printed by init, including those explicit flags
when present, as a managed foreground process whose handle
you retain. If it answers `Already running`, keep the original retained
handle rather than treating the short-lived contender as the server. Verify
`GET /` answers, then STOP. Report only the loopback URL, the
access-code-file path, that Ctrl+C/SIGTERM to the retained owner stops it,
and the exact command used to reopen it. Tell me to open the loopback URL in
my own browser, privately read the access-code file myself and paste the
code into the form; never read, print, log or transmit the access code or
any other secret. Tell me that execution and hosted writes each require a
separate explicit approval. When I ask, stop only that retained owner
process with Ctrl+C/SIGTERM; to reopen, repeat the exact serve argv from
init and again report only the URL and access-code-file path.
```

The local preparation is observation-only. `init --local` may publish the
checkout's state binding in its Git metadata so repeat observations reopen
the same local state owner; it does not create the intake database, write a
manifest, install workflows, enable execution, or grant hosted-write
authority. The dashboard binds loopback and the access code stays in the
printed private file. Do not read or transmit that code unless the operator
explicitly asks you to operate the dashboard yourself.

STOP after returning the URL and access-code-file path. Starting the live
driver is execution authority, and pushing, opening pull requests, comments,
hosted previews or any other hosted write is separate authority: each needs
its own explicit operator approval, not a general "continue".

## Migration and release readiness

Existing Hermes installations and trusted source checkouts share one rule:
keep the existing state in place and check readiness before resuming dispatch.
Run the read-only [migration check](../../scripts/validate-migration.sh) from the kit root:

```bash
scripts/validate-migration.sh --check
```

It checks only local prerequisites and reference files, then prints manual
ownership, backup, channel and harness gates. It neither inspects live state
nor grants release readiness.

1. **Observation and operator channels stay separate.** `init --local`
   performs the read-only status observation first, never creates the intake
   database, writes a manifest or accepts execution authority, and reuses an
   explicit, legacy or manifest-selected owner in place
   (`factory_kit/cli/commands/init.py:1-9`,
   `factory_kit/cli/commands/init.py:63-85`). The optional dashboard binds
   only loopback, has no host option, mints a per-server access code in a
   private file, and is read-only unless `--interactive` is explicitly passed
   (`factory_kit/cli/commands/serve.py:1-18`,
   `factory_kit/cli/commands/serve.py:54-68`). Starting the live driver and
   every hosted write each remain a separate explicit operator approval.

   The local fixture is not the hosted factory. Its worker treats the task
   text as inert bytes, recording only its digest and working directory with
   heartbeats and one receipt (`factory_kit/execution/local.py:100-108`).
   `submit` queues, plain `tick` reconciles, and only exact `tick --execute`
   launches (`factory_kit/run/local.py:823-892`,
   `factory_kit/run/local.py:1024-1033`). With a manifest present, submission
   or execution requires `authorization.execution_opt_in: true` and refuses
   pre-implementation gates or an enabled plan stage rather than bypassing
   them (`factory_kit/run/local.py:80-101`). The fixture makes no hosted
   write and has no review, approval, merge, preview or publication lane
   (`tests/run/test_local.py:531`); see [local-tasks.md](local-tasks.md).

   Telegram has two distinct uses. The optional standalone Bot API poller is
   a foreground control adapter: one process maps one allowlisted numeric
   Telegram user and fixed chat to one already execution-authorized GitHub
   operator (`factory_kit/notifications/telegram_bot.py:183-231`,
   `factory_kit/notifications/telegram_bot.py:729-747`). It deliberately has
   no `/approve` or `/reject`
   (`factory_kit/notifications/telegram_bot.py:498-505`); use an enabled
   merge channel instead. The older Hermes Telegram transport sends one-way
   notifications and never reads replies (`factory_kit/notifications/telegram.py:9-18`). Merge
   channels are policy: the template opts in to `operator-cli`
   (`docs/examples/template.factory-kit.yml:93-96`), whose trust boundary is
   the operator host — read
   [live-driver.md](live-driver.md#trust-caveat-the-operator-cli-trusts-the-local-host).
   Omitting `approval_channels` leaves the default `telegram` channel
   (`factory_kit/config/schema.py:1507-1512`), while `github-review` is valid
   only with a declared publication identity distinct from operators
   (`factory_kit/config/schema.py:711-773`,
   `factory_kit/config/schema.py:776-795`).

2. **Preserve the old state owner.** Never move, delete or copy state or a
   binding to make migration easier: resolution itself never migrates or
   deletes state (`factory_kit/config/paths.py:253-263`). An explicit
   `--state-dir` is the operator's disambiguator
   (`factory_kit/config/paths.py:41-46`,
   `factory_kit/cli/options.py:111-113`). Otherwise the CLI resolves flag,
   then environment, then a manifest `cli.state_dir` where applicable, then
   checkout-aware state; a manifest directory is ignored when the operator
   explicitly chose another profile (`factory_kit/cli/options.py:19-25`,
   `factory_kit/cli/options.py:212-254`). Legacy state lives at
   `~/.hermes/factory-kit` for `default` and
   `~/.hermes/profiles/<profile>/factory-kit` for a named profile, with
   `registrations.json`, `setup-state.json`, `intake.db` or `run.lock` as
   evidence (`factory_kit/config/paths.py:32-52`). A fresh Git checkout
   without that evidence resolves read-only to an unowned preview;
   initialization publishes the independent XDG leaf binding in the Git
   common directory, worktrees share it, and clones do not
   (`factory_kit/config/paths.py:139-152`,
   `factory_kit/config/paths.py:253-263`). If both legacy evidence and a
   binding exist, or the binding or Git metadata is corrupt or unsafe, stop,
   choose the owner explicitly and pass `--state-dir`; do not copy one side
   over the other (`factory_kit/config/paths.py:71-123`,
   `factory_kit/config/paths.py:154-187`,
   `factory_kit/config/paths.py:287-304`).

   **Before the first local task on a legacy checkout**, pass the established
   legacy directory with `--state-dir` on every fixture command, even for new
   tasks, or use a separate disposable clone. Implicit fixture mode requires a
   Git checkout and never probes legacy state. Its first submission can publish
   an independent binding alongside a legacy store; the next implicit live
   lookup then refuses dual ownership. Only lanes using the same independent
   binding share that store automatically (`factory_kit/config/paths.py:265-275`,
   `tests/run/test_local.py:413`).

3. **Upgrade the registration in place.** Pause dispatch first: pause the
   cron job and let any running tick finish rather than cancelling it into
   quarantine ([operations.md](operations.md#pause-resume-and-removal)).
   Back up the quiesced store, registration and setup files at their actual
   paths. The [backup rehearsal](backup-restore.md#backup-procedure-demonstrated)
   uses fixture names (`in.db` and `registration.json`); do not rename live
   `intake.db` or `registrations.json` to match it. Then follow
   [upgrade-repair.md](upgrade-repair.md): inspect with `setup upgrade`,
   confirm the candidate keeps the same `identity.repo_id`, review the exact
   diff and digest, accept and `migrate` with the same state and registration
   files, and re-run readiness before dispatch. Acceptance binds the
   reviewed upgrade digest; migration fences before mutation, checkpoints,
   mints the new generation, validates the written bytes and leaves dispatch
   denied until a fresh readiness pass. An interruption goes to `repair`;
   `rollback` restores checkpointed bytes and previous digests after a
   completed migration. After either path, resolve any parked conflict and
   re-check readiness. Do not move the state directory as part of the upgrade.

4. **Harness admission stays closed.** The live driver accepts only
   `hermes-kanban` and, since #248, `vibe`: unsupported selections refuse
   before any adapter probe (`factory_kit/run/cli.py:329-336`), and the
   composed live registry registers only the `runtime.name` adapter
   (`factory_kit/run/cli.py:405-424`). Read
   [harness-selection.md](harness-selection.md) and
   [../adapters/harness-matrix.md](../adapters/harness-matrix.md) together:
   Hermes and the Mistral Vibe CLI are the supported lanes (the matrix's
   Vibe row predates #248), Pi is experimental offline evaluation only,
   Codex is deferred, and the other rows are unsupported. Remote execution requires trusted
   constructor consent for the exact `(role, registration)` pair. YAML cannot grant it, and consent alone does
   not admit an adapter
   (`factory_kit/execution/harness.py:166-170`,
   `factory_kit/execution/harness.py:237-242`). Admission remains the owner
   act recorded in [docs/decisions/f13-admission.md](../decisions/f13-admission.md);
   issue #220 authorizes Pi evaluation only, not implementation, live
   execution, support or release.

5. **Evidence is fixture evidence.** The checks below exercise disposable
   fixtures, local temporary repositories and test doubles only. They do not
   publish, admit a harness, prove a live migration, or grant release; #220
   and F13 remain owner-gated, live non-Hermes execution is blocked, and
   for factory-kit changes in protected areas, the owner `security-areas`
   gate still applies (`AGENTS.md:21`). Record the tested commit, Python
   version, outcomes and outstanding gates in the PR.

   | Scenario | Representative coverage |
   |---|---|
   | local observation, owner reuse and reopen | repeated init keeps one binding without a database, worktree or policy change; the default dashboard reopens cleanly; legacy state stays in place (`tests/cli/test_init.py:127,176,290`) |
   | state-owner ambiguity and corruption | dual ownership, corrupt or symlinked bindings refuse; explicit state wins over broken ownership (`tests/test_checkout_storage.py:184,194,294`) |
   | local fixture admission, restart and failure | missing opt-in refuses before rows; the exact execute flag launches once; restart observes the live heartbeat to success; nonzero exit settles failed without publication (`tests/run/test_local.py:175,515,566,585`) |
   | Hermes workspace restart and failure | restart preserves base and idempotency; runtime timeout maps failed; uncertain termination stays uncertain (`tests/execution/test_hermes_worker.py:291,1106,1149`) |
   | harness selection and remote boundary | exact constructor consent can resolve a remote review lane; missing consent fails closed without calls; runtime keys never count as consent; wrong role, name or provider refuses (`tests/execution/test_harness.py:496,565,591,614`) |
   | live-driver build refusals | disabled registration and unsupported harness refuse before live probing (`tests/run/test_driver.py:740,765`) |
   | upgrade, repair and rollback | migration resumes only after readiness; repair restores the checkpoint; rollback and removal leave no orphaned authority; a tampered plan refuses (`tests/recipes/test_upgrade_recipe.py:127,172,200,258`) |
   | Telegram polling, approval exclusion and restart safety | restart or replay never duplicate effects; stale or unauthorized controls never approve; uncertain sends stop terminally instead of retrying (`tests/notifications/test_telegram_bot.py:296,346,656`) |

   Rerun the targeted fixture modules exactly as one command:

   ```bash
   PYTHONPATH=tests python3 -m unittest cli.test_init test_checkout_storage run.test_local execution.test_hermes_worker execution.test_harness run.test_driver.TestBuildRefusals recipes.test_upgrade_recipe notifications.test_telegram_bot
   ```

   Then run the full suite and the hook stages for the changed files:

   ```bash
   python3 -m unittest discover -s tests
   pre-commit run --files README.md CHANGELOG.md docs/recipes/agent-setup.md scripts/validate-migration.sh tests/recipes/test_recipe_docs.py
   pre-commit run --hook-stage pre-push --from-ref origin/main --to-ref HEAD
   ```

   For release evidence, follow the
   [verify skill](../../.agents/skills/verify/SKILL.md) on disposable
   fixtures. Its expected rows are F1 CLI help/unknown-command behavior, F2
   an appliable setup plan, F3 an invalid-schema refusal that leaves the
   fixture unchanged, and F4 a JSON test-guard verdict
   (`.agents/skills/verify/feature-map.md:8-11`); the skill forbids live
   subcommands (`.agents/skills/verify/SKILL.md:14-17`). Report the actual
   `VERIFY` outcome in the pull request.

## Hosted setup — a separate recipe

Use the following prompt only when the operator separately asks for the
full hosted factory. It is not part of local observation:

```text
Set up this project for hosted factory-kit automation. Follow the hosted
section of
https://raw.githubusercontent.com/luongnv89/factory-kit/main/docs/recipes/agent-setup.md
step by step, and stop at every operator stop it lists.
```

The rest of this file is addressed to the agent. Everything after this
paragraph is the hosted recipe unless a step explicitly sends you back to
the local-observation instructions above.

## Read this first: what you do and where you stop

You run the commands and draft the files. The operator makes every
decision that grants authority or publishes something. Stop, show what you
are about to do, and wait for an explicit reply before you:

| Stop | Why it is the operator's |
|---|---|
| create a GitHub repository, push a branch or open a pull request | it publishes code under the operator's account |
| choose the role models and the GitHub logins in `authorization` | they decide who and what acts on the repository |
| set `authorization.execution_opt_in: true` | it lets the factory act at all; it is part of the plan the operator accepts |
| pass `--accepted-by` to `setup apply` | acceptance binds the reviewed plan digest; never accept on the operator's behalf |
| change branch protection | it is a repository owner's act |
| create the `hermes cron` job | it starts the factory |

Never print, log or commit a token or secret value. Secrets appear in the
manifest only as `env:` or `hermes-secrets:` references.

"Deployment follows factory-kit" means: an issue labelled `factory-kit`
ends as a squash merge the operator approved, with an optional preview
(GitHub Pages or Vercel) of the exact head before the approval. A
production deploy and a package publish are disabled operations in every
manifest; factory-kit never runs them. If the operator expects either,
say so before you start.

Each step ends with a short report: the commands you ran, their exit
codes and the JSON fields you read. When a step is blocked, report the
blocker and stop; do not work around a check.

Relative links in this file resolve under `$KIT/docs/recipes/` once Step 1
has cloned the kit. This file tracks `main`; Step 1 installs the latest
release. Where they differ, the release's own files (the skill, the manifest template, the
workflows) win, except that Step 1 is the install command to use.

## Step 0 — Variables

Run every command from the project root. Set these once and reuse them:

```bash
REPO="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"   # the project
STATE="$REPO/.factory-kit"                                  # its factory-kit state
ST=(--state "$STATE/setup-state.json" --registrations "$STATE/registrations.json")
KIT="$HOME/.local/share/factory-kit"                        # the kit checkout
FK="$KIT/.venv/bin/factorykit"                              # the kit CLI
```

`ST` is the state-flag array the `factory-setup` skill passes to its
setup subcommands.

## Step 1 — Install the kit

You need git, the GitHub CLI logged in (`gh auth status`), Python 3.14
or later and Hermes 0.21.5 or later, which runs the Step 8 `hermes cron`
driver and the default `hermes-kanban` workers. If the operator picks the
Vibe runtime in Step 3b, you also need the Mistral Vibe CLI 3.2.0 or
later. Report a missing tool and stop; install Hermes or Vibe only if the
operator asks.

If `$KIT/.git` exists, a cron job on this host may run from that
checkout: keep it at the version it has (`git -C "$KIT" describe --tags`),
skip the clone and the checkout, and report that version. Otherwise clone
the kit and check out
its latest release tag (the version sort keeps `v1.0.0` above
`v1.0.0b1`):

```bash
git clone https://github.com/luongnv89/factory-kit.git "$KIT"
TAG="$(git -C "$KIT" -c versionsort.suffix=a -c versionsort.suffix=b \
    -c versionsort.suffix=rc tag --sort=-v:refname | head -1)"
git -C "$KIT" checkout "$TAG"
```

Then install the checkout into a virtual environment inside it (the
README's install from a checkout), so the CLI and the checkout's files are
one version. A reused checkout that already has a working `$FK` keeps it:
reinstalling under a running tick could break it.

```bash
if ! "$FK" --version 2>/dev/null; then
  python3.14 -m venv "$KIT/.venv"          # or python3, if it is 3.14 or later
  "$KIT/.venv/bin/pip" install "$KIT"
  "$FK" --version
fi
"$FK" doctor --repo "$REPO" --state-dir "$STATE"
```

`doctor` is read-only. Before setup, `manifest` and `state-dir` warnings
are expected; report every `fail` line. The checkout supplies the skill,
the manifest template, the workflow files and the cron wrapper; the
virtual environment supplies the `factorykit` command.

The setup procedure itself is the `factory-setup` skill,
`$KIT/skills/factory-setup/SKILL.md`. Read it now; Step 5 hands off to
it. Where the skill writes `factory-setup`, run `"$FK" setup`; where it
writes `factory-run`, run `"$FK" run`.

## Step 2 — Classify the project

Read these facts and report them as a table before you change anything.
On a new project several of them exit non-zero; that is a finding, not a
failure.

```bash
git -C "$REPO" rev-parse --is-inside-work-tree      # a git repository?
git -C "$REPO" rev-list -n 1 HEAD                    # any commit?
git -C "$REPO" remote get-url origin                 # a remote?
git -C "$REPO" status --porcelain                    # uncommitted work?
gh repo view --json nameWithOwner,visibility,defaultBranchRef   # needs a GitHub origin
ls "$REPO/.github/workflows" 2>/dev/null             # existing CI
for f in .factory-kit.yml .factory-kit .gitissue.yml .idd.yml; do
  [ -e "$REPO/$f" ] && echo "present: $f"
done
```

| Finding | Route |
|---|---|
| `.factory-kit.yml` already exists | the project is set up or half set up: follow the skill's "Re-check health" branch, not this recipe |
| uncommitted work | stop and ask the operator to commit or stash it; never stash it yourself |
| not a git repository, or no commit | new project: Step 3a from item 1 |
| no CI workflow that runs the tests on pull requests | Step 3a from item 2 |
| no `origin` on GitHub | Step 3a, item 3 |
| on GitHub with a CI job that runs the tests | existing project: Step 3b |

## Step 3a — New project: create what factory-kit needs

factory-kit needs a GitHub repository with a default branch, a test
command, and at least one CI job that runs it on every pull request.

1. **Initialize.** If there is no repository, run `git init -b main`. A
   project with no code yet needs at least a README and one passing test.
   Commit what is there.
2. **Add CI.** Find the test command (Step 3b, `acceptance_commands`
   row). Write `.github/workflows/ci.yml` that runs it on every pull
   request and on pushes to the default branch, with no `paths:` filter
   and no `if:` on the job: a required check must report on every pull
   request. The job's `name:` is the check context the manifest and
   branch protection will require. For a Python project:

   ```yaml
   name: CI
   on:
     pull_request:
     push:
       branches: [main]
   permissions:
     contents: read
   jobs:
     tests:
       name: Unit tests
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
         - uses: actions/setup-python@v5
           with:
             python-version: "3.14"
         - run: python3 -m unittest discover -s tests
   ```

   Use the project's own toolchain and test command for other stacks.
   On a project without a remote, commit it to the default branch; on a
   GitHub project, open it as a pull request (stop first).
3. **Create the GitHub repository.** Stop and ask for the owner, the name
   and the visibility, then run
   `gh repo create <owner>/<name> --<private|public> --source "$REPO" --push`.
   Branch protection on a private repository needs a paid GitHub plan;
   without it readiness blocks with `base-unprotected`. Say so when the
   operator picks private on a free account.

Then continue with Step 3b.

## Step 3b — Find the facts the manifest needs

Collect each value from its source. Never guess one: a value you cannot
read goes to the operator as a question.

| Manifest field | Source |
|---|---|
| `identity.repo_id` | `gh api repos/<owner>/<name> --jq .node_id` (an `R_…` node ID) |
| `identity.owner`, `identity.name`, `registration.owner` | `gh repo view --json nameWithOwner --jq .nameWithOwner`; keep it as `REPO_NAME`, the skill's `--repo-name` value |
| `authorization.github_actors` | the operator's GitHub login; `gh api user --jq .login` is a suggestion, not a decision |
| `runtime.name` | run `"$FK" discover-harnesses` (read-only): it lists the harness runtimes found on the machine and proposes a `runtime.name` built only from those discovered. Exit 1 means no usable harness: report it and stop. When both `hermes-kanban` and `vibe` are usable it proposes `hermes-kanban`; ask the operator which to use |
| `runtime.roles.*.model` | ask the operator; the tested model is in [support-matrix.md](support-matrix.md#tested-pin-set). Under `vibe` it is a Vibe model alias or id; Vibe resolves the provider and its credentials from its own configuration |
| `runtime.roles.*.harness` | normally absent; see [harness-selection.md](harness-selection.md). The live driver composes only the `runtime.name` adapter, so any other value refuses with `unsupported-harness` |
| `skills.approved` | the template's pins, which match the support matrix; readiness compares them with the host |
| `verification.acceptance_commands` | the command the CI job runs; else the README, `package.json` scripts, `Makefile`, `pyproject.toml`; else propose the stack's default runner (`python3 -m unittest discover -s tests`, `npm test`) and ask |
| `verification.required_checks.contexts` | the job `name:` values of the CI workflows that run on every pull request, plus `Test guard` (Step 6) and `Gitleaks`, `Semgrep`, `OSV-Scanner` (Step 4) |
| `endpoint.preview` | `provider: none` unless the operator wants a preview; see [github-pages-preview.md](github-pages-preview.md) |

With `runtime.name: vibe`, also change the candidate's `runtime.tools.allow`
from `[git, gh, hermes]` to `[git, gh, vibe]`, add no `profile` key to a
role (Vibe has none, so the driver refuses with `missing-worker-profile`),
and leave the triage stage off: the Vibe adapter has no triage seam, so an
enabled triage stage refuses with `unsupported-harness`
(`test_vibe_runtime_with_triage_stage_enabled_is_refused_at_build`).
Readiness then checks the `vibe` binary and version instead of Hermes, and
skips the Hermes skill-pin check.

Run the test command once locally and report whether it passes. A
failing suite is the operator's to fix before any work is dispatched.

## Step 4 — Copy in the security scanners (one pull request)

factory-kit never writes workflows into a project. You add them in one
pull request (stop before you push it), from the kit checkout.
The test guard follows in Step 6: it reads `.factory-kit.yml` from the
base branch, so it fails until the manifest is merged.

**Security scanners** ([security-scanning.md](security-scanning.md)).
   Copy `.github/workflows/security.yml` and
   `tools/security/scan_gate.py` to the same paths. If the default
   branch is not `main`, change the workflow's `push: branches:` to it.
   Create the three accept-lists fresh, not from the kit (the kit's carry
   its own findings): an empty `.gitleaksignore`, a
   `.semgrep-baseline.json` holding `{"version": 1, "accepted": []}`, and
   an `osv-scanner.toml` holding one comment line. Contexts: `Gitleaks`,
   `Semgrep`, `OSV-Scanner`.
If the project already runs a scanner or a check under one of these
names, report the clash and ask before you add a second one.

Wait until the pull request's checks pass and the operator merges it.

## Step 5 — Draft the manifest and run the setup skill

Create the state folder the skill expects (it ignores itself), and start
the candidate from the template:

```bash
mkdir -p "$STATE"
printf '%s\n' '# factory-kit per-repo state; untracked by default' '*' > "$STATE/.gitignore"
cp "$KIT/docs/examples/template.factory-kit.yml" "$STATE/candidate.factory-kit.yml"
```

Edit the candidate:

- Replace the template's header comment (the lines above `factory_kit: 1`)
  with one line, `# factory-kit manifest for <owner>/<name>`.
- Replace every `<...>` placeholder with the Step 3b values. Set
  `contexts` to the project's CI jobs plus `Test guard`, `Gitleaks`,
  `Semgrep` and `OSV-Scanner`. `grep -n '<' "$STATE/candidate.factory-kit.yml"`
  must then print nothing.
- Ask the operator whether to set `authorization.execution_opt_in: true`
  now. With `false`, setup and readiness still complete but the driver
  acts on nothing, and turning it on later is a manifest change through
  the skill's upgrade branch.
- Keep every other value from the template unless the operator asks
  otherwise or Step 3b's Vibe note applies; [the reference manifest](../examples/reference.factory-kit.yml)
  explains each field.

Now follow the skill, `$KIT/skills/factory-setup/SKILL.md`, from "Repo
Sync Before Edits" through Workflow Steps 1 to 5, with
`--manifest "$STATE/candidate.factory-kit.yml"` on Step 1 and
`--repo-name "$REPO_NAME"` on Step 4. The skill owns the sync, the plan,
the acceptance gate, apply, readiness and the read-back; follow its rules
as written. Notes:

- Run the skill's commands with its state flags (`"${ST[@]}"`,
  `--state-dir "$STATE"`). Ignore the `review_hint` in `plan.json`: it
  omits them and would write to the operator profile's state instead of
  `$STATE`.
- Readiness probes base protection, so on a project without it the first
  run ends `not-ready`. That is expected: Steps 6 and 7 clear it.
- Apply writes `.factory-kit.yml` and does not commit it. Commit it in its
  own pull request (stop first), and wait for the operator to merge it
  before Step 6.

## Step 6 — Add the test guard (one pull request)

Once `.factory-kit.yml` is on the default branch, add the test guard; with
no manifest at the base revision the guard exits 3 and the check fails.
**Test guard** ([test-guard.md](test-guard.md)). Add
`.github/workflows/test-guard.yml` below, with `<kit commit>` replaced
by `git -C "$KIT" rev-parse HEAD`. It is the recipe's
target-project variant: the guard code comes from the pinned kit
commit, never from the pull request. The recipe notes that no suite
test or live run has exercised this variant yet; say so in the pull
request. Context: `Test guard`.

```yaml
name: Test guard
run-name: "test-guard ${{ github.event.action }} #${{ github.event.pull_request.number }}"
on:
  pull_request:
    types: [opened, synchronize, reopened, edited, labeled, unlabeled]
permissions:
  contents: read
  pull-requests: read
  issues: read
  actions: read
concurrency:
  group: test-guard-${{ github.event.pull_request.number }}
  cancel-in-progress: true
jobs:
  test-guard:
    name: Test guard
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: actions/checkout@v4
        with:
          repository: luongnv89/factory-kit
          ref: <kit commit>
          path: .factory-kit-src
          persist-credentials: false
      - uses: actions/setup-python@v5
        with:
          python-version: "3.14"
      - name: Run the test guard
        env:
          GH_TOKEN: ${{ github.token }}
          BASE_SHA: ${{ github.event.pull_request.base.sha }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
          PR_NUMBER: ${{ github.event.pull_request.number }}
          REPO: ${{ github.repository }}
          HEAD_REPO: ${{ github.event.pull_request.head.repo.full_name }}
          HEAD_REF: ${{ github.event.pull_request.head.ref }}
        # -P keeps the PR checkout off sys.path: only the pinned kit runs.
        run: |
          export PYTHONPATH="$GITHUB_WORKSPACE/.factory-kit-src"
          python3 -P -m factory_kit.verification.testguard \
            --base "$BASE_SHA" --head "$HEAD_SHA" \
            --pr "$PR_NUMBER" --repo "$REPO" \
            --head-repo "$HEAD_REPO" --head-ref "$HEAD_REF" \
            --workflow test-guard.yml
```

Check that the default `test_globs` match the project's test files
([Configuration](test-guard.md#configuration)); if not, propose
`verification.test_guard` keys for the manifest.

Wait until its checks pass and the operator merges it.

## Step 7 — Clear readiness blockers

Readiness exits 1 with `blocker_codes` and a remediation for each. The
full list is in [operations.md](operations.md). Who clears them:

| Blocker | Who |
|---|---|
| `base-unprotected`, `verification-contract-unmet` | the repository owner; you may prepare the command below |
| `model-auth-failed`, `model-unavailable` | the operator (`hermes auth <provider>`, or another model) |
| `missing-worker-profile`, `skill-version-mismatch`, `worker-skill-unloadable` | the operator's Hermes setup; quote the remediation text |
| `conflicting-task-owner` | the operator: another automation merges in this repository |
| `missing-executable`, `unsupported-version` | install or upgrade the named tool, with the operator's go-ahead |

Branch protection that satisfies readiness requires every manifest
context, an up-to-date branch (`strict`) and `enforce_admins`. Read the
current rule first (`gh api repos/<owner>/<name>/branches/<branch>/protection`),
because the call below replaces it. Build the body from that rule: add the
manifest contexts to its existing ones, and carry over its
`required_pull_request_reviews` and `restrictions` (in the PUT shape: user
logins, team slugs and app slugs), or `null` where the branch has none.
Dropping either loosens the branch. Show the operator the full body and run
it only on their reply:

```bash
gh api -X PUT repos/<owner>/<name>/branches/<branch>/protection --input - <<'EOF'
{
  "required_status_checks": {
    "strict": true,
    "contexts": ["<every manifest context>"]
  },
  "enforce_admins": true,
  "required_pull_request_reviews": <the current rule's, or null>,
  "restrictions": <the current rule's, or null>
}
EOF
```

A pull request that edits a workflow can change the check that judges
it. [test-guard.md](test-guard.md#known-limits) recommends a flow gate on
`.github/workflows/**`; propose it to the operator as a later manifest
upgrade.

Re-run readiness (skill Step 4) after each fix until it reports
`verdict: ready` and `dispatch: allowed`, then run the skill's Step 5
read-back: `setup_enabled: true`, `registration.status: enabled`.

## Step 8 — Start the factory

Only after readiness passes, with `.factory-kit.yml` committed and
`execution_opt_in: true`, and only on the operator's reply.

### One foreground pass

Check the driver with one bounded pass and the dashboard. A pass may
dispatch an issue already labelled `factory-kit`.

```bash
"$FK" run --state-dir "$STATE" watch --repo "$REPO" --interval 1 --max-passes 1
"$FK" run --state-dir "$STATE" status --repo "$REPO"
```

### The cron tick

The live driver is a `hermes cron` job running
`tools/hermes/factory-kit-tick.sh` once a minute
([operations.md](operations.md#live-cadence--hermes-cron-runs-tick-72)).
The wrapper reads one settings file,
`~/.hermes/scripts/factory-kit-tick.env`, so a host drives one project
through it. If that file exists, or `hermes cron list` shows a
`factory-kit-tick` job, stop and ask: it serves another project.
Otherwise:

```bash
mkdir -p ~/.hermes/scripts
cp "$KIT/tools/hermes/factory-kit-tick.sh" ~/.hermes/scripts/
cat > ~/.hermes/scripts/factory-kit-tick.env <<EOF
FACTORY_KIT_CHECKOUT=$KIT
FACTORY_KIT_REPO=$REPO
FACTORY_KIT_STATE_DIR=$STATE
FACTORY_KIT_PYTHON=$KIT/.venv/bin/python
FACTORY_KIT_PATH=$(dirname "$(command -v hermes)"):$(dirname "$(command -v gh)"):$(dirname "$(command -v git)"):/usr/bin:/bin
EOF
hermes cron create 'every 1m' --name factory-kit-tick \
    --script factory-kit-tick.sh --no-agent --deliver local
```

`FACTORY_KIT_STATE_DIR` must be the same `$STATE` setup used: without
it the tick reads the profile's state, finds no registration and refuses
with `registration-not-enabled`. Size `cron.script_timeout_seconds` as
the operations recipe says, and add the preview CLI's folder to
`FACTORY_KIT_PATH` when the manifest declares a preview. Under
`runtime.name: vibe`, add `$(dirname "$(command -v vibe)")` too: without
`vibe` on that PATH the dispatch gate blocks with `missing-tool`.

### First issue

Ask the operator for a small issue and to label it `factory-kit`.
Approval requests name the pull request and its head; the operator
approves with `"$FK" run approve` ([live-driver.md](live-driver.md)).

## Final report

End with:

- **Result:** ready and running, ready but not started, or blocked.
- **Evidence:** each command, its exit code and the fields read
  (`plan_digest`, `outcome`, `verdict`, `blocker_codes`,
  `setup_enabled`), and the pull requests opened.
- **Operator actions left:** each open stop from the table at the top,
  each blocker with its remediation, and the pull requests waiting for a
  merge.
