# Architecture

factory-kit is a standard-library Python package, `factory_kit`, run from a
source checkout. Two command-line entry points drive it:

- `python3 -m factory_kit.setup`: reviewed setup of a target repository
  (plan, apply, readiness, status, uninstall/remove, upgrade/migrate,
  repair, rollback).
- `python3 -m factory_kit.run`: the live driver, one bounded pass over
  intake → lane → publish → verify → preview → approval → merge → recovery
  (`tick`, or `watch` on an interval), plus operator commands (`status`,
  `approve`, `reject`, `retry`, `triage-confirm`, `override`).

## Components

Each package's own docstring is the authoritative description.

| Package | Role |
|---|---|
| `config` | Validated configuration (`.factory-kit.yml`) and registration contract |
| `setup` | Reviewed additive setup and substantive readiness |
| `intake` | Authorized durable webhook and reconciliation intake |
| `durable` | Kit-owned durable intake records |
| `triage` | Closed-question triage |
| `policy` | Execution-authority policy surface |
| `execution` | The bounded sequential IDD execution lane |
| `publication` | Serialized publication intents and the remote-effect boundary |
| `verification` | Independent review, current-revision checks, and the test guard |
| `preview` | Revision-bound preview lifecycle |
| `approval` | One-use, revision-bound approval decisions |
| `merge` | Protected conditional merge and outcome reconciliation |
| `recovery` | Restart recovery and periodic GitHub reconciliation |
| `control` | Typed Telegram control: durable commands and pause boundaries |
| `notifications` | Durable notification outbox |
| `events` | Typed event contracts |
| `diagnostics` | Local status and summary views |
| `privacy` | Retention cleanup and guarded export |
| `run` | The live driver (`python3 -m factory_kit.run`) |

## Where to read more

- Requirements and acceptance criteria: [prd.md](../prd.md)
- Decision records: [docs/decisions/](decisions/)
- Operator recipes: [docs/recipes/](recipes/)
