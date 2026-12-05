#!/usr/bin/env python3
"""The security-scan recipe workflow, the manifests and the recipe agree
(#80).

- Each scanner is its own job, and each job name is a check context this
  repository's .factory-kit.yml requires; the default manifest template,
  docs/examples/template.factory-kit.yml, parses (through the kit's own
  config loader) to required contexts that end with the same three, and
  the canonical manifest example's CFG05 comment lists them too.
- The jobs run on every pull request: no paths filter and no skip
  condition, because a required check must always report.
- Only free tooling: pinned, checksum-verified public downloads, no
  repository secret, and nothing beyond a read-only GITHUB_TOKEN.
- OSV-Scanner reads the root osv-scanner.toml through --config (it would
  otherwise apply only beside a root manifest) and passes a repo with no
  lockfiles.
- docs/recipes/security-scanning.md names the same contexts, versions,
  thresholds and baseline files the workflow uses.

Run:  python3 -m unittest tests.recipes.test_security_workflow -v
"""

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.config import schema, yamlmini  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "security.yml"
RECIPE = ROOT / "docs" / "recipes" / "security-scanning.md"
REFERENCE = ROOT / "docs" / "examples" / "reference.factory-kit.yml"
TEMPLATE = ROOT / "docs" / "examples" / "template.factory-kit.yml"
CONTEXTS = ["Gitleaks", "Semgrep", "OSV-Scanner"]
BASELINES = (".gitleaksignore", ".semgrep-baseline.json",
             "osv-scanner.toml")


def _text(path):
    return path.read_text(encoding="utf-8")


def _code(value):
    """value as Markdown inline code."""
    return "`" + value + "`"


def _jobs():
    """job id -> its block of lines, from the two-space job keys under
    the top-level jobs: map."""
    lines = _text(WORKFLOW).split("\n")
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


def _job_name(body):
    return re.search(r"^    name: (.+)$", body, re.M).group(1).strip()


def _env(name):
    match = re.search(r'^\s+' + name + r': "([^"]*)"\s*$', _text(WORKFLOW),
                      re.M)
    return match.group(1) if match else None


class TestContexts(unittest.TestCase):
    def test_each_scanner_is_its_own_job_named_as_its_context(self):
        names = [_job_name(body) for body in _jobs().values()]
        self.assertEqual(names, CONTEXTS)

    def test_repo_manifest_requires_every_scanner_context(self):
        raw = yamlmini.load_file(ROOT / ".factory-kit.yml")
        checks = raw["verification"]["required_checks"]
        self.assertEqual(checks["contexts"],
                         ["Unit tests", "Test guard"] + CONTEXTS)
        self.assertEqual(checks["conclusions"], ["success"])
        # And the manifest is still valid policy.
        schema.load_manifest_file(ROOT / ".factory-kit.yml")

    def test_default_template_requires_every_scanner_context(self):
        # The default manifest template is loaded through the kit's own
        # parser and validator, so the contexts are live policy, not a
        # comment.
        effective = schema.load_manifest_file(TEMPLATE)
        checks = effective["verification"]["required_checks"]
        self.assertEqual(checks["provider"], "github")
        self.assertEqual(checks["contexts"][-3:], CONTEXTS)
        self.assertEqual(checks["conclusions"], ["success"])
        # The scanners follow the project's own CI context, as the recipe
        # says, and the raw file carries the same list.
        self.assertGreaterEqual(len(checks["contexts"]), 4)
        raw = yamlmini.load_file(TEMPLATE)
        self.assertEqual(
            raw["verification"]["required_checks"]["contexts"],
            checks["contexts"])

    def test_recipe_and_readme_name_the_default_template(self):
        link = "../examples/template.factory-kit.yml"
        self.assertIn(link, _text(RECIPE))
        self.assertIn("docs/examples/template.factory-kit.yml",
                      _text(ROOT / "README.md"))

    def test_reference_example_lists_the_scanner_contexts(self):
        # The live contexts value is a test fixture; the CFG05 comment is
        # the line a new manifest copies.
        match = re.search(r"^#\s+contexts: \[(.+)\]$", _text(REFERENCE),
                          re.M)
        self.assertIsNotNone(match)
        listed = re.findall(r'"([^"]+)"', match.group(1))
        self.assertEqual(listed[-3:], CONTEXTS)


class TestTriggers(unittest.TestCase):
    def test_runs_on_every_pull_request(self):
        text = _text(WORKFLOW)
        on = text[text.index("\non:"):text.index("\npermissions:")]
        self.assertIn("  pull_request:", on)
        for key in ("paths:", "paths-ignore:", "branches-ignore:",
                    "types:"):
            self.assertNotIn(key, on)

    def test_no_job_or_step_can_be_skipped(self):
        for job, body in _jobs().items():
            self.assertNotRegex(body, r"(?m)^\s+if:", job)
            self.assertNotIn("continue-on-error", body, job)


class TestFreeTooling(unittest.TestCase):
    def test_no_secret_or_write_permission(self):
        text = _text(WORKFLOW)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("GITLEAKS_LICENSE", text)
        self.assertNotIn("SEMGREP_APP_TOKEN", text)
        block = text[text.index("\npermissions:"):text.index("\nconcurrency:")]
        self.assertEqual(
            [ln.strip() for ln in block.strip().split("\n")[1:]],
            ["contents: read"])
        # No job widens the workflow's permissions.
        for job, body in _jobs().items():
            self.assertNotRegex(body, r"(?m)^\s+permissions:", job)

    def test_downloads_are_pinned_and_checksum_verified(self):
        for version, digest in (("GITLEAKS_VERSION", "GITLEAKS_SHA256"),
                                ("OSV_SCANNER_VERSION",
                                 "OSV_SCANNER_SHA256")):
            self.assertRegex(_env(version) or "", r"^\d+\.\d+\.\d+$")
            self.assertRegex(_env(digest) or "", r"^[0-9a-f]{64}$")
        self.assertRegex(_env("SEMGREP_VERSION") or "", r"^\d+\.\d+\.\d+$")
        self.assertEqual(_text(WORKFLOW).count("sha256sum -c -"), 2)
        self.assertIn('"semgrep==${SEMGREP_VERSION}"', _text(WORKFLOW))

    def test_semgrep_runs_without_a_login(self):
        body = _jobs()["semgrep"]
        self.assertIn("--metrics=off", body)
        self.assertNotIn("semgrep login", body)
        self.assertNotIn("semgrep ci", body)


class TestScannerCommands(unittest.TestCase):
    def test_gitleaks_scans_the_pull_request_commits(self):
        body = _jobs()["gitleaks"]
        self.assertIn("fetch-depth: 0", body)
        self.assertIn('range="FETCH_HEAD..HEAD"', body)
        self.assertIn("--exit-code 1", body)

    def test_osv_uses_the_root_config_and_allows_no_lockfiles(self):
        body = _jobs()["osv-scanner"]
        self.assertIn("--config osv-scanner.toml", body)
        self.assertIn("--allow-no-lockfiles", body)
        # Only exit 0 and 1 reach the gate.
        self.assertIn('[ "$code" -ne 0 ] && [ "$code" -ne 1 ]', body)

    def test_thresholds_go_through_the_gate(self):
        jobs = _jobs()
        self.assertIn("scan_gate.py semgrep", jobs["semgrep"])
        self.assertIn('--threshold "$SEMGREP_THRESHOLD"', jobs["semgrep"])
        self.assertIn("--baseline .semgrep-baseline.json", jobs["semgrep"])
        self.assertIn("scan_gate.py osv", jobs["osv-scanner"])
        self.assertIn('--threshold "$OSV_THRESHOLD"', jobs["osv-scanner"])
        self.assertTrue((ROOT / "tools/security/scan_gate.py").is_file())

    def test_baseline_files_exist(self):
        for name in BASELINES:
            self.assertTrue((ROOT / name).is_file(), name)


class TestRecipe(unittest.TestCase):
    def test_recipe_names_contexts_versions_thresholds_and_baselines(self):
        text = _text(RECIPE)
        for context in CONTEXTS:
            self.assertIn("| " + _code(context) + " |", text)
        for version in ("GITLEAKS_VERSION", "SEMGREP_VERSION",
                        "OSV_SCANNER_VERSION"):
            self.assertIn(_env(version), text)
        for setting in ("SEMGREP_THRESHOLD", "OSV_THRESHOLD"):
            row = next(ln for ln in text.splitlines()
                       if "| " + _code(setting) + " |" in ln)
            self.assertIn(_code(_env(setting)), row)
        for name in BASELINES:
            self.assertIn("### " + _code(name), text)

    def test_seeded_run_plants_all_three_findings(self):
        text = _text(RECIPE)
        self.assertIn("ghp_", text)
        self.assertIn("shell=True", text)
        self.assertIn("django==2.2.0", text)


if __name__ == "__main__":
    unittest.main()
