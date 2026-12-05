# Security scanning — free scanners as required checks (#80)

Agents write code faster than a person can read it. This recipe adds
three free, open-source scanners as GitHub Actions jobs, so that a hard-coded
secret, an injectable pattern or a known-vulnerable dependency fails a
required check before a pull request can reach `awaiting-approval`.

| Check context | Scanner | Looks for | Fails on |
|---|---|---|---|
| `Gitleaks` | [Gitleaks](https://github.com/gitleaks/gitleaks) 8.30.1 | secrets in the commits the pull request adds | any finding not in `.gitleaksignore` |
| `Semgrep` | [Semgrep](https://github.com/semgrep/semgrep) 1.186.0 with the `p/default` registry pack | injectable patterns and other code findings | findings at or above `SEMGREP_THRESHOLD` not in `.semgrep-baseline.json` |
| `OSV-Scanner` | [OSV-Scanner](https://github.com/google/osv-scanner) 2.7.1 | known-vulnerable dependencies in lockfiles and manifests | vulnerabilities with a CVSS score at or above `OSV_THRESHOLD`, or with no score, not in `osv-scanner.toml` |

Everything is free. There is no Semgrep Cloud login, no Gitleaks licence
key and no other account: the jobs download pinned releases from public
URLs, check the Gitleaks and OSV-Scanner binaries against pinned SHA-256
sums, and use only the default `GITHUB_TOKEN` with `contents: read`.

## 1 — Copy the files

Copy these files from this repository into the target project, at the same
paths:

| File | Role |
|---|---|
| `.github/workflows/security.yml` | the three jobs; each job `name:` is a check context |
| `tools/security/scan_gate.py` | stdlib-only severity and baseline gate for Semgrep and OSV-Scanner |
| `.gitleaksignore` | accepted Gitleaks findings (start it empty) |
| `.semgrep-baseline.json` | accepted Semgrep findings (start it as `{"version": 1, "accepted": []}`) |
| `osv-scanner.toml` | accepted OSV-Scanner findings (comments only to start) |

`factory-setup` never adds or edits workflows (existing CI stays
authoritative), so this is a reviewed copy-in, in a pull request of its own.

The jobs run on every pull request and on pushes to `main`, with no
`paths:` filter and no `if:` skips. A required check must always
report, and the verification contract accepts only the `success`
conclusion: a skipped scanner would hold every pull request.

## 2 — Require the checks

Add the three contexts to the project's `.factory-kit.yml`, after the
project's own CI contexts:

```yaml
verification:
  required_checks:
    provider: github
    contexts: ["<your CI job>", "Gitleaks", "Semgrep", "OSV-Scanner"]
    conclusions: [success]
```

[The default manifest template](../examples/template.factory-kit.yml),
the file a new `.factory-kit.yml` starts from, already requires these
contexts: its live `contexts` value is the line above, and the kit's
config loader reads it as policy. The same line is in the CFG05 comment
of [the canonical manifest example](../examples/reference.factory-kit.yml),
whose live `contexts` value stays as it is: it is a test fixture for
money-mind's CI, which many tests load.

Then, as the repository owner, add the same three contexts to the base
branch's protection rule. Readiness compares the two lists, and a context
the manifest requires but protection does not is the
`verification-contract-unmet` blocker; the merge guard refuses the
merge for the same reason. The manifest is policy: editing
`required_checks` changes `policy_digest`, so pending
approvals lapse and the new digest must be authorized (see
[operations](operations.md)).

This repository requires all three in its own `.factory-kit.yml`.

## 3 — Severity thresholds

Each threshold is a job `env:` value in the workflow, so changing it is
a reviewed workflow change.

| Scanner | Setting | Default | Values |
|---|---|---|---|
| Gitleaks | none | — | Gitleaks has no severity levels; every finding fails |
| Semgrep | `SEMGREP_THRESHOLD` | `ERROR` | `INFO`, `WARNING`, `ERROR` — findings at or above it fail |
| OSV-Scanner | `OSV_THRESHOLD` | `HIGH` (CVSS 7.0) | `LOW` (0.1), `MEDIUM` (4.0), `HIGH` (7.0), `CRITICAL` (9.0) or a CVSS score from 0 to 10 |

The gate fails closed:

- Semgrep's own `--severity` flag matches one level exactly, so the
  workflow runs every rule and `scan_gate.py` keeps what is at or above
  the threshold. Semgrep's newer `LOW`/`MEDIUM`/`HIGH`/`CRITICAL`
  severities fold onto `INFO`/`WARNING`/`ERROR`/`ERROR`; any other
  severity fails whatever the threshold.
- An OSV vulnerability group without a CVSS score fails whatever the
  threshold.
- A scanner error fails the check: a Semgrep exit other than 0, an
  OSV-Scanner exit other than 0 (none found) or 1 (found), or a missing or
  malformed report (`scan_gate.py` exit 2).

**The Semgrep rule pack floats.** `SEMGREP_CONFIG: p/default` is fetched
from the Semgrep registry on every run (no login needed). The CLI version is
pinned, but the rules are not, so a rule added to the pack can fail a pull
request that changed nothing it would flag, and a registry outage fails the
check. The gate prints each failing rule id, so a new rule is easy to tell
from new code. Fix the code, or accept the finding through the baseline in a
reviewed pull request. To pin the rules instead, commit a rules file you are
allowed to use and point `SEMGREP_CONFIG` at it.

## 4 — Baseline files (accepted findings)

Each scanner has one file of accepted findings at the repository root.
Change them only through a reviewed pull request: an accepted finding is a
policy decision, and the pull request diff is where a person approves it.

### `.gitleaksignore`

One Gitleaks fingerprint per line, `<commit>:<file>:<rule>:<line>`;
lines starting with `#` are comments. Gitleaks reads it from the scanned
directory. Get a finding's fingerprint from a local run:

```sh
gitleaks git . --redact --no-banner --report-format json --report-path /tmp/gl.json
python3 -c 'import json; [print(f["Fingerprint"]) for f in json.load(open("/tmp/gl.json"))]'
```

Rotate a real secret before you accept anything: a secret in history stays
readable. This repository accepts six findings in `validate.md`, which
are commit SHAs, not keys.

### `.semgrep-baseline.json`

```json
{
  "version": 1,
  "accepted": [
    {
      "rule": "python.lang.security.audit.subprocess-shell-true.subprocess-shell-true",
      "path": "scripts/build.py",
      "lines_sha256": "<sha256 of the matched lines>",
      "reason": "Why this finding is accepted."
    }
  ]
}
```

An entry matches a finding with the same rule id, the same path and the
same matched source lines: `scan_gate.py` reads lines
`start.line`–`end.line` from the checked-out file, strips each line
and hashes them with SHA-256. Semgrep without a login writes
"requires login" in its own fingerprint and lines fields, so the gate never
uses them. A new finding of the same rule in the same file therefore still
fails, and so does a copy of an accepted line: each entry accepts one
finding. Editing an accepted line makes its entry stale (reported, not
fatal) and the finding fail again. A finding whose lines cannot be read
never matches. Every entry needs a non-empty `reason`.

Print entries for the current findings, then fill in each reason:

```sh
semgrep scan --config p/default --metrics=off --json --output /tmp/semgrep.json .
python3 tools/security/scan_gate.py semgrep /tmp/semgrep.json --threshold ERROR --suggest
```

This repository accepts six `ERROR` findings: SQL built from table or
column names in a fixed tuple (sqlite3 code that a SQLAlchemy rule flags) and
the extraction of a tar that `git archive` builds from the operator's
own verified commit.

### `osv-scanner.toml`

OSV-Scanner's own configuration file:

```toml
[[IgnoredVulns]]
id = "GHSA-xxxx-xxxx-xxxx"
ignoreUntil = 2027-06-30
reason = "Why this finding is accepted, and until when."
```

OSV-Scanner normally reads this file only from the directory of each
manifest it scans. The workflow passes it with `--config osv-scanner.toml`
so the root file applies to every manifest and lockfile in the repository.
Give every entry an `ignoreUntil` date so an accepted vulnerability
comes back for review. A stdlib-only repository has no lockfiles: the job
runs with `--allow-no-lockfiles` and passes.

## 5 — Seeded run: each scanner fails on a planted finding

Run this to check that each scanner fails on a planted finding. The planted
inputs are generated in a temporary repository at run time, never committed,
so this repository's own scans stay clean. The secret is random, so no real
credential is involved. Run it from this repository's root with the three
scanners installed at the pinned versions; it needs network access for the
Semgrep registry and the OSV database.

```sh
gate="$PWD/tools/security/scan_gate.py"
seed="$(mktemp -d)" && cd "$seed" && git init -q
git commit -q --allow-empty -m base

# 1. A secret: a random GitHub token-shaped string in a new commit.
python3 -c 'import secrets, string; a = string.ascii_letters + string.digits; print("TOKEN = %r" % ("ghp_" + "".join(secrets.choice(a) for _ in range(36))))' > config.py
# 2. A Semgrep-detectable pattern: user input reaching a shell.
printf 'import subprocess\nimport flask\napp = flask.Flask(__name__)\n\n@app.route("/run")\ndef run():\n    cmd = flask.request.args.get("cmd")\n    return subprocess.check_output(cmd, shell=True)\n' > app.py
# 3. A vulnerable dependency.
printf 'django==2.2.0\n' > requirements.txt
git add -A && git commit -q -m seeded

gitleaks git . --log-opts="HEAD~1..HEAD" --redact --no-banner --exit-code 1; echo "Gitleaks exit $?"
semgrep scan --config p/default --metrics=off --json --output semgrep.json . \
  && python3 "$gate" semgrep semgrep.json --threshold ERROR; echo "Semgrep gate exit $?"
osv-scanner scan source -r --allow-no-lockfiles --format json --output-file osv.json .
python3 "$gate" osv osv.json --threshold HIGH; echo "OSV gate exit $?"
```

Expected: each of the three prints exit `1`. Recorded on 2026-12-04
with Gitleaks 8.30.1, Semgrep 1.186.0 and OSV-Scanner 2.7.1: Gitleaks found
the `github-pat` token; Semgrep reported four `ERROR` findings, three on
`app.py` (`subprocess-injection`, `dangerous-subprocess-use`,
`subprocess-shell-true`) and `detected-github-token` on `config.py`;
OSV-Scanner reported django 2.2.0 with 24
vulnerability groups at CVSS 7.0 or above.

The same pass/fail rules are unit-tested offline against captured reports in
`tests/security/test_scan_gate.py`, and
`tests/recipes/test_security_workflow.py` checks that the workflow's job
names, the manifest contexts and this recipe agree.
