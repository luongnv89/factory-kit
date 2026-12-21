# The factorykit command line

After [installation](../README.md#install), run `factorykit --help` to list
commands or `factorykit --version` to check the installed version. From
a checkout, `python3 -m factory_kit` runs the same CLI. Append `--help`
at any level, for example `factorykit setup plan --help`, to see required
arguments without running the command.

## Commands

| Command | Purpose |
|---|---|
| `factorykit doctor` | Check Python, git, GitHub CLI authentication, Hermes, the state directory and the manifest; `--scope local\|execution\|publication` runs a subset. |
| `factorykit discover-harnesses` | List the worker runtimes (`hermes-kanban`, `vibe`) installed on this machine and propose a `runtime.name`; exits 1 when none is usable. Read-only. |
| `factorykit status` | Show the read-only flow dashboard, including checks and stuck work. |
| `factorykit init --local` | Prepare checkout-aware local observation without enabling execution. |
| `factorykit serve` | Serve the loopback dashboard, read-only unless `--interactive` is passed. |
| `factorykit guard --base BASE --head HEAD` | Check a revision range for weakened tests using the base revision's [test guard policy](recipes/test-guard.md). |
| `factorykit setup` | Inspect and configure a repository or manage its registration. |
| `factorykit run` | Run the live driver or record an operator decision. |
| `factorykit completion SHELL` | Print a [shell completion script](#shell-completion). |

### Setup

Start with `factorykit setup plan`. Review the plan before applying it;
see the [installation recipe](recipes/installation.md) for the full sequence.

| After `factorykit setup` | Purpose |
|---|---|
| `plan`, `apply`, `readiness` | Generate a plan without changing the project, apply an accepted plan, then check whether dispatch is allowed. |
| `status` | Read the setup ledger, not the live dashboard. |
| `uninstall`, `remove` | Plan removal, then apply the accepted removal plan. |
| `upgrade`, `migrate` | Plan a version change, then apply the accepted upgrade plan. |
| `repair`, `rollback` | Recover an interrupted migration or restore the previous validated registration and configuration. |

### Run

| After `factorykit run` | Purpose |
|---|---|
| `tick`, `watch` | Run one live pass or repeat it at intervals. |
| `status` | Inspect work by stage, age, attempts and last event. |
| `approve`, `reject` | Record an operator decision on a request. |
| `retry` | Authorize another generation attempt for an issue. |
| `triage-confirm` | Confirm an opted-in issue marked `needs-human` for dispatch. |
| `override` | Skip optional stages for one issue's current work. |

See the [live driver recipe](recipes/live-driver.md) before running a pass.

### Shell completion

Use the line for your shell to complete `factorykit` command names,
including nested `setup` and `run` commands, in the current session.
For Zsh, initialize completion with `autoload -Uz compinit && compinit` first.

```sh
source <(factorykit completion bash)  # Bash
source <(factorykit completion zsh)   # Zsh
factorykit completion fish | source   # Fish
```

## Global options

Global options work before or after the command. For example,
`factorykit --repo /path/to/project status --json` prints the dashboard as JSON.

| Option | Purpose |
|---|---|
| `--repo PATH` | Select the [repository](#the-repository). |
| `--profile NAME`, `--state-dir PATH` | Select an operator profile or specify its state directory directly. |
| `--format text\|json`, `--json` | Select the output format. `--json` is shorthand for `--format json`. |
| `--no-color`, `-v`, `-q` | Disable color, increase verbosity or request quiet output. |

Flags override `FACTORYKIT_PROFILE`, `FACTORYKIT_STATE_DIR` and
`FACTORYKIT_FORMAT`, which override the `cli:` settings in `.factory-kit.yml`.
Selecting a profile by flag or environment variable ignores the manifest's
state directory. Defaults are profile `default`, the state directory
selected by the rules below and `text` output.

## State storage

Factory state is per operator profile, but a git checkout can own an
independent copy. Selection is deliberately conservative:

1. A per-file setup flag (`--state`, `--registrations` or `--intake-db`)
   wins for that file. `--state-dir`, `FACTORYKIT_STATE_DIR` and then
   `cli.state_dir` win for the state directory as a whole; no git ownership
   probe is needed for an explicit directory.
2. Without an explicit directory, an existing legacy profile store is used
   in place: `~/.hermes/factory-kit` for profile `default` and
   `~/.hermes/profiles/<name>/factory-kit` for a named profile. The legacy
   evidence is `registrations.json`, `setup-state.json`, `intake.db` or
   `run.lock`; an empty directory alone is not evidence.
3. A fresh git checkout has independent state under
   `$XDG_STATE_HOME/factory-kit/checkouts/<profile-key>/<id>` (or
   `~/.local/state/...` when `XDG_STATE_HOME` is unset or relative). The
   random `<id>` is recorded in a small binding file in the checkout's git
   common directory. Because worktrees share that common directory they
   share state; moving the checkout moves the binding with it; a clone has
   a different git directory and receives independent state.
4. Before that binding exists, read-only commands use only a deterministic
   unbound preview location. They may read a flow cache through memory, but
   they do not create the preview as a live store. `setup apply` publishes
   the binding only after the reviewed plan validates; `setup readiness`
   publishes it before recording the readiness ledger; `run tick` and
   `run watch` publish it before taking `run.lock` and pin the same
   directory for the driver. `init --local` publishes it after the
   read-only observation succeeds, but writes no durable store files.
   Status, serve, doctor, plan, uninstall, upgrade, rollback and operator
   queries never initialize it.

Storage is never migrated or deleted. A valid binding plus legacy evidence,
a corrupt or symlinked binding, a binding written for another XDG root,
durable files inside an unbound preview, or broken `.git` metadata is
ambiguous and fails closed with exit 3 in the unified CLI. Pass an explicit
`--state-dir` after choosing the owner.

Rollback is therefore non-destructive: legacy data remains where it always
was, and independent data remains under its `<id>` even if the binding is
removed or replaced. You can inspect or reuse either directory explicitly
with `--state-dir`; removing a binding does not delete or merge the data it
named, and a later first write claims a fresh independent identity rather
than silently adopting the old bytes.

## Exit codes

Every `factorykit` command (run as `factorykit` or `python3 -m
factory_kit`) exits with a code from one table. A script can branch on
the code alone; the `error:` and `hint:` lines on stderr say what
went wrong and how to fix it.

| Code | Name | Meaning |
|-----:|------|---------|
| 0 | ok | The command ran and the answer is yes. |
| 1 | no | The answer is no: refused, not ready, a guard failed. |
| 2 | usage | The command line is wrong: an unknown flag, a missing required flag, a bad flag value. argparse prints the usage. |
| 3 | input error | A value the user gave is bad: a missing or bad repository, a bad `FACTORYKIT_*` variable, a missing or invalid `.factory-kit.yml`, bad setup state. |
| 4 | unable | The command could not run to an answer: a tool or the network failed, or an unexpected exception (crash). |
| 130 | interrupted | Ctrl+C. |

`--help` and `--version` exit 0. The names are
`factory_kit.cli.exitcodes.ExitCode`.

On a Python older than 3.14, anything that imports `factory_kit` exits 2
before it reads the command line, `--help` and `--version` included, and
so do [the old entry points](#the-old-entry-points). The one line on
stderr names the Python it needs and the one it found.

## Errors on stderr

An exit of 3, 4 or 130 prints an `error:` line on stderr, and for 3
and 4 usually a `hint:` line. The failure itself prints nothing on
stdout, but `run watch` keeps the lines of the passes it finished
before the failure. A crash prints the
exception's type and message with the hint `re-run with -v for the
traceback`; with `-v` the traceback is printed too. Under `--format
json` the lines carry no color codes.

## The repository

`--repo` resolves as the flag, then `FACTORYKIT_REPO`, then the working
directory. Under `run`, `setup` and `guard`, a repository that does not
exist or is not a directory exits 3 before the command does anything:
no lock is taken, no state is written. The `error:` line names where
the value came from:

```text
✗ error: --repo /path/to/repo is not a directory
hint: pass --repo <the repository root>
```

`factorykit status` also exits 3 for such a repository, because it
cannot read the manifest there. `factorykit doctor` reports it as a
`manifest` warning and exits 1 only when another check fails.

## Per command

### `factorykit init --local`

`factorykit init --local` prepares a git checkout for local observation.
It first performs the same read-only observation as `factorykit status`.
For a checkout with no legacy or explicit state owner, it then publishes
the checkout-aware state binding and creates only the empty state
directory, so later read-only commands consistently reopen the same owner.
It does not write `.factory-kit.yml`, create `intake.db`, install hooks or
workflows, enable execution, create account artifacts or make a network
call. Existing explicit, manifest-selected and legacy state directories
are reused in place and are not written.

```text
$ factorykit init --local --repo /path/to/project
Local observation only; this command does not enable execution.
State directory: /home/you/.local/state/factory-kit/checkouts/default-…/…
Reopen the dashboard with: factorykit serve --repo /path/to/project
Stop the dashboard with Ctrl+C. Execution and hosted writes each require a separate explicit approval.
```

`--local` is required: it is the affirmative observation-only form. The
printed serve command includes `--profile` or `--state-dir` when either
was explicitly supplied through a flag or environment variable. With
`--format json`, the same answer is an object with `observation_only`,
`state_dir`, `state_owner`, `serve`, `stop`, `execution` and
`hosted_writes` fields. Initialization is not execution: starting the
live driver and every hosted write remain separate explicit operator
approvals. The command exits 3 when the repository is not a readable git
checkout or checkout state ownership is malformed or ambiguous, and it
fails closed instead of guessing.

### `factorykit run`

- 3: `--repo` is not a directory, or the repository has no valid
  `.factory-kit.yml` (`manifest-missing`, `manifest-invalid`,
  `manifest-unreadable`), or a cached `flow.extends` base is missing or
  changed. `run` launched without `--repo` from a directory that is
  not the repository stops this way.
- 4: the GitHub identity could not be read (`identity-unreadable`), or
  a crash.
- 1: every other refusal (`registration-not-enabled`,
  `identity-mismatch`, `missing-worker-profile`, `unsupported-harness`,
  `driver-already-running`), or an operator decision that was denied.
- 130: Ctrl+C, including between `run watch` passes.

### `factorykit setup`

- 3: `apply`, `readiness`, `remove`, `migrate`, `repair` and `rollback`
  write to the repository or the setup state, so they never take the
  repository from the working directory. Without `--repo` or
  `FACTORYKIT_REPO` they exit 3 before anything runs:

  ```text
  ✗ error: factorykit setup repair needs the repository
  hint: pass --repo <the repository root> or set FACTORYKIT_REPO
  ```

  A `--repo` that is not a directory exits 3 for every setup command
  that reads it (`status` reads it only when it was given). The cores
  also exit 3 for an unreadable plan file, an invalid manifest or bad
  setup state.
- 1: the plan is not appliable, readiness is not ready, an accepted plan
  was refused.
- 4: inspection failed or readings could not be read, or a crash.
- 130: Ctrl+C.

### `factorykit guard`

The test guard's own exit code passes through unchanged:

- 0: passed, or failed with an authorized override.
- 1: findings and no override.
- 2: a usage error, including the `--pr` co-flags.
- 3: the base revision has no valid `.factory-kit.yml`, or `--repo` is
  not a directory.
- 4: a git command failed (for example, the working directory is not a
  git repository and no `--repo` was given), or a crash.
- 130: Ctrl+C. The working directory is restored.

### `factorykit serve`

`factorykit serve` runs the flow dashboard as a small web
page. It pairs the same entirely local observation as `factorykit
status` — durable state, the manifest, read-only git probes — with a
shallow redacted ledger of the selected repository's head, commits,
changes, diff totals and worktrees, plus a task board. By default it
makes no remote call and builds no driver.

For a registered, ready project, `factorykit serve --interactive` starts
a separate server with a fresh access code. **Anyone with this code can
act as your verified GitHub operator.** Keep it private. Select **Chat &
controls** on a task. Opening, refreshing and submitting to the thread
use the live driver and GitHub credential, without running a tick or
recovery. The manifest must authorize execution for that login.

The thread refreshes every 15 seconds. **Queued** means the worker has
not taken the note; a worker without mailbox support may never take it.
Notes cannot approve work. Completed tasks accept explicit follow-up
notes only; these do not restart execution. Confirm pause, resume,
cancel or retry separately. Retry authorizes a new generation. If a
worker's exit cannot be confirmed, the task is quarantined instead.
After a connection loss check history and resubmit the same request
if needed. Reopen a changed task to target its new attempt.

```text
$ factorykit serve
http://127.0.0.1:51234/
Access code file: /tmp/factorykit-xxxxxxxx.txt
Stop with Ctrl+C; re-run this command to reopen.
```

Usage:

- The server binds `127.0.0.1` only — there is no host option and it
  never listens on a network interface. `--port N` picks the port; the
  default `--port 0` picks a free one and is what you should use: some
  explicit ports (6000, 6665–6669 and others) are blocked by browsers
  even on loopback, so a fixed port can refuse to display the page.
  A port already in use exits 4 with the hint to pass `--port 0`.
- Each new server mints a fresh random access code and writes it to the
  file whose path is printed (mode 0600, your temporary directory). Open
  the printed URL, open the access code file and paste its contents into
  the form; the page keeps it in memory only and never submits the form
  itself. The code never appears in a URL.
- With the default `--port 0`, one dashboard at a time serves a given
  `(repository, state directory)` pair. The owner keeps an exclusive
  private lock in `$XDG_CACHE_HOME/factory-kit/dashboard` (or
  `~/.cache/factory-kit/dashboard`) and publishes only its port and
  access-code-file path there — never the access code. A second default
  `serve` for the same pair prints the same URL and path, says it is
  already running and exits 0; it does not read or print the code.
  Stopping the owner truncates that publication, and a later serve opens
  a fresh server and fresh code. A stale unlocked lock file is never
  trusted as a live server. A nonzero `--port` keeps fixed-port semantics
  and does not join the singleton.
- The browser page has a manual Refresh button near the top; nothing is
  polled or pushed. It shows a shallow git ledger before the stage
  counts: current/unborn/detached head state, recent commit subjects,
  changed paths, numstat totals with their diff scope, and linked
  worktree basenames. It then shows the count of work per stage, how
  many works are stuck, and loading/empty/failure states. A rejected
  access code (401) drops back to the form — paste the right one. A
  temporarily unavailable status (the observation failed or the server
  restarted) keeps the code and offers a Retry button that reloads with
  it. Git and tasks refresh independently after status loads. If tasks
  are unavailable, the board labels any retained rows as the last
  successful result. A 401 clears all three sections.
- Below the counts, each task shows its stage, harness, heartbeat
  freshness, blocker when applicable and up to six recent activities.
  Worktree links focus a state-relative path. Hosted checks links open
  GitHub only when followed.

Trust boundaries:

- Every response is `Cache-Control: no-store` with a
  `default-src 'self'; form-action 'none'; frame-ancestors 'none'`
  content security policy;
  no CORS headers are emitted.
- A request whose `Host` is not exactly this server's own
  `127.0.0.1:<port>` is refused, as is a cross-site `Origin` or
  `Sec-Fetch-Site`. The only non-GET route is the interactive
  `POST /api/v1/thread`, which requires the bearer, same-origin
  `Origin`, JSON and the CSRF value from authenticated `GET /api/v1/thread`.
  Both thread routes require the opaque task reference from the board.
- The API endpoints, `GET /api/v1/status`, `GET /api/v1/tasks` and
  `GET /api/v1/git`,
  require exactly one `Authorization: Bearer <code>` header. Status
  answers only counts: `{"version": 1, "stages": [{"stage": ...,
  "count": ...}], "stuck": n}`. No work item, field or reason ever
  crosses that endpoint. Tasks returns redacted rows and hosted
  freshness, not transcripts or credentials. Git answers the version-1 local snapshot `{"version": 1,
  "head": ..., "commits": ..., "changes": ..., "diff": ..., "worktrees":
  ...}`: short object ids, redacted and control-escaped commit subjects,
  paths, branches and worktree basenames. Submodule changes are ignored,
  and untracked paths appear in `changes` but are excluded from the
  numstat totals. The answer contains no absolute worktree path or file
  content; each section is independently `null`
  when unavailable rather than pretending to be empty. The git probes are
  read-only, disable hooks, external diff/filter execution and terminal
  credential prompts, strip inherited `GIT_*` repository overrides, and
  make no remote request.

Stop the owning process with Ctrl+C (or SIGTERM); the exit code is 130,
the access code file is deleted and the singleton publication is
truncated. Reopen with the same `factorykit serve` command. If a second
process starts while the owner is still publishing its endpoint, it fails
closed with exit 4 rather than guessing. Exit codes otherwise follow the
table: 3 for the manifest problems of `factorykit status`, 1 for a local
observation refusal, 4 when the port cannot be bound or the private
singleton cache is unsafe.

## The old entry points

`python3 -m factory_kit.run`, `python3 -m factory_kit.setup` and
`python3 -m factory_kit.verification.testguard` keep their own exit
codes. In particular, every driver refusal under `python3 -m
factory_kit.run` exits 1.
