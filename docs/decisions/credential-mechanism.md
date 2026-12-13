# Decision record: credential mechanism at the effect boundary (issue #3)

- **Status:** Accepted for spike use — 2026-10-05
- **Scope:** confirms and sharpens the Q5 selection
  (`docs/decisions/tested-recipe-selection.md`) with the executable
  evidence from `tools/probes/fenced_effects.py` /
  `docs/spike/evidence/fenced-effects-2026-10-05.json`
- **Issue acceptance:** A1 (worker surface), A4 (secrets outside manifest,
  canary discipline, selected transports)

## Selection

**Scoped existing credentials behind a deterministic boundary** — unchanged
from Q5; this record pins down *who may hold which credential*:

| Principal | Credential surface | Evidence |
|---|---|---|
| Worker + descendants | A worker-scoped token for its own lane only (`FK_WORKER_TOKEN` analogue). **No** `GH_TOKEN`/`GH_CONFIG_DIR`/`GITHUB_TOKEN`, preview (`VERCEL_*`), Telegram, controller, or provider credentials | `credential-surface` scenario: env census of a real subprocess; `tests/test_fenced_effects.py` |
| Broker (boundary process) | Scoped capability token for the remote (fixture) → maps to the assignee profile's `gh` login / provider login on the controller host in production (Q5) | `scoped-publication`, `write-type-matrix` |
| Manifest | Secret **references** (`secrets/<name>`), never values; files `0600`, dir `0700` | `canary-hygiene` scenario |

Rules proven executable:

1. **Publication crosses the boundary or not at all.** A token-less handle
   refuses every privileged op, and the state file's `0400` mode refuses a
   raw bypass write. Worker-scoped credentials cannot widen into remote
   authority — scoping is enforced at the effect, not by convention.
2. **Untrusted text is never policy.** Request `notes`/`payload` carrying
   instruction-shaped content cannot alter authorization — the envelope
   (repo/actor/generation/op) is the entire decision input
   (`prompt-text-no-policy`).
3. **Denials are auditable without leaking.** Rejected intents persist
   redacted `audit` rows: a planted `ghp_…` canary survives only as
   `<redacted:github_token>`; exports and notification outbox stay clean
   (`canary-hygiene`).
4. **Transport assumptions are recorded, not implied:**
   `github = scoped-gh-profile`, `telegram = gateway-authz+numeric-allowlist`,
   `provider = vercel` — the Q5/Q10 selections — and worktree isolation /
   branch protection are context flags, never the effect boundary
   (`transports-selected`, `boundary-not-worktree`).

## Deferred / not selected

- **GitHub App installation (fine-grained, per-repo):** stays the Q5
  hardening fallback — evaluated only if scoped `gh` cannot satisfy F12's
  non-bypass requirement. Owner: Luong; blocks unattended merge automation,
  not this spike.
- **OS-user sandboxing for workers:** optional hardening beyond the spike;
  the same-UID limit is recorded in `authority-proof.md`.
- **Any bespoke credential broker for workers:** no-go — the profile's own
  scoped identity is the documented acceptance identity
  (`hermes-boundary-map.md`, "Boundaries that must not be rebuilt").

## Addendum: publication identity (#144, #146)

The manifest may now name the factory's own GitHub identity, distinct from
every operator, in an optional `publication` group:

```yaml
publication:
  github_login: factory-bot                     # a machine account
  token: "env:FACTORY_KIT_PUBLICATION_TOKEN"    # approved secret reference
```

A GitHub App works too (#156): set `github_login` to the App's login,
quoted because of the brackets (`github_login: "factory-kit[bot]"`), and
put an installation token in the variable.

- **Schema.** `github_login` is a machine-account login, or a GitHub
  App's `<slug>[bot]` login backed by an installation token. It must not
  match any `authorization.github_actors` entry (compared casefolded), so
  the factory's credential can never pass an operator check. `token` is an
  approved secret reference, never a value, and may not name gh's own
  ambient variables (`GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`,
  `GITHUB_ENTERPRISE_TOKEN`). The group enters the effective config only
  when declared, so existing manifests keep their digests. Declaring it
  changes `policy_digest` like any other policy edit.
- **Resolution.** Only `env:` references resolve today
  (`factory_kit/publication/credentials.py`). The other approved schemes
  validate but fail closed until a reader ships. The run CLI moves the
  variable out of the process environment before it starts any subprocess,
  so the worker CLI, the issue poller, the notification transport and the
  operator's gh calls never inherit it. Like any `unsetenv`, this is
  hygiene rather than isolation: a process with the same UID can still read
  the controller's exec-time environment.
- **Two remotes.** `factory-run` keeps a token-less remote on the
  operator's own gh login. It checks the repository identity and verifies
  who runs `approve`, `reject`, `retry`, `triage-confirm` and `override`.
  Every kit write (publish, PR, claim and triage labels, comments, merge)
  goes through a second remote that runs gh and git under the publication
  token alone. It inherits no other token and forces HTTPS through gh's
  credential helper. A push runs from a throwaway bare repository that
  borrows the checkout's objects, so no repo-local git config, hook or URL
  rewrite applies to it. The GitHub Pages preview push to `gh-pages` (#156)
  goes through the same remote, which re-reads the login before every
  push. The preview's reads (`git fetch`, the Pages, builds, contents and
  commits API calls) stay on the operator's credential.
- **Authorization.** `is_publication_authorized` is a separate,
  deny-by-default check. Once `publication` is declared, the broker accepts
  only that login as the actor of a kit write, and the operator's login no
  longer publishes. `is_execution_authorized` is unchanged.
- **Fail closed.** If the token cannot be resolved, or GitHub reports a
  login other than the declared one, the publication remote raises before
  or instead of running anything. The login is read with `gh api user`
  for a machine account and with GraphQL `viewer { login }` for a `[bot]`
  login, chosen by the declared login's shape with no fallback; a bare
  `<slug>` never passes for `<slug>[bot]`. The driver then waits with
  `actor-unresolved` and never retries on ambient auth, and so does a
  preview: it records nothing until the identity checks out. Every label
  write (claim and triage) and every Pages push re-reads the login first,
  uncached, so a rotated token is checked again. A Pages push the remote
  refuses for an invalid credential fails that preview with
  `actor-unresolved` without blocking the work, and the next tick retries;
  one refused for missing permission blocks the work like any provider
  failure.
- **App installation tokens.** An installation token expires after 60
  minutes and the kit does not mint new ones: restart `factory-run` with
  a fresh token in the variable. Until then publication and previews wait
  with `actor-unresolved`. Readiness reads the App's permissions from
  `installation/repositories`, probes pull-request creation and issue
  writes separately, requires the base branch's protection to be readable
  (Administration: read), and checks push restrictions against the App's
  slug. Install the App on the repository with Contents: write, Pull
  requests: write, Issues: write, Administration: read and Pages: read.
- **Branch protection.** Branch-protection reads now go through the
  publication account, so the machine account needs read access to branch
  protection (Administration: read, or admin). Without it, merges block with
  `protection-missing`.
- **Intake loop guard.** The declared login becomes the intake's
  `factory_actors`, so the factory's own events never open work. Operator
  opt-ins still count. With nothing declared, `factory_actors` stays empty.
- **Side effects of switching.** Kit comments are found by author. A kit
  comment the operator posted before the switch is not matched afterwards,
  so in-flight issues may get one new kit comment. A merge by the
  publication login is recorded as `factory`, and one by the operator as
  `external`. `gh pr view` reports an App merger without `[bot]`, so for a
  `[bot]` login the merger is re-read through the REST API; when that read
  fails the merge actor is recorded as `unknown`.
- **Not covered yet.** Vercel deploys use the provider's credential,
  which is not a GitHub identity.

## Replan trigger

If Task 1.3 cannot show the scoped-`gh` path satisfying non-bypass merge, or
no durable typed-action hook exists, this mechanism is revisited **explicitly**
— recorded here per A5 rather than silently extended.
