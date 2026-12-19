#!/usr/bin/env python3
"""The live-run recipes stay true to the code and to each other (#73).

- The support matrix and the installation recipe name the same skill
  pins, and those are the pins this repository's own `.factory-kit.yml`
  approves (the host the live run used).
- `docs/recipes/live-driver.md` documents every driver subcommand the
  issue names, and each is one the `factory_kit.run` parser accepts.
- `docs/recipes/github-pages-preview.md` names the schema's preview
  visibilities and the `github-pages` provider the schema supports.
- Every relative link in `docs/recipes/`, anchors included, resolves.

Run:  python3 -m unittest tests.recipes.test_recipe_docs -v
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RECIPES = ROOT / "docs" / "recipes"
sys.path.insert(0, str(ROOT))

from factory_kit.config import schema  # noqa: E402

SKILLS = ("issue-resolver", "issue-pr-review")
DRIVER_COMMANDS = ("tick", "watch", "status", "approve", "reject", "retry")
_LINK_RE = re.compile(r"\]\(([^)\s]+)\)")


def _read(name):
    return (RECIPES / name).read_text(encoding="utf-8")


def _manifest_pins():
    text = (ROOT / ".factory-kit.yml").read_text(encoding="utf-8")
    pins = {}
    for skill in SKILLS:
        match = re.search(
            rf'^\s+{re.escape(skill)}:\s*"([^"]+)"', text, re.M)
        if match:
            pins[skill] = match.group(1)
    return pins


def _doc_pins(text, row_label):
    row = next(line for line in text.splitlines()
               if line.startswith(f"| {row_label} |"))
    return {skill: re.search(rf"`{re.escape(skill)}: ([^`]+)`",
                             row).group(1)
            for skill in SKILLS}


def _slug(heading):
    """GitHub's heading anchor: lowercase, drop punctuation other than
    hyphens and spaces, then spaces become hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(
        " ", "-")


def _anchors(path):
    return {_slug(line.lstrip("#"))
            for line in path.read_text(encoding="utf-8").splitlines()
            if re.match(r"^#{1,6} ", line)}


class TestSkillPins(unittest.TestCase):
    def test_matrix_pins_match_the_repo_manifest(self):
        manifest = _manifest_pins()
        self.assertEqual(set(manifest), set(SKILLS))
        self.assertEqual(
            _doc_pins(_read("support-matrix.md"), "Skills (pinned)"),
            manifest)

    def test_installation_pins_match_the_matrix(self):
        self.assertEqual(
            _doc_pins(_read("installation.md"), "Skills"),
            _doc_pins(_read("support-matrix.md"), "Skills (pinned)"))


class TestLiveDriverRecipe(unittest.TestCase):
    def setUp(self):
        self.text = _read("live-driver.md")

    def test_documents_every_named_subcommand(self):
        for command in DRIVER_COMMANDS:
            self.assertIn(f"python3 -m factory_kit.run {command} ",
                          self.text, command)

    def test_subcommands_exist_in_the_parser(self):
        out = subprocess.run(
            [sys.executable, "-m", "factory_kit.run", "--help"],
            cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        for command in DRIVER_COMMANDS:
            self.assertRegex(out.stdout, rf"\b{command}\b")

    def test_names_every_build_refusal(self):
        cli = (ROOT / "factory_kit" / "run" / "cli.py").read_text(
            encoding="utf-8")
        codes = set(re.findall(r'Refusal\(\s*"([a-z-]+)"', cli))
        codes.update(schema.FLOW_BASE_CODES)
        self.assertIn("identity-unreadable", codes)
        for code in sorted(codes):
            self.assertIn(f"`{code}`", self.text, code)

    def test_exit_codes_match_the_cli(self):
        self.assertNotIn("`3` invalid input", self.text)
        self.assertNotIn("before any remote call", self.text)

    def test_operator_cli_channel_and_trust_caveat(self):
        self.assertIn("operator-cli", schema.APPROVAL_CHANNELS)
        self.assertIn("approval_channels: [operator-cli]", self.text)
        self.assertIn("trusts the local host", self.text)
        for reason in ("no-actor", "unknown-request",
                       "channel-not-enabled", "forged-actor",
                       "not-authorized"):
            self.assertIn(f"`{reason}`", self.text, reason)


class TestPagesRecipe(unittest.TestCase):
    def setUp(self):
        self.text = _read("github-pages-preview.md")

    def test_provider_is_supported(self):
        self.assertIn("github-pages", schema.SUPPORTED_PREVIEW_PROVIDERS)
        self.assertIn("provider: github-pages", self.text)

    def test_names_every_visibility(self):
        for visibility in schema.PREVIEW_VISIBILITIES:
            self.assertIn(f"`{visibility}`", self.text, visibility)

    def test_base_path_build_contract(self):
        for key in ("commands:", "output_dir:", "base_env:",
                    "previews/<preview_id>/", "factory-preview.json"):
            self.assertIn(key, self.text, key)


class TestRecipeLinks(unittest.TestCase):
    def test_relative_links_and_anchors_resolve(self):
        broken = []
        for doc in sorted(RECIPES.glob("*.md")):
            for target in _LINK_RE.findall(
                    doc.read_text(encoding="utf-8")):
                if re.match(r"^[a-z]+:", target):
                    continue
                path, _, anchor = target.partition("#")
                dest = (doc.parent / path).resolve() if path else doc
                if not dest.exists():
                    broken.append(f"{doc.name}: {target}")
                elif anchor and dest.suffix == ".md" and \
                        anchor not in _anchors(dest):
                    broken.append(f"{doc.name}: {target} (anchor)")
        self.assertEqual(broken, [])


class TestMigrationCheck(unittest.TestCase):
    SCRIPT = ROOT / "scripts" / "validate-migration.sh"
    PREREQUISITES = (
        "factory_kit/cli/commands/init.py",
        "factory_kit/config/paths.py",
        "docs/recipes/upgrade-repair.md",
        "docs/adapters/harness-matrix.md",
        ".agents/skills/verify/SKILL.md",
        ".agents/skills/verify/feature-map.md",
    )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.kit = self.root / "kit"
        self.home = self.root / "home"
        self.home.mkdir()
        self.copied_script = self.kit / "scripts" / self.SCRIPT.name
        self.copied_script.parent.mkdir(parents=True)
        shutil.copyfile(self.SCRIPT, self.copied_script)
        for name in self.PREREQUISITES:
            path = self.kit / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def run_check(self, *args, cwd):
        env = {
            **os.environ,
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.home / "state"),
            "PATH": str(Path(sys.executable).parent) + os.pathsep
            + os.environ["PATH"],
        }
        return subprocess.run(
            ["bash", str(self.copied_script), *args], cwd=cwd, env=env,
            capture_output=True, text=True, timeout=30)

    def snapshot(self):
        return {
            path: path.read_bytes() if path.is_file() else None
            for path in self.root.rglob("*")
        }

    def test_check_is_readonly_repeatable_and_cwd_neutral(self):
        with tempfile.TemporaryDirectory() as empty:
            before = self.snapshot()
            implicit = self.run_check(cwd=empty)
            self.assertEqual(implicit.returncode, 0, implicit.stderr)
            self.assertEqual(self.snapshot(), before)

            before = self.snapshot()
            explicit = self.run_check("--check", cwd=empty)
            self.assertEqual(explicit.returncode, 0, explicit.stderr)
            self.assertEqual(self.snapshot(), before)

            self.assertEqual(implicit.stdout, explicit.stdout)
            self.assertIn("[CHECK] Migration and verification prerequisites",
                          implicit.stdout)
            self.assertIn("[MANUAL]", implicit.stdout)
            self.assertEqual(list(Path(empty).iterdir()), [])

    def test_destructive_argument_is_rejected(self):
        with tempfile.TemporaryDirectory() as empty:
            before = self.snapshot()
            result = self.run_check("--run-destructive", cwd=empty)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(list(Path(empty).iterdir()), [])

    def test_missing_reference_fails_without_mutation(self):
        target = self.kit / "docs" / "adapters" / "harness-matrix.md"
        target.rename(target.with_name(target.name + ".missing"))
        before = self.snapshot()
        with tempfile.TemporaryDirectory() as empty:
            result = self.run_check(cwd=empty)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Missing: docs/adapters/harness-matrix.md",
                      result.stderr)
        self.assertEqual(self.snapshot(), before)

if __name__ == "__main__":
    unittest.main()
