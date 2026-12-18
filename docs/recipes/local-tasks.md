# Recipe: run a local task under lane supervision

Use this recipe for a one-off local task in a Git checkout without a
GitHub issue, live repository registration, or a running service. The
dedicated CLI supervises one bounded fixture worker through the shared
durable main lane.

The fixture is not a task runner. It treats the description as inert
bytes, records only its digest and working directory, emits heartbeats,
and writes one exit receipt. It never executes shell commands or control
directives from the description.

## Safety boundary

A local task:

- gets one durable implementation attempt and one stable detached Git
  worktree;
- uses the shared `intake.db`, so the live driver cannot overlap it;
- never enters review, approval, merge, preview or publication;
- keeps the lane when process termination is uncertain, and quarantines
  the task rather than risking overlapping authority;
- can be cancelled cooperatively, but is never signalled by a bare PID.

When `.factory-kit.yml` exists, `submit` and `tick --execute` refuse
unless `authorization.execution_opt_in: true`. They also refuse declared
pre-implementation gates and an enabled plan stage rather than bypassing
them, and they enforce the manifest's execution limits and digest
binding. Plain `tick` reconciliation and `cancel` do not launch anything,
so they remain available if the manifest is later disabled or unreadable.
In a plain Git checkout, `submit` only queues work. Only `tick --execute`
authorizes a launch.

## Command shape

```bash
python3 -m factory_kit.run.local submit \
  --repo /path/to/checkout --id TASK-ID --description TEXT \
  [--state-dir PATH]
python3 -m factory_kit.run.local tick \
  --repo /path/to/checkout [--state-dir PATH]
python3 -m factory_kit.run.local tick \
  --repo /path/to/checkout --execute [--state-dir PATH]
python3 -m factory_kit.run.local cancel \
  --repo /path/to/checkout --id TASK-ID [--state-dir PATH]
```

`--state-dir` selects the same checkout-aware state directory as the
other CLIs. Omit it to use the fixture's own checkout resolution —
which is *not* the normal profile/default resolution: the local CLI
never discovers, computes or even inspects the legacy per-profile
Hermes location, and it requires a real Git checkout. If you have local
tasks recorded in a legacy profile state directory from before this
split, pass that directory explicitly with `--state-dir` to keep
supervising them. The CLI prints one JSON object. Exit 1 is a refusal
or conflict; exit 0 means the command reached a durable answer.

## Submit

```bash
python3 -m factory_kit.run.local submit \
  --repo "$REPO" --id spike-1 \
  --description "Inspect the flaky parser test and summarize the cause."
```

The public id is hashed together with the local repository identity,
producing a stable `local:…` task key (`factory_kit/execution/local.py:35-43`,
`factory_kit/run/local.py:141-142`). For binding-owned independent checkout
state, that identity is `checkout:<binding id>` rather than the checkout's
filesystem path (`factory_kit/run/local.py:919-923`). The fixture shares
the one independent checkout binding with the live driver rather than
publishing a split marker of its own, so the checkout keeps a single
`intake.db` and `run.lock` and the lane, termination and cancellation rows
never fork into two stores. Because the binding is shared, a checkout that
also has pre-existing legacy state is exactly the live ambiguity case:
resolution refuses, and only an explicit `--state-dir` pointing at that
legacy state keeps supervising its tasks. The binding names the stable
state leaf, so renaming the
checkout does not split existing rows. Linked worktrees share that common
directory and binding, so they reuse the same task key; clones have their
own common directory and independent binding, so the same public id is a
distinct task (`factory_kit/config/paths.py:260-263`,
`factory_kit/config/paths.py:271`, `factory_kit/config/paths.py:310`).
When state comes from an explicit `--state-dir` or the legacy profile
location, the identity remains the canonical Git common path rather than
the state directory alone (`factory_kit/run/local.py:918-923`). Repeating
the same id with the same description returns `"outcome": "existing"`.
Repeating it with different content returns `"outcome": "conflict"`;
choose a new id rather than mutating a task in place.

The description is stored once as bytes under the local state directory.
The input file is written before the SQL commit, but the filesystem and
database writes are not one atomic operation; the durable digest is
checked before every launch. The input is not a shell script and is not
written to event log details.

## Tick and execute

A plain tick reconciles existing work but does not start new work:

```bash
python3 -m factory_kit.run.local tick --repo "$REPO"
```

A waiting task reports `"reason": "execute-not-requested"` and
`"outcome": "ready"`. Launching requires the explicit full flag:

```bash
python3 -m factory_kit.run.local tick --repo "$REPO" --execute
```

The first `--execute` tick claims the main lane, validates or creates the
stable detached worktree at `HEAD`, durably claims attempt `…-a01`,
persists the session handle, and only then spawns the fixed fixture
process with an empty environment. Later ticks are restart-safe:
they reconcile the persisted handle, lock, heartbeat and receipt instead
of launching another process.

Use repeated ticks until a settlement appears:

```bash
python3 -m factory_kit.run.local tick --repo "$REPO"
```

A zero fixture exit settles the work as `completed` with queue state
`done`. A nonzero exit settles it as `failed`, parks the work, and still
does not publish or mark it reviewed. There is no automatic retry.

## Cancel

```bash
python3 -m factory_kit.run.local cancel --repo "$REPO" --id spike-1
```

Cancellation first writes the durable fence. If no attempt was ever
claimed, cancellation is confirmed immediately. For a live attempt the
supervisor writes a cooperative cancellation marker and waits briefly for
the worker lock to be released with a valid receipt. A valid natural-exit
receipt after the fence also proves that the process cannot overlap
replacement work, so it is accepted as a confirmed cancellation.

If the worker disappears without a valid receipt, the session handle or
lock is unreadable, a heartbeat goes stale, settlement is rejected, or
cancellation cannot be confirmed, the task is fenced and resolved as
`quarantined`. The main lane deliberately remains occupied by that task,
and later ticks report the same quarantine. Do not manually delete state
or reuse the lane: uncertainty is the safety mechanism that prevents
overlapping work.

## State layout

```text
STATE/
  intake.db                         shared durable rows
  local/
    inputs/<task-key>               submitted input bytes
    sessions/<attempt>/             handle, lock, heartbeats, receipt
    workspaces/<work-key>/<task>/   stable detached Git worktree
```

The session directory is outside the task worktree. The worker receives
input through its standard input file descriptor and writes only protocol
files in the session directory.
