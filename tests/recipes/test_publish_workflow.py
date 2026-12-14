#!/usr/bin/env python3
"""The PyPI publish workflow uploads only from a v* tag, through trusted
publishing, with nothing a pull request or an event value can steer
(#187).

- The only trigger is a push of a v* tag: no branch push, pull request,
  manual dispatch or schedule.
- The workflow token is read-only; only the publish job gets id-token:
  write, for the OIDC exchange, and it runs in the protected "pypi"
  environment. No repository secret, password or API token is read.
- Every job is bounded by timeout-minutes.
- No run: block expands a ${{ }} expression (the tag reaches its check
  through env:), every action is pinned to a full commit SHA, and the
  build tools are pinned to exact versions.
- The build refuses a tag that is not on main or that does not match
  factory_kit.VERSION.

The workflow file passes actionlint; it has no live run here.

Run:  PYTHONPATH=tests python3 -m unittest recipes.test_publish_workflow -v
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "publish.yml"
BUILD_TOOLS = (("build", "BUILD_VERSION"), ("twine", "TWINE_VERSION"),
               ("setuptools", "SETUPTOOLS_VERSION"))


def _text():
    return WORKFLOW.read_text(encoding="utf-8")


def _top(key, following):
    """The top-level key's block, up to the next top-level key."""
    text = _text()
    return text[text.index("\n" + key + ":"):text.index("\n" + following + ":")]


def _settings(block):
    """The block's lines under its key, stripped, without comments."""
    lines = (ln.strip() for ln in block.strip().split("\n")[1:])
    return [ln for ln in lines if ln and not ln.startswith("#")]


def _jobs():
    """job id -> its block of lines, from the two-space job keys under
    the top-level jobs: map."""
    lines = _text().split("\n")
    start = lines.index("jobs:") + 1
    jobs, current = {}, None
    for line in lines[start:]:
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if match:
            current = match.group(1)
            jobs[current] = []
        elif current is not None:
            jobs[current].append(line)
    return {job: "\n".join(body) for job, body in jobs.items()}


def _job_permissions(body):
    lines = body.split("\n")
    start = lines.index("    permissions:") + 1
    block = []
    for line in lines[start:]:
        if not line.startswith("      "):
            break
        block.append(line)
    return _settings("permissions:\n" + "\n".join(block))


def _runs(text):
    """The script of every run: key, single-line or block scalar (the
    lines indented deeper than the key)."""
    lines = text.split("\n")
    scripts = []
    for i, line in enumerate(lines):
        match = re.match(r"^(\s*(?:- )?)run:\s*(.*)$", line)
        if not match:
            continue
        indent, value = len(match.group(1)), match.group(2)
        if not re.match(r"^[|>][+-]?\s*$", value):
            scripts.append(value)
            continue
        body = []
        for following in lines[i + 1:]:
            if following.strip() and \
                    len(following) - len(following.lstrip()) <= indent:
                break
            body.append(following)
        scripts.append("\n".join(body))
    return scripts


def _env(name):
    match = re.search(r'^\s+' + name + r': "([^"]*)"\s*$', _text(), re.M)
    return match.group(1) if match else None


class TestTrigger(unittest.TestCase):
    def test_only_a_v_tag_push_triggers_it(self):
        on = _settings(_top("on", "permissions"))
        self.assertEqual(on, ["push:", "tags: ['v*']"])
        for trigger in ("branches", "pull_request", "pull_request_target",
                        "workflow_dispatch", "workflow_call", "schedule",
                        "release"):
            self.assertNotIn(trigger, "\n".join(on))


class TestPermissions(unittest.TestCase):
    def test_workflow_token_is_read_only(self):
        self.assertEqual(_settings(_top("permissions", "concurrency")),
                         ["contents: read"])

    def test_only_the_publish_job_gets_an_id_token(self):
        jobs = _jobs()
        self.assertEqual(sorted(jobs), ["build", "publish"])
        self.assertEqual(_text().count("id-token:"), 1)
        self.assertEqual(_job_permissions(jobs["publish"]),
                         ["id-token: write"])
        self.assertEqual(_job_permissions(jobs["build"]),
                         ["contents: read"])

    def test_publish_runs_in_the_pypi_environment_after_the_build(self):
        body = _jobs()["publish"]
        self.assertIn("    needs: build", body)
        self.assertRegex(body, r"(?m)^    environment:\n      name: pypi$")
        self.assertRegex(
            body, r"(?m)^      - uses: pypa/gh-action-pypi-publish@")

    def test_no_secret_password_or_token(self):
        text = _text()
        self.assertNotIn("secrets.", text)
        self.assertNotIn("GITHUB_TOKEN", text)
        self.assertNotRegex(
            text, r"(?m)^\s+(password|user|api-token|token|"
                  r"repository-url):")

    def test_every_job_is_bounded(self):
        for job, body in _jobs().items():
            self.assertRegex(body, r"(?m)^    timeout-minutes: \d+$", job)


class TestPinnedInputs(unittest.TestCase):
    def test_no_run_block_expands_an_expression(self):
        scripts = _runs(_text())
        self.assertGreaterEqual(len(scripts), 5)
        for script in scripts:
            self.assertNotIn("${{", script)

    def test_every_action_is_pinned_to_a_commit(self):
        uses = re.findall(r"(?m)^\s+(?:- )?uses:\s*(\S+)", _text())
        self.assertEqual(len(uses), 5)
        for ref in uses:
            self.assertRegex(ref, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")

    def test_build_tools_are_pinned(self):
        text = _text()
        for tool, variable in BUILD_TOOLS:
            self.assertRegex(_env(variable) or "", r"^\d+\.\d+\.\d+$")
            self.assertIn('"' + tool + "==${" + variable + '}"', text)
        build = _jobs()["build"]
        self.assertIn("python -m build --no-isolation", build)
        self.assertIn("twine check --strict dist/*", build)


class TestTagChecks(unittest.TestCase):
    def test_the_tag_must_be_on_main(self):
        build = _jobs()["build"]
        self.assertIn("fetch-depth: 0", build)
        self.assertTrue(any(
            'git merge-base --is-ancestor "$GITHUB_SHA" origin/main' in s
            for s in _runs(build)))

    def test_the_tag_must_match_the_version(self):
        build = _jobs()["build"]
        self.assertIn("          TAG: ${{ github.ref_name }}", build)
        check = [s for s in _runs(build) if "factory_kit.VERSION" in s]
        self.assertEqual(len(check), 1)
        self.assertIn('[ "$TAG" != "v$version" ]', check[0])
        self.assertIn("exit 1", check[0])


if __name__ == "__main__":
    unittest.main()
