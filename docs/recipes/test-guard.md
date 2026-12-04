# Test guard — fail pull requests that weaken their tests (#79)

A green required check proves little when the pull request deleted the
failing test. The test guard is a required check that reads what a pull
request did to the tests and fails when it:

| Rule | Fails when |
|---|---|
| `test-deleted` | a file under the test globs is deleted, or renamed to a path outside them |
| `skip-marker-added` | a test file has more matches of a skip or focus pattern than before (a new test file: any match) |
| `assertions-lowered` | a changed test file has fewer matches of the assertion patterns than before |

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
- **By regex.** An assertion in a comment still counts, and
  `assert True` counts like any other. The guard catches the common
  ways to weaken tests, not every one; the review still reads the diff.
- **Config from the base.** Globs, patterns and the override's
  authorization come from `.factory-kit.yml` at the base revision,
  never the head, so a pull request cannot loosen its own guard or
  allowlist its own approver. The base manifest's `flow` group is not
  read, so a `flow.extends` base that only the operator host has cached
  does not stop the guard.

## Configuration

`verification.test_guard` is optional, and so is each of its keys. A
key left out takes the built-in default from
`factory_kit/verification/testguard/__init__.py`. Declaring the group
changes `policy_digest`; leaving it out keeps the digest.

| Key | Default |
|---|---|
| `test_globs` | Python `**/test_*.py`, `**/*_test.py`; JS/TS `**/*.test.{js,jsx,mjs,cjs,ts,tsx}`, `**/*.spec.{js,jsx,mjs,cjs,ts,tsx}`, `**/__tests__/**/*.{js,jsx,ts,tsx}`, one glob per extension (the glob syntax has no braces) |
| `skip_patterns` | `@unittest.skip`/`skipIf`/`skipUnless`/`expectedFailure`, `skipTest(`, `pytest.mark.skip`/`skipif`/`xfail`, `pytest.xfail(`, `.skip(`, `.only(`, and bare `xit(`, `xdescribe(`, `xtest(`, `fit(`, `fdescribe(` |
| `assertion_patterns` | `assert` as a word, `self.assert…(`, `expect(` |

Globs use the kit's glob syntax (`factory_kit/policy/globs.py`).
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
back to an earlier head, a reopen or an edit after the label voids it;
remove and re-add the label to approve the new head. Anything the guard
cannot read (the timeline, the workflow runs) denies, and the output
names the reason as `override-denied:<reason>`.

The guard only reads the pull request: it needs no write token, so it
works on pull requests from forks. While the operator and the factory
share one GitHub login (#70), the authorized actor is the operator
approving their own factory's pull request.

## The workflow

factory-kit never writes workflows into a project
([installation.md](installation.md)). Add this file as
`.github/workflows/test-guard.yml`. The run name carries the triggering
action, and the override reads it; keep the file name, the run name and
the `--workflow` value in step.

```yaml
name: Test guard

# The test guard (#79): fails a pull request that deletes a test file,
# adds a skip or focus marker, or lowers a test file's assertion count.
# See docs/recipes/test-guard.md.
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
        run: >-
          python3 -m factory_kit.verification.testguard
          --base "$BASE_SHA" --head "$HEAD_SHA"
          --pr "$PR_NUMBER" --repo "$REPO"
          --head-repo "$HEAD_REPO" --head-ref "$HEAD_REF"
          --workflow test-guard.yml
```

The step passes every event value through `env:`; the head branch name
is chosen by whoever opened the pull request.

**In a target project.** The file above is this repository's own, where
the checkout already contains `factory_kit`. A target project's
checkout does not, and the kit is not a package its CI can install
([installation.md](installation.md)). Check the kit out beside the
project and put it on `PYTHONPATH`; the guard still runs against the
project's checkout, its working directory. Add after the first
checkout step:

```yaml
      - uses: actions/checkout@v4
        with:
          repository: luongnv89/factory-kit
          ref: <40-hex factory-kit commit SHA>
          path: .factory-kit-src
```

and `PYTHONPATH: ${{ github.workspace }}/.factory-kit-src` to the
guard step's `env:`. Pin the kit to a commit as the manifest pins
skills: a moving ref would change the guard under the project's review.
This variant is not exercised by the test suite or a live run yet.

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
