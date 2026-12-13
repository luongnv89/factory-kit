#!/usr/bin/env python3
"""The shared exit-code table and the top-level error handler (issue
#177).

- AC1 — subprocess tests cover exits 0, 2, 3, 4 and 130. 0 and 2 run
  the real ``python3 -m factory_kit``. The root command has no
  subcommand that fails, crashes or blocks yet, so 3, 4 and 130 run the
  real :func:`factory_kit.cli.main.main` in a child process through a
  ``-c`` harness that mounts a ``dummy`` subcommand: a bad
  ``FACTORYKIT_FORMAT`` gives 3, a handler that divides by zero gives 4,
  and a handler that raises KeyboardInterrupt, or sends itself a real
  SIGINT, gives 130.
- Each failing run prints ``error:`` (and ``hint:`` where there is
  one) on stderr, nothing on stdout, and no ESC byte, since stderr is a
  pipe.
- :func:`~factory_kit.cli.exitcodes.run_guarded` in process: the
  handler's own code passes through, typed errors carry their hint, a
  traceback only with ``-v``, and SystemExit is never caught.
"""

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

from factory_kit.cli import exitcodes  # noqa: E402
from factory_kit.cli.exitcodes import (  # noqa: E402
    ExitCode, InputError, UnableError, run_guarded)
from factory_kit.cli.options import OptionError  # noqa: E402

#: Variables that would change what the CLI prints or resolves.
_SCRUBBED = ("FORCE_COLOR", "NO_COLOR", "PYTHON_COLORS", "TERM")

#: The child for exits 3, 4 and 130: the real main() with a ``dummy``
#: subcommand whose handler does what argv[1] names.
_HARNESS = """
import signal
import sys

from factory_kit.cli import main as cli_main
from factory_kit.cli.exitcodes import ExitCode


def handler(args, opts):
    action = sys.argv[1]
    if action == "crash":
        return 1 // 0
    if action == "interrupt":
        raise KeyboardInterrupt
    if action == "sigint":
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.raise_signal(signal.SIGINT)
        raise AssertionError("SIGINT was not delivered")
    if action == "no":
        return ExitCode.NO
    return ExitCode.OK


def register(subparsers, parent):
    p = subparsers.add_parser("dummy", parents=[parent], help="test")
    p.set_defaults(func=handler)


cli_main.COMMANDS.append(register)
sys.exit(cli_main.main(["dummy", *sys.argv[2:]]))
"""


def _env(**extra):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("FACTORYKIT_") and key not in _SCRUBBED}
    env["PYTHONPATH"] = str(ROOT)
    env.update(extra)
    return env


class _Child(unittest.TestCase):
    """A child process in a fresh temp directory, so the repo's own
    ``.factory-kit.yml`` is never read."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)

    def run_child(self, args, **extra_env):
        return subprocess.run(
            [sys.executable, *args], capture_output=True, text=True,
            cwd=str(self.cwd), env=_env(**extra_env), timeout=60,
            check=False)

    def run_cli(self, *args, **extra_env):
        return self.run_child(["-m", "factory_kit", *args], **extra_env)

    def run_harness(self, action, *args, **extra_env):
        return self.run_child(
            ["-c", _HARNESS, action, "--repo", str(self.cwd),
             "--state-dir", str(self.cwd / "state"), *args], **extra_env)

    def assert_error(self, proc, code, error, hint=None):
        self.assertEqual(proc.returncode, code, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn(f"error: {error}\n", proc.stderr)
        if hint is not None:
            self.assertIn(f"hint: {hint}\n", proc.stderr)
        self.assertNotIn("\x1b", proc.stderr)


class ExitOk(_Child):
    """0 — success."""

    def test_version_exits_zero(self):
        proc = self.run_cli("--version")
        self.assertEqual(proc.returncode, ExitCode.OK, proc.stderr)
        self.assertEqual(proc.stderr, "")

    def test_help_exits_zero(self):
        proc = self.run_cli("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.startswith("usage: factorykit"))
        self.assertEqual(proc.stderr, "")

    def test_handler_codes_pass_through_the_guard(self):
        for action, code in (("ok", 0), ("no", 1)):
            with self.subTest(action=action):
                proc = self.run_harness(action)
                self.assertEqual(proc.returncode, code, proc.stderr)
                self.assertEqual((proc.stdout, proc.stderr), ("", ""))


class ExitUsage(_Child):
    """2 — argparse rejects the command line; the guard never sees it."""

    def test_unknown_flag_exits_two(self):
        proc = self.run_cli("--no-such-flag")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")
        self.assertIn("error: unrecognized arguments: --no-such-flag",
                      proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertNotIn("\x1b", proc.stderr)

    def test_unknown_subcommand_exits_two(self):
        proc = self.run_cli("no-such-subcommand")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")
        self.assertIn("invalid choice: 'no-such-subcommand'", proc.stderr)
        self.assertNotIn("\x1b", proc.stderr)


class ExitInput(_Child):
    """3 — a bad variable value, raised by resolve() inside the guard."""

    def test_bad_format_variable_exits_three(self):
        proc = self.run_harness("ok", FACTORYKIT_FORMAT="xml")
        self.assert_error(
            proc, 3, "FACTORYKIT_FORMAT must be text or json, got 'xml'",
            "set FACTORYKIT_FORMAT to text or json, or unset it")


class ExitUnable(_Child):
    """4 — an unexpected exception in a handler."""

    def test_crash_exits_four_without_a_traceback(self):
        proc = self.run_harness("crash")
        self.assert_error(proc, 4, "ZeroDivisionError: division by zero",
                          "re-run with -v for the traceback")
        self.assertNotIn("Traceback", proc.stderr)

    def test_crash_with_verbose_prints_the_traceback_first(self):
        proc = self.run_harness("crash", "-v")
        self.assert_error(proc, 4, "ZeroDivisionError: division by zero")
        self.assertTrue(proc.stderr.startswith(
            "Traceback (most recent call last):"), proc.stderr)
        self.assertIn("1 // 0", proc.stderr)
        self.assertNotIn("re-run with -v", proc.stderr)

    def test_json_flag_keeps_stderr_plain_under_force_color(self):
        proc = self.run_harness("crash", "--json", FORCE_COLOR="1")
        self.assert_error(proc, 4, "ZeroDivisionError: division by zero")

    def test_no_color_flag_keeps_stderr_plain_under_force_color(self):
        proc = self.run_harness("crash", "--no-color", FORCE_COLOR="1")
        self.assert_error(proc, 4, "ZeroDivisionError: division by zero")

    def test_json_from_the_variable_keeps_stderr_plain(self):
        # The guard styles with the resolved format, not the raw flag.
        proc = self.run_harness("crash", FACTORYKIT_FORMAT="json",
                                FORCE_COLOR="1")
        self.assert_error(proc, 4, "ZeroDivisionError: division by zero")

    def test_json_from_the_manifest_keeps_stderr_plain(self):
        (self.cwd / ".factory-kit.yml").write_text(
            "cli:\n  format: json\n", encoding="utf-8")
        proc = self.run_harness("crash", FORCE_COLOR="1")
        self.assert_error(proc, 4, "ZeroDivisionError: division by zero")

    def test_text_format_under_force_color_styles_stderr(self):
        proc = self.run_harness("crash", FORCE_COLOR="1")
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertIn("\x1b[", proc.stderr)


class ExitInterrupted(_Child):
    """130 — Ctrl+C, as an exception and as a real signal."""

    def test_keyboard_interrupt_exits_130(self):
        proc = self.run_harness("interrupt")
        self.assert_error(proc, 130, "interrupted")
        self.assertNotIn("Traceback", proc.stderr)

    def test_real_sigint_exits_130(self):
        proc = self.run_harness("sigint")
        self.assert_error(proc, 130, "interrupted")
        self.assertNotIn("Traceback", proc.stderr)


class Table(unittest.TestCase):

    def test_codes_match_the_table(self):
        self.assertEqual(
            {code.name: int(code) for code in ExitCode},
            {"OK": 0, "NO": 1, "USAGE": 2, "INPUT": 3, "UNABLE": 4,
             "INTERRUPTED": 130})

    def test_option_error_is_an_input_error(self):
        exc = OptionError("bad", hint="fix")
        self.assertIsInstance(exc, InputError)
        self.assertIsInstance(exc, ValueError)
        self.assertEqual((exc.message, exc.hint), ("bad", "fix"))


class RunGuarded(unittest.TestCase):
    """run_guarded() in process, on a StringIO stream (plain, ASCII)."""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def guard(self, fn, **kwargs):
        stream = io.StringIO()
        code = run_guarded(fn, stream=stream, **kwargs)
        return code, stream.getvalue()

    @staticmethod
    def raising(exc):
        def fn():
            raise exc
        return fn

    def test_return_value_passes_through(self):
        for value in (0, 1, 7):
            with self.subTest(value=value):
                self.assertEqual(self.guard(lambda: value), (value, ""))

    def test_input_error_with_hint_exits_three(self):
        code, err = self.guard(self.raising(
            InputError("bad value", hint="use a good one")))
        self.assertEqual(code, ExitCode.INPUT)
        self.assertEqual(err, "x error: bad value\nhint: use a good one\n")

    def test_input_error_without_hint_prints_one_line(self):
        code, err = self.guard(self.raising(InputError("bad value")))
        self.assertEqual((code, err), (3, "x error: bad value\n"))

    def test_option_error_exits_three(self):
        code, err = self.guard(self.raising(OptionError("bad", "fix")))
        self.assertEqual((code, err), (3, "x error: bad\nhint: fix\n"))

    def test_unable_error_exits_four(self):
        code, err = self.guard(self.raising(
            UnableError("lock held", hint="wait for the other run")))
        self.assertEqual(code, ExitCode.UNABLE)
        self.assertEqual(err, "x error: lock held\n"
                              "hint: wait for the other run\n")

    def test_keyboard_interrupt_exits_130(self):
        code, err = self.guard(self.raising(KeyboardInterrupt()))
        self.assertEqual((code, err), (130, "x error: interrupted\n"))

    def test_unexpected_exception_exits_four_with_its_type(self):
        code, err = self.guard(self.raising(RuntimeError("boom")))
        self.assertEqual((code, err), (
            4, "x error: RuntimeError: boom\n"
               "hint: re-run with -v for the traceback\n"))

    def test_unexpected_exception_without_a_message_names_its_type(self):
        code, err = self.guard(self.raising(RuntimeError()))
        self.assertEqual((code, err), (
            4, "x error: RuntimeError\n"
               "hint: re-run with -v for the traceback\n"))

    def test_verbose_prints_the_traceback_before_the_error(self):
        code, err = self.guard(self.raising(RuntimeError("boom")),
                               verbose=1)
        self.assertEqual(code, 4)
        self.assertTrue(err.startswith("Traceback (most recent call last):"))
        self.assertTrue(err.endswith(
            "x error: RuntimeError: boom\n"
            "hint: the traceback above shows where it failed\n"), err)

    def test_control_characters_and_non_ascii_are_escaped(self):
        code, err = self.guard(self.raising(
            InputError("café \x1b[31m'x'\n", hint="<b>\tok</b>")))
        self.assertEqual(code, 3)
        self.assertEqual(err, "x error: café \\x1b[31m'x'\\n\n"
                              "hint: <b>\\tok</b>\n")

    def test_system_exit_is_not_caught(self):
        stream = io.StringIO()
        with self.assertRaises(SystemExit) as ctx:
            run_guarded(self.raising(SystemExit(2)), stream=stream)
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(stream.getvalue(), "")

    def test_other_base_exceptions_are_not_caught(self):
        class Stop(BaseException):
            pass
        stream = io.StringIO()
        with self.assertRaises(Stop):
            run_guarded(self.raising(Stop()), stream=stream)
        self.assertEqual(stream.getvalue(), "")

    def test_default_stream_is_stderr_at_call_time(self):
        err = io.StringIO()
        with mock.patch.object(exitcodes.sys, "stderr", err):
            code = run_guarded(self.raising(InputError("bad")))
        self.assertEqual((code, err.getvalue()), (3, "x error: bad\n"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
