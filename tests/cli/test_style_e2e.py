#!/usr/bin/env python3
"""The btop style checks end to end, and ``--help`` at every level
(issue #184).

The btop spec (btop-style.md `7) is outside the repo. The renderer unit
tests in tests/cli/test_style.py cover checks 5-9; this module drives
the real commands for the others, mapped as in the #184 analysis:

- Check 1 — piped text (not a TTY) has no ESC byte, on stdout or stderr.
- Check 2 — ``--json`` and ``--format json`` have no ESC byte, even under
  ``FORCE_COLOR``, and parse as JSON.
- Check 3 — ``NO_COLOR`` and ``--no-color`` have no ESC byte, even under
  ``FORCE_COLOR``.
- Check 4 — ``FORCE_COLOR`` styles piped output with SGR codes, and the
  styling is the only difference from ``--no-color``. ``FORCE_COLOR=0``
  does not force it.
- Check 10 — under ``FORCE_COLOR`` and ``COLUMNS=40`` every styled line
  fits 40 cells (and 80, 60 and 24, the epic's other widths).
- Check 11 — piped output is identical at any ``COLUMNS``.

The commands: ``status`` in process over the seeded store of
tests/cli/test_status.py (the GitHub remote is patched), ``setup
status`` as a ``python3 -m factory_kit`` subprocess over an empty state
directory, and ``doctor`` in process over fake tools. A doctor line is
never cut (its docstring), so check 10 does not apply to it.

``--help`` at every level: the walk follows every subparser that
:func:`factory_kit.cli.main.build_parser` mounts, so a new subcommand is
covered without a change here. At each level ``--help`` exits 0 with a
usage line for that level, lists the level's options and writes nothing
to stderr; under ``FORCE_COLOR`` it has no ESC byte, alone or with
``--json``, ``--no-color`` or ``TERM=dumb``, and a usage error (exit 2)
keeps stderr free of ESC too. argparse colours help itself before any
option is read, so the root parser turns colour off for every level.
Help text is not width-checked: argparse wraps it at ``COLUMNS`` but
cannot break a bracketed option group, so a level's usage line can pass
40 cells.
"""

import argparse
import contextlib
import io
import json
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
from factory_kit.cli import style  # noqa: E402
from factory_kit.cli.commands import doctor  # noqa: E402

from tests.cli import test_status  # noqa: E402
from tests.cli.test_doctor import _probes  # noqa: E402
from tests.cli.test_main import _env  # noqa: E402
from tests.run.test_no_preview import _none_manifest  # noqa: E402

ESC = "\x1b"

#: The widths check 11 compares piped output across.
ANY_WIDTH = (200, 80, 60, 40, 24, 20)

#: The widths check 10 holds styled output to (40 is the issue's).
FIT_WIDTHS = (80, 60, 40, 24)


class StyleChecks:
    """Checks 1-4 and 11 for one command. A subclass is also a
    :class:`unittest.TestCase` and defines ``factorykit(*flags, **env)``,
    which runs the command with ``flags`` added and ``env`` set over a
    scrubbed environment (no ``FORCE_COLOR``, ``NO_COLOR``, ``TERM`` or
    ``FACTORYKIT_*``) and returns ``(exit code, stdout, stderr)``."""

    def assert_no_esc(self, out, err):
        self.assertNotIn(ESC, out)
        self.assertNotIn(ESC, err)

    def test_check1_piped_output_has_no_esc(self):
        code, out, err = self.factorykit()
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip())
        self.assert_no_esc(out, err)

    def test_check2_json_has_no_esc_even_under_force_color(self):
        for flags in (["--json"], ["--format", "json"]):
            with self.subTest(flags=flags):
                code, out, err = self.factorykit(*flags, FORCE_COLOR="1")
                self.assertEqual(code, 0, err)
                self.assert_no_esc(out, err)
                json.loads(out)

    def test_check3_no_color_has_no_esc_even_under_force_color(self):
        for flags, env in (([], {"NO_COLOR": "1"}), (["--no-color"], {}),
                           ([], {"NO_COLOR": "1", "COLUMNS": "40"})):
            with self.subTest(flags=flags, env=env):
                code, out, err = self.factorykit(*flags, FORCE_COLOR="1",
                                                 **env)
                self.assertEqual(code, 0, err)
                self.assertTrue(out.strip())
                self.assert_no_esc(out, err)

    def test_check4_force_color_styles_piped_output(self):
        code, styled, err = self.factorykit(FORCE_COLOR="1")
        self.assertEqual(code, 0, err)
        self.assertIn(ESC + "[", styled)
        self.assertNotIn(ESC, err)
        no_color = self.factorykit("--no-color", FORCE_COLOR="1")[1]
        self.assertEqual(style.strip_sgr(styled), no_color)
        self.assertNotEqual(no_color, self.factorykit()[1])

    def test_check4_force_color_zero_does_not_force_it(self):
        self.assertEqual(self.factorykit(FORCE_COLOR="0"),
                         self.factorykit())

    def test_check11_piped_output_is_the_same_at_any_width(self):
        base = self.factorykit()
        self.assertEqual(base[0], 0, base[2])
        for width in ANY_WIDTH:
            with self.subTest(columns=width):
                self.assertEqual(self.factorykit(COLUMNS=str(width)), base)


class FitChecks:
    """Check 10, for a command that draws a box at the terminal width."""

    def test_check10_styled_output_fits_the_columns(self):
        for width in FIT_WIDTHS:
            with self.subTest(columns=width):
                code, out, err = self.factorykit(FORCE_COLOR="1",
                                                 COLUMNS=str(width))
                self.assertEqual(code, 0, err)
                self.assertIn(ESC + "[", out)
                lines = out.rstrip("\n").split("\n")
                widest = max(style.cell_width(style.strip_sgr(line))
                             for line in lines)
                self.assertLessEqual(widest, width, out)


class Status(StyleChecks, FitChecks, unittest.TestCase):
    """``factorykit status`` in process over two seeded works."""

    # The fixture of tests/cli/test_status.py, borrowed method by method
    # so its tests are not collected twice.
    setUp = test_status.StatusCommand.setUp
    seed = test_status.StatusCommand.seed
    _status = test_status.StatusCommand.factorykit

    def factorykit(self, *flags, **env):
        if not getattr(self, "_seeded", False):
            self.seed()
            self._seeded = True
        with mock.patch.dict(os.environ, env):
            return self._status(*flags)


class SetupStatus(StyleChecks, FitChecks, unittest.TestCase):
    """``python3 -m factory_kit setup status`` over an empty state
    directory: the real entry point, stdout and stderr real pipes."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = tmp.name
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()

    def factorykit(self, *flags, **env):
        proc = subprocess.run(
            [sys.executable, "-m", "factory_kit", "setup", "status",
             "--state-dir", str(self.state), *flags],
            capture_output=True, text=True, encoding="utf-8",
            cwd=self.cwd, env=_env(**env), timeout=60)
        return proc.returncode, proc.stdout, proc.stderr


class Doctor(StyleChecks, unittest.TestCase):
    """``factorykit doctor`` in process over fake tools that all pass,
    with a valid manifest and a writable state directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        _none_manifest(self.repo / ".factory-kit.yml")
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        for patch in (
                mock.patch.object(doctor, "default_probes",
                                  side_effect=lambda: _probes()),
                mock.patch.dict(os.environ, _env(), clear=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def factorykit(self, *flags, **env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli_main.main(["doctor", "--repo", str(self.repo),
                                  "--state-dir", str(self.state), *flags])
        return code, out.getvalue(), err.getvalue()

    def test_every_check_passes_over_the_fake_tools(self):
        code, out, err = self.factorykit("--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual({c["level"] for c in json.loads(out)}, {"ok"})


def parser_levels(parser, path=()):
    """``(path, parser)`` for ``parser`` and every subparser below it,
    depth first; ``path`` is the command words after ``factorykit``."""
    yield path, parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from parser_levels(sub, (*path, name))


#: Levels the walk must reach, so it can never pass on an empty tree.
FLOOR = {(), ("status",), ("guard",), ("doctor",), ("run",),
         ("run", "watch"), ("run", "status"), ("setup",),
         ("setup", "plan"), ("setup", "status")}


class HelpAtEveryLevel(unittest.TestCase):
    """``--help`` at each level of the parser tree, in process."""

    def setUp(self):
        self.levels = list(parser_levels(cli_main.build_parser()))
        patch = mock.patch.dict(os.environ, _env(), clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def factorykit(self, *argv, **env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                code = cli_main.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_the_walk_reaches_every_mounted_level(self):
        paths = {path for path, _ in self.levels}
        self.assertLessEqual(FLOOR, paths)
        self.assertEqual(len(paths), len(self.levels))

    def test_help_exits_zero_with_the_level_usage_and_options(self):
        for path, parser in self.levels:
            with self.subTest(level=" ".join(path) or "factorykit"):
                code, out, err = self.factorykit(*path, "--help")
                self.assertEqual((code, err), (0, ""))
                prog = " ".join(("factorykit", *path))
                self.assertTrue(out.startswith(f"usage: {prog} "), out)
                for action in parser._actions:
                    if action.help == argparse.SUPPRESS:
                        continue
                    for option in action.option_strings:
                        self.assertIn(option, out)

    def test_help_has_no_esc_under_force_color(self):
        variants = (((), {}), (("--json",), {}), (("--no-color",), {}),
                    ((), {"TERM": "dumb"}), ((), {"COLUMNS": "40"}))
        for path, _ in self.levels:
            for flags, env in variants:
                with self.subTest(level=" ".join(path) or "factorykit",
                                  flags=flags, env=env):
                    code, out, err = self.factorykit(
                        *path, *flags, "--help", FORCE_COLOR="1", **env)
                    self.assertEqual(code, 0, err)
                    self.assertTrue(out.startswith("usage: "))
                    self.assertNotIn(ESC, out)
                    self.assertNotIn(ESC, err)

    def test_a_usage_error_at_any_level_has_no_esc_under_force_color(self):
        for path, _ in self.levels:
            with self.subTest(level=" ".join(path) or "factorykit"):
                code, out, err = self.factorykit(
                    *path, "--no-such-flag", FORCE_COLOR="1")
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("usage: factorykit", err)
                self.assertNotIn(ESC, err)


class HelpSubprocess(unittest.TestCase):
    """``python3 -m factory_kit ... --help`` at every level under
    ``FORCE_COLOR``: the real entry point, stdout a real pipe."""

    def run_cli(self, *argv, **env):
        return subprocess.run(
            [sys.executable, "-m", "factory_kit", *argv],
            capture_output=True, text=True, encoding="utf-8",
            env=_env(**env), timeout=60)

    def test_help_works_at_every_level(self):
        for path, _ in parser_levels(cli_main.build_parser()):
            with self.subTest(level=" ".join(path) or "factorykit"):
                proc = self.run_cli(*path, "--help", FORCE_COLOR="1")
                self.assertEqual((proc.returncode, proc.stderr), (0, ""))
                prog = " ".join(("factorykit", *path))
                self.assertTrue(proc.stdout.startswith(f"usage: {prog} "))
                self.assertNotIn(ESC, proc.stdout)

    def test_a_bad_format_flag_keeps_stderr_plain_under_force_color(self):
        proc = self.run_cli("status", "--format", "xml", FORCE_COLOR="1")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")
        self.assertIn("invalid choice: 'xml'", proc.stderr)
        self.assertNotIn(ESC, proc.stderr)


if __name__ == "__main__":
    unittest.main()
