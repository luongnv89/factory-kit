# §8.4/GATE-E04 additional-harness admission assessment — issue #32 (task 5.1)

**Version:** 1.0.0 · **Recorded:** 2026-10-05 · **Status:** complete —
disposition `admission-deferred`

The versioned assessment task 5.1 owes before any F13 adapter work:
whether *one additional documented harness* has enough demand and
maintainable compatibility to justify expansion. The executable gate
is `tools/probes/harness_admission.py`; the recorded run is
`docs/adapters/admission-assessment-2026-10-05.json`; the operator
record this feeds is
[docs/decisions/f13-admission.md](../decisions/f13-admission.md). The
single candidate under assessment is declared in
`tests/fixtures/adapters/candidate-codex-cli.json`.

> **2026-12-18 supplement:** [Standalone Pi 1.9.0](#standalone-pi-190)
> is a separate assessment-only candidate reading for issue #220. It
> does not alter the October 2026 codex-cli history above, admit Pi,
> or make any Pi version supported.

**What this evidence is.** A read-only audit over the committed
recorded runs — the task-4.6 usefulness evaluation
(`pilot-evaluation-2026-10-05.json`), the scripted ten-issue
two-project dogfood cohort (`dogfood-comparison-2026-10-05.json`), the
scripted external-pilot study (`external-study-2026-10-05.json`), the
§8.2 fault matrix, the host readiness archive
(`readiness-2026-10-05.json`), the boundary map's no-go list, the
tested-recipe selection and the v1.1 release-gate ledger. Every
capability state is *derived* from those sources; the candidate
fixture's own claims are cross-checked and an over-claim is an
instrumentation breach.

**What it is not.** Not an admission — `admission-deferred` is the
honest outcome of the recorded evidence, and even
`admission-ready-for-owner` would execute nothing without the owner's
explicit act (§8.4). Not a capability probe run — no adapter code was
executed (`adapter_execution: none`, audited). Not a new measurement —
no study re-runs and no fixture verdict is promoted to a live-target
claim.

## A1 — pilot gate (the evidence the assessment cites)

| Requirement | Recorded | State |
|---|---|---|
| Ten-issue/two-project sequential dogfood complete | `cohort-run-complete`; project-a then project-b sequential; one-active-task 22/22 clean; 10/10 denominator | **passed** |
| Three external install/repeat-use measurements | `external-pilot-run-complete`; `onboarding_completed_60d` 3/4, `independent_setup_2_in_45min` 2/4, `repeat_use_2x4wk_90d` 1/2 | **passed** (measurements recorded — verdicts are data) |
| Operator-effort baseline + setup/maintenance cost | cohort median 16.0 vs baseline 23.0 min; overhead 75 min → 7.5 amortized; **total 23.5 ≥ 23.0** | **passed** |
| Actual continue/narrow/stop decision | **narrow-consolidate**, *pending owner confirmation* — a narrow outcome never authorizes §8.4 expansion | **blocked** |
| Repeated-use evidence favorable | repeat-use **fail** (1 < 2) — missing repeated-use evidence | **blocked** |

## A2 — exactly one candidate, documented

The candidate under assessment is **`codex-cli 0.160.0`** through
`hermes codex-runtime` — the only migration path the boundary map
documents; every other external CLI worker lane is a recorded no-go.
Provenance is pinned to the readiness archive: binary present on the
selected host (`codex-cli 0.160.0`), model provider `openai-codex` via
Hermes pooled OAuth, IDD skills bundle `v0.23.1-2-gd6a908f`.

| Requirement | Recorded | State |
|---|---|---|
| Exactly one candidate with provenance | 1 candidate, host/model/skill pinned | **passed** |
| Documented demand | **insufficient** — the only recorded alternate-runtime request (`denied-wl`, class `runtime-mirror`) was denied as unsupported; 0 cohort issues failed for want of a second harness; repeat-use failed | **blocked** |
| Incremental maintenance cost documented | surfaces enumerated (version tracking, fault-suite reruns, credential review, support row); effort bound ≤3 dev-days; measured context cited | **passed** |
| Capability/authority matrix complete + honest | all 6 required rows present; `resume_steering`/`live_steering` marked optional, never presumed; claims match derived states | **passed** |

### Capability/authority matrix — derived, not claimed

| Capability | Derived state | Evidence |
|---|---|---|
| readiness/auth | `conditional` | binary + version pinned; pooled `openai-codex` auth exists for the *model* lane — worker-lane readiness never probed |
| start | `unproven` | kanban create/claim/dispatch proven for the profile worker only |
| liveness | `unproven` | heartbeat/runs/tail/watch proven for the profile worker only |
| structured results | `unproven` | kanban complete/block/request-review + attach proven for the profile worker only |
| independent role sessions | `unproven` | separate implement/review profiles exist on the selected lane only |
| cancellation incl. descendants | `unproven` | block+reclaim generation fencing proven for the profile worker only |
| resume / live steering | `optional` | Should-tier capability, never presumed |

## A3 — compatibility probes

| Probe | Derived | Actionable evidence |
|---|---|---|
| Current-generation authorization | `unproven` | pooled OAuth authorizes the model lane; no worker-lane authorization for a codex-runtime lane is on record |
| Credential separation | `unproven` | `GH_CONFIG_DIR`/`GH_TOKEN` profile scoping is documented for kanban lanes; candidate worker credentials never separated or fenced |
| Supported Hermes lifecycle integration | **`no-go`** | boundary map: external CLI worker lanes are *not a paved path*; only `hermes codex-runtime` migration is documented and it has never been exercised against the kanban contract — a second scheduler stays forbidden |
| Preview/human-approved merge endpoint compatibility | `unproven` | the endpoint was exercised only through the selected lane, which itself carries open live blockers (`base-unprotected`, `telegram-adapter-live`, `vercel-linkage`, `kanban-live-write`) |

Unsupported primitives, isolation or cancellation capability reject
admission — that is exactly what `no-go`/`unproven` rows do here.

## A4 — operator adoption record

No adoption is recorded. The
[decision record](../decisions/f13-admission.md) carries the explicit
fields — adopted candidate/version: none; support/trust recipe: none;
bounded test scope: none; cost/capacity: documented-not-justified;
acceptance gates: the re-entry list. **No decision or a rejected
decision keeps task 5.2 deferred with no adapter code execution** —
`adapter_execution: none` is an audited field, and no
`factory_kit/adapters/` path exists.

## A5 — scope lock

One active task/project at a time, zero additional adapters admitted
(at most one is ever in scope), the selected preview provider only, no
dates promised, no broader harness/provider abstraction — emitted as
the `scope` block and audited against the tree.

## Recorded disposition

**`admission-deferred`** — 8 of 15 gate rows non-passed, every one
named in `deferred_reasons` (denominator-preserving). The deferred
outcome is a first-class result: the assessment completed, the
evidence does not justify F13, and nothing is admitted. Re-entry
conditions are enumerated in the decision record; a rerun after the
evidence moves re-judges the same gates deterministically.

## Aggregation audits

`gate_denominator`, `source_coverage`, `deferred_reason_coverage`,
`no_admission_on_gated`, `candidate_singleton`, `matrix_honesty`,
`no_adapter_execution`, `aggregate_only`, `secret_scan` — all clean on
the recorded run (`breaches: []`, verdict `assessment-complete`). The
audits are the replayable contract:
`tests/benchmarks/test_harness_admission.py` mutates the extracted
evidence to prove fabricated admissions, over-claimed capabilities,
dropped deferred reasons and asserted adapter execution each surface
as breaches — never an admissible verdict.

## Reproduce

```bash
python3 tools/probes/harness_admission.py --write \
    docs/adapters/admission-assessment-$(date +%F).json
python3 tools/probes/harness_admission.py --fixture \
    docs/adapters/admission-assessment-2026-10-05.json   # re-judge
python3 -m unittest tests.benchmarks.test_harness_admission -v
```

Exit codes: `0` assessment-complete, `1`
assessment-instrumentation-failed, `2` usage, `4` cannot-complete
(source archive or candidate fixture unreadable / wrong kind).

## Standalone Pi 1.9.0

**Assessment only — issue #220, recorded 2026-12-18.** This supplement
evaluates the standalone `pi` executable as a candidate input record
(`tests/fixtures/adapters/candidate-pi.json`). It is distinct from the
October codex-cli/Hermes history above: **no Pi version is supported,
no production adapter exists or is registered, task 5.2 remains disabled pending an explicit owner
act, and Codex assessment/adoption stays deferred.** The reading is a
fail-closed assessment, not a delivery claim.

### Host observation and boundary

Sanitized host verification on Linux x86_64 observed `pi --version`
as `1.9.0`, matching the managed `@earendil-works/pi-coding-agent`
`package.json:2-3,96` (`1.9.0`, Node `>=22.19.0`); `node --version`
was `v22.23.4` and Python was `3.14.9`. With an unwritable `HOME`,
`pi --help` failed with `EACCES` while creating `.pi/agent` for its
trust lock, so any future experiment needs a writable isolated state
directory. No task, provider/model pin, authentication pin, skill pin,
or factory session was exercised; the only Pi evidence beyond the
binary/version check is static bundled documentation.

The bundled CLI contract documents print/json/rpc modes,
`--session-dir`, `--no-session`, `--no-tools` and `--no-extensions`
(`docs/cli.md:43-50,98-102,129,200` in the bundled package). Its RPC
documentation warns that a prompt being accepted is not completion, a
handled command may start no agent turn, `agent_end` is not terminal,
and `agent_settled` is not a factory `WorkerResult`
(`rpc.md:58-71`). EOF/SIGTERM is described as orderly shutdown
(`rpc.md:91-95`). `steer` queues during a run after the current
turn’s tools before the next LLM call, while `abort` waits for idle;
`get_state` and `get_session_stats` are also RPC commands
(`rpc-commands.md:46-48,94,155,526`). Pi documents no built-in sandbox
(`security.md:16,99`).

### Seam-by-seam reading

| Required/optional seam | Reading |
|---|---|
| readiness/auth | **unproven** — binary/version are observed, but provider, model, credential and current-generation authorization pins are absent; missing-auth fail-closed behavior is required and untested |
| start | **unproven** — print/json/rpc prompt acceptance is not completion, and no `DispatchContext` → `SessionHandle` proof exists for `factory_kit/execution/harness.py:44-145` |
| liveness | **unproven** — RPC state/stats are not attempt-bound heartbeat evidence; counts must stay `None` when unknown rather than zero-filled |
| structured results | **unproven** — `agent_end`/`agent_settled` do not map to the `WorkerResult` contract in `factory_kit/execution/worker.py:102-137` |
| independent role sessions | **unproven** — implementation, review and plan roles (`worker.py:38-81`) require distinct sessions; Pi session-dir reuse, restart and role isolation are undemonstrated |
| cancellation incl. descendants | **unproven** — orderly EOF/SIGTERM is only top-process evidence and `abort` waiting for idle is not descendant cancellation; termination stays `uncertain` until descendants are fenced and exit accounting is proved |
| resume steering (optional) | **optional/unproven** — session-dir/no-session primitives exist, but restart versus live reattach is not established; never presumed |
| live steering (optional) | **optional/unproven** — `steer` queues during a run after the current turn’s tools before the next LLM call, but there is no registered `LiveMessaging` capability or supported messaging claim |
| workspace binding/cleanup | **unproven** — Pi has no evidence against the symlink/inode/head binding and clean-worktree fences in `factory_kit/execution/workspace.py:100,207` |
| recovery vs restart | **unproven** — no distinction is proven between reattaching a live session and starting a new generation; stale-generation fencing is therefore unresolved |
| endpoint/human gates | **unproven** — Pi has never driven the preview, human-approved merge, endpoint or approval gates |
| publish credentials / Hermes / Telegram | **unproven and unauthorized** — no publish credential, Hermes transport, Telegram or second-scheduler path may be introduced |
| runtime registration | **absent** — `factory_kit/run/cli.py:385-388` registers only `hermes-kanban`; there is no Pi adapter or registration |
| result lookup (optional) | **not bound** — no persisted `ResultLookup.result_for(attempt_id)` evidence exists; this is distinct from live recovery |
| triage (optional) | **not bound** — neither `triage_session` nor `cancel_triage` is implemented or evidenced |

### Assessment outcome

The candidate singleton is fully named as `pi 1.9.0`, but its
provenance is incomplete because model and skill pins have `source:
null`; the single-candidate gate is therefore **blocked**. Demand has
zero Pi-specific measurements or favorable signals. The maintenance
record enumerates version tracking, isolation/credential review,
lifecycle/fault tests and recipe upkeep; setup minutes are unknown and
the copied ≤3-developer-day cap remains explicitly ungrounded because
hooks are unproven. Historical context stands: amortized maintenance
already lifts total burden to 23.5 vs 23.0 min/issue.

All six required capability rows are **unproven**; both steering rows
remain optional. Authorization, credential separation and endpoint
compatibility probes are **unproven**. Hermes lifecycle integration is
**no-go** for the standalone path: it is outside the documented Hermes
boundary, the legacy external CLI lane has no supported replacement
proven, and a second scheduler remains forbidden. The assessment
therefore ends explicitly as `assessment-complete` /
`admission-deferred`; the paired precondition check is `precondition:
unmet`, `authorization: blocked`, with `adapter_execution: none` and no
support implication.

### Static inspection and outstanding proof

On 2026-12-18 we inspected the installed `@earendil-works/pi-coding-agent`
package (`package.json`: `1.9.0`) and its bundled `docs/rpc.md` and
`docs/rpc-commands.md`. This particular check was static inspection, not a session or a
model call. Against `factory_kit/execution/harness.py`, a documented RPC
operation does not supply a registered capability:

| Contract | Protocol evidence | Missing proof |
|---|---|---|
| Start and heartbeat | `prompt` can be handled without starting a run; `get_state` reports session state. | Bind a running attempt to its workspace and detect a stale worker. |
| Collect and results | `agent_end` can precede retries; `agent_settled` ends automatic continuation. | Validate a structured `WorkerResult` and retrieve it by attempt ID. Settlement alone is not success. |
| Restart | `switch_session` selects a session. | Recover the same attempt without replay or duplicate work. |
| Cancellation and cleanup | `abort` requests cancellation. | Confirm termination and clean up only the owned workspace. |
| Live messaging | `steer` and `follow_up` are protocol commands. | No registered delivery to a bound handle. Live messaging is unsupported in factory-kit. |
| Missing authentication | No real credential test was run. | Fail closed without leaking credentials or falling back to operator authority. |

No Pi capabilities, including triage, are registered. After
[admission](../decisions/f13-admission.md) and only within the approved
scope, demonstrate a local task in an isolated worktree without Hermes,
Telegram or publish rights. Test the lifecycle, result, restart,
cancellation and missing-auth cases above before claiming support.

### Owner and re-entry requirements

Per `docs/adapters/adapter-precondition.md`, re-opening requires every
one of: owner-confirmed `continue`; live repeat-use evidence or an
owner-accepted adjusted target; at least two favorable measured demand
signals for this lane; row-by-row proof of the capability/authority
matrix on the Pi lane; a demonstrated supported lifecycle integration
(or documented supported primitive replacing it); explicit operator
adoption in `docs/decisions/f13-admission.md` naming the assessed
candidate/version plus support/trust recipe, bounded test scope,
cost/capacity and acceptance gates; and a grounded estimate within the
≤3-developer-day bound. One active task per project, historical
metrics, and the distinction between bundled documentation and proof
must be preserved. A missing or rejected decision, wrong candidate,
unproven hook, ungrounded/out-of-bound estimate, or adapter code before
authorization fails closed.

### Paired reproduction (scratch outputs only)

These commands override the historical defaults and write only to a
scratch directory; do not commit the generated JSON:

```bash
scratch=$(mktemp -d ./.pi-assessment.XXXXXX) || exit 1
python3 tools/probes/harness_admission.py \
  --candidate tests/fixtures/adapters/candidate-pi.json \
  --write "$scratch/pi-assessment.json"
python3 tools/probes/adapter_precondition.py \
  --candidate tests/fixtures/adapters/candidate-pi.json \
  --assessment "$scratch/pi-assessment.json" \
  --write "$scratch/pi-precondition.json"
```

## Experimental offline lab (Pi 1.9.0)

The [owner decision](../decisions/f13-admission.md) permits evaluation only. The unregistered lab in
`tools/experimental/pi_worker.py` and `tools/experimental/pi_local.py`
is not an admitted adapter. Its presence does not authorize live execution,
production credentials, paid providers, deployment or a second scheduler.
The production precondition remains unmet and authorization blocked.

`tests/execution/test_pi_worker.py` uses `tests/fixtures/adapters/fake_pi.py`
for a fixed offline task (`local:pi` / `pi-smoke`) in an empty, remote-free
Git repository. The prompt is `Return exactly {"verdict":"completed"} as JSON.`
It carries no issue text or private content.

The real lane is designed for an operator-provisioned sterile offline
runtime directory — never a home, system or host-root tree — with only
the allowlisted top-level directories `bin`, `lib`, `lib64`, `pi` and
`usr` as needed. The required exact layout is `bin/node`,
`pi/dist/bundle/cli.js` and a `pi/package.json` object naming
`@earendil-works/pi-coding-agent` at exactly `1.9.0`. The scan rejects
unexpected entries, symlinked or special files, hardlinks, setuid/setgid
files and group/other-writable content, but this does **not** certify
that arbitrary runtime content is safe: the operator-provisioned tree is
the trust boundary. The lab copies only that allowlisted tree without
following symlinks, revalidates the private copy, and mounts no host
proc/sys/dev or credentials.

Launch is possible only through the explicit command `python3 -m
tools.experimental.pi_local --experimental-pi --runtime-root ...`; there
is no fixture fallback and no generic command runner. Linux `unshare`
user/network/mount/PID/IPC/UTS namespaces with `--map-current-user`,
`--fork` and `--kill-child=KILL` are required, with `--` separating the
fixed Node command from unshare options. Each attempt receives a fresh
random `/state-*/home` and `/state-*/tmp`, `PATH=/bin` and `PI_OFFLINE=1`
(the last is not a sandbox). Wall time and combined stdout/stderr are
bounded; descendants are fenced before collection or cleanup. Restart
means a higher generation with fresh session/attempt IDs, a fresh
process and fresh state; stale generations/handles are rejected, and
uncertain termination quarantines the lab, preventing restart and
cleanup. If isolation, version, manifest, ownership or path validation
fails, the lane refuses rather than degrading.

**Current evidence and limitation:** only deterministic unittest fake
processes have exercised argument/environment validation, output-shape
refusals, known missing-auth classification, bounds, cancellation,
stale handles, restart state and workspace cleanup. Missing-auth
evidence is fake-only. **No real Pi smoke was run**: namespace creation
is denied on this host, no provider/model authentication or skill pin
exists, and the expected real offline outcome is the missing-auth path,
not capability proof. `PI_OFFLINE` does not disable networking by
itself; the network namespace is the isolation boundary. Result lookup,
recovery, triage and messaging remain unbound. Pi stays unsupported and
production admission remains deferred pending every owner/re-entry
requirement above.
