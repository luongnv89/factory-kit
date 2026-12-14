#!/usr/bin/env python3
"""The ``factorykit run watch`` pass line (issue #180).

:func:`factory_kit.cli.render.run.render_pass` over ``Driver.tick``
reports, at a fixed epoch so no clock is read:

- plain: one tab-separated ``pass`` record with a fixed field count;
- styled: symbol, pass, UTC time, lane outcome and counts on one line,
  fit to the width (the counts and the error's start at 80), the same
  with SGR stripped as at tier ``none``;
- a pass whose lane did not run shows ``-``; the first error is named,
  with how many more follow, redacted and escaped, so a newline, a tab
  or an escape code in it never splits the line or reaches the
  terminal; non-ASCII text is kept.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import style  # noqa: E402
from factory_kit.cli.render import run as render_run  # noqa: E402

from tests.cli.test_run import report  # noqa: E402
from tests.diagnostics.test_stage_view import _canaries  # noqa: E402

#: 2026-12-14T09:30:05Z.
AT = 1797240605.0
STAMP = "2026-12-14T09:30:05Z"


def mode(width=100, tier="none", glyphs="ascii"):
    return style.Mode(styled=True, tier=tier, glyphs=glyphs, width=width)


def plain(*args, **kwargs):
    return render_run.render_pass(*args, at=AT, mode=style.PLAIN, **kwargs)


class PlainRecord(unittest.TestCase):

    def test_an_idle_pass(self):
        self.assertEqual(plain(1, report()),
                         f"pass\t1\t{STAMP}\tidle\t0\t0\t0\t0\t-")

    def test_counts_and_the_first_error(self):
        line = plain(7, report(
            "limited", stages={"wk-1": [], "wk-2": []},
            dispatched=["wk-2"], parks=[{"work_key": "wk-3"}],
            errors=[{"stage": "lane", "error": "RuntimeError",
                     "detail": "boom"},
                    {"work_key": "wk-1", "error": "OSError",
                     "detail": "disk"}]))
        self.assertEqual(line.split("\t"), [
            "pass", "7", STAMP, "limited", "2", "1", "2", "1",
            "lane: RuntimeError: boom (+1 more)"])

    def test_a_pass_the_lane_did_not_run(self):
        self.assertEqual(plain(2, report(lane=False)).split("\t")[3:6],
                         ["-", "0", "0"])

    def test_control_characters_never_split_the_record(self):
        line = plain(1, report(errors=[
            {"work_key": "wk-1", "error": "E",
             "detail": "a\nb\tc\r\x1b[2Jd\\e"}]))
        self.assertNotIn("\n", line)
        self.assertNotIn("\x1b", line)
        fields = line.split("\t")
        self.assertEqual(len(fields), 9)
        self.assertEqual(fields[8],
                         "wk-1: E: a\\nb\\tc\\x0d\\x1b[2Jd\\\\e")

    def test_non_ascii_and_markup_are_kept(self):
        detail = "échec ✓ \"quoted\" 'it' <b>&amp;</b> 合"
        line = plain(1, report(errors=[
            {"stage": "lane", "error": "E", "detail": detail}]))
        self.assertEqual(line.split("\t")[8], f"lane: E: {detail}")

    def test_secrets_in_the_error_are_redacted(self):
        canary = _canaries()[0]
        line = plain(1, report(errors=[
            {"stage": "lane", "error": "E", "detail": f"token {canary}"}]))
        self.assertNotIn(canary, line)
        self.assertIn("token [redacted]", line)


class StyledLine(unittest.TestCase):

    def test_an_idle_pass(self):
        self.assertEqual(
            render_run.render_pass(3, report(), at=AT, mode=mode()),
            "+ pass 3  09:30:05Z  idle")

    def test_only_counts_that_are_not_zero_are_shown(self):
        line = render_run.render_pass(4, report(
            "limited", stages={"wk-1": [], "wk-2": []}, dispatched=["wk-2"]),
            at=AT, mode=mode())
        self.assertEqual(line,
                         "+ pass 4  09:30:05Z  limited  driven 2  dispatched 1")

    def test_the_symbol_follows_errors_then_parks(self):
        cases = ((report(errors=[{"stage": "lane", "error": "E"}],
                         parks=[{}]), "x"),
                 (report(parks=[{}]), "!"), (report(), "+"))
        for rep, glyph in cases:
            with self.subTest(glyph=glyph):
                line = render_run.render_pass(1, rep, at=AT, mode=mode())
                self.assertEqual(line[:2], f"{glyph} ")

    def test_the_error_ends_the_line_escaped(self):
        line = render_run.render_pass(1, report(errors=[
            {"stage": "lane", "error": "E", "detail": "a\nb"}]),
            at=AT, mode=mode())
        self.assertTrue(line.endswith("idle  errors 1  lane: E: a\\nb"), line)

    def test_counts_and_the_error_start_fit_at_80(self):
        line = render_run.render_pass(
            100, report("limited", parks=[{}], errors=[
                {"stage": "lane", "error": "E", "detail": "boom " * 40}]),
            at=AT, mode=mode(80))
        self.assertEqual(style.cell_width(line), 80)
        self.assertIn("  errors 1  parked 1  lane: E: boom", line)

    def test_a_long_line_is_fit_to_the_width(self):
        rep = report(errors=[{"stage": "lane", "error": "E",
                              "detail": "boom " * 40}])
        for width in (20, 40, 80):
            for tier in ("none", "16"):
                with self.subTest(width=width, tier=tier):
                    line = render_run.render_pass(
                        1, rep, at=AT, mode=mode(width, tier))
                    self.assertEqual(style.cell_width(line), width)
                    self.assertTrue(style.strip_sgr(line).endswith("..."))

    def test_color_adds_only_sgr(self):
        rep = report(errors=[{"stage": "lane", "error": "E"}], parks=[{}])
        colored = render_run.render_pass(1, rep, at=AT,
                                         mode=mode(tier="24bit"))
        self.assertIn("\x1b[", colored)
        self.assertEqual(style.strip_sgr(colored),
                         render_run.render_pass(1, rep, at=AT, mode=mode()))


if __name__ == "__main__":
    unittest.main()
