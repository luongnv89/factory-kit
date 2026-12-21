# Harness capability matrix

**Status:** assessment reference only. The supported runtimes are
`hermes-kanban` and, since #248, `vibe` (`factory_kit/run/cli.py`); no
other row here is a supported harness. Issue #220 remains open; the owner permits
*evaluation only*, and no additional provider is admitted. Nothing in
this document authorizes live execution, production credentials, paid
providers, deployment or a second scheduler.

Every row distinguishes three evidence tiers:

- **assessed** — derived from a recorded, committed assessment artifact
  in this repository.
- **candidate interface** — a documented upstream interface that *could*
  in principle satisfy a seam; never exercised against the factory-kit
  worker contract.
- **unverified/unsupported** — no evidence exists; the seam must be
  treated as absent.

## Matrix

| Harness | Status | Boundary | Invocation | Auth | Recovery | Cancellation | Messaging |
|---|---|---|---|---|---|---|---|
| Pi 1.9.0 (offline lab) | evaluation only, unregistered (`tools/experimental/pi_worker.py`, `tools/experimental/pi_local.py`) | local; Linux user/network/mount/PID/IPC/UTS namespaces are the isolation boundary | `python3 -m tools.experimental.pi_local --experimental-pi --runtime-root ...` only; fixed Node command, `PATH=/bin`, `PI_OFFLINE=1` (not a sandbox) | unproven — no provider/model/credential pin; missing-auth evidence is fake-only | **unbound** — restart means a higher generation with fresh session/attempt IDs; stale generations are rejected; no live reattach | descendants fenced before collection/cleanup; uncertain termination quarantines the lab, preventing restart and cleanup; `abort` waits for idle and is not descendant cancellation | **unbound** — upstream `steer`/`follow_up` RPC commands are a candidate interface only; factory-kit registers no live messaging |
| Claude Code | unverified/unsupported — never assessed | local CLI process | `claude` CLI with print mode (`-p`) and structured output documented upstream — candidate interface | unverified — Anthropic API key or subscription OAuth documented upstream; no factory-lane credential separation evidence | unverified — upstream documents `--continue`/`--resume` session selection as a candidate interface; reattach-vs-restart distinction unproven | unverified — no documented descendant cancellation guarantee against the factory termination contract | unverified — upstream stream-json input is a candidate interface only |
| Mistral Vibe | supported runtime `vibe` (#248, `factory_kit/execution/vibe.py`); owner dogfood run only | local CLI process | headless `vibe --prompt-file … --output text --output-dir …`, one bounded subprocess per attempt in the owned worktree; Vibe CLI ≥ 3.2.0 | Vibe's own configuration (`~/.vibe/config.toml` and keyring); readiness records the model as vibe-resolved, not verified | the attempt result is persisted for re-read after a driver restart (#250); no live reattach | SIGTERM, then SIGKILL, of the worker process | unverified — no live messaging port |
| Devin (Cloud API) | unverified/unsupported — never assessed | **remote** — sessions are created and driven through the hosted API, not a local process; this is the boundary `HarnessRegistration.remote` exists to fence | remote API session creation/polling documented upstream — candidate interface; distinct from the local Devin CLI | unverified — service-token auth documented upstream; no credential-separation evidence for a factory lane | unverified — remote sessions persist server-side, but reattach-without-replay against a bound attempt is unproven | unverified — no descendant-fencing evidence | unverified — upstream session messaging is a candidate interface only |
| Devin CLI | unverified/unsupported — never assessed | local CLI process; distinct product surface from the Cloud API row above | `devin` CLI documented in its bundled upstream docs — candidate interface | unverified | unverified | unverified | unverified |
| OpenCode | unverified/unsupported — never assessed | local CLI process | `opencode` non-interactive run documented upstream — candidate interface | unverified — provider keys documented upstream; no lane evidence | unverified | unverified | unverified |
| Codex CLI | **deferred** — `admission-deferred` per the recorded GATE-E04 assessment | local CLI process via the documented `hermes codex-runtime` migration path only; never exercised against the kanban contract | deferred until available — no invocation may be claimed | unproven — pooled `openai-codex` OAuth authorizes the model lane only | unproven | unproven | unproven |

## Evidence and citations

- **Pi 1.9.0**: the seam-by-seam reading, host observation, offline-lab
  contract and its stated limitations are recorded in
  [admission-assessment.md](admission-assessment.md) (§ Standalone Pi
  1.9.0 and § Experimental offline lab). Upstream interface facts there
  cite the bundled package documentation of the managed
  `@earendil-works/pi-coding-agent` `1.9.0` install (`docs/cli.md`,
  `docs/rpc.md`, `docs/rpc-commands.md`, `docs/security.md` inside the
  package). Test evidence is fake-only:
  `tests/execution/test_pi_worker.py` with
  `tests/fixtures/adapters/fake_pi.py`.
- **Codex CLI**: [admission-assessment.md](admission-assessment.md) and
  [adapter-precondition.md](adapter-precondition.md) record
  `admission-deferred` / `precondition: unmet` /
  `authorization: blocked`; re-entry requirements are enumerated there.
- **Claude Code**: upstream product documentation at
  `https://docs.anthropic.com/en/docs/claude-code` — candidate interface
  only; no seam is verified against the factory-kit contract.
- **Mistral Vibe**: upstream documentation at
  `https://github.com/mistralai/mistral-vibe` — candidate interface only.
- **Devin**: upstream documentation at `https://docs.devin.ai` (Cloud
  API sessions) — candidate interface only. The Devin CLI is a separate
  local surface and must not be conflated with remote API sessions: the
  API row is the one carrying the **remote** boundary.
- **OpenCode**: upstream documentation at `https://opencode.ai/docs` —
  candidate interface only.

## What this matrix is not

Not a support promise, not an admission, not a roadmap. A row moving
from *candidate interface* to anything live requires the full owner and
re-entry requirements of
[adapter-precondition.md](adapter-precondition.md) and an explicit
operator act recorded in
[docs/decisions/f13-admission.md](../decisions/f13-admission.md). The
remote execution boundary enforced in
`factory_kit/execution/harness.py` refuses any remote registration —
including any future Devin Cloud API lane — unless the exact
`(role, registration)` pair was passed as trusted constructor opt-in;
see [harness-selection.md](../recipes/harness-selection.md).
