# Support matrix — tested pins only (issue #23 / Task 3.9, A1/A4/A5)

The single supported configuration. **Only rows exercised by the test
suite are listed**; anything not listed is unsupported, not merely
unverified. Readiness enforces this matrix — deviations are named
blockers, never silent degradation.

The *Live* column says whether a row also ran against real Hermes,
GitHub and GitHub Pages in the first dogfood run (2026-10-06, see
[Exercised live](#exercised-live--dogfood-run-2026-10-06)). "Suite"
means the test suite covers it, but no live run has used it yet.

## Tested pin set

| Component | Supported pin | Evidence | Live |
|---|---|---|---|
| Kit version | `factory-kit 0.2.0b2` | `factory_kit.VERSION`; `version_set` in readiness reports | no — the run used `0.1.0` at #66; `0.2.0b2` has not run live |
| Manifest schema | `factory_kit: 1` and `factory_kit: 2` (v2 adds the optional declared `flow:` group) | `tests/test_config_schema.py`; `tests/test_config_flow.py` (`test_schema_two_is_supported_with_a_registered_hop`); non-appliable-plan leg in recipe tests | yes (schema 1) |
| Host | Local operator host M1 | `docs/decisions/tested-recipe-selection.md` | yes (one local host) |
| OS / arch | macOS 27.0.0 arm64; Linux also accepted by readiness | readiness `unsupported-host` blocker; recipe walkthrough on macOS | macOS; version not recorded |
| Python | 3.14.7, stdlib-only | suite runner | used; version not recorded |
| git | 2.55.0 | host probe | used; version not recorded |
| GitHub CLI | 2.100.0, `gh auth status` → scoped assignee login | `docs/decisions/credential-mechanism.md` | used; version not recorded |
| Node / npm | 26.7.0 / 11.19.0 (target-project CI toolchain, not kit runtime) | host probe | used for preview builds; version not recorded |
| Hermes | **≥ 0.21.5**, tested at 0.21.5 | `readiness.HERMES_MIN_VERSION`; `unsupported-version` fixture | yes — 0.21.5, the CLI #66 was rewritten against |
| Runtime | `hermes-kanban` (kanban profile worker, gateway-embedded dispatcher) | `unsupported-runtime` blocker; spike boundary map | yes |
| Vibe runtime | `vibe` (Mistral Vibe CLI ≥ 3.2.0, `readiness.VIBE_MIN_VERSION`); not part of the tested pin set | `tests/execution/test_vibe_worker.py`; `missing-executable` and `unsupported-version` readiness blockers | owner dogfood run only (`docs/evidence/vibe-dogfood-2026-12-20/`) |
| Attempt usage (#159) | **Unknown on the live path.** Hermes 0.21.5 run rows (`hermes kanban runs --json`) carry `id`, `profile`, `status`, `outcome`, `started_at`, `ended_at`, `summary`, `error`, `metadata`, `worker_pid` and `step_key`: no token, billed or quota field. Active worker seconds are derived from `started_at`/`ended_at`; token usage stays unknown, never zero. The worker reads only a top-level `usage` object on the latest run row and records it as measured when it holds a numeric token count, billed amount or quota figure. Counts a worker reports in `metadata` are not treated as measured. `diagnostic_report`'s `per_merged_pr` section reports tokens per merged PR as `None` with every merged PR counted under `merged_prs_unknown` | `tests/execution/test_hermes_worker.py` (`test_live_0215_run_row_reports_unknown_usage`); `tests/diagnostics/test_report.py` (`TestPerMergedPR`) | suite — the 0.21.5 row shape in the test is the one recorded from smoke task `t_ad270327`; the report section has not run live |
| Model | `openai-codex / gpt-6-luna` — implementation and review roles | `docs/decisions/tested-recipe-selection.md` | yes — both roles in the dogfood manifest |
| Optional model | `dspark / montimage-dgx-spark` — only when the endpoint probes reachable; unreachable → `model-unavailable` blocker | `model-unavailable` fixture | suite |
| Skills (pinned) | `issue-resolver: 0.20.0`, `issue-pr-review: 2.8.0` — what the operator host runs and the dogfood manifest pins. Readiness compares each manifest pin with the host; the suite fixtures and `docs/examples/reference.factory-kit.yml` still use `0.19.0` as fixture values | `skill-version-mismatch` blocker; [dogfood manifest](https://github.com/luongnv89/factory-kit-website/blob/6103c5b025c0/.factory-kit.yml) | yes |
| Repository identity | Node ID keyed (fixture `R_TEST0001`; selected repo `R_kgDOQncOdA`) | manifest `identity.repo_id` | yes (`R_kgDOU9xrUg`) |
| Test guard (#79) | Required check `Test guard`: `python3 -m factory_kit.verification.testguard` from `.github/workflows/test-guard.yml` fails a PR that deletes tests or their support files, adds skip/focus markers or lowers a test file's assertion or test count. Recipe: [test-guard.md](test-guard.md) | `tests/verification/test_testguard.py`; `tests/recipes/test_test_guard_recipe.py` | no — added after the dogfood run |
| GitHub permissions | scoped assignee `gh` login (`repo`, `read:org`, `gist`, `admin:public_key` at probe time); base protection enforcing required checks `Code Quality & Build` + `Security Scan` | `base-unprotected`, `verification-contract-unmet` fixtures | yes |
| Preview provider — `github-pages` | GitHub Pages sub-path previews: `previews/<preview_id>/` on `gh-pages`, built on the operator host from the exact verified head; ≤24 h TTL, cleanup ≤60 min. Recipe: [github-pages-preview.md](github-pages-preview.md) | `tests/preview/test_pages_port.py`; `pages-not-configured` blocker | **yes** — 8 previews published, smoked and removed |
| Preview provider — `vercel` | Vercel preview, unlisted, ≤24 h TTL, cleanup ≤60 min. `VercelCliPreview` was rewritten for Vercel CLI 55 in [#66](https://github.com/luongnv89/factory-kit/pull/66) | `tests/preview/test_vercel_port.py`; `vercel-project-unlinked` blocker; `docs/decisions/tested-recipe-selection.md` Q10 | **no** — the rewrite has not run live; the last live Vercel deploy was the 2026-10-05 spike, before it |
| Merge method | Squash via human-approved `gh pr merge --squash`, expected-head recheck; auto-merge disabled | PRD F12; approval tests | yes |
| Telegram transport | Gateway-authorized bot; numeric user/chat allowlists (manifest `authorization.telegram_users/chats`) | `factory_kit/notification`, control tests | suite |
| Persistence | kit SQLite `intake.db` + `registrations.json` under `~/.hermes/factory-kit/` (default profile) or `~/.hermes/profiles/<profile>/factory-kit/` (named profiles); Hermes `kanban.db` is Hermes-owned | `tests/recovery/` | yes |
| Upgrade / repair / rollback | `upgrade` (read-only plan) → `migrate` (fenced staged apply) → `readiness` re-pass; `repair` restores the validated checkpoint or parks on a named conflict; `rollback` restores the previous validated digests under a fresh generation | `docs/recipes/upgrade-repair.md`; `tests/test_setup_upgrade.py`; `tests/recipes/test_upgrade_recipe.py` | suite |
| Schema migrations | `factory_kit: 1` and `factory_kit: 2`; the registry transforms `1 → 2` by bumping the version only (a v2 manifest without `flow:` runs the v1 lane); out-of-schema candidates are named conflicts | `factory_kit/config/migrations.py` | suite |
| Approval channel — `operator-cli` | `endpoint.merge.approval_channels: [operator-cli]`: `python3 -m factory_kit.run approve\|reject` decides as the host's verified `gh` login. Trusts the local host — see [live-driver.md](live-driver.md#4--approvals-from-the-operator-cli) | `tests/approval/test_decisions.py`; `tests/run/test_gate_cli.py` | **yes** — every dogfood merge was approved through it |
| Approval channel — `github-review` | `endpoint.merge.approval_channels: [github-review]` with a declared `publication` identity: an approving PR review by an allowlisted operator on the request's head, submitted after the request was issued, used once. See [live-driver.md](live-driver.md#approving-with-a-github-pr-review) | `tests/approval/test_decisions.py`; `tests/run/test_driver.py` | no — added after the dogfood run |
| Approval channel — `telegram` | The schema default when `approval_channels` is absent | `tests/approval/test_decisions.py` | suite |
| Security scanners | Required checks `Gitleaks` (8.30.1), `Semgrep` (1.186.0, `p/default`), `OSV-Scanner` (2.7.1) from the copy-in workflow; free, no account or token beyond `GITHUB_TOKEN`. Recipe: [security-scanning.md](security-scanning.md) | `tests/security/test_scan_gate.py`; `tests/recipes/test_security_workflow.py` | suite — this repo's own PRs run it; no factory-managed target has yet |
| Live driver | `python3 -m factory_kit.run tick\|watch\|status\|approve\|reject\|retry`. Recipe: [live-driver.md](live-driver.md) | `tests/run/` | **yes** (driver passes, approvals); the `hermes cron` cadence (#72) is suite only |

## Exercised live — dogfood run 2026-10-06

The first live run used factory-kit on its own landing page,
[luongnv89/factory-kit-website](https://github.com/luongnv89/factory-kit-website),
from the driver added in [#66](https://github.com/luongnv89/factory-kit/pull/66).
The repository's [manifest](https://github.com/luongnv89/factory-kit-website/blob/6103c5b025c0/.factory-kit.yml)
was committed once, before the first dispatch, and has not changed since.
It pins `issue-resolver: "0.20.0"` and `issue-pr-review: "2.8.0"`, sets
`endpoint.preview.provider: github-pages` and
`endpoint.merge.approval_channels: [operator-cli]`, and leaves both
Telegram allowlists empty.

Each row is one opted-in issue that went through the whole lane: worker
implementation and review, broker publication of the PR, required checks,
a Pages preview of the exact head, a smoke test, an operator approval and
a guarded squash merge. With Telegram deny-all, the operator CLI was the
only channel that could approve these merges. Each preview was removed
after its merge, within the 60-minute cleanup bound. Times are UTC.

| PR (issue) | Verified head | Preview on `gh-pages` | Cleanup | Merged |
|---|---|---|---|---|
| [#10](https://github.com/luongnv89/factory-kit-website/pull/10) (issue [#3](https://github.com/luongnv89/factory-kit-website/issues/3)) | [`3a7356402b21`](https://github.com/luongnv89/factory-kit-website/commit/3a7356402b212f5e246b98a2a91cbd4bf151fc40) | `prev-ef4331b3f028` — [published](https://github.com/luongnv89/factory-kit-website/commit/931c9b921fd41ea68f882d250d50b165cd40a5ed) | [removed](https://github.com/luongnv89/factory-kit-website/commit/d2c57acb01701f5da2073f1ed7fa8a1b0565ad2e) | 09:31:44 |
| [#11](https://github.com/luongnv89/factory-kit-website/pull/11) (issue [#4](https://github.com/luongnv89/factory-kit-website/issues/4)) | [`2945c2e4e927`](https://github.com/luongnv89/factory-kit-website/commit/2945c2e4e9270287ba97899d7512dc475e2032bf) | `prev-b565a2d30627` — [published](https://github.com/luongnv89/factory-kit-website/commit/efd68e9f1917bcb74dfac43aa1dad2cf3be07ea7) | [removed](https://github.com/luongnv89/factory-kit-website/commit/d4d6e1c974d8ac5181588bbb900bfd90ffc8b77b) | 09:44:53 |
| [#12](https://github.com/luongnv89/factory-kit-website/pull/12) (issue [#5](https://github.com/luongnv89/factory-kit-website/issues/5)) | [`c5e4e1746aec`](https://github.com/luongnv89/factory-kit-website/commit/c5e4e1746aecc90eda03bfd822da253a49fbbb05) | `prev-77c8c756d110` — [published](https://github.com/luongnv89/factory-kit-website/commit/4a603699d4ef028f528fdcc481cd7a0eb1628fe5) | [removed](https://github.com/luongnv89/factory-kit-website/commit/19800fcd3aa2d9355cbf862793610fe6ba136965) | 10:35:29 |
| [#13](https://github.com/luongnv89/factory-kit-website/pull/13) (issue [#6](https://github.com/luongnv89/factory-kit-website/issues/6)) | [`fa63c45ebeb2`](https://github.com/luongnv89/factory-kit-website/commit/fa63c45ebeb2cc9a56108ecf97479777f62b73d3) | `prev-12eb06e1ff73` — [published](https://github.com/luongnv89/factory-kit-website/commit/eea8dd1863055e67bf7eda7df05a2c3b10c5a976) | [removed](https://github.com/luongnv89/factory-kit-website/commit/acfe7ea18421808edb293a13041111f9fceeecbd) | 10:49:12 |
| [#14](https://github.com/luongnv89/factory-kit-website/pull/14) (issue [#7](https://github.com/luongnv89/factory-kit-website/issues/7)) | [`0fb7c984f4b4`](https://github.com/luongnv89/factory-kit-website/commit/0fb7c984f4b414226c32668282af7be4b7c1c5c5) | `prev-6a1bdd7e23f8` — [published](https://github.com/luongnv89/factory-kit-website/commit/6a83c8fffec348d28c8bb4c7b936f8d7a7543954) | [removed](https://github.com/luongnv89/factory-kit-website/commit/a5dac11a3fe7a2589df1b8d42e0897b8fc4b8f3f) | 11:17:14 |
| [#15](https://github.com/luongnv89/factory-kit-website/pull/15) (issue [#8](https://github.com/luongnv89/factory-kit-website/issues/8)) | [`f525105d62a8`](https://github.com/luongnv89/factory-kit-website/commit/f525105d62a809ee7b4b8adefba634466975046f) | `prev-a647520e7c02` — [published](https://github.com/luongnv89/factory-kit-website/commit/590eeb91e19eca8d48cd1b28abb592060e97f9ba) | [removed](https://github.com/luongnv89/factory-kit-website/commit/03332fda45f8f0217b90c8df31a5a1805b04811a) | 11:34:15 |
| [#16](https://github.com/luongnv89/factory-kit-website/pull/16) (issue [#9](https://github.com/luongnv89/factory-kit-website/issues/9)) | [`5a8aa25038d7`](https://github.com/luongnv89/factory-kit-website/commit/5a8aa25038d7943b651589abc3e0ebf04ac18989) | `prev-e8a41878e553` — [published](https://github.com/luongnv89/factory-kit-website/commit/8a0090599024af27992c11cdd9e016af7e8056b4) | [removed](https://github.com/luongnv89/factory-kit-website/commit/98b60c9ef521f2a0ee5f7467b62471f3abd84454) | 11:56:25 |
| [#19](https://github.com/luongnv89/factory-kit-website/pull/19) (issue [#18](https://github.com/luongnv89/factory-kit-website/issues/18)) | [`936084668d58`](https://github.com/luongnv89/factory-kit-website/commit/936084668d58da7ae8add0c7acb696a073a64b8e) | `prev-0c45654fea65` — [published](https://github.com/luongnv89/factory-kit-website/commit/ab6285b2fecf85e13ad9bbc29c0a25b3b59e43e8) | [removed](https://github.com/luongnv89/factory-kit-website/commit/2a257c7a2e77060624d357b33babce8f3d1e4984) | 15:55:51 |

Before the first issue, the Pages port was checked live with a one-off
preview, `prev-smoke00001`:
[published](https://github.com/luongnv89/factory-kit-website/commit/64c180c6bbb53f1ec19f46cbce8dab25f466b5f0),
[removed](https://github.com/luongnv89/factory-kit-website/commit/d754e40489d4b7bf3852fc4b7c93897cde7e89b2).

What this run did **not** exercise live:

- the `vercel` provider, including the Vercel CLI 55 rewrite of
  `VercelCliPreview` in #66;
- the `telegram` approval channel and Telegram notifications;
- features merged after the run, each covered by the suite only: the
  `hermes cron` tick cadence (#72), the driver readiness checks (#71),
  declared flow gates (#89), triage (#81, #103, #104), the plan stage
  (#82) and the operator flow override (#92).


## Explicitly unsupported (named so nobody claims them)

- `hermes plugins install` and any registry other than PyPI. The
  supported package is `factorykit` on PyPI (`pip install factorykit`);
  see `docs/decisions/q8-distribution.md`.
- External CLI harness lanes (`claude`, `codex`, `opencode`) — present
  on the probe host but explicitly *not* a paved integration path.
- Concurrent multi-project or multi-active-task execution — the lane is
  one task by contract (F03).
- Autonomous merge, GitHub auto-merge, production deploy, package
  publish — disabled operations in the manifest.
- Public distribution / external pilot — blocked on Q8 decisions
  (§9.1); this is an explicitly internal recipe (Task 3.9 A5).

## Kit CI vs target-project CI (A4)

- **Kit CI** (this repository) runs the identity/lifecycle/security
  contracts: `python3 -m unittest discover -s tests -v` — intake
  convergence, fencing, recovery, publication intents, approvals,
  setup/removal, webhook verification, recipe walkthroughs.
- **Target-project CI remains authoritative**: the default plan
  inventories existing workflows, checksums them into `preserved[]`, and
  proposes zero edits; required checks (`Code Quality & Build`,
  `Security Scan`, and the [test guard](test-guard.md)'s `Test guard`)
  are enforced by base protection, not by the kit.
- **Compatibility/version evidence** captured for the record:
  `docs/measurements/v1-targets.md`, `docs/evidence/fault-matrix.md`,
  `tests/fixtures/readiness/*.json` (the named probe fixtures),
  `tests/fixtures/setup_repo.py` (disposable-repository fixture the
  recipe tests run against).
