# Development

## Setup

Python 3.14, standard library only: clone the repository and work from its
root. Install the git hooks once per clone:

```bash
pre-commit install && pre-commit install --hook-type pre-push
```

## Tests

```bash
python3 -m unittest discover -s tests                 # whole suite, about 5 minutes
PYTHONPATH=tests python3 -m unittest run.test_flow    # one module (tests/ is the import root)
```

## Lint and type checks

```bash
ruff check <file>                                     # rules in ruff.toml
mypy --ignore-missing-imports --follow-imports=silent --python-version=3.14 <file under factory_kit/>
```

## Hooks

- On commit: whitespace and file checks, ruff, mypy on `factory_kit/`.
- On push: the unittest modules related to the changed files, the affected
  test areas (`scripts/affected-tests.py`) and the CLI smoke test
  (`scripts/e2e_test.sh`).
- The `Pre-commit guard` workflow re-runs both stages on every pull request.

## End-to-end check

Follow [.agents/skills/verify/SKILL.md](../.agents/skills/verify/SKILL.md). It
drives the CLIs against disposable fixtures and writes only under `.verify/`.
