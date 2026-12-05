# Test guard — fail pull requests that weaken their tests (#79)

A green required check proves little when the pull request deleted the
failing test. The test guard is a required check that reads what a pull
request did to the tests and fails when it:

| Rule | Fails when |
|---|---|
| `test-deleted` | a file under the test globs is deleted, or renamed to a path outside them; or a test support file (`__init__.py`, `conftest.py` by default) is deleted or renamed away from a directory that holds test files at both the merge base and the head |
| `skip-marker-added` | a test file has more matches of a skip or focus pattern than before (a new test file: any match) |
| `assertions-lowered` | a changed test file has fewer matches of the assertion patterns than before |
| `tests-lowered` | a changed test file has fewer matches of the test definition patterns than before (`def test_x` renamed to `def _test_x`, a test removed or commented out) |

It is stdlib-only and deterministic: git and regexes, no model and no
paid service.

```bash
python3 -m factory_kit.verification.testguard --base <base-sha> --head <head-sha>
```

Run it from the repository's working tree. It prints a JSON verdict on
stdout and one line per finding on stderr, naming the file and the rule:

```text
test-guard: tests/test_calc.py: assertions-lowered (3->2)
```

| Exit | Meaning |
|---|---|
| 0 | passed, or failed with an authorized override |
| 1 | findings and no override |
| 2 | usage error |
| 3 | the base revision has no valid `.factory-kit.yml` |
| 4 | a git command failed (for example a revision that was not fetched) |

## What it compares

- **From the merge base.** The diff is `git merge-base <base> <head>`
  to the head, with renames detected. Tests the base branch gained after
  the pull request forked are not read as deleted.
- **Per file.** Assertions are counted per test file. Moving assertions
  from one file to another lowers the first file's count and fails; use
  the override for that.
- **Support files.** Without its `__init__.py`, `unittest discover`
  silently skips a test package, so deleting or renaming away a file
  under `support_globs` is `test-deleted` when its directory holds
  test files at the merge base and still holds them at the head. Moving
  a whole test package elsewhere passes.
- **By regex.** Assertions and test definitions are counted with
  whole-line comments left out (`#` in `.py`, `//` in JS/TS), so
  commenting out a test body lowers the counts. A trailing comment, a
  block comment or a docstring still counts, and `assert True` counts
  like any other. Skip and focus markers are counted on the raw text.
  The guard catches the common ways to weaken tests, not every one; the
  review still reads the diff.
- **Config and code from the base.** Globs, patterns and the
  override's authorization come from `.factory-kit.yml` at the base
  revision, never the head, so a pull request cannot loosen its own
  config or allowlist its own approver. In this repository the workflow
  also runs the guard's code from a checkout of the base revision, so a
  pull request cannot edit the guard that judges it, with one
  exception: the bootstrap pull request that introduces the guard,
  whose base has none, runs the head's code and says so in the step
  log. The workflow file itself is read from the head; see
  [Known limits](#known-limits). The base manifest's `flow` group is
  not read, so a `flow.extends` base that only the operator host has
  cached does not stop the guard.

## Configuration

`verification.test_guard` is optional, and so is each of its keys. A
key left out takes the built-in default from
`factory_kit/verification/testguard/__init__.py`. Declaring the group
changes `policy_digest`; leaving it out keeps the digest.

| Key | Default |
|---|---|
| `test_globs` | Python `**/test_*.py`, `**/*_test.py`; JS/TS `**/*.test.{js,jsx,mjs,cjs,ts,tsx}`, `**/*.spec.{js,jsx,mjs,cjs,ts,tsx}`, `**/__tests__/**/*.{js,jsx,ts,tsx}`, one glob per extension (the glob syntax has no braces) |
| `support_globs` | `**/__init__.py`, `**/conftest.py` |
| `skip_patterns` | `@unittest.skip`/`skipIf`/`skipUnless`/`expectedFailure`, `skipTest(`, `pytest.mark.skip`/`skipif`/`xfail`, `pytest.xfail(`, `.skip(`, `.only(`, and bare `xit(`, `xdescribe(`, `xtest(`, `fit(`, `fdescribe(` |
| `assertion_patterns` | `assert` as a word, `self.assert…(`, `expect(` |
| `definition_patterns` | Python `def test…(` and `async def test…(`; JS/TS bare `it(` and `test(`, their `.each`/`.only`/`.skip`/`.todo`/`.concurrent`/`.failing` forms (a call or a tagged template) and the `x`/`f`-prefixed forms |

`test_globs` and `support_globs` use the kit's glob syntax (`factory_kit/policy/globs.py`).
Patterns are Python regexes: single-quote them so YAML keeps the
backslashes. The reference manifest
(`docs/examples/reference.factory-kit.yml`) carries the defaults as a
commented example:

```yaml
verification:
  test_guard:
    test_globs: ["**/test_*.py", "**/*.test.ts"]
    skip_patterns: ['\.skip\(', '\.only\(']
    assertion_patterns: ['\bassert\b', '\bexpect\(']
    definition_patterns: ['\bdef\s+test\w*\s*\(', '\bit\(']
```

## Override: `test-change-approved`

Some test changes are right: a feature is removed, or tests move between
files. An authorized actor accepts one by setting the
`test-change-approved` label on the pull request. The guard reruns on
`labeled` and passes only when all of these hold:

- the label is on the pull request now (its latest labeled/unlabeled
  event is `labeled`);
- the actor who set it passes the opt-in authorization of the **base**
  manifest: `authorization.execution_opt_in: true` and the login in
  `authorization.github_actors`;
- the latest guard run that a head change started (`opened`,
  `synchronize`, `reopened` or `edited`) is for the current head
  SHA;
- the label was set after that run was created. GitHub assigns both
  times.

So the label counts for the head it was set on. A push, a force-push
back to an earlier head, a reopen or an `edited` event after the label
voids it; remove and re-add the label to approve the new head. Anything the guard
cannot read (the timeline, the workflow runs) denies, and the output
names the reason as `override-denied:<reason>`.

The guard only reads the pull request: it needs no write token, so it
works on pull requests from forks. The override is only as strong as
the split between the factory's identity and the approver's; see
[Known limits](#known-limits).

## The workflow

factory-kit never writes workflows into a project
([installation.md](installation.md)). Add this file as
`.github/workflows/test-guard.yml`. The run name carries the triggering
action, and the override reads it; keep the file name, the run name and
the `--workflow` value in step.

```yaml
name: Test guard

# The test guard (#79): fails a pull request that deletes a test file or
# a test support file, adds a skip or focus marker, or lowers a test
# file's assertion or test count. See docs/recipes/test-guard.md.
#
# labeled/unlabeled re-run it so the test-change-approved override is
# read on the current head. The run name records the triggering action:
# the guard binds an override to the latest opened, synchronize,
# reopened or edited run, so a label set before a head change never
# counts after it.
run-name: "test-guard ${{ github.event.action }} #${{ github.event.pull_request.number }}"

on:
  pull_request:
    types: [opened, synchronize, reopened, edited, labeled, unlabeled]

permissions:
  contents: read
  pull-requests: read
  issues: read
  actions: read

concurrency:
  group: test-guard-${{ github.event.pull_request.number }}
  cancel-in-progress: true

jobs:
  test-guard:
    # The job name is the required status-check context the
    # .factory-kit.yml manifest and branch protection reference.
    name: Test guard
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
        with:
          # The guard diffs the merge base against the head.
          fetch-depth: 0
      # The guard's code comes from the base revision, so a pull request
      # cannot edit the guard that judges it. The PR checkout above stays
      # the working tree the guard reads with git.
      - uses: actions/checkout@v4
        with:
          ref: ${{ github.event.pull_request.base.sha }}
          path: guard-base
          persist-credentials: false
      - uses: actions/setup-python@v5
        with:
          python-version: "3.14"
      - name: Run the test guard
        env:
          GH_TOKEN: ${{ github.token }}
          BASE_SHA: ${{ github.event.pull_request.base.sha }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
          PR_NUMBER: ${{ github.event.pull_request.number }}
          REPO: ${{ github.repository }}
          HEAD_REPO: ${{ github.event.pull_request.head.repo.full_name }}
          HEAD_REF: ${{ github.event.pull_request.head.ref }}
        # -P keeps the working directory (the PR head) off sys.path, so
        # PYTHONPATH alone decides which factory_kit runs. Fallback: the
        # bootstrap pull request that introduces the guard has no guard
        # in its base revision, so it runs the head checkout's code.
        run: |
          if [ -d guard-base/factory_kit/verification/testguard ]; then
            echo "test-guard: guard code from the base revision $BASE_SHA"
            export PYTHONPATH="$GITHUB_WORKSPACE/guard-base"
          else
            echo "test-guard: the base revision $BASE_SHA has no factory_kit/verification/testguard (bootstrap pull request): falling back to the head checkout's guard code"
            export PYTHONPATH="$GITHUB_WORKSPACE"
          fi
          python3 -P -m factory_kit.verification.testguard \
            --base "$BASE_SHA" --head "$HEAD_SHA" \
            --pr "$PR_NUMBER" --repo "$REPO" \
            --head-repo "$HEAD_REPO" --head-ref "$HEAD_REF" \
            --workflow test-guard.yml
```

The step passes every event value through `env:`; the head branch name
is chosen by whoever opened the pull request.

**In a target project.** The file above is this repository's own,
where the base checkout contains `factory_kit`. A target project's
does not (the step would fall back to the head, which has no kit
either), and the kit is not a package its CI can install
([installation.md](installation.md)). Check the kit out beside the
project and put it on `PYTHONPATH`; the guard still runs against the
project's checkout, its working directory. Replace the `guard-base`
checkout step with:

```yaml
      - uses: actions/checkout@v4
        with:
          repository: luongnv89/factory-kit
          ref: <40-hex factory-kit commit SHA>
          path: .factory-kit-src
```

and the guard step's `if`/`else` with
`export PYTHONPATH="$GITHUB_WORKSPACE/.factory-kit-src"`. Keep `-P`:
without it the working directory comes first on `sys.path`, and a
pull request that adds a `factory_kit/` directory would run its own
guard. Pin the kit to a commit as the manifest pins skills: a moving
ref would change the guard under the project's review. This variant is
not exercised by the test suite or a live run yet.

## Operator steps

1. Add the workflow above, and `"Test guard"` to
   `verification.required_checks.contexts` in `.factory-kit.yml`.
2. Add `Test guard` to the base branch's protection as a required
   status check. Until it does, readiness blocks with
   `verification-contract-unmet` and the merge guard with
   `required-checks-unprotected:Test guard`.
3. The manifest change rekeys `policy_digest`: pending approvals lapse
   with `policy-changed` and the registration waits until the new digest
   is authorized (see [operations.md](operations.md)).
4. Add a flow gate on `.github/workflows/**` to `.factory-kit.yml`
   (this repository's `security-areas` gate covers it), so a pull
   request that edits a workflow waits for a human. See
   [Known limits](#known-limits).

## Known limits

- **The check is matched by name.** Branch protection and
  `factory_kit/verification/contract.py` match the `Test guard`
  context by its name. Another workflow can publish a run with that
  name, and so can a pull request that edits `test-guard.yml`, because
  a `pull_request` run uses the head's workflow file. Mitigation: a
  flow gate on `.github/workflows/**` so a workflow edit needs a human
  (this repository has one in the `security-areas` gate; target
  projects should add one), and, where branch protection offers it,
  pinning the check's expected source (the GitHub Actions app) on the
  required check.
- **One login for operator and factory (#70).** While the operator and
  the factory share one GitHub login, the factory can set
  `test-change-approved` itself and pass the authorization check: the
  actor is the allowlisted login either way. The override is only as
  strong as that identity split; this is a known gap until #70
  separates them.
- **Any `edited` event voids the override.** `edited` is a head-change
  action, and GitHub sends it for a title or body edit too, not only a
  base-branch change. An edit after the label starts a newer head-change
  run, the label then predates it, and the override is denied with
  `label-predates-head`. Remove and re-apply the label after the edit.
