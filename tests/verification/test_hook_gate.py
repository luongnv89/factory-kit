#!/usr/bin/env python3
"""Standalone checks for the base hook gate and test selector scripts."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts" / "base-hook-gate.py"
AFFECTED = ROOT / "scripts" / "affected-tests.py"
RELATED = ROOT / "scripts" / "related-tests.py"

YAML_STUB = "from json import JSONDecodeError as YAMLError, loads as safe_load\n"
PRE_COMMIT_STUB = """#!/bin/sh
set -eu
printf '%s\n' "$@" > "$LOGDIR/args"
for f in .pre-commit-config.yaml ruff.toml scripts/local_hook.py notes.txt; do
  cp "$f" "$LOGDIR/"
done
exit "${PC_EXIT:-0}"
"""


def clean_env():
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("GIT_"):
            del env[key]
    return env


class Repo:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True)
        self.git("init", "-q", "--initial-branch=main")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=test",
             "-c", "user.email=test@example.test",
             "-c", "commit.gpgsign=false", *args],
            check=True, capture_output=True, text=True,
            env=clean_env()).stdout.strip()

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def remove(self, path):
        (self.root / path).unlink()

    def read(self, path):
        return (self.root / path).read_text(encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")


BASE_HOOKS = {
    "default_stages": ["pre-commit"],
    "repos": [{
        "repo": "local",
        "hooks": [
            {"id": "local-check", "name": "local check",
             "entry": "python3 scripts/local_hook.py", "language": "system",
             "stages": ["pre-commit", "pre-push"]},
            {"id": "multi-stage", "name": "multi stage",
             "entry": "python3 scripts/local_hook.py", "language": "system",
             "stages": ["pre-commit", "pre-push", "manual"]},
        ],
    }],
}


def config_text(hooks=None):
    cfg = json.loads(json.dumps(BASE_HOOKS))
    if hooks is not None:
        cfg["repos"][0]["hooks"] = hooks
    return json.dumps(cfg, sort_keys=True)


def hook_repo(root, *, include_config=True, config=None):
    repo = Repo(root)
    if include_config:
        repo.write(".pre-commit-config.yaml", config or config_text())
    repo.write("ruff.toml", "base-rule = true\n")
    repo.write("scripts/local_hook.py", "print('base script')\n")
    repo.write("notes.txt", "base note\n")
    repo.base = repo.commit("base")
    repo.git("checkout", "-qb", "pr")
    return repo


class HookGateFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stub = self.root / "stub"
        self.logdir = self.root / "pre-commit-log"
        self.stub.mkdir()
        self.logdir.mkdir()
        (self.stub / "yaml.py").write_text(YAML_STUB, encoding="utf-8")
        pre_commit = self.stub / "pre-commit"
        pre_commit.write_text(PRE_COMMIT_STUB, encoding="utf-8")
        pre_commit.chmod(0o755)

    def run_gate(self, repo, *stages, pc_exit=0):
        env = clean_env()
        env["PATH"] = f"{self.stub}{os.pathsep}{env.get('PATH', '')}"
        env["PYTHONPATH"] = str(self.stub)
        env["LOGDIR"] = str(self.logdir)
        env["PC_EXIT"] = str(pc_exit)
        return subprocess.run(
            [sys.executable, str(GATE), "--base", repo.base,
             *(stages or ("pre-push",))],
            cwd=repo.root, env=env, capture_output=True, text=True)

    def recorded(self, filename):
        return (self.logdir / filename).read_text()

    def args(self):
        return (self.logdir / "args").read_text().splitlines()

    def expected_args(self, repo):
        return ["run", "--hook-stage", "pre-push", "--from-ref", repo.base,
                "--to-ref", "HEAD"]

    def test_base_without_config_bootstraps(self):
        repo = hook_repo(self.root / "repo", include_config=False)
        repo.write(".pre-commit-config.yaml", config_text())
        repo.commit("add hooks")
        proc = self.run_gate(repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("nothing to compare", proc.stdout)
        self.assertFalse((self.logdir / "args").exists())

    def test_invalid_base_fails_instead_of_bootstrapping(self):
        repo = hook_repo(self.root / "repo")
        repo.base = "0" * 40
        proc = self.run_gate(repo)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("git ls-tree failed", proc.stderr)
        self.assertNotIn("nothing to compare", proc.stdout)

    def test_ordinary_diff_skips(self):
        repo = hook_repo(self.root / "repo")
        repo.write("notes.txt", "ordinary PR note\n")
        repo.commit("ordinary change")
        proc = self.run_gate(repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("skipped", proc.stdout)
        self.assertFalse((self.logdir / "args").exists())

    def test_ruff_change_replays_base_and_restores_after_success_or_failure(self):
        for pc_exit, expected in ((0, 0), (1, 1)):
            with self.subTest(pc_exit=pc_exit):
                self.logdir = self.root / f"log-{pc_exit}"
                self.logdir.mkdir()
                repo = hook_repo(self.root / f"repo-{pc_exit}")
                repo.write("ruff.toml", "pr-rule = true\n")
                repo.commit("change ruff")
                proc = self.run_gate(repo, pc_exit=pc_exit)
                self.assertEqual(proc.returncode, expected, proc.stderr + proc.stdout)
                self.assertEqual(self.args(), self.expected_args(repo))
                self.assertEqual(self.recorded("ruff.toml"), "base-rule = true\n")
                self.assertEqual(self.recorded(".pre-commit-config.yaml"), config_text())
                self.assertEqual(repo.read("ruff.toml"), "pr-rule = true\n")

    def test_local_script_replays_base_while_other_pr_files_stay(self):
        repo = hook_repo(self.root / "repo")
        repo.write("scripts/local_hook.py", "print('pr script')\n")
        repo.write("notes.txt", "pr note\n")
        repo.commit("change local hook")
        proc = self.run_gate(repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.recorded("local_hook.py"), "print('base script')\n")
        self.assertEqual(self.recorded("notes.txt"), "pr note\n")
        self.assertEqual(repo.read("scripts/local_hook.py"), "print('pr script')\n")
        self.assertEqual(repo.read("notes.txt"), "pr note\n")
        self.assertEqual(self.args(), self.expected_args(repo))

    def test_hook_removal_or_stage_narrowing_fails_pre_push(self):
        base_hooks = BASE_HOOKS["repos"][0]["hooks"]
        cases = {
            "removed": [base_hooks[0]],
            "narrowed": [base_hooks[0], {**base_hooks[1], "stages": ["pre-commit"]}],
        }
        for name, hooks in cases.items():
            with self.subTest(name):
                repo = hook_repo(self.root / f"repo-{name}")
                repo.write(".pre-commit-config.yaml", config_text(hooks))
                repo.commit("weaken hooks")
                proc = self.run_gate(repo, "pre-push")
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn("multi-stage", proc.stdout)
                self.assertIn("pre-push", proc.stdout)

    def test_deleted_policy_files_stay_deleted_after_base_replay(self):
        repo = hook_repo(self.root / "repo")
        repo.remove(".pre-commit-config.yaml")
        repo.remove("ruff.toml")
        repo.commit("delete policy")
        proc = self.run_gate(repo)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse((repo.root / ".pre-commit-config.yaml").exists())
        self.assertFalse((repo.root / "ruff.toml").exists())

    def test_invalid_present_base_config_fails_closed(self):
        repo = hook_repo(self.root / "repo", config="repos: [\n")
        proc = self.run_gate(repo)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("invalid .pre-commit-config.yaml", proc.stderr)
        self.assertNotIn("nothing to compare", proc.stdout)

    def test_actual_pre_commit_contract(self):
        text = (ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
        stanzas = {part.splitlines()[0]: part.split("\n\n", 1)[0]
                   for part in text.split("      - id: ")[1:]}
        for hook in ("trailing-whitespace", "end-of-file-fixer", "check-added-large-files"):
            self.assertIn("stages: [pre-commit, pre-push, manual]", stanzas[hook], hook)
        self.assertIn("args: [--enforce-all]", stanzas["check-added-large-files"])
        self.assertIn("args: [--config, ruff.toml, --fix]", stanzas["ruff-check"])
        self.assertIn("always_run: true", stanzas["e2e-cli"])

    def test_debug_statements_hook_pinned_to_python314(self):
        # Read the committed config at HEAD, not the working tree: the base
        # hook gate replays the base branch's policy files over the PR diff
        # (scripts/base-hook-gate.py restores .pre-commit-config.yaml from
        # the base), so a working-tree read sees the base's unpinned config
        # during that replay and fails for the wrong reason. HEAD still
        # names the PR commit then, and a pin removal still fails here.
        text = subprocess.run(
            ["git", "-C", str(ROOT), "show", "HEAD:.pre-commit-config.yaml"],
            check=True, capture_output=True, text=True).stdout
        stanzas = {part.splitlines()[0]: part.split("\n\n", 1)[0]
                   for part in text.split("      - id: ")[1:]}
        self.assertIn("language_version: python3.14", stanzas["debug-statements"])

    def test_local_pre_push_hooks_pinned_to_python314(self):
        # HEAD, not the working tree, for the reason the debug-statements
        # test above gives. A system hook runs the machine's python3, which
        # cannot import the 3.14 codebase where it is older (#252).
        text = subprocess.run(
            ["git", "-C", str(ROOT), "show", "HEAD:.pre-commit-config.yaml"],
            check=True, capture_output=True, text=True).stdout
        stanzas = {part.splitlines()[0]: part.split("\n\n", 1)[0]
                   for part in text.split("      - id: ")[1:]}
        for hook in ("unittest-related", "unittest-affected", "e2e-cli"):
            self.assertIn("language: python\n", stanzas[hook], hook)
            self.assertIn("language_version: python3.14", stanzas[hook], hook)
            self.assertNotIn("language: system", stanzas[hook], hook)


TEST_MODULE = """import os
import unittest


class MarkerTest(unittest.TestCase):
    def test_write_marker(self):
        with open(os.environ[{env!r}], 'w', encoding='utf-8') as stream:
            stream.write({name!r})
"""


def selector_repo(root):
    repo = Repo(root)
    repo.write("tests/alpha/__init__.py", "")
    repo.write("tests/alpha/test_widget.py",
               TEST_MODULE.format(env="MARKER_ALPHA", name="alpha"))
    repo.write("tests/test_beta.py",
               TEST_MODULE.format(env="MARKER_BETA", name="beta"))
    repo.write("factory_kit/alpha/widget.py", "VALUE = 1\n")
    repo.write("docs/readme.md", "docs\n")
    repo.base = repo.commit("base")
    repo.git("checkout", "-qb", "pr")
    return repo


class SelectorScripts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def markers(self):
        return self.root / "alpha.marker", self.root / "beta.marker"

    def env(self, repo):
        env = clean_env()
        alpha, beta = self.markers()
        env["MARKER_ALPHA"] = str(alpha)
        env["MARKER_BETA"] = str(beta)
        env["PRE_COMMIT_FROM_REF"] = repo.base
        env["PRE_COMMIT_TO_REF"] = "HEAD"
        return env

    def seen(self):
        return {p.name for p in self.markers() if p.exists()}

    def run_script(self, repo, script, *args):
        return subprocess.run(
            [sys.executable, str(script), *args], cwd=repo.root,
            env=self.env(repo), capture_output=True, text=True)

    def test_alpha_source_selects_only_alpha_in_both_scripts(self):
        for script, args in ((AFFECTED, ()), (RELATED, ("factory_kit/alpha/widget.py",))):
            with self.subTest(script=script.name):
                for marker in self.markers():
                    marker.unlink(missing_ok=True)
                repo = selector_repo(self.root / f"repo-{script.name}")
                if script == AFFECTED:
                    repo.write("factory_kit/alpha/widget.py", "VALUE = 2\n")
                    repo.commit("change widget")
                proc = self.run_script(repo, script, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertEqual(self.seen(), {"alpha.marker"})

    def test_directly_changed_test_selects_itself_in_both_scripts(self):
        for script, args in ((AFFECTED, ()), (RELATED, ("tests/test_beta.py",))):
            with self.subTest(script=script.name):
                for marker in self.markers():
                    marker.unlink(missing_ok=True)
                repo = selector_repo(self.root / f"repo-test-{script.name}")
                if script == AFFECTED:
                    repo.write("tests/test_beta.py",
                               TEST_MODULE.format(env="MARKER_BETA", name="beta") + "\n")
                    repo.commit("change beta test")
                proc = self.run_script(repo, script, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertEqual(self.seen(), {"beta.marker"})

    def test_affected_runs_all_on_deletion_or_unknown_area(self):
        for name, mutate in (
                ("deletion", lambda repo: repo.remove("factory_kit/alpha/widget.py")),
                ("unknown", lambda repo: repo.write("factory_kit/core/thing.py", "X = 1\n"))):
            with self.subTest(name):
                for marker in self.markers():
                    marker.unlink(missing_ok=True)
                repo = selector_repo(self.root / f"repo-{name}")
                mutate(repo)
                repo.commit(name)
                proc = self.run_script(repo, AFFECTED)
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                self.assertEqual(self.seen(), {"alpha.marker", "beta.marker"})

    def test_docs_only_affected_and_unrelated_related_select_neither(self):
        repo = selector_repo(self.root / "repo-docs")
        repo.write("docs/readme.md", "changed docs\n")
        repo.commit("docs")
        proc = self.run_script(repo, AFFECTED)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.seen(), set())
        proc = self.run_script(repo, RELATED, "factory_kit/core/nothing.py", "docs/readme.md")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.seen(), set())


if __name__ == "__main__":
    unittest.main()
