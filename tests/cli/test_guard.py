#!/usr/bin/env python3
"""``factorykit guard`` passes the test guard's exit codes through
(issue #181).

- AC1 — exit-code passthrough. ``python3 -m factory_kit guard`` runs
  as a subprocess against throwaway git repositories and exits as
  ``python3 -m factory_kit.verification.testguard`` does: 0 with a
  ``passed`` verdict, 1 with a ``failed`` verdict naming the deleted
  test, 2 for a usage error, 3 for a base revision without a
  ``.factory-kit.yml``, and 4 when git cannot resolve a revision. Each
  case also checks the guard's own output, so a crash in the wrapper
  (exit 4 from the top-level handler) or the wrapper's own input error
  (exit 3) cannot pass for the guard's code. 130 runs in process:
  Ctrl+C inside the guard exits 130 and the working directory is
  restored.
- ``--github-repo`` reaches the guard as its ``--repo``; the global
  ``--repo`` picks the repository directory and is never forwarded.
- The ``--pr`` co-flags are checked with this command's flag names.

Run:  python3 -m unittest tests.cli.test_guard -v
"""

import argparse
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import main as cli_main  # noqa: E402
from factory_kit.cli.commands import guard  # noqa: E402
from factory_kit.cli.exitcodes import ExitCode  # noqa: E402
from factory_kit.verification import testguard  # noqa: E402

MANIFEST = (ROOT / "docs" / "examples" /
            "reference.factory-kit.yml").read_text(encoding="utf-8")

PY_TEST = (
    "import unittest\n"
    "\n"
    "\n"
    "class CalcTest(unittest.TestCase):\n"
    "    def test_add(self):\n"
    "        self.assertEqual(1 + 1, 2)\n"
)

#: Variables that would change what the CLI prints or resolves.
_SCRUBBED = ("FORCE_COLOR", "NO_COLOR", "PYTHON_COLORS", "TERM")


def _env():
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("FACTORYKIT_") and key not in _SCRUBBED}
    env["PYTHONPATH"] = str(ROOT)
    return env


class Repo:
    """A throwaway repository: main holds the manifest and a test,
    ``pr`` is the pull request branch."""

    def __init__(self, root, *, manifest=True):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "--initial-branch=main")
        if manifest:
            self.write(".factory-kit.yml", MANIFEST)
        self.write("tests/test_calc.py", PY_TEST)
        self.write("README.md", "calc\n")
        self.base = self.commit("base")
        self.git("checkout", "-q", "-b", "pr")

    def git(self, *argv):
        proc = subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=t",
             "-c", "user.email=t@example.test", "-c",
             "commit.gpgsign=false", *argv],
            capture_output=True, text=True, check=True)
        return proc.stdout.strip()

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")


def factorykit(*argv, cwd):
    return subprocess.run(
        [sys.executable, "-m", "factory_kit", *argv], cwd=cwd,
        capture_output=True, text=True, env=_env(), timeout=60,
        check=False)


def direct_guard(*argv, cwd):
    return subprocess.run(
        [sys.executable, "-m", "factory_kit.verification.testguard",
         *argv], cwd=cwd, capture_output=True, text=True, env=_env(),
        timeout=60, check=False)


class TestExitCodePassthrough(unittest.TestCase):
    """AC1 — each of the guard's exit codes comes out of
    ``factorykit guard`` unchanged, with the guard's own output."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = Repo(self.tmp / "repo")

    def guard(self, *extra, base=None, head="HEAD", cwd=None):
        return factorykit("guard", "--base", base or self.repo.base,
                          "--head", head, *extra,
                          cwd=cwd or self.repo.root)

    def assertNotWrapperError(self, proc):
        """The top-level handler reported nothing of its own."""
        self.assertNotIn("re-run with -v", proc.stderr)
        self.assertNotIn("error:", proc.stderr)

    def test_passed_exits_zero(self):
        self.repo.write("tests/test_more.py", PY_TEST)
        self.repo.commit("add a test")
        proc = self.guard()
        self.assertEqual(proc.returncode, ExitCode.OK, proc.stderr)
        verdict = json.loads(proc.stdout)
        self.assertEqual(verdict["status"], "passed")
        self.assertEqual(verdict["findings"], [])

    def test_findings_exit_one(self):
        self.repo.git("rm", "-q", "tests/test_calc.py")
        self.repo.commit("drop the test")
        proc = self.guard()
        self.assertEqual(proc.returncode, ExitCode.NO, proc.stderr)
        verdict = json.loads(proc.stdout)
        self.assertEqual(verdict["status"], "failed")
        self.assertEqual(
            [(f["file"], f["rule"]) for f in verdict["findings"]],
            [("tests/test_calc.py", "test-deleted")])
        self.assertIn("test-guard: tests/test_calc.py: test-deleted",
                      proc.stderr)
        self.assertNotWrapperError(proc)

    def test_same_verdict_and_code_as_the_guard_itself(self):
        self.repo.git("rm", "-q", "tests/test_calc.py")
        self.repo.commit("drop the test")
        wrapped = self.guard()
        direct = direct_guard("--base", self.repo.base, "--head", "HEAD",
                              cwd=self.repo.root)
        self.assertEqual(wrapped.returncode, direct.returncode)
        self.assertEqual(wrapped.stdout, direct.stdout)
        self.assertEqual(wrapped.stderr, direct.stderr)

    def test_missing_base_is_a_usage_error(self):
        proc = factorykit("guard", "--head", "HEAD", cwd=self.repo.root)
        self.assertEqual(proc.returncode, ExitCode.USAGE)
        self.assertIn("factorykit guard", proc.stderr)
        self.assertIn("--base", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_base_without_manifest_is_an_input_error(self):
        bare = Repo(self.tmp / "bare", manifest=False)
        bare.commit("next")
        proc = factorykit("guard", "--base", bare.base, "--head", "HEAD",
                          cwd=bare.root)
        self.assertEqual(proc.returncode, ExitCode.INPUT, proc.stderr)
        self.assertIn("test-guard:", proc.stderr)
        self.assertIn(".factory-kit.yml", proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertNotWrapperError(proc)

    def test_unresolvable_revision_is_unable(self):
        proc = self.guard(base="no-such-revision")
        self.assertEqual(proc.returncode, ExitCode.UNABLE, proc.stderr)
        self.assertIn("test-guard: git", proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertNotWrapperError(proc)

    def test_repo_option_picks_the_repository(self):
        """Launched from elsewhere, --repo names the repository the
        guard reads."""
        self.repo.git("rm", "-q", "tests/test_calc.py")
        self.repo.commit("drop the test")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        proc = self.guard("--repo", str(self.repo.root), cwd=elsewhere)
        self.assertEqual(proc.returncode, ExitCode.NO, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["status"], "failed")

    def test_missing_repo_directory_is_an_input_error(self):
        proc = self.guard("--repo", str(self.tmp / "absent"))
        self.assertEqual(proc.returncode, ExitCode.INPUT)
        self.assertIn("is not a directory", proc.stderr)
        self.assertEqual(proc.stdout, "")


class TestOverrideFlags(unittest.TestCase):
    """The --pr co-flags are checked with this command's names."""

    def run_cli(self, *argv):
        err = io.StringIO()
        with redirect_stderr(err), \
                mock.patch.object(testguard, "main") as guard_main:
            with self.assertRaises(SystemExit) as ctx:
                cli_main.main(["guard", "--base", "a", "--head", "b",
                               *argv])
        guard_main.assert_not_called()
        return ctx.exception.code, err.getvalue()

    def test_pr_without_github_repo_names_this_commands_flag(self):
        code, err = self.run_cli("--pr", "5")
        self.assertEqual(code, ExitCode.USAGE)
        self.assertIn("--github-repo OWNER/NAME is required with --pr",
                      err)
        self.assertIn("usage: factorykit guard", err)
        self.assertNotIn("factory_kit.verification.testguard", err)

    def test_pr_must_be_positive(self):
        code, err = self.run_cli("--pr", "0")
        self.assertEqual(code, ExitCode.USAGE)
        self.assertIn("--pr must be a positive", err)

    def test_pr_needs_head_ref_and_workflow(self):
        nwo = ("--github-repo", "o/n", "--head-repo", "o/n")
        code, err = self.run_cli("--pr", "5", *nwo)
        self.assertEqual(code, ExitCode.USAGE)
        self.assertIn("--head-ref BRANCH is required with --pr", err)
        code, err = self.run_cli("--pr", "5", *nwo, "--head-ref", "b",
                                 "--workflow", "not-a-workflow")
        self.assertEqual(code, ExitCode.USAGE)
        self.assertIn("--workflow FILE.yml is required with --pr", err)

    def test_values_follow_the_guards_own_patterns(self):
        """What the guard rejects exits 2 here with this command's
        names; what it accepts passes through to the guard."""
        good = {"--github-repo": "o/n", "--head-repo": "o/n",
                "--head-ref": "b", "--workflow": "test-guard.yml"}
        bad = [("--github-repo", "a/b/c"), ("--github-repo", "a b/c"),
               ("--head-repo", ""), ("--workflow", "x.txt"),
               ("--workflow", "dir/test-guard.yml")]
        for flag, value in bad:
            with self.subTest(flag=flag, value=value):
                argv = dict(good, **{flag: value})
                code, err = self.run_cli(
                    "--pr", "5", *[x for kv in argv.items() for x in kv])
                self.assertEqual(code, ExitCode.USAGE)
                self.assertIn(f"{flag} ", err)
                self.assertNotIn("factory_kit.verification.testguard", err)
        accepted = [("--workflow", "test-guard.yaml"),
                    ("--github-repo", "owner/name.with.dots"),
                    ("--head-repo", "my_org/re-po")]
        for flag, value in accepted:
            with self.subTest(flag=flag, value=value):
                argv = dict(good, **{flag: value})
                err = io.StringIO()
                with redirect_stderr(err), mock.patch.object(
                        testguard, "main", return_value=0) as guard_main:
                    code = cli_main.main(
                        ["guard", "--base", "a", "--head", "b", "--pr",
                         "5", *[x for kv in argv.items() for x in kv]])
                self.assertEqual(code, ExitCode.OK, err.getvalue())
                guard_main.assert_called_once()
                forwarded = "--repo" if flag == "--github-repo" else flag
                self.assertIn(f"{forwarded}={value}",
                              guard_main.call_args.args[0])


class TestInProcess(unittest.TestCase):
    """The argv the guard receives, the working directory, and 130."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo_dir = os.path.realpath(tmp.name)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("FACTORYKIT_")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv, side_effect=None):
        seen = {}

        def fake_main(guard_argv):
            seen["argv"] = guard_argv
            seen["cwd"] = os.path.realpath(os.getcwd())
            if side_effect is not None:
                raise side_effect
            return 1

        before = os.getcwd()
        err = io.StringIO()
        with redirect_stderr(err), \
                mock.patch.object(testguard, "main", fake_main):
            code = cli_main.main(["--repo", self.repo_dir, "guard",
                                  *argv])
        self.assertEqual(os.getcwd(), before)
        return code, seen, err.getvalue()

    def test_every_flag_is_forwarded_and_github_repo_becomes_repo(self):
        code, seen, _ = self.run_cli(
            "--base", "b1", "--head", "h1", "--pr", "7",
            "--github-repo", "owner/base", "--head-repo", "fork/head",
            "--head-ref", "feature", "--workflow", "test-guard.yml")
        self.assertEqual(code, ExitCode.NO)
        self.assertEqual(seen["argv"], [
            "--base=b1", "--head=h1", "--pr=7", "--repo=owner/base",
            "--head-repo=fork/head", "--head-ref=feature",
            "--workflow=test-guard.yml"])
        self.assertEqual(seen["cwd"], self.repo_dir)

    def test_global_repo_is_not_forwarded(self):
        _, seen, _ = self.run_cli("--base", "b1", "--head", "h1")
        self.assertEqual(seen["argv"], ["--base=b1", "--head=h1"])

    def test_a_value_starting_with_a_dash_stays_a_value(self):
        args = argparse.Namespace(base="-x", head="--y", pr=None,
                                  github_repo=None, head_repo=None,
                                  head_ref=None, workflow=None)
        self.assertEqual(guard.guard_argv(args),
                         ["--base=-x", "--head=--y"])

    def test_ctrl_c_exits_130_and_restores_the_directory(self):
        code, seen, err = self.run_cli("--base", "b1", "--head", "h1",
                                       side_effect=KeyboardInterrupt())
        self.assertEqual(code, ExitCode.INTERRUPTED)
        self.assertEqual(seen["cwd"], self.repo_dir)
        self.assertIn("interrupted", err)

    def test_a_crash_exits_4_and_restores_the_directory(self):
        code, _, err = self.run_cli("--base", "b1", "--head", "h1",
                                    side_effect=RuntimeError("boom"))
        self.assertEqual(code, ExitCode.UNABLE)
        self.assertIn("RuntimeError: boom", err)


if __name__ == "__main__":
    unittest.main()
