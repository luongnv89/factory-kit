#!/usr/bin/env python3
"""``factorykit run``, ``setup`` and ``guard`` on the shared exit-code
table (issue #183; the table is docs/cli.md).

For each command:

- 3 — a missing or bad repository: a ``--repo`` (or ``FACTORYKIT_REPO``)
  that does not exist or is a regular file, and for the setup commands
  that write, no repository at all. The command stops before its core
  runs, with an ``error:`` line naming where the repository came from
  and a ``hint:`` line, and stdout stays empty. ``run`` launched without
  ``--repo`` from a directory with no manifest is 3 as well.
- 4 — an unexpected exception inside the command, reported as
  ``<Type>: <message>`` with a hint to re-run with ``-v``.
- 130 — Ctrl+C inside the command.

In process the command's core is faked at its seam: ``run_cli.build``
for run, ``setup_cli.CORES`` for setup and ``testguard.main`` for
guard. The bad-repository cases also run as ``python3 -m factory_kit``
subprocesses, so the exit code is the process's own.

Run:  python3 -m unittest tests.cli.test_command_exits -v
"""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import main as cli_main  # noqa: E402
from factory_kit.cli.exitcodes import ExitCode  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402
from factory_kit.setup import cli as setup_cli  # noqa: E402
from factory_kit.verification import testguard  # noqa: E402

from tests.cli.test_main import _env  # noqa: E402

#: One command line per command under test, after the global options.
#: Each needs nothing but a repository to reach its core.
COMMANDS = {
    "run tick": ("run", "tick"),
    "run watch": ("run", "watch", "--interval", "0", "--max-passes", "1"),
    "run status": ("run", "status"),
    "setup plan": ("setup", "plan"),
    "setup status": ("setup", "status"),
    "setup repair": ("setup", "repair", "--repaired-by", "op-1"),
    "guard": ("guard", "--base", "b1", "--head", "h1"),
}


class _Base(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.state = self.tmp / "state"
        self.file = self.tmp / "a-file"
        self.file.write_text("not a repository\n", encoding="utf-8")
        self.absent = self.tmp / "absent"
        patcher = mock.patch.dict(os.environ, _env(), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def factorykit(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli_main.main(["--state-dir", str(self.state), *argv])
        return code, out.getvalue(), err.getvalue()


class InProcess(_Base):
    """Each command with its core faked: 3, 4 and 130."""

    def setUp(self):
        super().setUp()
        self.calls = []
        self.raises = None

        def core(*args, **kwargs):
            self.calls.append(args)
            if self.raises is not None:
                raise self.raises
            raise AssertionError("the fake core only raises")

        for patch in (
                mock.patch.object(run_cli, "build", side_effect=core),
                mock.patch.object(run_cli, "observe_status",
                                  side_effect=core),
                mock.patch.dict(setup_cli.CORES,
                                dict.fromkeys(setup_cli.CORES, core)),
                mock.patch.object(testguard, "main", side_effect=core)):
            patch.start()
            self.addCleanup(patch.stop)

    def assert_input_error(self, code, out, err, needle):
        self.assertEqual(code, ExitCode.INPUT, err)
        self.assertEqual(out, "")
        error, hint, end = err.split("\n")
        self.assertRegex(error, r"^. error: ")
        self.assertIn(needle, error)
        self.assertTrue(hint.startswith("hint: pass --repo "), hint)
        self.assertEqual(end, "")
        self.assertEqual(self.calls, [], "the core ran")
        self.assertFalse(self.state.exists(), "the state directory was "
                                              "touched")

    def test_a_repo_that_does_not_exist_exits_3(self):
        for name, argv in COMMANDS.items():
            with self.subTest(command=name):
                code, out, err = self.factorykit(
                    "--repo", str(self.absent), *argv)
                self.assert_input_error(
                    code, out, err,
                    f"--repo {self.absent} is not a directory")

    def test_a_repo_that_is_a_file_exits_3(self):
        for name, argv in COMMANDS.items():
            with self.subTest(command=name):
                code, out, err = self.factorykit(
                    *argv, "--repo", str(self.file))
                self.assert_input_error(
                    code, out, err, f"--repo {self.file} is not a directory")

    def test_a_bad_factorykit_repo_variable_exits_3_and_names_it(self):
        for name, argv in COMMANDS.items():
            with self.subTest(command=name), mock.patch.dict(
                    os.environ, {"FACTORYKIT_REPO": str(self.absent)}):
                code, out, err = self.factorykit(*argv)
                self.assert_input_error(
                    code, out, err,
                    f"FACTORYKIT_REPO {self.absent} is not a directory")

    def test_setup_writing_commands_without_a_repo_exit_3(self):
        code, out, err = self.factorykit(*COMMANDS["setup repair"])
        self.assert_input_error(
            code, out, err, "factorykit setup repair needs the repository")
        self.assertIn("or set FACTORYKIT_REPO", err)

    def test_an_unexpected_exception_exits_4(self):
        self.raises = RuntimeError("boom")
        for name, argv in COMMANDS.items():
            with self.subTest(command=name):
                self.calls.clear()
                code, out, err = self.factorykit(
                    "--repo", str(self.repo), *argv)
                self.assertEqual(code, ExitCode.UNABLE, err)
                self.assertEqual(len(self.calls), 1, "the core never ran")
                self.assertIn("error: RuntimeError: boom\n", err)
                self.assertIn("hint: re-run with -v for the traceback", err)

    def test_ctrl_c_exits_130(self):
        self.raises = KeyboardInterrupt()
        for name, argv in COMMANDS.items():
            with self.subTest(command=name):
                self.calls.clear()
                before = os.getcwd()
                code, out, err = self.factorykit(
                    "--repo", str(self.repo), *argv)
                self.assertEqual(code, ExitCode.INTERRUPTED, err)
                self.assertEqual(len(self.calls), 1, "the core never ran")
                self.assertRegex(err, r"^. error: interrupted\n$")
                self.assertEqual(os.getcwd(), before)

    def test_ctrl_c_between_watch_passes_exits_130(self):
        driver = mock.MagicMock()
        driver.tick.side_effect = [
            {"recovery": None, "lane": None, "notifications": [],
             "stages": {}, "errors": [], "parks": [], "scored": []},
            KeyboardInterrupt()]
        run_cli.build.side_effect = None
        run_cli.build.return_value = driver
        code, out, err = self.factorykit(
            "--repo", str(self.repo), "run", "watch", "--interval", "0")
        self.assertEqual(code, ExitCode.INTERRUPTED, err)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertTrue(err.endswith("error: interrupted\n"), err)


class Subprocess(_Base):
    """``python3 -m factory_kit`` exits 3 for a bad repository."""

    def run_cli(self, *argv, cwd=None, **env):
        return subprocess.run(
            [sys.executable, "-m", "factory_kit", "--state-dir",
             str(self.state), *argv],
            capture_output=True, text=True, cwd=str(cwd or self.tmp),
            env=_env(HOME=str(self.tmp / "home"), **env), timeout=120)

    def test_a_bad_repo_exits_3_for_every_command(self):
        for name, argv in COMMANDS.items():
            for bad in (self.absent, self.file):
                with self.subTest(command=name, repo=bad.name):
                    proc = self.run_cli("--repo", str(bad), *argv)
                    self.assertEqual(proc.returncode, ExitCode.INPUT,
                                     proc.stderr)
                    self.assertEqual(proc.stdout, "")
                    self.assertIn(f"--repo {bad} is not a directory",
                                  proc.stderr)
        self.assertFalse(self.state.exists())

    def test_run_without_a_repo_or_manifest_exits_3(self):
        for name in ("run tick", "run status"):
            with self.subTest(command=name):
                proc = self.run_cli(*COMMANDS[name], cwd=self.repo)
                self.assertEqual(proc.returncode, ExitCode.INPUT,
                                 proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("error: manifest-", proc.stderr)
                self.assertIn("hint: pass --repo <the repository root>",
                              proc.stderr)

    def test_setup_writing_command_without_a_repo_exits_3(self):
        proc = self.run_cli(*COMMANDS["setup repair"], cwd=self.repo)
        self.assertEqual(proc.returncode, ExitCode.INPUT, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("factorykit setup repair needs the repository",
                      proc.stderr)


if __name__ == "__main__":
    unittest.main()
