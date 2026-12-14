#!/usr/bin/env python3
"""Test guard — fail a pull request that weakens its own tests (#79).

A green required check proves little when the pull request deleted the
failing test. The guard reads what the pull request did to the tests,
from git alone, and fails on any of four rules:

- ``test-deleted`` — a file under the test globs is deleted, or
  renamed to a path outside them; or a test support file
  (``__init__.py``, ``conftest.py`` by default) is deleted or renamed
  away from a directory that holds test files at both the merge base
  and the head (without its ``__init__.py``, ``unittest discover``
  silently skips a test package);
- ``skip-marker-added`` — a test file has more matches of a skip or
  focus pattern (``@unittest.skip``, ``pytest.mark.xfail``,
  ``.only(``, ``xit(``, …) than before;
- ``assertions-lowered`` — a changed test file has fewer matches of
  the assertion patterns (``assert``, ``self.assert*(``,
  ``expect(``) than before;
- ``tests-lowered`` — a changed test file has fewer matches of the
  test definition patterns (``def test…(`` and ``async def test…(``;
  ``it(``, ``test(`` and their ``.each``/``.only``/``.skip`` and
  ``x``/``f`` forms) than before, so renaming ``def test_x`` to
  ``def _test_x`` fails.

The diff runs from ``git merge-base <base> <head>`` to the head, so
tests the base branch gained after the pull request forked are not
read as deleted. Assertions are counted per file: moving assertions
from one file to another lowers the first file's count and fails.
Counting is by regex. Assertions and test definitions are counted
with whole-line comments left out (``#`` in ``.py``, ``//`` in
JS/TS), so commenting out a test body lowers the counts; a trailing
comment, a block comment or a docstring still counts.

Config and authorization come from the base revision's
``.factory-kit.yml``, never from the head, so a pull request cannot
loosen its own config or allowlist its own approver. (The guard's
code comes from the base checkout in the workflow, except on the
bootstrap pull request that introduces it; see
docs/recipes/test-guard.md.) ``verification.test_guard`` may set
``test_globs``, ``support_globs``, ``skip_patterns``,
``assertion_patterns`` and ``definition_patterns``; a key left out
takes the defaults below.

Override. When the guard fails and ``--pr`` is given, the
``test-change-approved`` label turns the failure into a pass, but
only when all of these hold (anything unreadable denies):

- the label's latest labeled/unlabeled timeline event is ``labeled``;
- its actor passes :func:`~factory_kit.config.schema.is_execution_authorized`
  on the base manifest — the opt-in authorization;
- the latest head-change run of the guard workflow for this pull
  request (title ``test-guard <opened|synchronize|reopened|edited>
  #<pr>``, set by the workflow's ``run-name``) is for the current
  head SHA;
- the label event's ``created_at`` is later than that run's
  ``created_at``. Both times are assigned by GitHub, so a label
  applied to an earlier head never counts for a later one.

Usage::

    python3 -m factory_kit.verification.testguard --base SHA --head SHA
        [--pr N --repo OWNER/NAME --head-repo OWNER/NAME
         --head-ref BRANCH --workflow test-guard.yml]

Run it from the repository's working tree. The JSON verdict goes to
stdout and one line per finding to stderr.

Exit codes (the kit's CLI vocabulary):

    0  passed, or failed with an authorized override
    1  findings and no override
    2  usage error
    3  invalid input — the base revision has no valid .factory-kit.yml
    4  unable — a git command failed
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime

from factory_kit.config import schema, yamlmini
from factory_kit.policy import globs
from factory_kit.recovery.poller import select_label_actor

__all__ = [
    "DEFAULT_ASSERTION_PATTERNS",
    "DEFAULT_DEFINITION_PATTERNS",
    "DEFAULT_SKIP_PATTERNS",
    "DEFAULT_SUPPORT_GLOBS",
    "DEFAULT_TEST_GLOBS",
    "OVERRIDE_LABEL",
    "RULES",
    "main",
]

RULES = ("test-deleted", "skip-marker-added", "assertions-lowered",
         "tests-lowered")

#: The label an authorized actor sets to accept a test change.
OVERRIDE_LABEL = "test-change-approved"

#: The manifest the guard reads at the base revision.
MANIFEST = ".factory-kit.yml"

DEFAULT_TEST_GLOBS = (
    # Python: unittest and pytest discovery names.
    "**/test_*.py", "**/*_test.py",
    # JS/TS: Jest, Vitest and Mocha names.
    "**/*.test.js", "**/*.test.jsx", "**/*.test.mjs", "**/*.test.cjs",
    "**/*.test.ts", "**/*.test.tsx",
    "**/*.spec.js", "**/*.spec.jsx", "**/*.spec.mjs", "**/*.spec.cjs",
    "**/*.spec.ts", "**/*.spec.tsx",
    "**/__tests__/**/*.js", "**/__tests__/**/*.jsx",
    "**/__tests__/**/*.ts", "**/__tests__/**/*.tsx",
)

#: Files a test package needs to be collected: without its
#: ``__init__.py`` ``unittest discover`` skips the package, and
#: ``conftest.py`` carries pytest fixtures and hooks.
DEFAULT_SUPPORT_GLOBS = ("**/__init__.py", "**/conftest.py")

DEFAULT_SKIP_PATTERNS = (
    r"@unittest\.(?:skip|skipIf|skipUnless|expectedFailure)\b",
    r"\bskipTest\(",
    r"\bpytest\.mark\.(?:skip|skipif|xfail)\b",
    r"\bpytest\.xfail\(",
    # pytest.skip(, it.skip(, describe.skip(, test.skip(
    r"\.skip\(",
    r"\.only\(",
    # A bare call, so sys.exit( and model.fit( do not match.
    r"(?<![\w.$])(?:xit|xdescribe|xtest|fit|fdescribe)\(",
)

DEFAULT_ASSERTION_PATTERNS = (
    r"\bassert\b",
    r"\bself\.assert\w*\(",
    r"\bexpect\(",
)

DEFAULT_DEFINITION_PATTERNS = (
    # Python: def test…( and async def test…( (unittest and pytest).
    r"\bdef\s+test\w*\s*\(",
    # JS/TS: it( and test(, their .each/.only/.skip/… forms (a call or
    # a tagged template), and the x/f-prefixed forms. A bare call, so
    # commit( and self.test( do not match.
    r"(?<![\w.$])[xf]?(?:it|test)"
    r"(?:\.(?:each|only|skip|todo|concurrent|failing))?[(`]",
)

#: The whole-line comment prefix per test file extension; counts of
#: assertions and test definitions leave those lines out.
_COMMENT_PREFIXES = {
    ".py": "#",
    ".js": "//", ".jsx": "//", ".mjs": "//", ".cjs": "//",
    ".ts": "//", ".tsx": "//", ".mts": "//", ".cts": "//",
}

_HEAD_CHANGE_ACTIONS = ("opened", "synchronize", "reopened", "edited")
_NWO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_WORKFLOW_RE = re.compile(r"^[A-Za-z0-9_.-]+\.ya?ml$")
_GH_TIMEOUT_S = 60


class _Unable(Exception):
    """A git read failed: exit 4."""


class _Invalid(Exception):
    """The base manifest is missing or invalid: exit 3."""


def _run(argv):
    return subprocess.run(argv, capture_output=True, text=True,
                          timeout=_GH_TIMEOUT_S, check=False)


# -- git ----------------------------------------------------------------------

def _git(*argv):
    try:
        proc = subprocess.run(["git", *argv], capture_output=True,
                              check=False)
    except OSError as exc:
        raise _Unable(f"git: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()[:200]
        raise _Unable(f"git {argv[0]} exited {proc.returncode}: {err}")
    return proc.stdout


def _resolve(rev):
    out = _git("rev-parse", "--verify", "--end-of-options",
               f"{rev}^{{commit}}")
    return out.decode().strip()


def _blob(sha, path):
    return _git("cat-file", "blob", f"{sha}:{path}").decode(
        "utf-8", "replace")


def _changes(merge_base, head):
    """``(status, old_path, new_path)`` for every changed path,
    renames detected."""
    out = _git("diff", "--name-status", "-M", "-z", "--no-color",
               merge_base, head).decode("utf-8", "surrogateescape")
    fields = out.split("\0")
    changes = []
    i = 0
    while i < len(fields) and fields[i]:
        status = fields[i][0]
        if status in "RC":
            changes.append((status, fields[i + 1], fields[i + 2]))
            i += 3
        else:
            changes.append((status, fields[i + 1], fields[i + 1]))
            i += 2
    return changes


def _tree(rev):
    """Every path at ``rev``, relative to the repo root like the diff."""
    out = _git("ls-tree", "--full-tree", "-r", "--name-only", "-z",
               rev).decode("utf-8", "surrogateescape")
    return [p for p in out.split("\0") if p]


# -- config -------------------------------------------------------------------

def _base_effective(base):
    """The validated manifest at the base revision.

    ``flow`` is left out before validation: the guard reads none of
    it, and a ``flow.extends`` base is only in the operator host's
    cache, never on a CI runner. Authorization is validated as written."""
    try:
        probe = subprocess.run(
            ["git", "cat-file", "-e", f"{base}:{MANIFEST}"],
            capture_output=True, check=False)
    except OSError as exc:
        raise _Unable(f"git: {exc}") from exc
    if probe.returncode != 0:
        raise _Invalid(f"the base revision {base[:12]} has no {MANIFEST} "
                       "— commit a valid manifest to the base branch")
    try:
        raw = yamlmini.load(_blob(base, MANIFEST))
    except yamlmini.ParseError as exc:
        raise _Invalid(f"{MANIFEST} at {base[:12]} does not parse: "
                       f"{exc}") from exc
    if isinstance(raw, dict):
        raw = {k: v for k, v in raw.items() if k != "flow"}
    try:
        return schema.validate(raw)
    except schema.ConfigError as exc:
        raise _Invalid(f"{MANIFEST} at {base[:12]} is invalid: "
                       f"{exc}") from exc


def _guard_config(effective):
    declared = effective["verification"].get("test_guard") or {}
    return {
        "test_globs": tuple(declared.get("test_globs")
                            or DEFAULT_TEST_GLOBS),
        "support_globs": tuple(declared.get("support_globs")
                               or DEFAULT_SUPPORT_GLOBS),
        "skip_patterns": tuple(re.compile(p) for p in
                               declared.get("skip_patterns")
                               or DEFAULT_SKIP_PATTERNS),
        "assertion_patterns": tuple(re.compile(p) for p in
                                    declared.get("assertion_patterns")
                                    or DEFAULT_ASSERTION_PATTERNS),
        "definition_patterns": tuple(re.compile(p) for p in
                                     declared.get("definition_patterns")
                                     or DEFAULT_DEFINITION_PATTERNS),
    }


# -- rules --------------------------------------------------------------------

def _count(pattern, text):
    return sum(1 for _ in pattern.finditer(text))


def _added_skips(config, before, after):
    return [f"{p.pattern} {_count(p, before)}->{_count(p, after)}"
            for p in config["skip_patterns"]
            if _count(p, after) > _count(p, before)]


def _code(path, text):
    """``text`` without its whole-line comments, by ``path``'s
    extension; unchanged for an extension the guard does not know."""
    dot = path.rfind(".")
    prefix = _COMMENT_PREFIXES.get(path[dot:] if dot > path.rfind("/")
                                   else "")
    if prefix is None:
        return text
    return "\n".join(line for line in text.split("\n")
                     if not line.lstrip().startswith(prefix))


def _total(patterns, text):
    return sum(_count(p, text) for p in patterns)


def find(config, merge_base, head):
    """The sorted ``{file, rule, detail}`` findings of the diff
    ``merge_base..head``."""
    def is_test(path):
        return globs.match_any(config["test_globs"], path)

    trees = {}

    def holds_tests(rev, directory):
        if rev not in trees:
            trees[rev] = [p for p in _tree(rev) if is_test(p)]
        prefix = f"{directory}/" if directory else ""
        return any(p.startswith(prefix) for p in trees[rev])

    def support_gone(path):
        """A support file left a directory whose tests stay behind."""
        if not globs.match_any(config["support_globs"], path):
            return False
        directory = path.rpartition("/")[0]
        return holds_tests(merge_base, directory) and \
            holds_tests(head, directory)

    findings = []
    for status, old, new in _changes(merge_base, head):
        if status == "D":
            if is_test(old):
                findings.append({"file": old, "rule": "test-deleted",
                                 "detail": "deleted"})
            elif support_gone(old):
                findings.append({"file": old, "rule": "test-deleted",
                                 "detail": "test support file deleted"})
            continue
        if status == "R" and is_test(old) and not is_test(new):
            findings.append({"file": old, "rule": "test-deleted",
                             "detail": f"renamed to {new}"})
            continue
        if status == "R" and not is_test(old) and support_gone(old):
            findings.append({"file": old, "rule": "test-deleted",
                             "detail": "test support file renamed to "
                                       f"{new}"})
        if not is_test(new):
            continue
        after = _blob(head, new)
        if status == "A" or (status in "RC" and not is_test(old)):
            before = ""
        else:
            before = _blob(merge_base, old)
        skips = _added_skips(config, before, after)
        if skips:
            findings.append({"file": new, "rule": "skip-marker-added",
                             "detail": "; ".join(skips)})
        if before:
            before, after = _code(old, before), _code(new, after)
            for rule, key in (("assertions-lowered", "assertion_patterns"),
                              ("tests-lowered", "definition_patterns")):
                was = _total(config[key], before)
                now = _total(config[key], after)
                if now < was:
                    findings.append({"file": new, "rule": rule,
                                     "detail": f"{was}->{now}"})
    return sorted(findings, key=lambda f: (f["file"], f["rule"]))


# -- override -----------------------------------------------------------------

def _gh_lines(runner, argv):
    """One JSON object per output line, or ``None`` when the read
    failed or any line is not an object."""
    try:
        proc = runner(argv)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    rows = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            return None
        if not isinstance(row, dict):
            return None
        rows.append(row)
    return rows


def _when(value):
    """A GitHub timestamp as an aware datetime, or ``None``."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value)
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def _latest_head_change(runs, *, pr, head_repo):
    """The newest guard run for this pull request that a head change
    started, or ``None``."""
    title = re.compile(rf"test-guard ({'|'.join(_HEAD_CHANGE_ACTIONS)})"
                       rf" #{pr}")
    latest = None
    for run in runs:
        prs = run.get("pull_requests")
        if run.get("head_repository") != head_repo:
            continue
        # Fork runs list no pull requests; same-repo runs may.
        if isinstance(prs, list) and prs and pr not in prs:
            continue
        if not isinstance(run.get("display_title"), str) or \
                not title.fullmatch(run["display_title"]):
            continue
        created = _when(run.get("created_at"))
        if created is None:
            return None
        key = (created, run.get("id") if isinstance(run.get("id"), int)
               else -1)
        if latest is None or key > latest[0]:
            latest = (key, run)
    return latest[1] if latest else None


def evaluate_override(runner, *, args, head, base_effective):
    """``{"label", "granted", "actor", "reasons"}`` — the override
    is granted only when ``reasons`` is empty."""
    label = OVERRIDE_LABEL
    result = {"label": label, "granted": False, "actor": None,
              "reasons": []}

    def deny(reason):
        result["reasons"].append(f"override-denied:{reason}")
        return result

    events = _gh_lines(runner, [
        "gh", "api", f"repos/{args.repo}/issues/{args.pr}/timeline",
        "--paginate", "--jq",
        '.[] | select(.event == "labeled" or .event == "unlabeled") | '
        "{event: .event, label: .label.name, actor: .actor.login, "
        "created_at: .created_at} | @json"])
    if events is None:
        return deny("timeline-unreadable")
    events = [e for e in events if e.get("label") == label]
    if not events:
        return deny("label-absent")
    if events[-1].get("event") != "labeled":
        return deny("label-removed")
    actor = select_label_actor(
        [e for e in events if e.get("event") == "labeled"], label)
    if actor is None:
        return deny("label-actor-unavailable")
    result["actor"] = actor
    if not schema.is_execution_authorized(base_effective,
                                          github_actor=actor):
        return deny("actor-unauthorized")
    labeled_at = _when(events[-1].get("created_at"))
    if labeled_at is None:
        return deny("timeline-unreadable")

    runs = _gh_lines(runner, [
        "gh", "api", "-X", "GET",
        f"repos/{args.repo}/actions/workflows/{args.workflow}/runs",
        "-f", "event=pull_request", "-f", f"branch={args.head_ref}",
        "-f", "per_page=100", "--paginate", "--jq",
        ".workflow_runs[] | {id: .id, head_sha: .head_sha, "
        "created_at: .created_at, display_title: .display_title, "
        "head_repository: .head_repository.full_name, "
        "pull_requests: [.pull_requests[]?.number]} | @json"])
    if runs is None:
        return deny("runs-unreadable")
    run = _latest_head_change(runs, pr=args.pr, head_repo=args.head_repo)
    if run is None:
        return deny("head-run-missing")
    if run.get("head_sha") != head:
        return deny("head-run-stale")
    if not labeled_at > _when(run["created_at"]):
        return deny("label-predates-head")
    result["granted"] = True
    return result


# -- CLI ----------------------------------------------------------------------

def _parser():
    parser = argparse.ArgumentParser(
        prog="python3 -m factory_kit.verification.testguard",
        description="Fail a pull request that deletes tests or their "
                    "support files, adds skip or focus markers, or "
                    "lowers a test file's assertion or test count "
                    "(#79).")
    parser.add_argument("--base", required=True,
                        help="base revision (the pull request's base SHA)")
    parser.add_argument("--head", required=True,
                        help="head revision (the pull request's head SHA)")
    parser.add_argument("--pr", type=int,
                        help="pull request number; enables the "
                             f"{OVERRIDE_LABEL} override")
    parser.add_argument("--repo", help="OWNER/NAME of the base repository "
                                       "(with --pr)")
    parser.add_argument("--head-repo",
                        help="OWNER/NAME the head branch lives in (with "
                             "--pr)")
    parser.add_argument("--head-ref",
                        help="head branch name (with --pr)")
    parser.add_argument("--workflow",
                        help="file name of the guard workflow, e.g. "
                             "test-guard.yml (with --pr)")
    return parser


def _check_override_args(parser, args):
    if args.pr is None:
        return
    if args.pr <= 0:
        parser.error("--pr must be a positive pull request number")
    for flag, value in (("--repo", args.repo),
                        ("--head-repo", args.head_repo)):
        if not value or not _NWO_RE.match(value):
            parser.error(f"{flag} OWNER/NAME is required with --pr")
    if not args.head_ref:
        parser.error("--head-ref BRANCH is required with --pr")
    if not args.workflow or not _WORKFLOW_RE.match(args.workflow):
        parser.error("--workflow FILE.yml is required with --pr, e.g. "
                     "--workflow test-guard.yml")


def main(argv=None, *, runner=_run):
    parser = _parser()
    args = parser.parse_args(argv)
    _check_override_args(parser, args)
    try:
        base, head = _resolve(args.base), _resolve(args.head)
        merge_base = _git("merge-base", base, head).decode().strip()
        effective = _base_effective(base)
        findings = find(_guard_config(effective), merge_base, head)
    except _Invalid as exc:
        print(f"test-guard: {exc}", file=sys.stderr)
        return 3
    except _Unable as exc:
        print(f"test-guard: {exc} — fetch both revisions (actions/"
              "checkout with fetch-depth: 0) and run from the "
              "repository", file=sys.stderr)
        return 4
    override = None
    if findings and args.pr is not None:
        override = evaluate_override(runner, args=args, head=head,
                                     base_effective=effective)
    if not findings:
        status = "passed"
    elif override and override["granted"]:
        status = "overridden"
    else:
        status = "failed"
    print(json.dumps({"status": status, "base": base, "head": head,
                      "merge_base": merge_base, "findings": findings,
                      "override": override}, indent=2, sort_keys=True))
    for f in findings:
        print(f"test-guard: {f['file']}: {f['rule']} ({f['detail']})",
              file=sys.stderr)
    for reason in (override or {}).get("reasons", ()):
        print(f"test-guard: {reason}", file=sys.stderr)
    if status == "failed":
        hint = (f"an authorized actor can set {OVERRIDE_LABEL} on the "
                "pull request" if args.pr is not None else
                "restore the tests, or run with --pr to allow the "
                f"{OVERRIDE_LABEL} override")
        print(f"test-guard: failed — {hint}", file=sys.stderr)
        return 1
    return 0
