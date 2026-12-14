#!/usr/bin/env python3
"""The ``factorykit setup`` renders (issue #179).

Every case renders a JSON fixture from tests/cli/fixtures/setup_*.json,
each the stdout of ``python3 -m factory_kit.setup`` (or of
``readiness.record_flow_base_blocked``) on the disposable repo of
tests/fixtures/setup_repo.py, with the temp root written as ``/work``.

- Golden snapshots at 80, 60, 40 and 24 columns for the plan, readiness
  and status fixtures, rendered styled with color tier ``none`` and
  Unicode glyphs, so they hold no ESC and no TTY or environment changes
  them. They live in tests/cli/snapshots/setup_<fixture>_<width>.txt;
  ``FACTORYKIT_UPDATE_SNAPSHOTS=1`` rewrites them instead of comparing.
- No line is wider than the width (tier ``none``, and tier ``16`` once
  SGR is stripped), and at 40 and 24 every field of every record appears.
- The plain form is one tab-separated record per line, its type first,
  with no ESC, the same at any width; a plain mode renders it.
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
from factory_kit.cli.render import setup as render_setup  # noqa: E402

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
SNAPSHOTS = HERE / "snapshots"
#: Fixture name -> the setup command whose payload it is.
FIXTURE_COMMANDS = {
    "plan_ready": "plan",
    "plan_invalid": "plan",
    "plan_no_manifest": "plan",
    "readiness_blocked": "readiness",
    "readiness_ready": "readiness",
    "readiness_flow_base": "readiness",
    "status_typical": "status",
    "status_empty": "status",
}
SNAPSHOT_NAMES = ("plan_ready", "plan_invalid", "readiness_blocked",
                  "readiness_flow_base", "status_typical")
WIDTHS = (80, 60, 40, 24)
NARROW = (40, 24)
RECORD_TYPES = {
    "plan": {"plan", "entry", "conflict", "finding", "note", "next"},
    "readiness": {"readiness", "versions", "check", "blocker", "next"},
    "status": {"ledger", "owned", "effect", "migration", "event", "next"},
}
#: The type of each command's first plain record, its summary.
SUMMARY_TYPES = {"plan": "plan", "readiness": "readiness",
                 "status": "ledger"}
NEXT = ("save: factorykit setup plan --repo /work/repo --out <file>",
        "accept: factorykit setup apply --repo /work/repo --plan <file> "
        "--accepted-by <you>")
UPDATE = os.environ.get("FACTORYKIT_UPDATE_SNAPSHOTS") == "1"


def load(name):
    return json.loads((FIXTURES / f"setup_{name}.json")
                      .read_text(encoding="utf-8"))


def mode(width, tier="none", glyphs="unicode"):
    return style.Mode(styled=True, tier=tier, glyphs=glyphs, width=width)


def squash(text):
    """``text`` without SGR, frame sides and whitespace, so a value
    wrapped over several lines reads back in one piece."""
    return re.sub(r"[\s│|]", "", style.strip_sgr(text))


def fields(command, view):
    """Every value the box must show for ``view``, as the reader sees
    it: from the payload itself, not from the renderer's helpers."""
    out = []
    if command == "plan":
        for entry in view["entries"]:
            out += [entry["kind"], entry["action"], entry["id"],
                    entry["reason"], entry.get("path")]
        for conflict in view["conflicts"]:
            out += [conflict["source"], conflict["detail"]]
            for problem in conflict.get("problems", []):
                out += [problem["path"], problem["message"]]
        for finding in view["findings"]:
            out += [finding["source"], finding["detail"]]
        out += view["notes"]
        out.append(view["plan_digest"][:12])
    elif command == "readiness":
        for outcome in view["prerequisite_outcomes"]:
            out += [outcome["name"], outcome["status"], outcome["detail"]]
        for blocker in view["blockers"]:
            out += [blocker["code"], blocker["detail"],
                    blocker["remediation"]]
        out += [view["verdict"], view["registration"]["status"]]
    else:
        states = view.get("ownership_state", {})
        for path, record in view["ownership"].items():
            out += [path, states.get(path), record["sha256"][:12],
                    record["kind"]]
        for effect_id, effect in view["remote_effects"].items():
            removal = effect.get("removal") or {}
            out += [effect_id, effect["entry"]["kind"],
                    effect["entry"]["action"],
                    removal.get("status") or effect["entry"]["status"],
                    effect["recorded_at"]]
        for migration_id, migration in view["migrations"].items():
            out += [migration_id, migration["stage"],
                    migration["accepted_by"], migration["updated_at"]]
        for event in view["events"]:
            out += [event["at"], event["event"]]
    return [style.escape(str(v)) for v in out if v is not None]


class Snapshots(unittest.TestCase):
    """One golden file per snapshot fixture and width."""

    def test_render_matches_the_golden_file(self):
        for name in SNAPSHOT_NAMES:
            command = FIXTURE_COMMANDS[name]
            view = load(name)
            steps = NEXT if command == "plan" else ()
            for width in WIDTHS:
                with self.subTest(fixture=name, width=width):
                    got = render_setup.render(
                        command, view, mode=mode(width),
                        next_steps=steps) + "\n"
                    path = SNAPSHOTS / f"setup_{name}_{width}.txt"
                    if UPDATE:
                        path.write_text(got, encoding="utf-8")
                    self.assertEqual(got, path.read_text(encoding="utf-8"))

    def test_every_snapshot_fixture_and_width_has_a_golden_file(self):
        expected = {f"setup_{n}_{w}.txt" for n in SNAPSHOT_NAMES
                    for w in WIDTHS}
        self.assertEqual({p.name for p in SNAPSHOTS.glob("setup_*.txt")},
                         expected)


class Invariants(unittest.TestCase):

    def test_no_line_is_wider_than_the_width(self):
        for name, command in FIXTURE_COMMANDS.items():
            view = load(name)
            for width in WIDTHS:
                for tier in ("none", "16"):
                    for glyphs in ("unicode", "ascii"):
                        with self.subTest(fixture=name, width=width,
                                          tier=tier, glyphs=glyphs):
                            text = render_setup.render(
                                command, view,
                                mode=mode(width, tier, glyphs),
                                next_steps=NEXT)
                            widest = max(style.cell_width(line)
                                         for line in text.split("\n"))
                            self.assertLessEqual(widest, width)

    def test_every_field_of_every_record_appears_at_40_and_24(self):
        for name, command in FIXTURE_COMMANDS.items():
            view = load(name)
            for width in NARROW:
                text = squash(render_setup.render(command, view,
                                                  mode=mode(width)))
                for value in fields(command, view):
                    with self.subTest(fixture=name, width=width,
                                      value=value):
                        self.assertIn(squash(value), text)

    def test_the_footer_names_the_verdict(self):
        cases = {"plan_ready": "appliable",
                 "plan_invalid": "not appliable: 1 conflicts",
                 "readiness_ready": "ready",
                 "readiness_blocked": "blockers: model-unavailable",
                 "readiness_flow_base": "blockers: flow-base-missing",
                 "status_empty": "open migrations: none"}
        for name, footer in cases.items():
            with self.subTest(fixture=name):
                last = render_setup.render(
                    FIXTURE_COMMANDS[name], load(name),
                    mode=mode(80)).split("\n")[-1]
                self.assertIn(f"┘{footer}└", last)

    def test_a_failed_check_is_marked_and_a_passed_one_is_not(self):
        text = render_setup.render("readiness", load("readiness_blocked"),
                                   mode=mode(80, glyphs="ascii"))
        self.assertIn("x model", text)
        self.assertIn("+ executable", text)

    def test_status_without_a_repo_shows_no_file_state(self):
        view = load("status_typical")
        del view["ownership_state"]
        rows = [r for r in render_setup.render_plain("status", view)
                .split("\n") if r.startswith("owned\t")]
        self.assertEqual(rows, [
            "owned\t.factory-kit.yml\t-\t"
            f"{view['ownership']['.factory-kit.yml']['sha256'][:12]}\t"
            "configuration"])

    def test_next_steps_are_shown_only_when_given(self):
        view = load("plan_ready")
        bare = render_setup.render("plan", view, mode=mode(80))
        self.assertNotIn("next", squash(bare).split("findings")[-1])
        shown = squash(render_setup.render("plan", view, mode=mode(80),
                                           next_steps=NEXT))
        for step in NEXT:
            self.assertIn(squash(step), shown)

    def test_review_hint_is_never_shown(self):
        # It names the old entry point; factorykit shows its own next step.
        for name in ("plan_ready", "plan_invalid", "plan_no_manifest"):
            view = load(name)
            for text in (render_setup.render("plan", view, mode=mode(80)),
                         render_setup.render_plain("plan", view)):
                with self.subTest(fixture=name):
                    self.assertNotIn("factory_kit.setup", text)

    def test_an_unknown_command_has_no_render(self):
        with self.assertRaises(KeyError):
            render_setup.render("apply", {}, mode=mode(80))
        self.assertEqual(render_setup.COMMANDS,
                         ("plan", "readiness", "status"))


class Plain(unittest.TestCase):

    def test_one_typed_tab_separated_record_per_line(self):
        for name, command in FIXTURE_COMMANDS.items():
            view = load(name)
            text = render_setup.render_plain(command, view, next_steps=NEXT)
            with self.subTest(fixture=name):
                self.assertNotIn("\x1b", text)
                lines = text.split("\n")
                self.assertEqual({line.split("\t")[0] for line in lines}
                                 - RECORD_TYPES[command], set())
                self.assertEqual(lines[0].split("\t")[0],
                                 SUMMARY_TYPES[command])
                self.assertEqual(
                    sum(line.startswith("next\t") for line in lines), 2)

    def test_a_plain_mode_renders_the_plain_form(self):
        for name, command in FIXTURE_COMMANDS.items():
            view = load(name)
            with self.subTest(fixture=name):
                self.assertEqual(
                    render_setup.render(command, view, mode=style.PLAIN),
                    render_setup.render_plain(command, view))

    def test_plain_records_carry_every_row(self):
        plan = load("plan_ready")
        entries = [line.split("\t") for line in
                   render_setup.render_plain("plan", plan).split("\n")
                   if line.startswith("entry\t")]
        self.assertEqual([e[3] for e in entries],
                         [e["id"] for e in plan["entries"]])
        ready = load("readiness_ready")
        checks = [line.split("\t")[1:3] for line in
                  render_setup.render_plain("readiness", ready).split("\n")
                  if line.startswith("check\t")]
        self.assertEqual(checks, [[o["name"], o["status"]] for o in
                                  ready["prerequisite_outcomes"]])
        status = load("status_typical")
        events = [line.split("\t")[1:3] for line in
                  render_setup.render_plain("status", status).split("\n")
                  if line.startswith("event\t")]
        self.assertEqual(events, [[e["at"], e["event"]]
                                  for e in status["events"]])

    def test_a_tab_or_newline_in_a_value_keeps_the_field_count(self):
        view = load("plan_no_manifest")
        view["notes"] = ["one\ttwo\nthree"]
        notes = [line for line in render_setup.render_plain("plan", view)
                 .split("\n") if line.startswith("note\t")]
        self.assertEqual(notes, ["note\tone\\ttwo\\nthree"])


if __name__ == "__main__":
    unittest.main()
