#!/usr/bin/env python3
r"""The btop style module behind the factorykit CLI (issue #176).

Acceptance mapping — AC1: renderer unit tests pass for btop checks
5-9. Each check is quoted as recorded in the #176 analysis;
btop-style.md §7 is outside the repo:

- Check 5 (TestCheck5Styled16): "styled 16-color Unicode output contains
  '\x1b[' and '╭─┐'." The box draws its title notch as ╭─┐title┌──╮, so
  the recorded '╭─┐' is asserted literally.
- Check 6 (TestCheck6AsciiGlyphs): "in the ASCII glyph set every
  character is below 0x80 ('+', '-', '|', '[', ']', '#', '.', '+ ! x',
  'x error:', '...', '; ')."
- Check 7 (TestCheck7Meter): "meter(value=50, width=10, tier none) ==
  '■'*5 + '·'*5 + ' 50%'. Cell i is filled when value >=
  floor(i*100/width + 0.5), using math.floor rather than Python's
  round()."
- Check 8 (TestCheck8Escaping): "a value holding ESC and TAB, rendered
  plain and styled with tier none, leaves no raw ESC in either output,
  and the plain record keeps its field count. C0, DEL and C1 characters
  are escaped as visible '\t', '\n', '\xNN', and plain output also
  escapes '\' as '\\'."
- Check 9 (TestCheck9WidthTiers): "render the widest table at 80, 60,
  40 and 24. After strip_sgr, no line measured with cell_width is wider
  than the width. At 40 and 24 every field of every record appears. At
  60 the hidden line, or its wrapped continuation, names each hidden
  column." No command ships in #176, so the subject is a fixture table
  shaped like the stage and work tables of ``views.stage_view``.

The supporting classes pin the spec §2 decision precedence through
injected env dicts and fake streams, the theme tiers, status symbols,
error and hint lines, and cell widths. Every renderer takes an explicit
``Mode``, so no test needs a TTY.
"""

import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import style  # noqa: E402
from factory_kit.cli.style import Column, Mode  # noqa: E402

ESC = "\x1b"
U16 = Mode(styled=True, tier="16", glyphs="unicode", width=80)
UNONE = Mode(styled=True, tier="none", glyphs="unicode", width=80)
ANONE = Mode(styled=True, tier="none", glyphs="ascii", width=80)
WIDTHS = (80, 60, 40, 24)

# Shaped like views.stage_view: a stage table (stage + work priority 1,
# a share meter, the oldest age) and a work table (issue + stage + state
# priority 1, age, tries, last event).
STAGE_COLUMNS = [Column("stage"), Column("work"),
                 Column("share", priority=2, kind="meter"),
                 Column("oldest", priority=3)]
STAGE_ROWS = [["implement", "3", 42, "2d4h"],
              ["verify", "1", 7, "12m"],
              ["approve", "0", 0, "-"]]
WORK_COLUMNS = [Column("issue"), Column("stage"), Column("state"),
                Column("age", priority=2), Column("tries", priority=3),
                Column("last event", priority=3)]
WORK_ROWS = [["#1234", "implement", "awaiting-approval", "3h12m", "2/3",
              "pr.published 4m"],
             ["#7", "verify", "active", "45s", "1/3", "合并请求已发布"],
             ["#88", "approve", "parked", "2d", "3/3", "gate.expired 1h"]]
FIXTURES = {"stage": (STAGE_COLUMNS, STAGE_ROWS),
            "work": (WORK_COLUMNS, WORK_ROWS)}


def _mode(width, tier="none", glyphs="unicode"):
    return Mode(styled=True, tier=tier, glyphs=glyphs, width=width)


def _squash(text):
    return re.sub(r"\s", "", text)


class FakeStream:
    """The two stream attributes ``decide`` reads, plus ``fileno``."""

    def __init__(self, *, tty=False, encoding="utf-8", fd=None):
        self._tty = tty
        self.encoding = encoding
        self._fd = fd

    def isatty(self):
        return self._tty

    def fileno(self):
        if self._fd is None:
            raise OSError("no file descriptor")
        return self._fd


class TestCheck5Styled16(unittest.TestCase):
    r"""Check 5: "styled 16-color Unicode output contains '\x1b[' and
    '╭─┐'" (as recorded in the #176 analysis; btop-style.md §7 is
    outside the repo)."""

    def test_box_carries_sgr_and_the_notched_corner(self):
        out = "\n".join(style.box("stages", ["implement  3"], mode=U16))
        self.assertIn("\x1b[", out)
        self.assertIn("╭─┐", style.strip_sgr(out))
        self.assertIn("┌", style.strip_sgr(out.splitlines()[0]))
        self.assertTrue(style.strip_sgr(out.splitlines()[0]).endswith("╮"))

    def test_table_carries_sgr_and_the_notched_corner(self):
        out = "\n".join(style.table(STAGE_COLUMNS, STAGE_ROWS, U16,
                                    title="stages"))
        self.assertIn("\x1b[", out)
        self.assertIn("╭─┐stages┌", style.strip_sgr(out))

    def test_footer_sits_in_a_bottom_notch(self):
        out = style.box("stages", ["x"], footer="q quit", mode=UNONE)
        self.assertTrue(out[-1].startswith("╰─┘q quit└"))
        self.assertTrue(out[-1].endswith("╯"))


class TestCheck6AsciiGlyphs(unittest.TestCase):
    """Check 6: "in the ASCII glyph set every character is below 0x80
    ('+', '-', '|', '[', ']', '#', '.', '+ ! x', 'x error:', '...',
    '; ')" (as recorded in the #176 analysis; btop-style.md §7 is
    outside the repo)."""

    def _everything(self, tier):
        mode = _mode(80, tier, "ascii")
        out = style.box("stages", ["implement"], footer="q quit",
                        mode=mode)
        out.append(style.meter(50, 10, mode))
        out += [style.status(level, level, mode) for level in style.LEVELS]
        out += [style.symbol(level, mode) for level in style.LEVELS]
        out.append(style.error_line("boom", mode))
        out.append(style.hint_line("pass --help", mode))
        out.append(style.fit("abcdefghij", 6, mode))
        for width in WIDTHS:
            for columns, rows in FIXTURES.values():
                ascii_rows = [[v.replace("合并请求已发布", "pr.merged")
                               if isinstance(v, str) else v for v in row]
                              for row in rows]
                out += style.table(columns, ascii_rows, mode, width=width,
                                   title="work")
        return out

    def test_every_character_is_below_0x80(self):
        for tier in ("none", "16"):
            for line in self._everything(tier):
                bad = [ch for ch in line if ord(ch) >= 0x80]
                self.assertEqual(bad, [], f"{tier}: {line!r}")

    def test_the_ascii_forms(self):
        framed = style.box("t", ["x"], footer="f", mode=ANONE)
        self.assertEqual(framed[0], "+-[t]" + "-" * 74 + "+")
        self.assertEqual(framed[1], "| x" + " " * 75 + " |")
        self.assertEqual(framed[2], "+-[f]" + "-" * 74 + "+")
        self.assertEqual(style.meter(50, 10, ANONE), "#####..... 50%")
        self.assertEqual([style.status(lv, lv, ANONE) for lv in style.LEVELS],
                         ["+ ok", "! warn", "x fail"])
        self.assertEqual(style.error_line("boom", ANONE), "x error: boom")
        self.assertEqual(style.fit("abcdefghij", 6, ANONE), "abc...")
        hidden = style.table(WORK_COLUMNS, WORK_ROWS[:1],
                             _mode(60, "none", "ascii"))
        self.assertIn("hidden: last event; all fields: --format json",
                      "\n".join(hidden))
        stacked = style.table(WORK_COLUMNS, WORK_ROWS[:2],
                              _mode(40, "none", "ascii"))
        self.assertIn("+" + "-" * 38 + "+", stacked)


class TestCheck7Meter(unittest.TestCase):
    """Check 7: "meter(value=50, width=10, tier none) == '■'*5 + '·'*5 +
    ' 50%'. Cell i is filled when value >= floor(i*100/width + 0.5),
    using math.floor rather than Python's round()" (as recorded in the
    #176 analysis; btop-style.md §7 is outside the repo)."""

    def test_value_50_width_10(self):
        self.assertEqual(style.meter(50, 10, UNONE), "■" * 5 + "·" * 5 + " 50%")

    def test_bounds(self):
        self.assertEqual(style.meter(0, 10, UNONE), "·" * 10 + " 0%")
        self.assertEqual(style.meter(100, 10, UNONE), "■" * 10 + " 100%")
        self.assertEqual(style.meter(49, 10, UNONE), "■" * 4 + "·" * 6 + " 49%")

    def test_half_rounds_up_not_to_even(self):
        # width 8, cell 1: floor(100/8 + 0.5) = floor(13.0) = 13, where
        # round(12.5) would give 12.
        self.assertEqual(style.meter(12, 8, UNONE), "·" * 8 + " 12%")
        self.assertEqual(style.meter(13, 8, UNONE), "■" + "·" * 7 + " 13%")

    def test_out_of_range_values_clamp(self):
        self.assertEqual(style.meter(150, 4, UNONE), "■" * 4 + " 100%")
        self.assertEqual(style.meter(-5, 4, UNONE), "·" * 4 + " 0%")

    def test_width_below_one_is_refused(self):
        with self.assertRaisesRegex(ValueError, "meter width must be at "
                                                "least 1, got 0"):
            style.meter(50, 0, UNONE)

    def test_styled_meter_keeps_the_cells(self):
        out = style.meter(50, 10, U16)
        self.assertIn(ESC, out)
        self.assertEqual(style.strip_sgr(out), "■" * 5 + "·" * 5 + " 50%")


class TestCheck8Escaping(unittest.TestCase):
    r"""Check 8: "a value holding ESC and TAB, rendered plain and styled
    with tier none, leaves no raw ESC in either output, and the plain
    record keeps its field count. C0, DEL and C1 characters are escaped
    as visible '\t', '\n', '\xNN', and plain output also escapes '\' as
    '\\'" (as recorded in the #176 analysis; btop-style.md §7 is outside
    the repo)."""

    ROW = ["#9", "im\x1b[31mplement", "a\tb", "1m", "1/3", "x"]

    def test_plain_record_keeps_its_field_count(self):
        out = style.table(WORK_COLUMNS, [self.ROW], style.PLAIN)
        self.assertEqual(len(out), 1)
        self.assertNotIn(ESC, out[0])
        self.assertEqual(out[0].split("\t"),
                         ["#9", "im\\x1b[31mplement", "a\\tb", "1m", "1/3",
                          "x"])

    def test_styled_tier_none_has_no_raw_esc(self):
        for width in WIDTHS:
            out = "\n".join(style.table(WORK_COLUMNS, [self.ROW],
                                        _mode(width), title="w\x1bx"))
            self.assertNotIn(ESC, out, width)
            self.assertIn("\\x1b", out, width)

    def test_escape_values(self):
        self.assertEqual(style.escape("a\tb\nc"), "a\\tb\\nc")
        self.assertEqual(style.escape("\x00\x1b\r\x7f\x80\x9b\x9f"),
                         "\\x00\\x1b\\x0d\\x7f\\x80\\x9b\\x9f")
        self.assertEqual(style.escape("C:\\dir"), "C:\\dir")
        self.assertEqual(style.escape("C:\\dir", plain=True), "C:\\\\dir")
        self.assertEqual(style.escape("合并 «é» \"q\" <b>"),
                         "合并 «é» \"q\" <b>")

    def test_every_renderer_escapes_its_text(self):
        bad = "x\x1by\x9bz"
        lines = (style.box(bad, [], footer=bad, mode=UNONE)
                 + [style.status("ok", bad, UNONE),
                    style.error_line(bad, UNONE),
                    style.hint_line(bad, UNONE),
                    style.plain_record([bad, 1])])
        for line in lines:
            self.assertNotIn(ESC, line)
            self.assertNotIn("\x9b", line)


class TestCheck9WidthTiers(unittest.TestCase):
    """Check 9: "render the widest table at 80, 60, 40 and 24. After
    strip_sgr, no line measured with cell_width is wider than the width.
    At 40 and 24 every field of every record appears. At 60 the hidden
    line, or its wrapped continuation, names each hidden column" (as
    recorded in the #176 analysis; btop-style.md §7 is outside the
    repo). The subject is a fixture table with priority-ranked columns
    and a meter column, shaped like the stage_view stage and work
    tables."""

    def _render(self, name, width, tier="none"):
        columns, rows = FIXTURES[name]
        return style.table(columns, rows, _mode(width, tier), title=name)

    def test_no_line_is_wider_than_the_width(self):
        for name in FIXTURES:
            for width in WIDTHS:
                for tier in ("none", "16", "256", "24bit"):
                    for line in self._render(name, width, tier):
                        self.assertLessEqual(
                            style.cell_width(style.strip_sgr(line)), width,
                            f"{name} at {width} ({tier}): {line!r}")

    def test_box_fits_every_line(self):
        lines = ["x" * 100, "合并" * 40, "plain"]
        for width in WIDTHS:
            for line in style.box("t" * 90, lines, footer="f" * 90,
                                  mode=_mode(width, "16")):
                self.assertLessEqual(style.cell_width(line), width,
                                     f"{width}: {line!r}")

    def test_80_is_the_full_table(self):
        for name, (columns, rows) in FIXTURES.items():
            out = [style.strip_sgr(line) for line in self._render(name, 80)]
            header = out[1]
            for column in columns:
                self.assertIn(column.name, header, name)
            self.assertFalse(any("hidden:" in line for line in out), name)
            for row in rows:
                for column, value in zip(columns, row):
                    expect = f"{value}%" if column.kind == "meter" else value
                    self.assertIn(expect, "\n".join(out), name)

    def test_60_names_each_hidden_column(self):
        out = [style.strip_sgr(line) for line in self._render("work", 60)]
        header = out[1]
        hidden = [c.name for c in WORK_COLUMNS if c.name not in header]
        self.assertEqual(hidden, ["last event"])
        start = next((i for i, line in enumerate(out) if "hidden:" in line),
                     None)
        self.assertIsNotNone(start, "no hidden line")
        note = _squash("".join(out[start:-1]).replace("│", ""))
        for name in hidden:
            self.assertIn(_squash(name), note)
        self.assertIn(_squash("all fields: --format json"), note)

    def test_60_hidden_line_wraps_within_the_frame(self):
        columns = WORK_COLUMNS + [Column(f"extra column {n}", priority=4)
                                  for n in range(4)]
        rows = [row + ["v"] * 4 for row in WORK_ROWS]
        out = [style.strip_sgr(line)
               for line in style.table(columns, rows, _mode(60))]
        header = out[1]
        hidden = [c.name for c in columns if c.name not in header]
        self.assertEqual(len(hidden), 5)
        start = next((i for i, line in enumerate(out) if "hidden:" in line),
                     None)
        self.assertIsNotNone(start, "no hidden line")
        self.assertGreater(len(out) - 1 - start, 1, "the note wraps")
        note = _squash("".join(line[1:-1] for line in out[start:-1]))
        for name in hidden:
            self.assertIn(_squash(name), note)
        for line in out:
            self.assertLessEqual(style.cell_width(line), 60)

    def test_40_and_24_show_every_field_of_every_record(self):
        for name, (columns, rows) in FIXTURES.items():
            for width in (40, 24):
                out = _squash("".join(
                    style.strip_sgr(line) for line in
                    self._render(name, width)))
                for row in rows:
                    for column, value in zip(columns, row):
                        expect = f"{value}%" if column.kind == "meter" \
                            else value
                        self.assertIn(_squash(expect), out,
                                      f"{name} at {width}")

    def test_40_stacks_framed_blocks_and_24_has_no_frame(self):
        at40 = self._render("work", 40)
        self.assertIn("├" + "─" * 38 + "┤", at40)
        self.assertTrue(at40[0].startswith("╭"))
        at24 = "".join(self._render("work", 24))
        for glyph in "╭╮╰╯│├┤":
            self.assertNotIn(glyph, at24)

    def test_a_long_value_shrinks_at_80_and_wraps_when_stacked(self):
        long_value = "checks.completed-with-a-long-reason-" * 3
        rows = [WORK_ROWS[0][:5] + [long_value]]
        at80 = style.table(WORK_COLUMNS, rows, _mode(80))
        self.assertIn("…", "".join(at80))
        self.assertIn("last event", at80[1])
        at40 = style.table(WORK_COLUMNS, rows, _mode(40))
        self.assertIn(long_value, "".join(
            line[1:-1].strip() for line in at40))
        for line in at80:
            self.assertLessEqual(style.cell_width(line), 80)
        for line in at40:
            self.assertLessEqual(style.cell_width(line), 40)

    def test_plain_is_one_record_per_row_at_any_width(self):
        for width in WIDTHS:
            plain = Mode(styled=False, tier="none", glyphs="ascii",
                         width=width)
            out = style.table(WORK_COLUMNS, WORK_ROWS, plain)
            self.assertEqual(out, ["\t".join(row) for row in WORK_ROWS])
        self.assertEqual(style.table(STAGE_COLUMNS, STAGE_ROWS[:1],
                                     style.PLAIN),
                         ["implement\t3\t42\t2d4h"])


class TestTableBody(unittest.TestCase):
    """table_body() is table() without the frame: box(title, body) is
    the table at every tier, and every body line fits inner_width()."""

    def test_inner_width(self):
        self.assertEqual([style.inner_width(w) for w in (80, 30, 29, 24)],
                         [76, 26, 29, 24])

    def test_table_is_the_body_in_a_box(self):
        for name, (columns, rows) in FIXTURES.items():
            for width in (*WIDTHS, 30, 29):
                for tier in ("none", "16"):
                    mode = _mode(width, tier)
                    body = style.table_body(columns, rows, mode)
                    self.assertEqual(
                        style.table(columns, rows, mode, title=name,
                                    footer="f"),
                        style.box(name, body, footer="f", mode=mode),
                        f"{name} at {width} ({tier})")
                    for line in body:
                        self.assertLessEqual(
                            style.cell_width(style.strip_sgr(line)),
                            style.inner_width(width),
                            f"{name} at {width} ({tier}): {line!r}")

    def test_width_overrides_the_mode_width(self):
        self.assertEqual(
            style.table_body(WORK_COLUMNS, WORK_ROWS, _mode(80), width=40),
            style.table_body(WORK_COLUMNS, WORK_ROWS, _mode(40)))

    def test_plain_is_one_record_per_row(self):
        self.assertEqual(style.table_body(WORK_COLUMNS, WORK_ROWS,
                                          style.PLAIN),
                         ["\t".join(row) for row in WORK_ROWS])

    def test_bad_rows_are_refused(self):
        with self.assertRaisesRegex(ValueError, "2 fields for 6 columns"):
            style.table_body(WORK_COLUMNS, [["a", "b"]], UNONE)
        with self.assertRaisesRegex(ValueError, "at least one column"):
            style.table_body([], [], UNONE)


class TestDecide(unittest.TestCase):
    """Spec §2 precedence: machine format, TERM=dumb, TTY or
    FORCE_COLOR, NO_COLOR or --no-color, then the color tier."""

    def _decide(self, env, *, tty=True, fmt="text", no_color=False,
                encoding="utf-8"):
        return style.decide(FakeStream(tty=tty, encoding=encoding),
                            fmt=fmt, no_color=no_color, env=env)

    def test_a_tty_is_styled_16(self):
        self.assertEqual(self._decide({"TERM": "xterm"}),
                         Mode(styled=True, tier="16", glyphs="unicode",
                              width=80))

    def test_a_non_tty_is_plain_unless_forced(self):
        self.assertFalse(self._decide({}, tty=False).styled)
        self.assertEqual(self._decide({}, tty=False).tier, "none")
        self.assertTrue(self._decide({"FORCE_COLOR": "1"}, tty=False).styled)
        self.assertFalse(self._decide({"FORCE_COLOR": "0"}, tty=False).styled)
        self.assertFalse(self._decide({"FORCE_COLOR": ""}, tty=False).styled)

    def test_a_machine_format_beats_force_color(self):
        mode = self._decide({"FORCE_COLOR": "1"}, fmt="json")
        self.assertFalse(mode.styled)
        self.assertEqual(mode.tier, "none")
        self.assertTrue(self._decide({"FORCE_COLOR": "1"}).styled)

    def test_term_dumb_is_plain(self):
        self.assertFalse(self._decide({"TERM": "dumb"}).styled)
        self.assertFalse(self._decide({"TERM": "dumb",
                                       "FORCE_COLOR": "1"}).styled)

    def test_no_color_keeps_frames_without_sgr(self):
        for mode in (self._decide({"NO_COLOR": "1"}),
                     self._decide({}, no_color=True),
                     self._decide({"NO_COLOR": "1", "FORCE_COLOR": "1"},
                                  tty=False)):
            self.assertTrue(mode.styled)
            self.assertEqual(mode.tier, "none")
            self.assertNotIn(ESC, "".join(style.table(
                STAGE_COLUMNS, STAGE_ROWS, mode)))
        self.assertEqual(self._decide({"NO_COLOR": ""}).tier, "16")

    def test_color_tiers(self):
        self.assertEqual(self._decide({"COLORTERM": "truecolor"}).tier,
                         "24bit")
        self.assertEqual(self._decide({"COLORTERM": "24bit"}).tier, "24bit")
        self.assertEqual(self._decide({"TERM": "xterm-256color"}).tier, "256")
        self.assertEqual(self._decide({"COLORTERM": "truecolor",
                                       "TERM": "xterm-256color"}).tier,
                         "24bit")
        self.assertEqual(self._decide({"TERM": "xterm-color"}).tier, "16")

    def test_glyphs_follow_the_stream_encoding(self):
        self.assertEqual(self._decide({}, encoding="UTF8").glyphs, "unicode")
        self.assertEqual(self._decide({}, encoding="ascii").glyphs, "ascii")
        self.assertEqual(self._decide({}, encoding=None).glyphs, "ascii")
        self.assertEqual(self._decide({}, encoding="no-such").glyphs,
                         "ascii")

    def test_env_none_reads_os_environ(self):
        with mock.patch.dict(os.environ, {"COLUMNS": "91", "NO_COLOR": "1"}):
            mode = style.decide(FakeStream(tty=True))
        self.assertEqual((mode.width, mode.tier), (91, "none"))


class TestDecideWidth(unittest.TestCase):

    def test_columns_digits(self):
        stream = FakeStream()
        self.assertEqual(style.decide_width({"COLUMNS": "100"}, stream), 100)
        self.assertEqual(style.decide_width({"COLUMNS": "10"}, stream), 20)
        for bad in ("0", "", "abc", "-5", "١٢٠", " 90"):
            self.assertEqual(style.decide_width({"COLUMNS": bad}, stream),
                             80, repr(bad))

    def test_terminal_size_when_a_tty(self):
        size = os.terminal_size((132, 40))
        with mock.patch.object(style.os, "get_terminal_size",
                               return_value=size) as get:
            self.assertEqual(style.decide_width({}, FakeStream(tty=True,
                                                               fd=1)), 132)
            self.assertEqual(style.decide_width(
                {"COLUMNS": "70"}, FakeStream(tty=True, fd=1)), 70)
            self.assertEqual(style.decide_width({}, FakeStream(fd=1)), 80)
        get.assert_called_once_with(1)

    def test_no_terminal_size_falls_back_to_80(self):
        self.assertEqual(style.decide_width({}, FakeStream(tty=True)), 80)


class TestTheme(unittest.TestCase):

    def _params(self, text):
        return [m.split(";") for m in re.findall(r"\x1b\[([0-9;]*)m", text)]

    def test_no_role_sets_a_background(self):
        for tier in ("16", "256", "24bit"):
            mode = _mode(80, tier)
            for role in style.ROLES:
                for params in self._params(style.paint(role, "x", mode)):
                    i = 0
                    while i < len(params):
                        p = int(params[i])
                        if p == 38:
                            i += 3 if params[i + 1] == "5" else 5
                            continue
                        self.assertFalse(40 <= p <= 49 or 100 <= p <= 107,
                                         f"{tier} {role}: {params}")
                        i += 1

    def test_tier_codes(self):
        self.assertEqual(style.paint("fail", "x", _mode(80, "16")),
                         "\x1b[31mx\x1b[0m")
        self.assertIn("\x1b[38;5;", style.paint("ok", "x", _mode(80, "256")))
        self.assertIn("\x1b[38;2;", style.paint("ok", "x",
                                                _mode(80, "24bit")))

    def test_tier_none_and_plain_are_unchanged(self):
        self.assertEqual(style.paint("title", "x", UNONE), "x")
        self.assertEqual(style.paint("title", "x", style.PLAIN), "x")

    def test_unknown_role_and_tier_are_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown theme role 'red'"):
            style.paint("red", "x", U16)
        with self.assertRaisesRegex(ValueError, "unknown color tier '8'"):
            Mode(styled=True, tier="8", glyphs="unicode", width=80)


class TestStatusAndMessages(unittest.TestCase):

    def test_status_symbols(self):
        self.assertEqual([style.status(lv, lv, UNONE) for lv in style.LEVELS],
                         ["● ok", "▲ warn", "✗ fail"])
        self.assertEqual(style.status("fail", "fail", U16),
                         "\x1b[31m✗ fail\x1b[0m")
        with self.assertRaisesRegex(ValueError, "unknown status level 'bad'"):
            style.status("bad", "x", UNONE)
        with self.assertRaisesRegex(ValueError, "unknown status level 'bad'"):
            style.symbol("bad", UNONE)

    def test_error_and_hint_lines(self):
        self.assertEqual(style.error_line("no manifest", UNONE),
                         "✗ error: no manifest")
        self.assertEqual(style.hint_line("pass --manifest", UNONE),
                         "hint: pass --manifest")
        self.assertEqual(style.strip_sgr(style.error_line("x", U16)),
                         "✗ error: x")
        self.assertIn("\x1b[31m", style.error_line("x", U16))


class TestCellWidth(unittest.TestCase):

    def test_widths(self):
        self.assertEqual(style.cell_width("abc"), 3)
        self.assertEqual(style.cell_width("合并"), 4)
        self.assertEqual(style.cell_width("e" + chr(0x301)), 1)
        self.assertEqual(style.cell_width("a" + chr(0x200D) + "b"), 2)
        self.assertEqual(style.cell_width(chr(0x1F642)), 2)
        self.assertEqual(style.cell_width("\x1b[1;31mab\x1b[0m"), 2)

    def test_fit_never_splits_a_wide_character(self):
        self.assertEqual(style.fit("合并请求", 5, UNONE), "合并…")
        self.assertEqual(style.fit("合并请求", 4, UNONE), "合…")
        self.assertEqual(style.fit("合并请求", 8, UNONE), "合并请求")
        self.assertEqual(style.fit("abcdef", 2, ANONE), "ab")

    def test_fit_closes_a_cut_sgr_run(self):
        out = style.fit("\x1b[31mabcdef\x1b[0m", 4, U16)
        self.assertEqual(out, "\x1b[31mabc\x1b[0m…")

    def test_wrap_cells_keeps_every_character(self):
        self.assertEqual(style.wrap_cells("合并请求x", 3),
                         ["合", "并", "请", "求x"])
        self.assertEqual(style.wrap_cells("abcde", 2), ["ab", "cd", "e"])
        self.assertEqual(style.wrap_cells("", 5), [""])
        self.assertEqual(style.wrap_cells("合a", 1), ["合", "a"])
        with self.assertRaisesRegex(ValueError, "at least 1, got 0"):
            style.wrap_cells("x", 0)


class TestTableInputs(unittest.TestCase):

    def test_bad_rows_are_refused(self):
        with self.assertRaisesRegex(ValueError, "2 fields for 6 columns"):
            style.table(WORK_COLUMNS, [["a", "b"]], UNONE)
        with self.assertRaisesRegex(ValueError, "at least one column"):
            style.table([], [], UNONE)
        with self.assertRaisesRegex(TypeError, "meter column 'share' takes "
                                               "a number"):
            style.table(STAGE_COLUMNS, [["a", "1", "42", "1m"]], UNONE)

    def test_bad_columns_are_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown column kind 'bar'"):
            Column("x", kind="bar")
        with self.assertRaisesRegex(ValueError, "at least 1, got 0"):
            Column("x", priority=0)


if __name__ == "__main__":
    unittest.main()
