#!/usr/bin/env python3
"""The ``factorykit status`` renderer (issue #178).

Every case renders a JSON fixture from tests/cli/fixtures, shaped like
``factory_kit.run.cli.status_payload`` (the ``run status --json``
payload). A ``<canary N>`` placeholder in a fixture becomes the N-th
redaction canary of tests/diagnostics/test_stage_view.py at load time,
so no real-looking token is committed.

- AC1 — golden snapshots at 80, 60, 40 and 24 columns for each fixture,
  rendered styled with color tier ``none`` and Unicode glyphs, so they
  hold no ESC and no TTY or environment changes them. They live in
  tests/cli/snapshots/status_<fixture>_<width>.txt;
  ``FACTORYKIT_UPDATE_SNAPSHOTS=1`` rewrites them instead of comparing.
- AC2 — no line is wider than the width (tier ``none``, and tier ``16``
  once SGR is stripped), and at 40 and 24 every field of every stage
  item, status block and stuck entry appears in the box.
- At 60 the hidden line names every column the table hides; with no
  work the share meters are empty at 0%; free-text reasons are
  redacted while SHAs and URLs are kept; the plain form is one
  tab-separated record per line with no ESC, the same at any width.
"""

import json
import os
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import style  # noqa: E402
from factory_kit.cli.render import status as render_status  # noqa: E402
from factory_kit.diagnostics import views  # noqa: E402

from tests.diagnostics.test_stage_view import _canaries  # noqa: E402

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
SNAPSHOTS = HERE / "snapshots"
NAMES = ("empty", "typical", "stuck_long")
WIDTHS = (80, 60, 40, 24)
NARROW = (40, 24)
RECORD_TYPES = {"banner", "stage", "work", "check", "stuck"}
UPDATE = os.environ.get("FACTORYKIT_UPDATE_SNAPSHOTS") == "1"


def load(name):
    text = (FIXTURES / f"status_{name}.json").read_text(encoding="utf-8")
    text = re.sub(r"<canary (\d+)>",
                  lambda m: _canaries()[int(m.group(1))], text)
    return json.loads(text)


def mode(width, tier="none", glyphs="unicode"):
    return style.Mode(styled=True, tier=tier, glyphs=glyphs, width=width)


def squash(text):
    """``text`` without SGR, frame sides and whitespace, so a value
    wrapped over several lines reads back in one piece."""
    return re.sub(r"[\s│|]", "", style.strip_sgr(text))


def leaves(node, key=""):
    """(key, value) for every leaf under ``node``; a list's items take
    its key."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from leaves(v, k)
    elif isinstance(node, list):
        for v in node:
            yield from leaves(v, key)
    else:
        yield key, node


#: The free-text fields; identifiers, SHAs and URLs are never redacted.
FREE_TEXT = {"state_reason", "queue_reason", "reason"}


def shown(key, value):
    """How a leaf reads in the box: ages and times as ``run status``
    prints them, free text redacted, control characters escaped."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if key.endswith("_s"):
        return views._fmt_age(value)
    if key.endswith("_epoch"):
        return views._fmt_epoch(value)
    text = str(value)
    return style.escape(views.redact(text) if key in FREE_TEXT else text)


def records(view):
    items = [i for g in view["stages"] for i in g["items"]]
    stages = [{"stage": g["stage"], "count": g["count"]}
              for g in view["stages"] if g["stage"] in view["flow"]
              or g["items"]]
    return items + list(view["work"]) + list(view["stuck"]) + stages


class Snapshots(unittest.TestCase):
    """AC1 — one golden file per fixture and width."""

    def test_render_matches_the_golden_file(self):
        for name in NAMES:
            view = load(name)
            for width in WIDTHS:
                with self.subTest(fixture=name, width=width):
                    got = render_status.render(view, mode=mode(width)) + "\n"
                    path = SNAPSHOTS / f"status_{name}_{width}.txt"
                    if UPDATE:
                        path.write_text(got, encoding="utf-8")
                    self.assertEqual(got, path.read_text(encoding="utf-8"))

    def test_every_fixture_and_width_has_a_golden_file(self):
        expected = {f"status_{n}_{w}.txt" for n in NAMES for w in WIDTHS}
        self.assertEqual({p.name for p in SNAPSHOTS.glob("status_*.txt")},
                         expected)


class Invariants(unittest.TestCase):
    """AC2 over every fixture and width."""

    def test_no_line_is_wider_than_the_width(self):
        for name in NAMES:
            view = load(name)
            for width in WIDTHS:
                for tier in ("none", "16"):
                    for glyphs in ("unicode", "ascii"):
                        with self.subTest(fixture=name, width=width,
                                          tier=tier, glyphs=glyphs):
                            text = render_status.render(
                                view, mode=mode(width, tier, glyphs))
                            widest = max(style.cell_width(line)
                                         for line in text.split("\n"))
                            self.assertLessEqual(widest, width)

    def test_every_field_of_every_record_appears_at_40_and_24(self):
        for name in NAMES:
            view = load(name)
            for width in NARROW:
                text = squash(render_status.render(view, mode=mode(width)))
                for record in records(view):
                    for key, value in leaves(record):
                        if value is None:
                            continue        # rendered "-"
                        with self.subTest(fixture=name, width=width,
                                          key=key, value=value):
                            self.assertIn(squash(shown(key, value)), text)



class Layout(unittest.TestCase):

    def section(self, text, heading, end):
        lines = [line.strip("│ ") for line in text.split("\n")]
        start = lines.index(heading) + 1
        stop = next(i for i in range(start, len(lines))
                    if lines[i].startswith(end))
        return lines[start:stop]

    def test_the_hidden_line_at_60_names_every_hidden_column(self):
        text = render_status.render(load("typical"), mode=mode(60))
        for heading, end, columns in (
                ("work", "├", render_status.WORK_COLUMNS),
                ("checks", "╰", render_status.CHECK_COLUMNS)):
            with self.subTest(section=heading):
                lines = self.section(text, heading, end)
                visible = {name.strip() for name in lines[0].split("  ")}
                hidden = [c.name for c in columns if c.name not in visible]
                self.assertTrue(hidden)
                start = next(i for i, line in enumerate(lines)
                             if line.startswith("hidden: "))
                note = " ".join(lines[start:])
                for name in hidden:
                    self.assertIn(squash(name), squash(note))

    def test_no_work_draws_empty_meters_at_zero_percent(self):
        view = load("empty")
        for width in WIDTHS:
            with self.subTest(width=width):
                text = render_status.render(view, mode=mode(width))
                self.assertNotIn("■", text)
                self.assertEqual(text.count(" 0%"), len(view["flow"]))
        plain = render_status.render_plain(view)
        self.assertEqual(
            [line.split("\t")[3] for line in plain.split("\n")
             if line.startswith("stage\t")],
            ["0%"] * len(view["flow"]))

    def test_shares_are_each_stage_over_all_work(self):
        plain = render_status.render_plain(load("typical"))
        shares = {f[1]: f[3] for f in (line.split("\t") for line in
                                       plain.split("\n"))
                  if f[0] == "stage"}
        # 6 work: 2 at implement, 1 each at review, approve, paused and
        # completed.
        self.assertEqual(shares["implement"], "33%")
        self.assertEqual(shares["review"], "17%")
        self.assertEqual(shares["publish"], "0%")
        self.assertEqual(shares["completed"], "17%")


class Redaction(unittest.TestCase):

    def test_reason_canaries_never_reach_the_output(self):
        view = load("stuck_long")
        plain = render_status.render_plain(view)
        outputs = [(0, plain)] + [
            (w, render_status.render(view, mode=mode(w, tier)))
            for w in WIDTHS for tier in ("none", "16")]
        for width, text in outputs:
            flat = squash(text)
            for canary in _canaries():
                with self.subTest(width=width, canary=canary[:8]):
                    self.assertNotIn(squash(canary), flat)
            if width in (0, *NARROW):       # wider tables may cut it
                # The work reason, the verification reason and the queue
                # reason; the block's state reason repeats the work's.
                self.assertEqual(flat.count("[redacted]"), 3)

    def test_shas_and_urls_are_kept_whole(self):
        view = load("stuck_long")
        plain = render_status.render_plain(view)
        narrow = squash(render_status.render(view, mode=mode(24)))
        for block in view["work"]:
            for value in (block["head_sha"], block["preview"]["url"]):
                if value is None:
                    continue
                with self.subTest(value=value):
                    self.assertIn(value, plain)
                    self.assertIn(squash(value), narrow)


class Plain(unittest.TestCase):

    def test_one_record_per_line_with_no_escape(self):
        for name in NAMES:
            view = load(name)
            plain = render_status.render_plain(view)
            with self.subTest(fixture=name):
                self.assertNotIn("\x1b", plain)
                lines = plain.split("\n")
                self.assertEqual({line.split("\t")[0] for line in lines}
                                 - RECORD_TYPES, set())
                items = sum(len(g["items"]) for g in view["stages"])
                stages = len(records(view)) - items - len(view["work"]) \
                    - len(view["stuck"])
                self.assertEqual(len(lines),
                                 bool(view["banner"]) + stages + items
                                 + len(view["work"]) + len(view["stuck"]))

    def test_plain_is_the_same_at_any_width(self):
        view = load("typical")
        expected = render_status.render_plain(view)
        for width in WIDTHS:
            with self.subTest(width=width):
                got = render_status.render(view, mode=style.Mode(
                    styled=False, tier="none", glyphs="ascii", width=width))
                self.assertEqual(got, expected)

    def test_unusual_text_is_escaped_and_kept(self):
        plain = render_status.render_plain(load("stuck_long"))
        self.assertIn("\ttab\\there and a newline\\nhere", plain)
        self.assertIn("\tレビュー待ちの作業 — 全角テキスト\t", plain)
        self.assertIn("\tfailed: テスト失敗\t", plain)


if __name__ == "__main__":
    unittest.main()
