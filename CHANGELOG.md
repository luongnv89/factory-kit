# Changelog

All notable changes to factory-kit are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Declared flow (#88): manifest schema v2 adds an optional `flow:` group —
  stages, their order, transitions with closed yes/no `when:` rules, and
  (empty until #89) gates. Without it, and for every v1 manifest, the
  factory runs the default flow, which is today's lane. See
  `docs/decisions/declared-flow.md`.
- `flow_transition_decided` event kind recording a transition decision as
  closed values only.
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

### Changed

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

### Fixed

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

## [0.2.0b1] - 2026-10-06

First beta-testing version, covering the user-visible work since 0.1.0.

### Added

- Live driver and real Hermes/GitHub adapters (#66, #67), including bounded
  `tick`/`watch` operation and guarded operator decisions.
- A declared no-preview contract and a `Unit tests` CI workflow (#75).
- Self-management support: factory-kit can use the same setup and workflow
  in its own repository (#76).
- A source-checkout beta guide and this changelog.

### Changed

- Kit version and readiness `version_set` now report `0.2.0b1`. Existing
  registrations recorded with `factory-kit/0.1.0` remain valid; readiness
  reports the running kit version without requiring registration migration.

### Not supported

- Package-registry publication, `pip install`, and `hermes plugins install`.
- Autonomous merge, production deployment, and package publication.
