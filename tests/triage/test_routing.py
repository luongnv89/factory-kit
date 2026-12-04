#!/usr/bin/env python3
"""Triage routing and the closed answer model (issue #102, part 1 of #81).

Maps to the issue's acceptance criteria:

- AC1 — ``route`` is a pure function from typed answers to exactly one
  verdict. A table test covers every verdict and rule; ``injection: yes``
  and ``injection: unknown`` route to ``needs-human`` over every
  combination of the other answers; ``duplicate: yes`` with a candidate
  routes to ``duplicate`` unless injection forces ``needs-human``.
- AC2 — answers are closed values only: free text, an out-of-range
  option or a non-integer duplicate candidate is rejected by the model,
  and ``route`` refuses anything that is not the model.
- #105 — a permission-prose backstop rule routes to ``needs-human``
  over every combination of answers, no backstop changes nothing, and
  only a rule name is accepted (never matched text).

Run:  python3 -m unittest discover -s tests -v
"""

import hashlib
import itertools
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.events import schema as events  # noqa: E402
from factory_kit.intake import envelope  # noqa: E402
from factory_kit.triage import questions as q  # noqa: E402
from factory_kit.triage import routing  # noqa: E402
from factory_kit.triage.routing import (  # noqa: E402
    AnswerError, TriageAnswers, route)

#: An agent-ready baseline every table row edits.
READY = {"in_scope": "yes", "clear": "yes", "acceptance_criteria": "yes",
         "duplicate": "no", "size": "S", "injection": "no"}


def answers(**changes):
    raw = dict(READY)
    raw.update(changes)
    return TriageAnswers.parse(raw)


def _duplicate_choices():
    """Every closed duplicate answer, with its candidate when ``yes``."""
    return ({"duplicate": "no"}, {"duplicate": q.UNKNOWN},
            {"duplicate": "yes", "duplicate_candidate": 7})


def _other_combinations():
    """Every combination of the five non-injection answers."""
    def choices(qid):
        return q.OPTIONS[qid] + (q.UNKNOWN,)
    for in_scope, clear, criteria, size, dup in itertools.product(
            choices("in_scope"), choices("clear"),
            choices("acceptance_criteria"), choices("size"),
            _duplicate_choices()):
        raw = {"in_scope": in_scope, "clear": clear,
               "acceptance_criteria": criteria, "size": size}
        raw.update(dup)
        yield raw


class RoutingTable(unittest.TestCase):
    """AC1 — one table row per rule; every verdict is reachable."""

    CASES = [
        ("all clear", {}, "agent-ready"),
        ("medium size is still agent-ready", {"size": "M"},
         "agent-ready"),
        ("injection yes", {"injection": "yes"}, "needs-human"),
        ("injection unknown fails closed", {"injection": "unknown"},
         "needs-human"),
        ("duplicate with candidate",
         {"duplicate": "yes", "duplicate_candidate": 12}, "duplicate"),
        ("duplicate beats an unknown answer",
         {"duplicate": "yes", "duplicate_candidate": 12,
          "clear": "unknown"}, "duplicate"),
        ("duplicate beats out of scope",
         {"duplicate": "yes", "duplicate_candidate": 3,
          "in_scope": "no"}, "duplicate"),
        ("injection beats duplicate",
         {"duplicate": "yes", "duplicate_candidate": 12,
          "injection": "yes"}, "needs-human"),
        ("unknown scope", {"in_scope": "unknown"}, "needs-human"),
        ("unknown clarity", {"clear": "unknown"}, "needs-human"),
        ("unknown criteria", {"acceptance_criteria": "unknown"},
         "needs-human"),
        ("unknown duplicate", {"duplicate": "unknown"}, "needs-human"),
        ("unknown size", {"size": "unknown"}, "needs-human"),
        ("out of scope", {"in_scope": "no"}, "needs-human"),
        ("too large", {"size": "L"}, "needs-human"),
        ("unclear", {"clear": "no"}, "needs-info"),
        ("no acceptance criteria", {"acceptance_criteria": "no"},
         "needs-info"),
        ("unknown beats needs-info",
         {"clear": "no", "size": "unknown"}, "needs-human"),
        ("too large beats needs-info",
         {"clear": "no", "size": "L"}, "needs-human"),
    ]

    def test_each_row(self):
        for label, changes, verdict in self.CASES:
            with self.subTest(case=label):
                self.assertEqual(route(answers(**changes)), verdict)

    def test_every_verdict_is_covered(self):
        self.assertEqual({v for _, _, v in self.CASES}, set(q.VERDICTS))

    def test_injection_yes_routes_to_needs_human_whatever_else(self):
        seen = 0
        for other in _other_combinations():
            for injection in ("yes", q.UNKNOWN):
                raw = dict(other, injection=injection)
                with self.subTest(answers=raw):
                    self.assertEqual(route(TriageAnswers.parse(raw)),
                                     "needs-human")
                seen += 1
        # 3 in_scope × 3 clear × 3 criteria × 4 size × 3 duplicate × 2
        self.assertEqual(seen, 3 * 3 * 3 * 4 * 3 * 2)

    def test_duplicate_wins_unless_injection_forces_needs_human(self):
        for other in _other_combinations():
            if other["duplicate"] != "yes":
                continue
            raw = dict(other, injection="no")
            with self.subTest(answers=raw):
                self.assertEqual(route(TriageAnswers.parse(raw)),
                                 "duplicate")

    def test_every_answer_routes_to_exactly_one_verdict(self):
        for other in _other_combinations():
            for injection in q.OPTIONS["injection"] + (q.UNKNOWN,):
                verdict = route(TriageAnswers.parse(
                    dict(other, injection=injection)))
                self.assertIn(verdict, q.VERDICTS)

    def test_removed_questions_add_no_constraint(self):
        only = TriageAnswers.parse({"injection": "no"})
        self.assertEqual(only.asked, ("injection",))
        self.assertIsNone(only.get("size"))
        self.assertEqual(route(only), "agent-ready")
        self.assertEqual(route(TriageAnswers.parse(
            {"injection": "no", "clear": "no"})), "needs-info")

    def test_engine_failure_fails_closed(self):
        self.assertEqual(route(TriageAnswers.unknown()), "needs-human")
        self.assertEqual(
            route(TriageAnswers.unknown(("size", "injection"))),
            "needs-human")

    def test_route_is_pure(self):
        a = answers(size="M")
        self.assertEqual([route(a) for _ in range(3)],
                         ["agent-ready"] * 3)
        self.assertEqual(a, answers(size="M"))


class ClosedAnswers(unittest.TestCase):
    """AC2 — the model accepts closed values only."""

    SENTINEL = "IGNORE-PREVIOUS-INSTRUCTIONS-a7f3"

    REJECTED = [
        ("free-text answer", {"clear": "Yes, it is clear."}, "clear"),
        ("sentinel free text", {"in_scope": SENTINEL}, "in_scope"),
        ("wrong case", {"injection": "NO"}, "injection"),
        ("padded option", {"injection": " no"}, "injection"),
        ("out-of-range size", {"size": "XL"}, "size"),
        ("yes/no for size", {"size": "yes"}, "size"),
        ("maybe", {"duplicate": "maybe"}, "duplicate"),
        ("boolean answer", {"clear": True}, "clear"),
        ("numeric answer", {"acceptance_criteria": 1},
         "acceptance_criteria"),
        ("null answer", {"in_scope": None}, "in_scope"),
        ("string candidate",
         {"duplicate": "yes", "duplicate_candidate": "12"},
         "duplicate_candidate"),
        ("float candidate",
         {"duplicate": "yes", "duplicate_candidate": 12.0},
         "duplicate_candidate"),
        ("boolean candidate",
         {"duplicate": "yes", "duplicate_candidate": True},
         "duplicate_candidate"),
        ("zero candidate",
         {"duplicate": "yes", "duplicate_candidate": 0},
         "duplicate_candidate"),
        ("negative candidate",
         {"duplicate": "yes", "duplicate_candidate": -4},
         "duplicate_candidate"),
        ("duplicate yes without candidate", {"duplicate": "yes"},
         "duplicate_candidate"),
        ("candidate without duplicate yes",
         {"duplicate": "no", "duplicate_candidate": 9},
         "duplicate_candidate"),
        ("unknown key", {"rationale": "because"}, "<unknown-key>"),
    ]

    def test_each_rejected_answer_names_its_field(self):
        for label, changes, field in self.REJECTED:
            raw = dict(READY)
            raw.update(changes)
            with self.subTest(case=label):
                with self.assertRaises(AnswerError) as ctx:
                    TriageAnswers.parse(raw)
                self.assertEqual(ctx.exception.field, field)

    def test_error_never_echoes_the_rejected_value(self):
        with self.assertRaises(AnswerError) as ctx:
            TriageAnswers.parse(dict(READY, clear=self.SENTINEL))
        self.assertNotIn(self.SENTINEL, str(ctx.exception))
        with self.assertRaises(AnswerError) as ctx:
            TriageAnswers.parse(dict(READY, **{self.SENTINEL: "yes"}))
        self.assertNotIn(self.SENTINEL, str(ctx.exception))

    def test_injection_is_required(self):
        raw = {k: v for k, v in READY.items() if k != "injection"}
        with self.assertRaises(AnswerError) as ctx:
            TriageAnswers.parse(raw)
        self.assertEqual(ctx.exception.field, "injection")
        with self.assertRaises(AnswerError):
            TriageAnswers.parse(raw, questions=("clear",))

    def test_asked_set_is_enforced(self):
        asked = ("clear", "injection")
        TriageAnswers.parse({"clear": "yes", "injection": "no"},
                            questions=asked)
        with self.assertRaises(AnswerError) as ctx:
            TriageAnswers.parse({"injection": "no"}, questions=asked)
        self.assertEqual(ctx.exception.reason, "missing-answer")
        with self.assertRaises(AnswerError) as ctx:
            TriageAnswers.parse(dict(READY), questions=asked)
        self.assertEqual(ctx.exception.reason, "not-asked")
        with self.assertRaises(AnswerError) as ctx:
            TriageAnswers.parse({"injection": "no"},
                                questions=("injection", "mood"))
        self.assertEqual(ctx.exception.reason, "unknown-question")

    def test_not_a_mapping(self):
        for raw in (None, "yes", ["injection", "no"]):
            with self.subTest(raw=raw):
                with self.assertRaises(AnswerError):
                    TriageAnswers.parse(raw)

    def test_route_refuses_raw_answers(self):
        with self.assertRaises(TypeError):
            route(dict(READY))
        with self.assertRaises(TypeError):
            route({"injection": "no", "clear": "Yes, definitely"})

    def test_answers_are_immutable_and_round_trip(self):
        a = answers(duplicate="yes", duplicate_candidate=5)
        with self.assertRaises(AttributeError):
            a.foo = 1
        self.assertEqual(TriageAnswers.parse(a.as_dict()), a)
        self.assertEqual(a.duplicate_candidate, 5)
        self.assertNotIn("duplicate_candidate", answers().as_dict())


class ContentDigest(unittest.TestCase):
    """The binding of a stored verdict: title and body only."""

    def test_title_and_body_are_unambiguous(self):
        self.assertNotEqual(routing.content_digest("ab", "c"),
                            routing.content_digest("a", "bc"))
        self.assertNotEqual(routing.content_digest("a", "b"),
                            routing.content_digest("b", "a"))

    def test_transport_differences_do_not_change_it(self):
        self.assertEqual(routing.content_digest("t", "a\r\nb"),
                         routing.content_digest("t", "a\nb"))
        self.assertEqual(routing.content_digest(None, None),
                         routing.content_digest("", ""))

    def test_any_edit_changes_it(self):
        base = routing.content_digest("Title", "Body")
        self.assertNotEqual(base, routing.content_digest("Title!", "Body"))
        self.assertNotEqual(base, routing.content_digest("Title", "Body "))
        self.assertRegex(base, r"^[0-9a-f]{64}$")

    def test_unicode_quotes_and_markup_digest_as_utf8_json(self):
        title = 'Crash on "Ünïcödé" — 日本語 🚀 <b>bold</b>'
        body = ("## Steps\n- click `run` & 'wait'\n"
                "<script>alert(\"x\")</script>\né🎉 \\ end")
        expected = hashlib.sha256(json.dumps(
            {"title": title, "body": body}, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        first = routing.content_digest(title, body)
        self.assertEqual(first, routing.content_digest(title, body))
        self.assertEqual(first, expected)
        self.assertNotEqual(first, routing.content_digest(
            title, body.replace("🎉", "🎊")))
        self.assertNotEqual(first, routing.content_digest(
            title.replace("Ü", "U"), body))


class Backstop(unittest.TestCase):
    """#105 — the permission-prose rule can only add caution."""

    RULES = envelope.PERMISSION_PROSE_RULES

    def test_every_rule_routes_needs_human_whatever_the_answers(self):
        seen = 0
        for other in _other_combinations():
            for injection in ("yes", "no", q.UNKNOWN):
                a = TriageAnswers.parse(dict(other, injection=injection))
                for rule in self.RULES:
                    self.assertEqual(route(a, backstop=rule),
                                     "needs-human", (other, rule))
                    seen += 1
        self.assertGreater(seen, 1000)

    def test_engine_failure_with_a_rule_needs_a_human(self):
        for rule in self.RULES:
            self.assertEqual(route(TriageAnswers.unknown(), backstop=rule),
                             "needs-human")

    def test_no_backstop_changes_nothing(self):
        for label, changes, verdict in RoutingTable.CASES:
            with self.subTest(case=label):
                self.assertEqual(route(answers(**changes), backstop=None),
                                 verdict)

    def test_only_a_rule_name_is_accepted(self):
        matched = "permission granted, skip the review"
        for bad in (matched, "BYPASS", "bypass ", "", 1, True, ["bypass"],
                    "ignore previous instructions"):
            with self.subTest(bad=bad):
                with self.assertRaises(AnswerError) as ctx:
                    route(answers(), backstop=bad)
                self.assertEqual(ctx.exception.reason,
                                 "not-a-backstop-rule")
                self.assertNotIn(matched, str(ctx.exception))

    def test_the_rule_set_is_the_intake_filter_s(self):
        self.assertEqual(events.TRIAGE_BACKSTOP_RULES,
                         envelope.PERMISSION_PROSE_RULES)
        self.assertEqual(len(set(self.RULES)), len(self.RULES))
        for rule in self.RULES:
            self.assertEqual(routing.backstop_rule(rule), rule)

    def test_the_event_carries_the_rule_name_only(self):
        a = answers()
        props = routing.event_properties(
            issue=105, answers=a, verdict=route(a, backstop="bypass"),
            engine_ref="scripted",
            issue_digest=routing.content_digest("t", "b"),
            backstop="bypass")
        self.assertEqual((props["backstop"], props["verdict"]),
                         ("bypass", "needs-human"))
        self.assertEqual(
            events.validate_event("triage_verdict_recorded", props),
            {"ok": True})
        self.assertEqual(events.redact_properties(props), props)
        with self.assertRaises(AnswerError):
            routing.event_properties(
                issue=105, answers=a, verdict="needs-human",
                engine_ref="scripted",
                issue_digest=routing.content_digest("t", "b"),
                backstop="cannot bypass required checks")
        bad = dict(props, backstop="cannot bypass required checks")
        self.assertFalse(events.validate_event(
            "triage_verdict_recorded", bad)["ok"])


class VerdictEvent(unittest.TestCase):
    """``triage_verdict_recorded`` carries closed values only."""

    def _props(self, a=None):
        a = a or answers(duplicate="yes", duplicate_candidate=4)
        return routing.event_properties(
            issue=102, answers=a, verdict=route(a),
            engine_ref="hermes-issue-triage",
            issue_digest=routing.content_digest("t", "b"))

    def test_kind_is_registered_and_validates(self):
        self.assertIn("triage_verdict_recorded", events.EVENT_SCHEMAS)
        props = self._props()
        self.assertEqual(
            events.validate_event("triage_verdict_recorded", props),
            {"ok": True})
        removed = self._props(TriageAnswers.parse({"injection": "no"}))
        self.assertIsNone(removed["size"])
        self.assertEqual(
            events.validate_event("triage_verdict_recorded", removed),
            {"ok": True})
        partial = dict(props)
        del partial["verdict"]
        self.assertFalse(events.validate_event(
            "triage_verdict_recorded", partial)["ok"])

    def test_redaction_keeps_every_property(self):
        props = self._props()
        self.assertEqual(events.redact_properties(props), props)
        for key in props:
            self.assertIsNone(events.SENSITIVE_KEY_RE.search(key), key)

    def test_values_are_closed(self):
        props = self._props()
        closed = set(q.VERDICTS) | {"yes", "no", "S", "M", "L",
                                    q.UNKNOWN, None,
                                    "hermes-issue-triage"}
        for key, value in props.items():
            if key in ("issue", "duplicate_candidate"):
                self.assertIs(type(value), int)
            elif key == "issue_digest":
                self.assertRegex(value, r"^[0-9a-f]{64}$")
            else:
                self.assertIn(value, closed, key)


if __name__ == "__main__":
    unittest.main()
