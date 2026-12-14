"""The shared exit-code table and the top-level error handler of the
``factorykit`` CLI (epic #174, issue #177).

Exit codes (every ``factorykit`` command):

    0    ok — the command ran and the answer is yes
    1    no — refused, not ready, a guard failed
    2    usage error — argparse rejected the command line
    3    input error — a bad variable, manifest or state value
    4    unable — the command could not run to an answer, including
         an unexpected exception
    130  interrupted — Ctrl+C

docs/cli.md documents the table and what each command does with it.

A command handler returns 0 or 1 itself and raises :class:`InputError`
or :class:`UnableError` for 3 or 4. :func:`run_guarded` turns those,
Ctrl+C and any other exception into the exit code and ``error:`` /
``hint:`` lines on stderr. argparse exits 2 for a usage error, and 0
for ``--help`` and ``--version``, by raising :class:`SystemExit`, which
:func:`run_guarded` never catches.
"""

import sys
import traceback
from collections.abc import Callable
from enum import IntEnum
from typing import TextIO

from . import style

__all__ = ["ExitCode", "InputError", "UnableError", "run_guarded"]


class ExitCode(IntEnum):
    """The exit-code table; see the module docstring."""

    OK = 0
    NO = 1
    USAGE = 2
    INPUT = 3
    UNABLE = 4
    INTERRUPTED = 130


class _CommandError(Exception):
    """An error a command reports as ``message``, with an optional
    ``hint`` that says how to fix it."""

    code = ExitCode.UNABLE

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class InputError(_CommandError):
    """A bad value the user gave: a variable, the manifest, state
    (exit 3)."""

    code = ExitCode.INPUT


class UnableError(_CommandError):
    """The command could not run to an answer (exit 4)."""

    code = ExitCode.UNABLE


def _report(stream: TextIO, message: str, hint: str | None, *, fmt: str,
            no_color: bool) -> None:
    mode = style.decide(stream, fmt=fmt, no_color=no_color)
    print(style.error_line(message, mode), file=stream)
    if hint:
        print(style.hint_line(hint, mode), file=stream)


def run_guarded(fn: Callable[[], int], *, verbose: int = 0,
                stream: TextIO | None = None, fmt: str = "text",
                no_color: bool = False) -> int:
    """Run ``fn`` and return its exit code, or the code of what it
    raised, reported on ``stream`` (default: ``sys.stderr`` at call
    time).

    :class:`InputError` gives 3 and :class:`UnableError` 4, each with
    its message and hint. Ctrl+C gives 130. Any other exception gives 4
    with its type and message; ``verbose`` above 0 also prints the
    traceback. ``fmt`` and ``no_color`` style the lines through
    :func:`factory_kit.cli.style.decide`, so a machine format keeps
    stderr plain. :class:`SystemExit` and every other
    :class:`BaseException` propagate.
    """
    out = sys.stderr if stream is None else stream
    try:
        return fn()
    except (InputError, UnableError) as exc:
        _report(out, exc.message, exc.hint, fmt=fmt, no_color=no_color)
        return exc.code
    except KeyboardInterrupt:
        _report(out, "interrupted", None, fmt=fmt, no_color=no_color)
        return ExitCode.INTERRUPTED
    except Exception as exc:
        text = str(exc)
        name = type(exc).__name__
        if verbose > 0:
            traceback.print_exc(file=out)
            hint = "the traceback above shows where it failed"
        else:
            hint = "re-run with -v for the traceback"
        _report(out, f"{name}: {text}" if text else name, hint, fmt=fmt,
                no_color=no_color)
        return ExitCode.UNABLE
