# Changelog

All notable changes to factory-kit are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Running factory-kit from a checkout with a Python older than 3.14 prints
  one line that names the required and the found version, and exits 2,
  instead of a `TypeError` or `SyntaxError` traceback (#268). The check runs
  on any import of `factory_kit`, so commands that happened to work on an
  older Python, such as `python3 -m factory_kit.privacy.boundary` and some
  `tools/probes` scripts, now stop there too.

## [0.2.0b2] - 2026-12-21

Second beta-testing version (tag `v0.2.0b2`), a pre-release. It adds a
local loopback dashboard with `factorykit init --local`, checkout-aware
state, supervised local tasks, typed per-role harness capability checks, the
Mistral Vibe CLI worker runtime and optional standalone Telegram polling.
The factory still runs one task at a time for one repository per operator
host; this beta is not production-ready.

### Added

- The Mistral Vibe CLI headless mode is a supported worker runtime:
  `runtime.name: vibe` dispatches through the new `VibeWorker` adapter
  (`factory_kit/execution/vibe.py`), and preflight, readiness and
  `discover-harnesses` report the Vibe CLI requirements (#248).
- Readiness and the remote port surface the repository's squash-merge
  commit settings (`repo_rules.squash_merge_commit_title` /
  `squash_merge_commit_message`, and `repository_capabilities`), and
  `read_pr` returns the PR `title`/`body` — making visible the durable
  review record that the repo settings `squash_merge_commit_title=PR_TITLE`
  and `squash_merge_commit_message=PR_BODY` carry into hand and kit-driven
  squash merges (#246).
- `factorykit discover-harnesses` lists the harness runtimes available on
  the machine and proposes a `runtime.name` configuration built only from
  the harnesses found (#243). Read-only: each known harness is probed on
  PATH, identified distinctly by name, binary and version, and only a
  discovered, usable harness is named in the proposal.
- Migration guidance and a read-only prerequisite check for existing Hermes installations and local observation (#225).
- Optional standalone Telegram Bot API polling through
  `python3 -m factory_kit.notifications.telegram_bot` (#224). The explicit
  foreground adapter maps one allowlisted Telegram user and chat to one
  authorized GitHub operator, shares task threads and revision-bound
  controls with the dashboard, persists replay-safe polling offsets under
  an exclusive poller lock, keeps approvals off the transport and records
  ambiguous response sends as terminal `uncertain` instead of retrying
  them into duplicates. The Hermes transport remains the default.
- `factorykit serve --interactive` adds authenticated per-task threads,
  delivery state and confirmed execution controls to the loopback dashboard.
  The default remains read-only (#223).
- Shared conversation service for trusted adapters (#222). Private messages
  target a single project, task and attempt. A registered live messaging
  port can deliver them immediately; otherwise the worker can take them
  on its next turn. Finished tasks accept only explicit follow-up notes.
  Merge approval requires a structured decision, not natural-language text.
- [Agent setup recipe](docs/recipes/agent-setup.md): point a coding agent
  at it from a new or existing project, and it installs the kit, adds the
  missing CI and required checks, drafts `.factory-kit.yml` from the
  project, runs the `factory-setup` skill and starts the `hermes cron`
  driver, stopping at each operator decision. The README's quick start
  carries the copy-paste prompt.
- The `Publish to PyPI` workflow (#187), `.github/workflows/publish.yml`.
  A pushed `v*` tag is its only trigger. The build job refuses a tag that
  is not on main or does not match `factory_kit.VERSION`, builds the sdist
  and wheel with pinned `build`, `setuptools` and `twine`, and runs
  `twine check --strict`; the publish job uploads them from the `pypi`
  environment through PyPI trusted publishing (OIDC), so no API token or
  repository secret is stored. Before the first automated release the owner
  creates the `pypi` environment with a required reviewer and a `v*` tag
  rule, then registers the trusted publisher on PyPI, as the workflow's
  header comment lists. 0.2.0b1 was uploaded by hand, and 0.2.0b2 is not on PyPI:
  the workflow's first run waits for that owner setup.
- `factorykit serve` runs a read-only flow dashboard bound to `127.0.0.1`
  only (#214). Each new server mints a random access code and writes it to
  a mode-0600 file whose path is printed; the API requires it as a single
  `Authorization: Bearer` header and refuses a foreign `Host`, a cross-site
  `Origin` or `Sec-Fetch-Site`, and any method other than GET. The server
  makes no remote call and builds no driver. The page shows the work count
  per stage and stuck work, a shallow redacted Git ledger of the head,
  recent commits, changed paths, diff totals and worktree basenames (#215),
  and a task board with each task's stage, harness, heartbeat freshness,
  blocker and recent activity (#216). Refresh is manual; nothing is polled.
- `factorykit init --local` prepares a checkout for local observation only
  (#217). After the same read-only observation as `factorykit status`
  succeeds, it publishes the checkout's state binding, creates an empty
  state directory and prints the `factorykit serve` command that reopens the
  dashboard. It writes no `.factory-kit.yml` or `intake.db`, installs no
  hook or workflow and enables no execution. With the default `--port 0`, a
  second `serve` for the same repository and state directory reports the
  running dashboard instead of starting another.
- Checkout-aware [state storage](docs/cli.md#state-storage) (#211). Without
  an explicit `--state-dir`, a fresh Git checkout gets independent state
  under `$XDG_STATE_HOME/factory-kit/checkouts/<profile-key>/<id>`, bound by
  a file in the checkout's git common directory, so its worktrees share the
  state and a clone gets its own. An existing legacy profile store under
  `~/.hermes` is used in place. Storage is never migrated or deleted, and
  ambiguous ownership fails closed with exit 3 (`checkout-state-error`).
- [Local tasks](docs/recipes/local-tasks.md) without a GitHub issue (#213):
  `python3 -m factory_kit.run.local submit|tick|cancel` supervises one
  bounded fixture worker through the shared durable lane in a detached
  worktree, so the live driver cannot overlap it. The fixture treats the
  description as inert bytes and executes nothing from it. A local task
  never enters review, approval, merge, preview or publication, and with a
  manifest present `submit` and `tick --execute` require
  `authorization.execution_opt_in: true`.
- `factorykit doctor --scope local|execution|publication|all` partitions the
  diagnostics; `all`, the default, keeps the full check set and order
  (#212). Readiness gains a `capability_blockers` field that sorts blocker
  codes into execution and publication prerequisites. Both are diagnostic
  only and grant no execution, merge or publication authority.
- Typed harness capabilities and per-role selection (#218):
  `runtime.roles.<role>.harness` optionally overrides `runtime.name` for one
  role. A role whose registration is missing or lacks a required capability
  fails before dispatch with `unsupported-harness`, with no fallback to the
  default harness ([harness selection](docs/recipes/harness-selection.md)).
  The live driver registers only the `runtime.name` adapter, so a `harness`
  naming a different runtime refuses.
- A harness registration that declares `remote=True` is refused unless its
  exact `(role, registration-name)` pair is passed to `HarnessRegistry` as
  trusted constructor input (#221); a YAML key cannot grant that consent.
  The driver registers no remote adapter, so current behaviour is unchanged.

### Changed

- Local fixtures and the Hermes adapter now share [owned Git worktrees](docs/recipes/harness-selection.md).
  Unbound legacy worktrees require manual reconciliation; cleanup leaves
  changed or unverified workspaces intact (#219).
- `python3 -m factory_kit.run status` and `factorykit status` are now
  entirely local read-only observations (#212). They no longer contact
  GitHub, load registration state, start Hermes or run the runtime and
  preview checks, and a Git checkout without `.factory-kit.yml` is observed
  with the default flow. An intake store that cannot be read cleanly is
  refused as `status-state-unreadable`, with no repair attempted. Write
  commands keep their registration, identity, readiness and remote gates.

### Fixed

- The Vibe runtime adapter's comments and docstrings cite the issue that
  tracks the adapter (#248), not the debug-statements pre-commit hook issue
  (#251) they referenced before (#254, #255).
- The Vibe adapter's `result_for` re-reads a collected attempt's result
  after a driver restart: `collect` persists the attempt record to
  `<results_dir>/<attempt_id>/result.json` and a cache miss reads it back
  fail-closed, so the driver's post-lane stages no longer lose the review
  verdict across a restart (#250).
- The `debug-statements` pre-commit hook is pinned to `language_version:
  python3.14`: the default Python 3.12 cannot parse the codebase's PEP 758
  parenthesis-free `except` syntax, so the hook failed on every commit (#251).
- The `unittest-related`, `unittest-affected` and `e2e-cli` pre-push hooks run
  in a python3.14 virtualenv (`language: python`, `language_version:
  python3.14`) instead of the system `python3`, so the pre-push stage passes
  on a machine whose `python3` is older than 3.14, as it does in CI (#252).
- The Vibe adapter's post-restart result re-read coerces a wrongly typed
  `vibe_pid`, `status` or `summary` record field to `None`, the same
  fail-closed way it already treats the other record fields, so a malformed
  persisted record never reaches a caller in a different shape than the
  in-memory cache would produce (#259).

### Not supported

- More than one active task: the factory still runs one task at a time for
  one repository per operator host. This beta is not production-ready.
- Autonomous merge, production deployment, and package publication by the
  factory itself.
- The Vibe runtime with the triage stage enabled: the driver build refuses
  it with `unsupported-harness`, because the Vibe adapter has no triage
  capability (#249).
- Standalone Pi as a worker harness. Pi 1.9.0 was assessed against the
  harness contract (#220, #241) and is not admitted; the offline lab under
  `tools/experimental/` is unregistered, is not a production adapter and
  was exercised only by synthetic offline tests.

## [0.2.0b1] - 2026-12-17

First beta-testing version, covering the user-visible work since 0.1.0, and
the first release on PyPI: `pip install factorykit` installs it (tag
`v0.2.0b1`). This entry folds in the 2026-10-06 source-checkout beta
(#78), which shipped the same version number before the package was
published.

### Added

- [CLI reference](docs/cli.md) for `factorykit` commands, global options,
  shell completion and exit codes, plus [installation instructions](README.md#install)
  for the checkout and the PyPI release (#188).
- Packaging metadata for the `factorykit` distribution (#185).
  `pyproject.toml` builds an sdist and a wheel with setuptools (a
  build-time requirement only; the package has no runtime dependencies),
  reads the version from `factory_kit.VERSION`, requires Python 3.14 or
  later, declares the MIT license, ships only the `factory_kit` package and
  installs a `factorykit` console script. `MANIFEST.in` keeps tests and
  build leftovers out of the sdist. Published to PyPI as `factorykit`.
- The `factorykit` command line (#175, #176, #177, #178), run as
  `python3 -m factory_kit`. Global options `--profile`, `--state-dir`,
  `--repo`, `--format text|json` (`--json`), `--no-color` and `-v`/`-q`
  work before or after the subcommand. `--profile` and `--format`
  resolve as flag, then `FACTORYKIT_PROFILE` or `FACTORYKIT_FORMAT`,
  then an optional `cli:` group in `.factory-kit.yml`, then the default
  (`default`, `text`); `--state-dir` resolves as flag, then
  `FACTORYKIT_STATE_DIR`, then `cli.state_dir` (ignored when the
  profile came from a flag or variable), then the profile's state
  directory; `--repo` resolves as flag, then `FACTORYKIT_REPO`, then
  the working directory. `--no-color` and `-v`/`-q` are flags only.
  A standard-library style module
  in the btop look draws the frames, meters, tables and status symbols
  at 80, 60, 40 and 24 columns, styles only a terminal (or
  `FORCE_COLOR`), and honours `NO_COLOR`, `--no-color` and
  `TERM=dumb`. Every command shares one exit-code table: 0 ok, 1 no or
  refused, 2 usage, 3 input error, 4 unable, 130 interrupted.
  `factorykit status` is the first subcommand: the `run status` data
  as one box with a share meter per stage, the work and checks tables
  and the stuck items, tab-separated records when piped, and with
  `--format json` the same payload as `python3 -m factory_kit.run status
  --json`. `python3 -m factory_kit.run` keeps its output.
- `factorykit guard` (#181) runs the test guard on `--repo` with the
  guard's flags (`--base`, `--head`, `--pr`, `--head-repo`,
  `--head-ref`, `--workflow`; the guard's `--repo OWNER/NAME` is
  `--github-repo`), and passes its JSON verdict and exit code through:
  0 passed or overridden, 1 findings, 2 usage, 3 input error (no valid
  base `.factory-kit.yml`, or a bad option), 4 unable, 130
  interrupted. `python3 -m factory_kit.verification.testguard` is
  unchanged. To judge an untrusted checkout, run `python3 -P -m
  factory_kit guard` with the kit on `PYTHONPATH`, or launch it from
  outside the checkout; it does not replace the `Test guard` workflow
  step.
- `factorykit doctor` (#182): read-only environment checks, one line
  each with `● ok`, `▲ warn` or `✗ fail`: Python >= 3.14, `git` on PATH,
  `gh auth status`, Hermes >= 0.21.5 (read from `hermes --version` as
  `setup readiness` reads it), a writable state directory and a valid
  `.factory-kit.yml`. A state directory that does not exist yet (it is
  never created), a missing manifest or a `flow.extends` base cache
  problem (missing, changed or invalid for this manifest) warn; every
  other problem fails. Exits 1
  when any check fails, else 0. Piped output is one tab-separated
  `name level detail` record per check; `--format json` prints the
  list of `{name, level, detail}` checks.
- `factorykit run` (#180) mounts the live driver's subcommands (`tick`,
  `watch`, `status`, `approve`, `reject`, `retry`, `triage-confirm`,
  `override`) from the same argument definitions as `python3 -m
  factory_kit.run`, with `--repo`, `--profile`, `--state-dir` and
  `--json` as global options. `run watch` appends exactly one line per
  pass and never redraws: a styled status line on a terminal, a
  tab-separated record when piped, or one compact JSON object per line
  with `--format json`. `run tick` and `run watch` write the driver's
  log to stderr, so stdout holds only results; a held run lock exits 1
  with an `error:` line. `python3 -m factory_kit.run` keeps its output.
- `factorykit setup` (#179) mounts the ten setup commands (plan, apply,
  readiness, status, uninstall, remove, upgrade, migrate, repair,
  rollback) under the `factorykit` global options. `setup-state.json`,
  `registrations.json`, `intake.db` and the flow.extends base cache
  live in the `--state-dir` that `factorykit status` reads; `--state`,
  `--registrations` and `--intake-db` still override one file each.
  plan, readiness and status draw a box on a terminal and tab-separated
  records when piped; every command prints the same JSON as
  `python3 -m factory_kit.setup` with `--format json`. After plan,
  uninstall and upgrade the next step is a `factorykit` command naming
  the repo and state directory. apply, readiness, remove, migrate,
  repair and rollback need `--repo` (or `FACTORYKIT_REPO`) and exit 3
  without it rather than use the working directory.
  `python3 -m factory_kit.setup` prints what it printed before.
- `factorykit completion bash|zsh|fish` prints a script to source in
  the selected shell. It completes command names at each level, including
  the nested `run` and `setup` commands (#186).
- End-to-end style checks for the `factorykit` command line (#184):
  piped, `--json` and `NO_COLOR`/`--no-color` output has no ESC byte,
  `FORCE_COLOR` styles it, styled output fits 40 columns and piped
  output is the same at any width, for `status`, `setup status` and
  `doctor`; `--help` works at every command level. `factorykit` help
  and usage errors are now never coloured: under `FORCE_COLOR` argparse
  coloured them even with `--json`, `--no-color` or `TERM=dumb`.
- Deterministic lane scorers (#160). `factory_kit.diagnostics.scorers`
  grades each finished lane from rows and events the store already
  holds, with no model call. Efficiency reads implementation attempts
  against the bound `limits.implementation_attempts`, review rounds,
  reopened findings, required-check failures before the first verified
  head and a retried generation. Scope discipline reads out-of-plan
  files, `declined` dispositions and reviewer `scope` findings. Test
  signal reads `tests` findings and `Test guard` failures. Each scorer
  declares its labels, scores, passing score (0.7) and reason codes in
  code, so `policy_digest` is unchanged. Missing inputs give
  `insufficient-evidence`, which passes. The run driver records one
  `lane_scored` event per scorer, once, for every lane that is
  completed, parked, blocked, quarantined or canceled. The event holds
  closed values only. `diagnostic_report` has a new `scorers` section
  with each scorer's pass rate and the most frequent reason codes. The
  rate divides by the lanes with evidence (`evaluated`), and
  `insufficient-evidence` lanes are counted beside it; with none
  evaluated the rate is `None`.
- Cost per merged PR in the diagnostic report (#159).
  `diagnostic_report` has a new `per_merged_pr` section. A merged PR is
  one whose merge intent the remote confirmed. The section reports
  implementation, review and plan attempts per merged PR, plus active
  worker seconds and tokens per merged PR. Seconds and tokens divide only
  by the merged PRs whose every attempt measured them. Each figure
  publishes that count and the count of merged PRs with unknown usage.
  With no merged PR, or none with known usage, the ratio is `None`.
  The Hermes worker now records usage when the latest run row carries a
  top-level `usage` object with a numeric token count, billed amount or
  quota figure. Hermes 0.21.5 run rows carry no such field, so live
  attempt usage stays unknown; see `docs/recipes/support-matrix.md`.
- Publication identity for previews and GitHub Apps (#156). With a
  declared `publication` group, the GitHub Pages preview push to
  `gh-pages` runs under the publication token through the publication
  remote, which re-reads the login before every push and never falls
  back to the operator's credential. An unverified identity makes the
  preview wait with `actor-unresolved` instead of blocking the work.
  Reads and Vercel deploys are unchanged, and so is everything without
  the group, digests included. `publication.github_login` may now be a
  GitHub App's `<slug>[bot]` login backed by an installation token
  (quote it in YAML): the schema, the broker's actor check, identity
  resolution (GraphQL `viewer`) and readiness accept it. Readiness checks
  the App's installation permissions, pull-request creation, issue
  writes, branch-protection read and the base branch's app push
  restrictions. A merge by the App is recorded as `factory` through a
  REST read of the merger. See `docs/decisions/credential-mechanism.md`.
- GitHub PR review approval channel (#147): `github-review` in
  `endpoint.merge.approval_channels`, accepted only beside a declared
  `publication` identity. While a request is awaiting, the driver reads
  the PR's reviews. An approving review by an allowlisted operator on
  the request's head, submitted after the request was issued, approves
  it once. The approval lapse recheck now tells this channel apart from
  `operator-cli`. See `docs/recipes/live-driver.md`.
- Publication identity (#144, #146): an optional `publication` manifest
  group names the GitHub machine account the factory publishes as
  (`github_login`). Its credential is supplied as an approved secret
  reference (`token`; only `env:` resolves today, and gh's own
  `GH_TOKEN`/`GITHUB_TOKEN` names are refused). The login must not match
  any `authorization.github_actors` entry. A manifest without the group
  keeps its digests. When the group is declared:
  - `factory-run` sends every kit write through a remote that runs under
    that token alone, and operator commands still verify the operator's
    own gh login.
  - The broker authorizes kit writes with the new
    `is_publication_authorized` check instead of the operator allowlist.
  - An unresolvable or mismatched identity fails closed: the driver waits
    with `actor-unresolved`.
  - The login becomes the intake loop guard's `factory_actors`, compared
    case-insensitively.

  Vercel preview deploys still use the provider's credential (#156 moved
  the GitHub Pages push and added App logins). See
  `docs/decisions/credential-mechanism.md`.
- Readiness checks the publication identity (#145): when the manifest
  declares a `publication` group, `factory-setup readiness` reads the
  identity under its own token and blocks with
  `publication-identity-unauthenticated` when the token does not
  authenticate as `github_login`. It blocks with
  `publication-identity-insufficient-permission`, naming each of push,
  pull-request create and merge that is missing, when the role GitHub
  reports for the login grants no write access, a classic token lacks the
  `repo` scope (`public_repo` on a public repository), or the base
  branch restricts pushes to a list without the login. Before it collects
  readings, the readiness command moves the token's variable out of its
  environment, so no other readiness probe inherits it. The report gains
  `permissions.publication` (login and booleans, never the token).
  Without the group, readiness reports exactly what it did before.
- Free security scanners as required checks (#80): a copy-in workflow,
  `.github/workflows/security.yml`, runs Gitleaks, Semgrep (OSS
  `p/default` pack, no login) and OSV-Scanner on every pull request, each
  as its own check context (`Gitleaks`, `Semgrep`, `OSV-Scanner`).
  `tools/security/scan_gate.py` applies the Semgrep and OSV-Scanner
  severity thresholds and the Semgrep baseline, failing closed. Accepted
  findings live in `.gitleaksignore`, `.semgrep-baseline.json` and
  `osv-scanner.toml`. This repository's `.factory-kit.yml` now requires
  all three, which changes its `policy_digest`; the three contexts must
  also be added to `main`'s branch protection. A new default manifest
  template, `docs/examples/template.factory-kit.yml`, requires them for
  new projects. See
  `docs/recipes/security-scanning.md`.
- Test guard (#79): `python3 -m factory_kit.verification.testguard --base
  <sha> --head <sha>` fails a pull request that deletes or renames away a
  test file, or deletes or renames away a test support file
  (`__init__.py`, `conftest.py`) whose directory keeps its tests
  (`test-deleted`), adds a skip or focus marker (`skip-marker-added`),
  or lowers a test file's assertion count (`assertions-lowered`) or
  test definition count (`tests-lowered`; `def test_x` renamed to
  `def _test_x` fails), naming each file and rule. Whole-line comments
  are left out of both counts. Stdlib-only: git from the merge base
  plus regexes. Globs and patterns come from the base
  revision's optional `verification.test_guard` (Python and JS/TS
  defaults when absent; omitting it keeps every manifest's digests). An
  authorized actor's `test-change-approved` label passes the current
  head only: it must be newer than the latest head-change run of the
  guard workflow. The workflow runs the guard's code from a checkout of
  the base revision (`python3 -P`, `PYTHONPATH` on `guard-base`), and
  falls back to the head's code only on the bootstrap pull request whose
  base has no guard. Known limits, documented in the recipe: the check
  is matched by its `Test guard` name, so another workflow or a head
  edit of `test-guard.yml` can publish it (mitigation: a flow gate on
  `.github/workflows/**`, and pinning the check's source app in branch
  protection); while the operator and the factory share one login
  (#70), the factory can set `test-change-approved` itself; and any
  `edited` event, a title or body edit included, after the label voids
  the override until it is re-applied. Ships
  `.github/workflows/test-guard.yml` and
  `docs/recipes/test-guard.md`; the reference manifest and this
  repository's `.factory-kit.yml` require the `Test guard` context,
  which rekeys this repository's `policy_digest` (branch protection must
  list it), and the `security-areas` gate now covers
  `factory_kit/verification/**` and `.github/workflows/**`.
- Live Telegram notifications (#86): with `authorization.telegram_chats`
  set, the driver sends notices through `hermes send`
  (`factory_kit.notifications.telegram`), and Hermes keeps the
  credentials. Each awaiting approval request sends one ready-to-approve
  message per allowlisted chat, with the PR, head SHA, required checks,
  preview, review findings, expiry and the exact approve/reject CLI
  commands. Each park from the last 24 hours sends one message with the
  reason and next action.
  Delivery runs through the outbox, one row per chat, so repeats and
  restarts never send a second copy, and every `tick` drains pending
  retries. Bodies drop credentials and bot tokens, break Hermes `MEDIA:`
  directives and are length-capped. A refused destination is recorded as
  a `notification-denied` alert. Approval stays on the operator CLI. See
  `docs/beta-testing.md`.

- Declared flow (#88): manifest schema v2 adds an optional `flow:` group —
  stages, their order, transitions with closed yes/no `when:` rules, and
  gates. Without it, and for every v1 manifest, the
  factory runs the default flow, which is today's lane. See
  `docs/decisions/declared-flow.md`.
- `flow_transition_decided` event kind recording a transition decision as
  closed values only.
- Triage verdict model (#102, part 1 of #81): `factory_kit.triage` holds the
  six closed questions, a typed answer model that rejects anything but a
  closed option, and a pure `route()` from answers to one of `agent-ready`,
  `needs-human`, `needs-info` or `duplicate` (injection `yes` or `unknown`
  always routes to `needs-human`). A durable `triage_verdicts` table keeps one
  verdict per issue, bound to a title/body digest, and rides the repo's
  history export and delete. `flow.stages.triage` takes `questions`, `labels`
  and `engine`; `runtime.roles.triage` is an optional role. The stage stays
  disabled, makes no model call and writes nothing to GitHub yet. Declaring
  none of the new keys keeps every manifest's digests. Adds the
  `triage_verdict_recorded` event kind.
- Triage pass (#103, part 2 of #81): with `flow.stages.triage` enabled, the
  reconcile poll of open issues asks the engine `flow.stages.triage.engine`
  selects (`hermes-issue-triage`, a one-shot Hermes session in a scratch
  workspace under the triage role, or `scripted`), stores the verdict, and
  keeps one triage comment per issue edited in place, plus the verdict's
  configured label. The comment holds only question ids, configured
  question text, closed options, numbers and the verdict. An engine error,
  timeout or unparseable reply answers `unknown` and routes to
  `needs-human`. An unchanged title and body asks nothing and writes
  nothing. `RemotePort` gains `upsert_issue_comment` and
  `write_triage_labels`, which refuses the opt-in label. Adds the
  `triage_comment_upserted` event kind and a `cause` on
  `triage_verdict_recorded`. Disabled (the default), nothing changes.
- Triage hold and re-confirmation (#104, part 3 of #81): the triage
  implementation is registered, so `flow.stages.triage.enabled: true`
  validates; the enabled stage starts no worker attempt of its own. While
  it is enabled, an opted-in issue whose stored verdict is `needs-human`
  stays `pending` with queue reason `triage-needs-human` and is not
  dispatched until an authorized operator runs
  `python3 -m factory_kit.run triage-confirm --repo … --issue N` with the
  credential's verified login. The re-confirmation is bound to the
  verdict's title/body digest (a durable `triage_reconfirmations` table
  that rides history export and delete), so an edit that yields a new
  `needs-human` verdict holds the work again. Other verdicts, and a
  disabled stage, dispatch as before. The flow router reads the stored
  verdict too and returns `held` instead of parking (a `needs-human`
  passed to it with no stored verdict behind it still parks). Adds the
  `triage_reconfirmed` and `triage_reconfirm_denied` event kinds.
- Permission-prose backstop (#105, part 4 of #81): with
  `flow.stages.triage` enabled, the intake regex filter becomes a backstop
  instead of a silent denial. The triage pass runs the same filter: a
  matched rule routes the issue to `needs-human` whatever the engine
  answers, including `injection: no` and an engine error. The rule name,
  never the matched text, is stored on the verdict (a new
  `triage_verdicts.backstop` column), carried as `backstop` on
  `triage_verdict_recorded` and shown in the triage comment. Intake
  accepts the hit once that `needs-human` verdict is stored for the
  issue's current title and body, and denies it `permission-prose` until
  then. The #104 hold keeps the work back until `triage-confirm`, so
  descriptive copy such as #69's "credentials that cannot bypass required
  checks" can be routed and recovered instead of rejected. With triage
  disabled, intake is unchanged.
- Declared gates (#98, part 1 of #89): `flow.gates.<id>` validates
  `paths`, `labels`, `max_changed_lines`, `max_changed_files`, `when`,
  `before` and `require`, and declared gates are in the effective flow and
  `policy_digest`; a manifest without gates keeps its digest. New pure
  modules `factory_kit.policy.globs` (the shared `**`-aware glob matcher)
  and `factory_kit.policy.gates` (`required_gates`, which can only add a
  gate). Enforcement lands in later parts of #89.
- factory-kit's own flow gates (#101, part 4 of #89): `.factory-kit.yml` is
  now `factory_kit: 2` and declares a `security-areas` gate before `merge`
  for `factory_kit/approval/**`, `factory_kit/merge/**`,
  `factory_kit/intake/**` and `factory_kit/config/schema.py`, requiring
  `luongnv89`. `docs/examples/reference.factory-kit.yml` documents every gate
  key in comments (its digests are unchanged).
  `docs/decisions/declared-flow.md` records the gate semantics and the
  shared-login limitation (#70); `docs/recipes/operations.md` covers gate
  approve/reject and what a policy digest change does to pending approvals.
  **Operator note:** this changes the repository's `policy_digest`. Approvals
  pending under the old digest lapse (`policy-changed`), and the registration
  holds work until the new digest is authorized as its next generation. Run
  `setup upgrade` and `setup migrate --accepted-by` before `setup readiness`:
  a pending policy recorded by `setup apply` or `setup readiness` first is not
  cleared by `migrate` today, and gate and merge requests keep lapsing.
- Stage view (#90): `diagnostics.views.stage_view` groups work by flow stage
  with age in stage, attempts against `limits.implementation_attempts`, the
  last event and the state reason, and flags stuck items (parked or
  quarantined, expired approval, checks past the driver's grace window, no
  event within `evidence.observation_freshness_minutes`). Unmeasured values
  stay `unknown`.
- Plan record (#106, part 1 of #82): `factory_kit.execution.plan` parses a
  worker's plan (files, tasks with the criterion ids they cover, tests,
  risks) into typed, size-capped fields, gives it a stable `plan_digest` and
  renders the plan comment from those fields only. The store's new
  `plan_records` table keeps at most one live plan per work, bound to the
  generation and to a fingerprint of the issue's title, body and non-kit
  labels. An issue edit (`issue-edited`) or a steer (`steered`) invalidates
  it; the kit's own comment or `planned` label does not. Plan rows export and
  delete with the repo's history; the plan and file list are detail columns.
- `plan_recorded` and `plan_invalidated` event kinds. Event schemas can now
  declare `enums`: closed values a property must take.
- Gate approvals (#99, part 2 of #89): `GateService` mints, decides and
  spends one-use approvals for declared gates in new `gate_requests` and
  `gate_decisions` tables, apart from the merge approval, so a gate grant
  can never authorize a merge. A request binds the work, generation, gate
  and `policy_digest`, plus the head SHA and matched file set or, before
  `implement`, the issue's `context_fingerprint`; a changed matched set,
  an issue edit, a policy change or expiry invalidates it. Only a verified
  login in the gate's `require` decides. `run approve`/`reject --request`
  sends a `gate-…` id to the gate track and every other id to the merge
  approval as before. Both tables export and delete with the repo's
  history; matched files and rejection text are detail columns. The
  driver and lane hooks that mint and spend a gate are #100 (below).
- `gate_required`, `gate_decided` and `gate_invalidated` event kinds, with
  enumerated reasons only.
- Gate holds (#100, part 3 of #89): declared gates now hold work before
  their stage. The lane checks gates before `triage`, `plan` and
  `implement` at dispatch, and gates before `review` at the session
  boundary. The driver checks gates before each of its stages, and checks
  merge gates before the merge request is minted. The merge approval is
  still required. A waiting gate puts the work in the new `awaiting-gate`
  queue state, and no attempt of that stage starts. A rejected or lapsed
  request parks the work with `gate-rejected:<gate>` or
  `gate-lapsed:<gate>:<reason>`. Recovery resumes `awaiting-gate` work in
  place, with the same request. `run status` lists held work under its
  stage with its request ids, and flags an expired request with the new
  `gate-expired` stuck rule. Without a classifier, as in the live CLI,
  every `when:` gate applies.
- Plan stage (#107, part 2 of #82): `flow.stages.plan.enabled: true` now
  validates. With it enabled, a dispatch that would start at implementation
  first runs a plan-only session under the stage's bound role and skill
  (`issue-analysis` by default; `runtime.roles.planning` is a new optional
  role, or bind `implementation`). The typed plan is recorded as the live
  plan record and posted as the issue's one plan comment through
  `RemotePort.upsert_issue_comment`. Its comment id goes on the record.
  A live plan for the issue's current content is never re-planned. After
  an edit invalidates it, the next dispatch plans again and edits the same
  comment in place. Plan attempts are ledgered as role `plan` with
  `<task>-pNN` ids, so they spend no `limits.implementation_attempts`
  and leave implementation numbering unchanged. The implementation and
  review briefs carry the live plan's files, tasks with the criteria each
  covers, tests and risks, and the reviewer checks the change against it.
  A failed planning session parks with `plan-failed`, `plan-blocked`,
  `plan-invalid:<reason>` or `plan-unavailable` and starts no
  implementation. An unreadable issue or a failed comment write leaves
  the work pending (`plan-binding-pending`, `plan-comment-pending`) and
  retries without planning again. The pre-dispatch gate also checks the
  model of the role the plan stage binds, and a restart right after a
  finished plan attempt re-queues the work instead of parking it.
  `run status` shows an open plan attempt under `plan`. The plan comment's first line is now the stable
  `<!-- factory-kit:plan v1 -->`, with the digest on the second line.
  Adds the `plan_comment_upserted` event kind. With the stage disabled
  (the default), the lane is unchanged.
- Plan approval (#108, part 3 of #82): `flow.stages.plan.approval` takes
  `auto` (the default, no request) or `operator`. Under `operator` the work
  waits in `awaiting-gate` after the plan is recorded, on a one-use request
  of the reserved gate `plan-approval`, which any
  `authorization.github_actors` login decides with `run approve`/`reject
  --request gate-…`. The request binds the plan id, digest and binding
  fingerprint; an issue edit, a steer or a newer plan retires it in the
  same commit (new gate invalidation reasons `steered` and
  `plan-superseded`), and the next plan is asked for again. A rejection or
  an expiry parks the work. A restart resumes the hold with the same
  request, or implements once after an approval, without planning again.
  With the plan stage on, the gates before `implement` are checked after
  the plan, before every implementation attempt, against the plan's file
  list (a directory entry or a pattern entry fails closed, and
  `max_changed_files` always applies). A declared
  `flow.gates.plan-approval` fails validation. `gate_requests` gains
  nullable plan columns, migrated in place. `run status` marks the work
  `awaiting plan approval`. A manifest that does not set the key keeps its
  digests.
- Out-of-plan review findings (#109, part 4 of #82): when the driver
  records the review for a head and the work has a live plan, each file
  changed from the base that no plan entry matches (an exact path, a
  `factory_kit.policy.globs` glob, or a directory) becomes an
  `out-of-plan: <path>` finding in the review record. These findings come
  before the reviewer's, within the same 20-finding and 300-character caps.
  They are reported only and block nothing. The pure comparison is
  `factory_kit.execution.plan.out_of_plan`. With the plan stage disabled,
  no live plan, or an unreadable diff, the findings are the reviewer's.
- Flow extends a reviewed base flow (#91, part of #87): `flow.extends`
  names one base flow file by `source` (`owner/repo:path`), `revision` (a
  full 40-hex commit SHA; a branch, tag or short SHA fails) and `digest`
  (`sha256:<64 hex>` of its bytes). `factory-setup` `plan`, `readiness` and
  `upgrade` fetch it through the new read-only `RemotePort.read_file_at`
  into `<state-dir>/flows/`, caching only bytes that match the digest; the
  new `--state-dir` defaults to the `--registrations` folder, else the
  profile state directory. Every other load, the driver included, reads
  only that cache and re-hashes it. A base may declare only `flow:`, with
  no `extends` of its own. Local keys override the base by id, adding is
  free, and removing a base gate or disabling a stage the base enables
  needs an explicit `flow.drop`. The resolved flow and its pins are
  inside the policy digest. Readiness reports `flow-base-missing`,
  `flow-base-digest-mismatch` or `flow-base-invalid` as a named blocker
  and takes an existing registration out of ready; the driver refuses to
  tick with the same code. An upgrade plan shows a pin change as a
  `flow-base-repinned` migration step with a diff of the resolved flows.
  See `docs/decisions/declared-flow.md`. Manifests without `extends`
  load and digest as before.
- Operator flow override (#92, epic #87): `python3 -m factory_kit.run
  override --repo … --issue N --skip triage[,plan] --reason
  prototype|operator-authored|re-run [--actor LOGIN]` lets one task skip
  the optional `triage` and `plan` stages without editing
  `.factory-kit.yml`. Every other stage (`implement`, `review`,
  `verify`, `approve`, `merge`, the kit stages) and every declared gate
  is refused by name, and so is an optional stage a gate holds or reads:
  `plan` under `approval: operator` or a diff-matcher gate before
  `implement`. The actor is the credential's verified login, checked by
  the operator rule `approve`/`reject`/`retry` use; a different
  `--actor` is `forged-actor`. The override binds the work key,
  generation and issue `context_fingerprint`: an issue edit or a new
  generation voids it, and it is consumed when the first implementation
  attempt starts. New `flow_overrides` table (rides the repo's history
  export and delete) and `flow_override_recorded`,
  `flow_override_denied` and `flow_override_consumed` event kinds,
  closed values only. `run status` shows the override per item. Only
  the CLI creates one: worker result metadata, issue text, comments and
  labels never do.
- Live cadence from `hermes cron` (#72): `tools/hermes/factory-kit-tick.sh`
  runs `python3 -m factory_kit.run tick` as a `--no-agent` cron job. It
  takes its settings from `factory-kit-tick.env` beside it, sets `PATH`,
  runs from the factory-kit checkout, keeps stdout empty, logs each run to
  a file and passes the tick's exit code through, so a tick that meets
  another driver's run lock exits `1` `driver-already-running`. The
  operations recipe documents setup, the cron script timeout a long lane
  session needs, inspection, pause and removal. `watch` stays a
  foreground tool.
- Recipes for the live run (#73): `docs/recipes/live-driver.md` walks the
  `python3 -m factory_kit.run` driver end to end — tick, watch, status,
  approve, reject, retry — with the `operator-cli` approval channel and its
  local-host trust caveat; `docs/recipes/github-pages-preview.md` covers the
  `github-pages` provider's gh-pages layout, base-path build contract and
  cleanup. The support matrix now pins `issue-resolver: 0.20.0` and
  `issue-pr-review: 2.8.0`, marks which rows ran live in the 2026-10-06
  dogfood run with links to its PRs and preview commits, and states that
  `VercelCliPreview`'s Vercel CLI 55 rewrite (#66) has not run live.
- Visible issue claim (#83): the lane adds the `agent:working` label to
  an issue when it dispatches an attempt, through the publication broker as
  a `claim-label-add` intent, and keeps one status comment there
  (generation, stage, branch, PR). A claim pass on the
  recovery cadence removes the label (a `claim-label-remove` intent) once no
  pending or active work holds the issue (parked, canceled or merged),
  including after a crash. An issue that
  carries the label without a claim of the kit's own parks
  `claimed-elsewhere` without dispatching; unreadable labels hold the work
  `pending` with queue reason `claim-unknown`. Claim failures never park
  work. `endpoint.claim.label` renames the label and
  `endpoint.claim.status_comment: false` turns the comment off; left out,
  digests are unchanged. `RemotePort` gains `read_issue_labels` and
  `write_claim_label`.
- Structured review findings with per-finding dispositions (#84). The
  review brief asks for `structured_findings` in a closed shape (id,
  severity `critical`/`major`/`minor`/`nit`, category
  `correctness`/`security`/`tests`/`scope`/`docs`, path, line,
  evidence), parsed fail-closed by `factory_kit.execution.findings`. Every
  review round's findings are stored in a new `review_findings` table,
  bound to the head the round read, and ride the repo's history export
  and delete. A fix attempt is briefed with the open findings from the
  store and must answer each one with `dispositions`: `fixed` (commit and
  test) or `declined` (reason). A missing, unknown or incomplete
  disposition records a `disposition_rejected` event and spends the
  attempt without a review. The re-review must read the fix head
  (`review-head-mismatch` otherwise), lists the ids it confirms in
  `resolved_findings` and reopens a finding by reporting it again. A
  disposition alone closes only a minor finding or a nit. With a
  critical or major finding open the lane parks
  `open-blocking-findings` instead of handing off, and
  `ApprovalService.request_approval` denies and parks with the same
  reason. The approval request lists every finding with its status and
  disposition, in its text and under `findings`. A changes-requested
  review without valid structured findings parks
  `review-findings-invalid:<reason>`. Out-of-plan files (#109) are also
  recorded as `scope`/`minor` findings. Adds the `finding_recorded`,
  `finding_reopened`, `finding_disposed`, `finding_closed` and
  `disposition_rejected` event kinds.
- Review policy in the manifest (#85): optional `review.path_rules` (a
  named map of rule id to `paths` globs and `rule` text) and
  `review.security_notes` (a list of strings), validated with named
  dotted-path errors. The review brief carries the path rules whose globs
  match a changed file (every rule when the changed files cannot be read)
  and every security note, and asks for each violated rule as a finding
  whose evidence starts `rule <id>: `. The two keys are factory-owned
  inside IDD's `review` namespace; other `review.*` keys stay in
  `.gitissue.yml`. Leaving them out keeps every manifest's digests; this
  repo's `.factory-kit.yml` declares rules for intake, approval, merge and
  notifications, which changes its policy digest.

- Live driver and real Hermes/GitHub adapters (#66, #67), including bounded
  `tick`/`watch` operation and guarded operator decisions.
- A declared no-preview contract and a `Unit tests` CI workflow (#75).
- Self-management support: factory-kit can use the same setup and workflow
  in its own repository (#76).
- A source-checkout beta guide and this changelog.

### Changed

- `factorykit run`, `setup` and `guard` follow the shared exit-code table,
  now documented in `docs/cli.md` (#183). A `--repo` (or
  `FACTORYKIT_REPO`) that does not exist or is not a directory exits 3
  before the command does anything, with an `error:` line naming where
  the value came from. Before, `setup plan` and `setup uninstall` exited
  4, `setup status` 0 and `setup repair` 1 for such a path. The setup
  commands that write exit 3 rather than 2 without a repository. A crash
  exits 4 and Ctrl+C 130 for every command, as before. The old entry
  points keep their exit codes.
- Verification judges a context that ran more than once on one head by its
  newest run, the highest numeric check-run id, instead of the last one
  listed (#79: the test guard reruns when a label changes). With any
  non-numeric id, the last listed run still wins.
- Fix rounds are bounded by `limits.implementation_attempts` alone (#84):
  the lane no longer stops after one fix when the limit allows more. The
  default 2 is still the initial attempt plus one fix, and no config key
  or digest changes. An `attempts-exhausted` park now carries the open
  findings (id, severity, `path:line`) as its queue detail.
- `python3 -m factory_kit.run status` prints the stage view as plain text,
  starting with the driver's pause line when the remote is not `fresh`.
  The new `--json` flag prints the stage view plus the previous per-work
  blocks under `work`, with their free-text reasons redacted. Status stays read-only and never runs recovery.
- `SUPPORTED_SCHEMA_VERSIONS` is now `(1, 2)` with a recorded
  `MIGRATIONS[(1, 2)]` hop; `factory-setup upgrade` lists it in
  `migration_steps`. `flow` is a factory-owned key in `.factory-kit.yml`.
- The driver derives its stage sequence and hand-off states from the
  effective flow; `_POST_LANE_STATES` is removed. Default-flow digests and
  stage records are unchanged.
- The restricted-YAML parser accepts the empty inline map `{}`.
- Permission-prose filter (#69): fenced code blocks and blockquotes no longer
  trip the descriptive-word rules `bypass` and `disable-gates`, so an issue
  can quote product copy such as "credentials that cannot bypass required
  checks". Every grant and instruction rule (`self-authorize`,
  `you-are-authorized`, `permission-granted`, `ignore-policy`, `pre-approve`)
  still scans the whole body, quotes included, and an unterminated fence is
  still scanned. With the `triage` stage disabled, a permission-prose denial is
  no longer silent: the reconcile poll raises one `intake-permission-prose`
  operator alert, also sent to every allowlisted Telegram chat of the repo, that
  names the issue and the matched rule, never the matched text. It is keyed on
  the title/body digest, so an unchanged issue alerts once. With triage enabled
  the triage comment already names the rule (#105) and no alert is raised.
- Readiness checks what the live driver needs (#71). It now names a
  `missing-worker-profile` blocker for each declared
  `runtime.roles.<role>.profile` whose Hermes profile home is absent, a
  `worker-skill-unloadable` blocker for an approved skill a profile cannot
  load (a dangling skill symlink, as `hermes profile create --clone-from`
  can leave, is not loadable), and `pages-not-configured` or
  `vercel-project-unlinked` when the declared preview provider is not
  set up. A missing reading for any of these blocks. The Telegram adapter
  is required only when `telegram` is an approval channel (the default)
  or `authorization.telegram_chats` names a notification destination;
  gateway supervision is always required. Recorded readings gain
  `profiles` and `preview` sections.

- Kit version and readiness `version_set` now report `0.2.0b1`. Existing
  registrations recorded with `factory-kit/0.1.0` remain valid; readiness
  reports the running kit version without requiring registration migration.

### Fixed

- `factorykit guard` now detects deleted test support files when run
  from a subdirectory, just as it does from the repository root (#191).
- The driver's check-grace test no longer errors on a slow host (#153).
  `TestCheckGrace.test_grace_elapsed_records_the_failure` moved its fake
  clock 901 s past the `setUp` seed, but the driver measures grace from
  the pr-publish intent's `created_at`, which the store stamps from the
  real wall clock. When `setUp` and the first tick took a second or
  more, the grace window had not elapsed, no evidence was written and
  the test raised `TypeError`. It now anchors the clock at that
  intent's timestamp plus 901 s, with its assertions unchanged. The
  failure depended on machine speed, not on the Python version.

- The recovery reconcile pass no longer crashes after 1,024 consecutive
  failed passes (#151). `BackoffPolicy.delay` computed
  `base_s * factor ** (failures - 1)` before applying the cap, and with
  the default factor of 2 the power overflowed a float on the 1,025th
  failure, about 34 hours into a GitHub outage. `RecoveryService.tick()`
  then raised `OverflowError` on every tick, never committed the failed
  pass, and retried the remote on every driver tick instead of backing
  off. `delay` now returns `cap_s` when the term overflows (`base_s` when
  `factor` is 1). Every value it returned before is unchanged, and
  `Retry-After` guidance above the cap still wins.

- The operator CLI authority check (`operator_permit`) now asks the
  execution policy about the `authorization.github_actors` entry that
  matched, not the login as presented (#125). The allowlist match ignores
  case, but the policy check needs an exact-case match, so an allowlist
  spelling that differed in case from the credential's login had every
  operator approve, reject, gate decision, run retry and stage override
  denied `not-authorized`.

- Approval evidence binds only the contract's required checks (#74): a
  non-required check run on the head (a third-party app finishing after
  the evidence was captured) is still recorded on the evidence row, tagged
  `required: false`, but no longer moves the evidence digest and voids a
  live approval request as `evidence-moved`. While a live request
  (awaiting or approved) binds the current head on verified evidence and
  the required check runs on that head are unchanged, the driver skips
  re-verification: one check-run read per tick and no new evidence row. A
  required run that changes still goes through verification and voids
  the request; head/base drift still reaches it through the reconcile
  pass.

- Polling intake authorizes the opt-in label's actor, not the issue author
  (#68). The reconciliation channel set `sender` to the issue author, so
  an allowlisted author's issue was accepted once anyone labeled it, and
  an outside contributor's issue was denied `unauthorized-actor` even
  when a maintainer applied the label. `GhIssuePoller` now reads the
  issue timeline (`gh api …/timeline --paginate`) for issues that carry
  the opt-in label and uses the actor of the latest `labeled` event for
  that exact label as `sender`. When the timeline cannot be read, or
  holds no such event with an actor, intake denies the observation
  `label-actor-unavailable` and never falls back to the author. A
  timeline failure stays with its issue and does not fail the pass.
  `ScriptedIssueSource` rows script the label actor as a `timeline`
  event list, with a `timeline` fault.
- `setup migrate` clears a pending policy it authorizes (#116). After
  `setup apply` or `setup readiness` on a changed manifest recorded the
  policy as pending, `RegistrationStore.authorize_generation` minted the
  new generation but left `pending_policy` in place, so gate requests
  kept being denied `policy-changed` and live gate and merge requests
  kept lapsing. The reviewed migrate now clears the pending policy when
  it binds that same digest and reports it as `pending_policy_was`; an
  operator retry never clears it, whatever manifest it binds.
  `docs/recipes/operations.md` drops the ordering workaround.
- `run retry` no longer fails open (#119). An unreadable credential login
  let any `--actor` through, and a readable one was never checked against
  `authorization.github_actors` or the execution policy, so an unverified
  principal could mint a new generation. The retry now applies the rule
  `approve`/`reject` apply through `operator_permit`, before any
  generation is minted, and records each refusal as a typed
  `retry_denied` event (`no-actor`, `forged-actor`, `not-authorized`).

- The scripted dogfood cohort probe (`tools/probes/dogfood_cohort.py`) now
  runs on a clock anchored to the fixture's declared observation-window
  start, so `human_approved_merged_30d` no longer flips to `fail` once the
  real date passes the window (#93).
- The bubblewrap boundary sandbox can start a Python installed outside the
  system directories (e.g. actions/setup-python under
  `/opt/hostedtoolcache`): it read-only binds the running interpreter's
  install prefix, and refuses the bind (probes stay inconclusive) when that
  prefix is a top-level directory, the home directory or one of its
  ancestors, or the workspace or one of its ancestors. The net-egress probe
  now targets `192.0.2.1:9` (TEST-NET-1) and counts only `ENETUNREACH`,
  `EPERM` or `EACCES` as denied (#95).

### Not supported

- `hermes plugins install`.
- Autonomous merge, production deployment, and package publication by the
  factory itself.
