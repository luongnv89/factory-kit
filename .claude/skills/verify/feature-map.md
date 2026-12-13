# Feature map: factory-kit

Rubric for `.claude/skills/verify/SKILL.md`. Keep this file identical to its copy in `.agents/skills/verify/`.
Base: a73b2b7 · App type: CLI

| ID | Feature | How to reach | Action | Expected result | Mutates | Source |
|---|---|---|---|---|---|---|
| F1 | Every CLI answers `--help` and rejects an unknown subcommand | `bash scripts/e2e_test.sh` | run | exit 0; last line `=== Results: N passed, 0 failed ===` | no | scripts/e2e_test.sh, factory_kit/setup/cli.py and factory_kit/run/cli.py (argparse subparsers: unknown choice exits 2) |
| F2 | Setup inspection of a project (main path) | `python3 -m factory_kit.setup plan --repo $RUN_DIR/repo --manifest $RUN_DIR/candidate.factory-kit.yml --out $RUN_DIR/plan.json --state-dir $RUN_DIR/state` | run on the fixture repo | exit 0; `appliable` true; 0 conflicts; entry kinds configuration, dependency, registration, webhook; fixture files unchanged | yes: only the disposable fixture repo and plan file under `$RUN_DIR` | docs/recipes/installation.md:31-46, tests/test_setup_plan.py:51-60, :67 |
| F3 | Incompatible manifest is not appliable (error path) | same command with a `factory_kit: 99` manifest | run | exit 1; `appliable` false; a `manifest-validation` conflict; the fixture repo's status shows only its own dirty work (` M app.py`, `?? scratch-notes.txt`) | yes: only `$RUN_DIR` | docs/recipes/installation.md:31,42-45, tests/test_setup_plan.py:127-133, tests/fixtures/setup_repo.py:139-143 |
| F4 | Test guard passes a range that only adds a test file | `python3 -m factory_kit.verification.testguard --base 796343c --head a73b2b7` | run | exit 0; stdout is a JSON verdict | no | docs/recipes/test-guard.md:18, tests/verification/test_testguard.py:126, :352 |
