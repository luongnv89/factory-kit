#!/usr/bin/env python3
"""Declared-gate matchers and the add-only evaluation (issue #98, part 1
of #89).

Maps to the issue's acceptance criteria:

- AC3 — the matchers are pure functions over (changed files, labels,
  changed-line count, changed-file count): labels, line and file
  thresholds below, at and above the limit, and an explicit empty diff,
  which matches no diff matcher. Unknown facts match (fail closed) and
  malformed facts raise.
- AC4 — ``required_gates(gates, facts, answers)``: a config x answer
  table shows a deterministic match always applies, a ``when:`` gate
  applies on every answer except an explicit "no" (errors, unknown and
  missing answers included), inputs are never modified, and the flow
  validation rejects every attempt to disable or skip ``approve`` or
  ``merge``.
- AC5 — labels (and every other fact or answer) can only add a gate,
  and the modules expose no satisfy, waive, remove or skip path.
- The policy modules import nothing from ``factory_kit.config`` or
  ``factory_kit.run``, checked in a fresh interpreter.

Run:  python3 -m unittest discover -s tests -v
"""

import copy
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from factory_kit import policy  # noqa: E402
from factory_kit.config import flow, schema, yamlmini  # noqa: E402
from factory_kit.policy import gates  # noqa: E402
from factory_kit.policy.gates import GateFacts, required_gates  # noqa: E402

REFERENCE = ROOT / "docs" / "examples" / "reference.factory-kit.yml"


def gate(**declared):
    """A gate in its effective shape: every key, defaults for the
    absent ones."""
    out = {"paths": [], "labels": [], "max_changed_lines": None,
           "max_changed_files": None, "when": None, "before": "merge",
           "require": ["luongnv89"]}
    out.update(declared)
    return out


#: An explicit empty diff with a complete listing and no labels.
EMPTY = GateFacts(changed_files=(), listing_complete=True, labels=(),
                  changed_lines=0)


def facts(files=(), labels=(), lines=0, count=None, complete=True):
    return GateFacts(changed_files=tuple(files), listing_complete=complete,
                     labels=tuple(labels), changed_lines=lines,
                     changed_file_count=count)


class LabelsMatcher(unittest.TestCase):
    """AC3 — labels: hit, miss, case, empty and unknown."""

    CASES = [
        (["needs-design"], ["needs-design"], True),
        (["needs-design"], ["bug", "needs-design"], True),
        (["needs-design"], ["Needs-Design"], True),
        (["Needs-Design"], ["needs-design"], True),
        (["needs-design"], ["needs-designer"], False),
        (["needs-design"], ["bug"], False),
        (["needs-design"], [], False),
        (["needs-design"], None, True),
    ]

    def test_each_case(self):
        for wanted, labels, expected in self.CASES:
            with self.subTest(wanted=wanted, labels=labels):
                self.assertIs(gates.labels_match(wanted, labels), expected)


class Thresholds(unittest.TestCase):
    """AC3 — a threshold applies strictly above its limit."""

    LIMIT = 400

    def test_lines(self):
        for lines, expected in ((0, False), (399, False), (400, False),
                                (401, True), (None, True)):
            with self.subTest(lines=lines):
                self.assertIs(gates.lines_match(self.LIMIT, lines),
                              expected)
                g = gate(max_changed_lines=self.LIMIT)
                f = GateFacts(changed_lines=lines)
                self.assertIs(gates.deterministic_match(g, f), expected)

    def test_files(self):
        for count, expected in ((0, False), (2, False), (3, False),
                                (4, True), (None, True)):
            with self.subTest(count=count):
                self.assertIs(gates.files_match(3, count), expected)
                g = gate(max_changed_files=3)
                f = GateFacts(changed_file_count=count)
                self.assertIs(gates.deterministic_match(g, f), expected)

    def test_file_count_from_a_complete_listing(self):
        g = gate(max_changed_files=3)
        for files, expected in ((["a", "b", "c"], False),
                                (["a", "b", "c", "d"], True),
                                (["a", "a", "b", "c"], False)):
            with self.subTest(files=files):
                self.assertIs(gates.deterministic_match(g, facts(files)),
                              expected)


class PathsMatcher(unittest.TestCase):
    """AC3 — any changed file against any glob."""

    GATE = gate(paths=["migrations/**", "**/schema*"])

    def test_hit_and_miss(self):
        self.assertTrue(gates.deterministic_match(
            self.GATE, facts(["app/models.py", "db/schema.sql"])))
        self.assertTrue(gates.deterministic_match(
            self.GATE, facts(["migrations/0001.sql"])))
        self.assertFalse(gates.deterministic_match(
            self.GATE, facts(["app/models.py", "migrations"])))

    def test_paths_match_helper(self):
        self.assertTrue(gates.paths_match(["*.py"], ["a.py"]))
        self.assertFalse(gates.paths_match(["*.py"], ["a/b.py"]))
        self.assertFalse(gates.paths_match(["*.py"], []))
        self.assertTrue(gates.paths_match(["*.py"], None))

    def test_matched_files(self):
        self.assertEqual(
            gates.matched_files(self.GATE, ["z/schema.py", "app/x.py",
                                            "migrations/1.sql"]),
            ("migrations/1.sql", "z/schema.py"))
        self.assertEqual(gates.matched_files(self.GATE, []), ())
        self.assertEqual(gates.matched_files(gate(labels=["x"]),
                                             ["z/schema.py"]), ())


class EmptyDiff(unittest.TestCase):
    """AC3 — an explicit empty diff matches no matcher; a labels gate
    still matches on the labels it is given."""

    DIFF_GATES = {
        "paths": gate(paths=["**"]),
        "lines": gate(max_changed_lines=1),
        "files": gate(max_changed_files=1),
        "labels": gate(labels=["needs-design"]),
        "all": gate(paths=["**"], labels=["needs-design"],
                    max_changed_lines=1, max_changed_files=1),
    }

    def test_empty_diff_matches_nothing(self):
        for gate_id, g in self.DIFF_GATES.items():
            with self.subTest(gate=gate_id):
                self.assertFalse(gates.deterministic_match(g, EMPTY))
        self.assertEqual(required_gates(self.DIFF_GATES, EMPTY, {}), ())

    def test_labels_gate_still_matches_on_labels(self):
        labelled = GateFacts(changed_files=(), listing_complete=True,
                             labels=("needs-design",), changed_lines=0)
        self.assertEqual(required_gates(self.DIFF_GATES, labelled, {}),
                         ("all", "labels"))


class UnknownFacts(unittest.TestCase):
    """AC3/P11 — a fact the collector does not know matches every
    matcher that reads it."""

    def test_nothing_known_applies_every_matcher(self):
        unknown = GateFacts()
        for g in (gate(paths=["nowhere/**"]), gate(labels=["x"]),
                  gate(max_changed_lines=10 ** 9),
                  gate(max_changed_files=10 ** 9)):
            with self.subTest(gate=g):
                self.assertTrue(gates.deterministic_match(g, unknown))

    def test_listing_not_vouched_complete_is_unknown(self):
        g = gate(paths=["nowhere/**"])
        listed = ("app/a.py",)
        self.assertTrue(gates.deterministic_match(
            g, GateFacts(changed_files=listed)))
        self.assertFalse(gates.deterministic_match(
            g, GateFacts(changed_files=listed, listing_complete=True)))

    def test_truncated_listing_with_a_rename(self):
        # A capped listing shows both sides of a rename; the collector
        # cannot vouch for the rest, so a gate on an unlisted path
        # still applies, and the count is the larger of the two.
        renamed = GateFacts(
            changed_files=("old/schema.py", "new/schema.py"),
            listing_complete=False, changed_file_count=1,
            labels=(), changed_lines=2)
        self.assertTrue(gates.deterministic_match(
            gate(paths=["migrations/**"]), renamed))
        self.assertTrue(gates.deterministic_match(
            gate(paths=["old/**"]), renamed))

    def test_complete_rename_listing_matches_the_old_path(self):
        renamed = GateFacts(
            changed_files=("old/schema.py", "new/schema.py"),
            listing_complete=True, changed_file_count=1,
            labels=(), changed_lines=2)
        self.assertTrue(gates.deterministic_match(
            gate(paths=["old/**"]), renamed))
        self.assertFalse(gates.deterministic_match(
            gate(paths=["migrations/**"]), renamed))
        # Both sides count: two distinct paths beat the count of one.
        self.assertEqual(renamed.file_count, 2)
        self.assertTrue(gates.deterministic_match(
            gate(max_changed_files=1), renamed))

    def test_count_above_the_listing_wins(self):
        f = facts(["a.py"], count=5)
        self.assertEqual(f.file_count, 5)
        self.assertTrue(gates.deterministic_match(
            gate(max_changed_files=4), f))


class MalformedFacts(unittest.TestCase):
    """Malformed facts raise at construction — never a silent no
    match."""

    CASES = [
        ({"changed_files": "a.py"}, TypeError),
        ({"changed_files": ["/abs.py"]}, ValueError),
        ({"changed_files": ["a/../b.py"]}, ValueError),
        ({"changed_files": [None]}, ValueError),
        ({"labels": "bug"}, TypeError),
        ({"labels": [1]}, TypeError),
        ({"listing_complete": 1}, TypeError),
        ({"listing_complete": None}, TypeError),
        ({"changed_lines": -1}, ValueError),
        ({"changed_lines": True}, ValueError),
        ({"changed_lines": 1.5}, ValueError),
        ({"changed_file_count": "3"}, ValueError),
        ({"changed_file_count": -2}, ValueError),
    ]

    def test_each_case_raises(self):
        for kwargs, error in self.CASES:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(error):
                    GateFacts(**kwargs)

    def test_collections_are_normalized(self):
        f = GateFacts(changed_files=["a.py"], labels=["bug", "bug"])
        self.assertEqual(f.changed_files, ("a.py",))
        self.assertEqual(f.labels, frozenset({"bug"}))

    def test_required_gates_needs_gate_facts(self):
        with self.assertRaises(TypeError):
            required_gates({}, {"changed_files": []}, {})


class ExplicitNo(unittest.TestCase):
    """Only an explicit "no" declines a ``when:`` gate."""

    NO = ["no", "No", "NO", "No.", " no ", "no .", "\tNO.\n"]
    NOT_NO = ["yes", "Yes.", "unknown", "maybe", "", "no!", "no..",
              "not", "nope", "no, but", None, 0, 42, False, b"no",
              ["no"], Exception("no")]

    def test_explicit_no(self):
        for answer in self.NO:
            with self.subTest(answer=answer):
                self.assertTrue(gates.is_explicit_no(answer))

    def test_anything_else_is_not_a_no(self):
        for answer in self.NOT_NO:
            with self.subTest(answer=answer):
                self.assertFalse(gates.is_explicit_no(answer))


_MISSING = object()


class RequiredGatesTable(unittest.TestCase):
    """AC4/P6 — config x answer: deterministic matches never disappear,
    and a ``when:`` gate applies on every answer but an explicit no."""

    CONFIGS = {
        "deterministic-only": gate(labels=["security"]),
        "when-only": gate(when="Does it touch auth? (yes/no)"),
        "both": gate(labels=["security"],
                     when="Does it touch auth? (yes/no)"),
    }

    #: label -> answer value. _MISSING leaves the key out.
    ANSWERS = {
        "yes": "yes",
        "no": "no",
        "No.": "No.",
        "unknown": "unknown",
        "maybe": "maybe",
        "empty": "",
        "None": None,
        "int": 42,
        "error": Exception("classifier timed out"),
        "missing": _MISSING,
    }

    FACTS = {
        "labels-hit": facts(labels=["security"]),
        "labels-miss": facts(labels=["docs"]),
        "empty-diff": EMPTY,
    }

    def _expected(self, g, f, answer):
        deterministic = "security" in {x.casefold() for x in f.labels} \
            and bool(g["labels"])
        if deterministic:
            return True
        if g["when"] is None:
            return False
        return answer not in ("no", "No.")

    def test_config_by_answer(self):
        for cfg_id, g in self.CONFIGS.items():
            for facts_id, f in self.FACTS.items():
                for label, answer in self.ANSWERS.items():
                    with self.subTest(config=cfg_id, facts=facts_id,
                                      answer=label):
                        gate_map = {cfg_id: g}
                        answers = {} if answer is _MISSING \
                            else {cfg_id: answer}
                        before = copy.deepcopy((gate_map, answers))
                        got = required_gates(gate_map, f, answers)
                        expected = (cfg_id,) if self._expected(
                            g, f, answer) else ()
                        self.assertEqual(got, expected)
                        deterministic = {
                            k for k, v in gate_map.items()
                            if gates.deterministic_match(v, f)}
                        self.assertLessEqual(deterministic, set(got))
                        self.assertEqual(
                            repr((gate_map, answers)), repr(before))

    def test_answers_that_are_not_a_mapping_count_as_missing(self):
        g = {"risky": gate(when="Risky? (yes/no)"),
             "sec": gate(labels=["security"])}
        for answers in (None, "no", ["no"], 42, ("risky", "no")):
            with self.subTest(answers=answers):
                self.assertEqual(
                    required_gates(g, facts(labels=["security"]), answers),
                    ("risky", "sec"))

    def test_an_answer_for_another_gate_does_not_decline(self):
        g = {"risky": gate(when="Risky? (yes/no)")}
        self.assertEqual(required_gates(g, EMPTY, {"other": "no"}),
                         ("risky",))

    def test_classifier_error_adds_the_gate(self):
        g = {"risky": gate(when="Risky? (yes/no)")}
        self.assertEqual(
            required_gates(g, EMPTY, {"risky": RuntimeError("boom")}),
            ("risky",))
        self.assertEqual(required_gates(g, EMPTY, {"risky": "no"}), ())

    def test_result_is_sorted(self):
        g = {"zeta": gate(labels=["x"]), "alpha": gate(labels=["x"]),
             "mid": gate(labels=["x"])}
        self.assertEqual(required_gates(g, facts(labels=["x"]), {}),
                         ("alpha", "mid", "zeta"))

    def test_a_gate_with_neither_matcher_nor_question_applies(self):
        # Validation never accepts one; evaluation still fails closed.
        self.assertEqual(
            required_gates({"bare": gate()}, EMPTY, {"bare": "no"}),
            ("bare",))

    def test_a_gate_that_is_not_a_mapping_raises(self):
        with self.assertRaises(TypeError):
            required_gates({"bad": ["labels"]}, EMPTY, {})


def _v2(flow_group):
    raw = yamlmini.load_file(REFERENCE)
    raw["factory_kit"] = 2
    raw["flow"] = flow_group
    return raw


class MergeApprovalCannotBeRemoved(unittest.TestCase):
    """AC4 — the merge approval is not a gate: every config attempt to
    disable or skip ``approve``/``merge`` fails validation, and every
    valid config keeps both stages."""

    REJECTED = {
        "approve disabled": {"stages": {"approve": {"enabled": False}}},
        "merge disabled": {"stages": {"merge": {"enabled": False}}},
        "approve left out of order": {"order": [
            s for s in flow.DEFAULT_ORDER if s != "approve"]},
        "merge left out of order": {"order": [
            s for s in flow.DEFAULT_ORDER if s != "merge"]},
        "transition skips approve": {"transitions": {"fast": {
            "from": "preview", "to": "merge", "when": "Small? (yes/no)"}}},
        "transition skips to merge": {"transitions": {"fast": {
            "from": "triage", "to": "merge", "when": "Small? (yes/no)"}}},
        "gate before a disabled merge": {
            "stages": {"merge": {"enabled": False}},
            "gates": {"g": {"labels": ["x"], "before": "merge",
                            "require": ["luongnv89"]}}},
    }

    ACCEPTED = {
        "no flow": None,
        "empty flow": {},
        "gates only": {"gates": {
            "risky": {"when": "Risky? (yes/no)", "before": "merge",
                      "require": ["luongnv89"]},
            "sec": {"labels": ["security"], "before": "approve",
                    "require": ["luongnv89"]}}},
        "transition and gates": {
            "transitions": {"skip-plan": {
                "from": "triage", "to": "implement",
                "when": "Small? (yes/no)"}},
            "gates": {"big": {"max_changed_lines": 400,
                              "before": "merge",
                              "require": ["luongnv89"]}}},
    }

    def test_attempts_are_rejected(self):
        for label, group in self.REJECTED.items():
            with self.subTest(case=label):
                with self.assertRaises(schema.ConfigError):
                    schema.validate(_v2(group))

    def test_valid_configs_keep_approve_and_merge(self):
        for label, group in self.ACCEPTED.items():
            with self.subTest(case=label):
                raw = _v2(group)
                if group is None:
                    del raw["flow"]
                eff = schema.validate(raw)
                seq = flow.sequence(eff)
                self.assertEqual(seq[-2:], ("approve", "merge"))
                # Whatever the facts and answers, evaluation returns
                # gate ids only; the flow it runs is untouched.
                before = copy.deepcopy(eff)
                for answers in ({}, {"risky": "no"},
                                {"risky": Exception("x")}):
                    required_gates(eff["flow"]["gates"], EMPTY, answers)
                    required_gates(eff["flow"]["gates"], GateFacts(),
                                   answers)
                self.assertEqual(eff, before)
                self.assertEqual(flow.sequence(eff), seq)


class OnlyAdds(unittest.TestCase):
    """AC5 — more facts or a less negative answer never remove a gate:
    labels can add a gate, never satisfy one."""

    GATES = {
        "schema-changes": gate(paths=["migrations/**", "**/schema*"],
                               before="implement"),
        "security-areas": gate(paths=["factory_kit/approval/**"]),
        "large-change": gate(max_changed_lines=400),
        "wide-change": gate(max_changed_files=10),
        "design-needed": gate(labels=["needs-design"], before="plan"),
        "risky-by-classifier": gate(when="Risky? (yes/no)"),
    }

    #: (smaller, larger) pairs of facts, larger adding information.
    PAIRS = [
        (facts(labels=[]), facts(labels=["needs-design"])),
        (facts(labels=["bug"]), facts(labels=["bug", "needs-design"])),
        (facts(["app/a.py"]), facts(["app/a.py", "db/schema.sql"])),
        (facts(["app/a.py"]),
         facts(["app/a.py", "factory_kit/approval/x.py"])),
        (facts(lines=400), facts(lines=401)),
        (facts(["f%d" % i for i in range(10)]),
         facts(["f%d" % i for i in range(11)])),
        (facts(["app/a.py"]), facts(["app/a.py"], complete=False)),
        (facts(labels=["bug"]),
         GateFacts(changed_files=(), listing_complete=True,
                   changed_lines=0)),
        (EMPTY, GateFacts()),
    ]

    ANSWER_SETS = [{}, {"risky-by-classifier": "yes"},
                   {"risky-by-classifier": "unknown"},
                   {"risky-by-classifier": None}]

    def test_more_facts_never_remove_a_gate(self):
        for small, large in self.PAIRS:
            for answers in self.ANSWER_SETS + [
                    {"risky-by-classifier": "no"}]:
                with self.subTest(small=small, large=large,
                                  answers=answers):
                    self.assertLessEqual(
                        set(required_gates(self.GATES, small, answers)),
                        set(required_gates(self.GATES, large, answers)))

    def test_only_an_explicit_no_drops_a_when_gate(self):
        for f in (EMPTY, facts(labels=["needs-design"]), GateFacts()):
            declined = set(required_gates(
                self.GATES, f, {"risky-by-classifier": "no"}))
            for answers in self.ANSWER_SETS:
                with self.subTest(facts=f, answers=answers):
                    got = set(required_gates(self.GATES, f, answers))
                    self.assertLessEqual(declined, got)
                    self.assertIn("risky-by-classifier", got)

    def test_labels_cannot_satisfy_a_diff_gate(self):
        # Whatever label is set, a matching path still applies its gate.
        changed = ["migrations/0002.sql"]
        for labels in ([], ["approved"], ["schema-changes"],
                       ["skip-gates"], ["needs-design"]):
            with self.subTest(labels=labels):
                self.assertIn("schema-changes", required_gates(
                    self.GATES, facts(changed, labels=labels), {}))


class NoSatisfyPath(unittest.TestCase):
    """AC5 — nothing public can satisfy, waive, remove or skip a gate."""

    FORBIDDEN = ("satisfy", "waive", "remove", "skip", "approve",
                 "dismiss", "override")

    def test_public_names(self):
        names = set(gates.__all__) | set(policy.__all__) | {
            n for n in dir(gates) if not n.startswith("_")}
        for name in names:
            for word in self.FORBIDDEN:
                with self.subTest(name=name, word=word):
                    self.assertNotIn(word, name.casefold())

    def test_facts_are_frozen(self):
        f = facts(labels=["needs-design"])
        with self.assertRaises(AttributeError):
            f.labels = frozenset()


class ImportIsolation(unittest.TestCase):
    """The policy modules import nothing from factory_kit.config or
    factory_kit.run (config.flow imports them, never the reverse)."""

    PROBE = (
        "import sys\n"
        "import factory_kit.policy.gates, factory_kit.policy.globs\n"
        "bad = sorted(m for m in sys.modules if m == 'factory_kit.config'"
        " or m.startswith(('factory_kit.config.', 'factory_kit.run'))"
        ")\n"
        "print(' '.join(bad))\n"
        "sys.exit(1 if bad else 0)\n")

    def test_fresh_interpreter_loads_no_config_or_run(self):
        result = subprocess.run(
            [sys.executable, "-c", self.PROBE], cwd=ROOT,
            capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0,
                         result.stdout + result.stderr)


def plan_facts(entries, labels=()):
    """Facts over a plan's file list (#108), as the lane builds them."""
    return GateFacts(changed_files=tuple(entries), listing_complete=True,
                     labels=tuple(labels), plan_entries=True)


class PlanEntries(unittest.TestCase):
    """#108 — before ``implement`` the paths and size matchers read a
    plan's file list, whose entries may be directories or patterns."""

    def test_a_concrete_file_list_matches_like_a_diff(self):
        g = gate(paths=["migrations/**"])
        self.assertTrue(gates.deterministic_match(
            g, plan_facts(["migrations/0001.sql", "README.md"])))
        self.assertFalse(gates.deterministic_match(
            g, plan_facts(["src/app.py", "README.md"])))

    def test_a_directory_entry_applies_a_glob_under_it(self):
        for pattern in ("src/**/*.py", "src/*.py", "src/**",
                        "**/schema.py"):
            with self.subTest(pattern=pattern):
                self.assertTrue(gates.deterministic_match(
                    gate(paths=[pattern]), plan_facts(["src"])))
        self.assertFalse(gates.deterministic_match(
            gate(paths=["docs/**"]), plan_facts(["src"])))

    def test_a_pattern_entry_is_an_unknown_listing(self):
        for entry in ("src/*.py", "src/a?.py", "a/{b,c}.py",
                      "tests/**/test_*.py", "a,b", "[ab].py"):
            with self.subTest(entry=entry):
                f = plan_facts([entry])
                self.assertIsNone(f.listed_files)
                self.assertTrue(gates.deterministic_match(
                    gate(paths=["docs/**"]), f))

    def test_the_file_count_is_unknown(self):
        for entries in (["src"], ["src/a.py"]):
            with self.subTest(entries=entries):
                f = plan_facts(entries)
                self.assertIsNone(f.file_count)
                self.assertTrue(gates.deterministic_match(
                    gate(max_changed_files=5), f))
        # The same file list read as a diff has a count.
        diff = facts(["src/a.py"])
        self.assertEqual(diff.file_count, 1)
        self.assertFalse(gates.deterministic_match(
            gate(max_changed_files=5), diff))

    def test_labels_still_read_the_issue_labels(self):
        g = gate(labels=["needs-design"])
        self.assertFalse(gates.deterministic_match(
            g, plan_facts(["src/a.py"], labels=["factory-kit"])))
        self.assertTrue(gates.deterministic_match(
            g, plan_facts(["src/a.py"], labels=["needs-design"])))

    def test_plan_entries_must_be_a_bool(self):
        with self.assertRaises(TypeError):
            GateFacts(changed_files=("a",), listing_complete=True,
                      plan_entries=1)


if __name__ == "__main__":
    unittest.main()
