#!/usr/bin/env python3
"""The ``factorykit`` root command (issue #175).

- AC1 — ``factorykit --help`` and ``factorykit --version`` exit 0. These
  run ``python3 -m factory_kit``, whose parser is ``prog="factorykit"``;
  the installed ``factorykit`` console script (pyproject.toml, #185)
  calls the same ``main``, and tests/release/test_packaging.py locks that
  target. The version line is ``factorykit <factory_kit.VERSION>``.
- ``--help`` and ``--version`` never resolve options or read the
  manifest: they exit 0 in a directory whose ``.factory-kit.yml`` has a
  bad ``cli.format``, with a bad ``FACTORYKIT_FORMAT`` set — either one
  is an exit-3 input error once a subcommand resolves its options.
- A bad flag is a usage error (exit 2); a bad variable is an input
  error (exit 3) that names the variable on stderr.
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

from factory_kit import VERSION  # noqa: E402
from factory_kit.cli import main as cli_main  # noqa: E402
from factory_kit.cli import options  # noqa: E402
from factory_kit.config import paths  # noqa: E402

#: Variables that would change what the CLI prints or resolves.
_SCRUBBED = ("FORCE_COLOR", "NO_COLOR", "PYTHON_COLORS", "TERM")


def _env(**extra):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("FACTORYKIT_") and key not in _SCRUBBED}
    env["PYTHONPATH"] = str(ROOT)
    env.update(extra)
    return env


class ModuleEntryPoint(unittest.TestCase):
    """``python3 -m factory_kit`` in a fresh temp directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)

    def run_cli(self, *args, **extra_env):
        return subprocess.run(
            [sys.executable, "-m", "factory_kit", *args],
            capture_output=True, text=True, cwd=str(self.cwd),
            env=_env(**extra_env), timeout=60)

    def test_help_exits_zero_and_lists_the_global_options(self):
        proc = self.run_cli("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("usage: factorykit"))
        for flag in ("--profile", "--state-dir", "--repo", "--format",
                     "--json", "--no-color", "--verbose", "--quiet",
                     "--version"):
            self.assertIn(flag, proc.stdout)
        for command in ("status", "doctor"):
            self.assertIn(command, proc.stdout)
        self.assertEqual(proc.stderr, "")

    def test_version_exits_zero_with_the_package_version(self):
        for flag in ("--version", "-V"):
            with self.subTest(flag=flag):
                proc = self.run_cli(flag)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout, f"factorykit {VERSION}\n")

    def test_help_and_version_never_read_the_manifest(self):
        (self.cwd / ".factory-kit.yml").write_text(
            "cli:\n  format: xml\n",
            encoding="utf-8")
        for flag in ("--version", "--help"):
            with self.subTest(flag=flag):
                proc = self.run_cli(flag, FACTORYKIT_FORMAT="xml")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stderr, "")

    def test_no_subcommand_prints_help_and_exits_zero(self):
        proc = self.run_cli(FACTORYKIT_FORMAT="xml")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("usage: factorykit"))
        self.assertEqual(proc.stderr, "")

    def test_valid_format_flag_is_accepted(self):
        proc = self.run_cli("--format", "json")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_bad_format_flag_is_a_usage_error(self):
        proc = self.run_cli("--format", "xml")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid choice: 'xml'", proc.stderr)
        self.assertEqual(proc.stdout, "")

    def test_unknown_flag_is_a_usage_error(self):
        proc = self.run_cli("--no-such-flag")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("unrecognized arguments: --no-such-flag",
                      proc.stderr)

    def test_unknown_subcommand_is_a_usage_error(self):
        proc = self.run_cli("no-such-subcommand")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid choice", proc.stderr)


class Dispatch(unittest.TestCase):
    """``main()`` resolves the options once a subcommand is given, and
    hands them to the subcommand's handler."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.seen = []

        def handler(args, opts):
            self.seen.append(opts)
            return 7

        def register(subparsers, parent):
            p = subparsers.add_parser("dummy", parents=[parent],
                                      help="test command")
            p.set_defaults(func=handler)

        for patcher in (
                mock.patch.object(cli_main, "COMMANDS", [register]),
                mock.patch.object(paths, "HERMES_HOME",
                                  self.repo / "hermes"),
                mock.patch.dict(os.environ, {}, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli_main.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_handler_gets_the_resolved_options_and_sets_the_exit(self):
        code, _, err = self.main("dummy", "--repo", str(self.repo),
                                 "--json")
        self.assertEqual((code, err), (7, ""))
        self.assertEqual(len(self.seen), 1)
        self.assertIsInstance(self.seen[0], options.Options)
        self.assertEqual(self.seen[0].format, "json")
        self.assertEqual(self.seen[0].repo, str(self.repo))

    def test_bad_format_variable_is_an_input_error(self):
        os.environ["FACTORYKIT_FORMAT"] = "xml"
        code, out, err = self.main("dummy", "--repo", str(self.repo))
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertEqual(self.seen, [])
        self.assertIn("error: FACTORYKIT_FORMAT must be text or json, "
                      "got 'xml'", err)
        self.assertIn("hint: set FACTORYKIT_FORMAT to text or json", err)
        self.assertNotIn("\x1b", err)

    def test_bad_manifest_format_is_an_input_error(self):
        (self.repo / ".factory-kit.yml").write_text(
            "cli:\n  format: xml\n", encoding="utf-8")
        code, _, err = self.main("dummy", "--repo", str(self.repo))
        self.assertEqual(code, 3)
        self.assertIn("cli.format must be text or json, got 'xml'", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
