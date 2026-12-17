# AGENTS.md

These rules are for working on factory-kit itself. To set up factory-kit in another project, follow `docs/recipes/agent-setup.md` instead.

## Commands
- Runtime: Python 3.14, stdlib only. There is no install step; don't add third-party imports to `factory_kit/`
- Test one module: `PYTHONPATH=tests python3 -m unittest run.test_flow` (`tests/` is the import root, so `tests/run/test_flow.py` is `run.test_flow`)
- Test all: `python3 -m unittest discover -s tests` (about 5 minutes; CI's `Unit tests` job runs it on every PR)
- Lint one file: `ruff check <file>` (rules in `ruff.toml`)
- Typecheck one file: `mypy --ignore-missing-imports --follow-imports=silent --python-version=3.14 <file under factory_kit/>`
- Hooks, once per clone: `pre-commit install && pre-commit install --hook-type pre-push`
- CLI end-to-end check: follow `.agents/skills/verify/SKILL.md`

## Constraints
- Never: `git commit --no-verify` or `git push --no-verify`; the `Pre-commit guard` workflow re-runs both hook stages on every PR
- Never: rename the CI jobs `Unit tests`, `Test guard`, `Gitleaks`, `Semgrep` or `OSV-Scanner`; `.factory-kit.yml` and branch protection require them by name
- Never: delete a test file, add a skip or focus marker, or lower a test file's assertion count; `Test guard` fails the PR (`docs/recipes/test-guard.md`)
- Never: log, print or commit tokens, credentials or secret values
- Ask first: editing `.factory-kit.yml` (it changes `policy_digest`, and pending approvals lapse)
- Ask first: adding a dependency of any kind, or a new required check
- Changes under `factory_kit/{approval,merge,intake,verification}/`, `factory_kit/config/schema.py` or `.github/workflows/` wait for the owner's `security-areas` gate before merge

## Done when
- `pre-commit run --files <changed files>` passes
- `pre-commit run --hook-stage pre-push --from-ref origin/main --to-ref HEAD` passes (affected test areas plus CLI smoke)
- A CLI change ends with `VERIFY PASS` from `.agents/skills/verify/SKILL.md`
- New behavior has a unittest under `tests/<area>/`

## Token Efficiency
- Never re-read files you just wrote or edited. You know the contents.
- Never re-run commands to "verify" unless the outcome was uncertain.
- Don't echo back large blocks of code or file contents unless asked.
- Batch related edits into single operations. Don't make 5 edits when 1 handles it.
- Report results and blockers plainly.
- If a task needs 1 tool call, don't use 3.
