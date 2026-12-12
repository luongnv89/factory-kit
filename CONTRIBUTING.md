# Contributing to factory-kit

Thanks for your interest in factory-kit. Bugs and feature requests go to the
[issue tracker](https://github.com/luongnv89/factory-kit/issues); use the issue templates.

## Development setup

The kit is standard-library Python (3.14): there is nothing to install.

```bash
git clone https://github.com/luongnv89/factory-kit.git
cd factory-kit
pre-commit install && pre-commit install --hook-type pre-push
python3 -m unittest discover -s tests
```

Tool versions the tested recipe uses are in
[docs/recipes/support-matrix.md](docs/recipes/support-matrix.md).

## Branching and commits

- Branch from `main` with a feature branch (`feat/…`, `fix/…`, `docs/…`, `chore/…`).
- Commit messages follow Conventional Commits with a scope and the issue
  number, as in the history: `feat(diagnostics): add deterministic lane scorers (#160)`.
- Never bypass the hooks (`--no-verify`): the `Pre-commit guard` workflow
  runs them again on every pull request.

## Pull requests

1. Open the pull request against `main` and fill in the template.
2. The required checks must pass: `Unit tests`, `Test guard`, `Gitleaks`,
   `Semgrep` and `OSV-Scanner`.
3. `Test guard` fails a pull request that deletes a test, adds a skip or
   focus marker, or lowers a test file's assertion count
   ([docs/recipes/test-guard.md](docs/recipes/test-guard.md)).
4. Changes under `factory_kit/{approval,merge,intake,verification}/`,
   `factory_kit/config/schema.py` or `.github/workflows/` also wait for the
   maintainer's `security-areas` approval (`.factory-kit.yml`).
5. A maintainer reviews and merges.

## Coding standards

- Lint: `ruff check <file>` (rules in `ruff.toml`).
- Types: `mypy --ignore-missing-imports --follow-imports=silent --python-version=3.14 <file>` on `factory_kit/`.
- Both run in the pre-commit hook on the files you change.

## Testing

- One module: `PYTHONPATH=tests python3 -m unittest run.test_flow`.
- Everything: `python3 -m unittest discover -s tests` (about 5 minutes).
- New behavior gets a unittest under `tests/<area>/`.
- CLI changes: follow [.agents/skills/verify/SKILL.md](.agents/skills/verify/SKILL.md).
