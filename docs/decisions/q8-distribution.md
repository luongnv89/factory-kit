# Decision record: provenance, trust/license review and Q8 distribution (issue #23 / Task 3.9, A5)

- **Status:** Q8 decided by the owner on 2026-12-17 — MIT license, PyPI channel (`factorykit` 0.2.0b1 published), best-effort support, no separate notice process (PRD §9.1; `tasks.md` Q-table)
- **Owner:** Luong — Q8 is an explicit release decision, not silently defaulted
- **Scope:** dependency/skill provenance, trust/license notice review, and the Q8 license/channel/support/notice decisions
- **Rule (Task 3.9 A5):** unresolved public-release decisions **block public publication** — they do **not** block this explicitly internal support recipe

## Dependency and component provenance

| Component | Origin | License/notice | Trust review |
|---|---|---|---|
| `factory_kit.*` (setup, durable, intake, execution, recovery, publication, approval, notification, preview, verification, config) | This repository, first-party | MIT (root `LICENSE`, shipped in the sdist and wheel) | Authored in-repo; full unittest coverage under `tests/` |
| `skills/factory-setup` SKILL.md | This repository | MIT (front-matter `license: MIT`) | Versioned 0.4.1, authored Luong NGUYEN |
| IDD skill pins `issue-resolver: 0.19.0`, `issue-pr-review: 0.19.0` | Luong's IDD skill bundle (`~/.agents/skills/`) | Internal skill bundle | Pinned revision enforced by readiness (`skill-version-mismatch`); never auto-discovered (`skills.auto_discover: false`) |
| Hermes (`hermes-kanban`) | External runtime, ≥ 0.21.5 tested | Vendor terms | Probed live by readiness; boundary map in `docs/spike/hermes-boundary-map.md` |
| Python 3.14.7 stdlib | PSF | PSF license | No third-party Python dependencies — the kit is stdlib-only by construction |
| git 2.55.0, GitHub CLI 2.100.0 | Host toolchain | GPL-2.0 / MIT respectively | Executables probed, versions recorded |
| Vercel (preview) | External service | Vercel terms | Selected provider Q10; unlisted previews, TTL-bound |
| Telegram Bot API | External service | Telegram terms | Gateway-authorized; numeric allowlists; notifications carry summaries/links only |

## Trust and license notice review

- **No vendored third-party code** — the kit tree is first-party and
  MIT-licensed by the root `LICENSE`; `skills/factory-setup` carries the
  same MIT notice in front-matter.
- **Notices to preserve on any distribution:** the root `LICENSE`,
  `skills/factory-setup` MIT line, and this provenance table.
- **Trust posture:** GitHub credentials are the scoped assignee `gh`
  login; secrets are references (`env:` / `hermes-secrets:`), never
  literals in plans, reports or committed files (canary-scanned).
- **Honest gaps (recorded, not papered):** external CLIs unpaved; dspark
  optional-only; the full endpoint live run is Task 3.10 scope.

## Q8 — distribution decisions (owner: Luong)

| Question | Decision | Effect |
|---|---|---|
| License for public release | **MIT** | Root `LICENSE`; `pyproject.toml` declares `license = "MIT"` and ships the file in the sdist and wheel |
| Channel (PyPI / hermes plugin / source-only) | **PyPI, plus the source checkout** | `factorykit` 0.2.0b1 published 2026-12-17 (tag `v0.2.0b1`); `pip install factorykit` is the install command. `hermes plugins install` is not supported |
| Support commitment | **Best effort** | Issues on GitHub, answered best effort; no SLA. The tested pins in the support matrix remain the supported combination |
| Dependency notice process | **None needed** | The package is stdlib-only with no runtime dependencies and no vendored code; the root `LICENSE` is the only notice. Revisit if a dependency is ever added |

**Blocking relationship:** all four rows are now owner decisions, so Q8
no longer blocks public publication. The owner published `factorykit`
0.2.0b1 to PyPI on 2026-12-17 and recorded these decisions the same day.
The dated release-gate evidence (`docs/releases/v1.1/release-gate-2026-10-05.json`)
still shows `q8_resolved` as blocked; it is a historical record and is
not rewritten.
