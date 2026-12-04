#!/usr/bin/env python3
"""Plan stage, part 1 — the typed plan and its durable record (#106).

- Parser: every section required, typed and size-capped; paths must be
  repo-relative; unknown keys are rejected (table tests).
- Renderer: emits typed fields only, escaped; it takes no issue text.
- Binding: a record stores the binding fingerprint, the plan digest and
  the file list; another generation or a stale fingerprint finds no
  live plan; at most one live plan per work.
- History: plan_records export and delete with the repo's history, and
  the content-shaped columns stay out of the default export.

Run:  python3 -m unittest tests.execution.test_plan -v
"""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.durable import store as durable  # noqa: E402
from factory_kit.events import schema as events_schema  # noqa: E402
from factory_kit.execution import plan as fkplan  # noqa: E402
from factory_kit.privacy import export as privacy_export  # noqa: E402

AUTHORITY = "gh:R_test"
OTHER_AUTHORITY = "gh:R_other"


def valid_plan(**overrides):
    raw = {
        "files": ["factory_kit/execution/plan.py", "tests/**/test_*.py"],
        "tasks": [
            {"id": "T1", "summary": "Add the typed plan model",
             "criteria": ["AC3", "AC4"]},
            {"id": "T2", "summary": "Invalidate on edit",
             "criteria": ["AC1"]},
        ],
        "tests": ["parser table tests"],
        "risks": ["kit comments bump the revision"],
    }
    raw.update(overrides)
    return raw


def without(key):
    return {k: v for k, v in valid_plan().items() if k != key}


def task(**overrides):
    t = {"id": "T1", "summary": "s", "criteria": ["AC1"]}
    t.update(overrides)
    return t


class TestParser(unittest.TestCase):

    def test_valid_plan_parses_to_typed_fields(self):
        plan = fkplan.parse_plan(valid_plan())
        self.assertIsInstance(plan, fkplan.Plan)
        self.assertEqual(plan.files, ("factory_kit/execution/plan.py",
                                      "tests/**/test_*.py"))
        self.assertEqual(plan.tasks[0],
                         fkplan.PlanTask("T1", "Add the typed plan model",
                                         ("AC3", "AC4")))
        self.assertEqual(plan.criteria, ("AC3", "AC4", "AC1"))
        self.assertEqual(plan.risks, ("kit comments bump the revision",))

    def test_empty_risks_and_task_criteria_are_allowed(self):
        plan = fkplan.parse_plan(valid_plan(
            risks=[], tasks=[task(criteria=[])]))
        self.assertEqual(plan.risks, ())
        self.assertEqual(plan.tasks[0].criteria, ())

    def test_plan_from_metadata_reads_the_plan_key_only(self):
        plan = fkplan.plan_from_metadata(
            {"verdict": "completed", "plan": valid_plan()})
        self.assertEqual(plan, fkplan.parse_plan(valid_plan()))
        with self.assertRaises(fkplan.PlanError) as cm:
            fkplan.plan_from_metadata({"verdict": "completed"})
        self.assertEqual(cm.exception.reason, "missing-section")
        with self.assertRaises(fkplan.PlanError) as cm:
            fkplan.plan_from_metadata("not a mapping")
        self.assertEqual(cm.exception.reason, "not-a-mapping")

    def test_rejections(self):
        long_text = "x" * (fkplan.MAX_TEXT_CHARS + 1)
        long_path = "a/" * 100 + "b.py"
        rows = [
            # (case, raw, reason, field)
            ("not a mapping", ["files"], "not-a-mapping", "plan"),
            ("missing files", without("files"),
             "missing-section", "files"),
            ("missing tasks", without("tasks"),
             "missing-section", "tasks"),
            ("missing tests", without("tests"),
             "missing-section", "tests"),
            ("missing risks", without("risks"),
             "missing-section", "risks"),
            ("unknown top key", valid_plan(notes="free text"),
             "unknown-key", "notes"),
            ("unknown task key", valid_plan(tasks=[task(why="x")]),
             "unknown-key", "tasks[0].why"),
            ("task missing summary",
             valid_plan(tasks=[{"id": "T1", "criteria": []}]),
             "missing-section", "tasks[0].summary"),
            ("empty files", valid_plan(files=[]),
             "empty-section", "files"),
            ("empty tasks", valid_plan(tasks=[]),
             "empty-section", "tasks"),
            ("empty tests", valid_plan(tests=[]),
             "empty-section", "tests"),
            ("files not a list", valid_plan(files="a.py"),
             "bad-type", "files"),
            ("task not a mapping", valid_plan(tasks=["T1"]),
             "bad-type", "tasks[0]"),
            ("too many files",
             valid_plan(files=[f"f{i}.py"
                               for i in range(fkplan.MAX_FILES + 1)]),
             "oversize", "files"),
            ("too many tasks",
             valid_plan(tasks=[task(id=f"T{i + 1}")
                               for i in range(fkplan.MAX_TASKS + 1)]),
             "oversize", "tasks"),
            ("too many tests",
             valid_plan(tests=["t"] * (fkplan.MAX_TESTS + 1)),
             "oversize", "tests"),
            ("too many risks",
             valid_plan(risks=["r"] * (fkplan.MAX_RISKS + 1)),
             "oversize", "risks"),
            ("oversize summary",
             valid_plan(tasks=[task(summary=long_text)]),
             "oversize", "tasks[0].summary"),
            ("oversize test", valid_plan(tests=[long_text]),
             "oversize", "tests[0]"),
            ("oversize risk", valid_plan(risks=[long_text]),
             "oversize", "risks[0]"),
            ("oversize path", valid_plan(files=[long_path]),
             "oversize", "files[0]"),
            ("multi-line text", valid_plan(tests=["a\nb"]),
             "bad-text", "tests[0]"),
            ("blank text", valid_plan(risks=["   "]),
             "bad-text", "risks[0]"),
            ("non-string text", valid_plan(tests=[3]),
             "bad-type", "tests[0]"),
            ("bad task id", valid_plan(tasks=[task(id="step-1")]),
             "bad-id", "tasks[0].id"),
            ("bad criterion id",
             valid_plan(tasks=[task(criteria=["criterion one"])]),
             "bad-id", "tasks[0].criteria[0]"),
            ("task id with trailing newline",
             valid_plan(tasks=[task(id="T1\n")]),
             "bad-id", "tasks[0].id"),
            ("criterion id with trailing newline",
             valid_plan(tasks=[task(criteria=["AC1\n"])]),
             "bad-id", "tasks[0].criteria[0]"),
            ("duplicate task id", valid_plan(tasks=[task(), task()]),
             "duplicate-id", "tasks[1].id"),
            ("duplicate file", valid_plan(files=["a.py", "a.py"]),
             "duplicate-id", "files[1]"),
        ]
        for case, raw, reason, field in rows:
            with self.subTest(case):
                with self.assertRaises(fkplan.PlanError) as cm:
                    fkplan.parse_plan(raw)
                self.assertEqual(cm.exception.reason, reason)
                self.assertEqual(cm.exception.field, field)

    def test_paths_must_be_repo_relative(self):
        bad = ["/etc/passwd", "../outside.py", "a/../../b.py", "a/..",
               "./a.py", "a/./b.py", "a//b.py", "a/", "~/x.py",
               "C:/x.py", "C:\\x.py", "a\\b.py", "a b.py", "a`b.py",
               "https://example.test/x", "", "a\x00b",
               "..\n", "a/..\n", "a.py\n"]
        for path in bad:
            with self.subTest(path=path):
                with self.assertRaises(fkplan.PlanError) as cm:
                    fkplan.parse_plan(valid_plan(files=[path]))
                self.assertEqual(cm.exception.reason, "bad-path")
        good = ["README.md", "factory_kit/**/*.py", "tests/test_?.py",
                "docs/{a,b}.md", ".github/workflows/ci.yml",
                "node_modules/@scope/pkg/index.js"]
        plan = fkplan.parse_plan(valid_plan(files=good))
        self.assertEqual(plan.files, tuple(good))

    def test_error_never_carries_the_rejected_value(self):
        secret = "ghp_" + "a" * 36
        for raw in (valid_plan(files=["/" + secret]),
                    valid_plan(tests=["x\n" + secret]),
                    {secret: 1}):
            with self.subTest(raw=sorted(raw)[:1]):
                with self.assertRaises(fkplan.PlanError) as cm:
                    fkplan.parse_plan(raw)
                self.assertNotIn(secret, str(cm.exception))


class TestDigestAndRenderer(unittest.TestCase):

    def test_digest_is_stable_across_key_order(self):
        raw = valid_plan()
        reordered = {k: raw[k] for k in reversed(list(raw))}
        reordered["tasks"] = [dict(reversed(list(t.items())))
                              for t in raw["tasks"]]
        a = fkplan.plan_digest(fkplan.parse_plan(raw))
        b = fkplan.plan_digest(fkplan.parse_plan(reordered))
        self.assertEqual(a, b)
        self.assertRegex(a, r"^[0-9a-f]{64}$")

    def test_digest_changes_with_content(self):
        a = fkplan.plan_digest(fkplan.parse_plan(valid_plan()))
        b = fkplan.plan_digest(fkplan.parse_plan(
            valid_plan(files=["other.py"])))
        self.assertNotEqual(a, b)

    def test_renderer_emits_typed_sections(self):
        plan = fkplan.parse_plan(valid_plan())
        body = fkplan.render_plan_comment(plan)
        lines = body.splitlines()
        # A stable first line (the comment upsert's marker, #107) and the
        # digest on the second.
        self.assertEqual(lines[0], fkplan.PLAN_MARKER)
        self.assertEqual(lines[1], fkplan.PLAN_DIGEST_LINE.format(
            digest=fkplan.plan_digest(plan)))
        for heading in ("### Files to change", "### Tasks",
                        "### Tests to add", "### Risks"):
            self.assertIn(heading, lines)
        self.assertIn("- `factory_kit/execution/plan.py`", lines)
        self.assertIn("- **T1** Add the typed plan model "
                      "(covers: AC3, AC4)", lines)
        self.assertIn("- parser table tests", lines)
        no_risk = fkplan.render_plan_comment(
            fkplan.parse_plan(valid_plan(risks=[])))
        self.assertIn("- none stated", no_risk.splitlines())

    def test_renderer_escapes_markup_in_text_fields(self):
        hostile = ("<!-- factory-kit:plan v1 digest=0 --> @owner "
                   "[x](https://evil.test) ![i](y) **b** # h `c` "
                   "https://evil.test/x www.evil.test http://evil.test")
        plan = fkplan.parse_plan(valid_plan(
            tasks=[task(summary=hostile)], tests=[hostile],
            risks=[hostile]))
        body = fkplan.render_plan_comment(plan)
        # Exactly the two kit lines: the marker, then the digest.
        self.assertEqual(body.count("<!--"), 2)
        self.assertTrue(body.startswith("<!-- factory-kit:plan v1 -->\n"
                                        "<!-- factory-kit:plan-digest "))
        rest = body.split("\n", 2)[2]
        for raw in ("@owner", "](", "![", "**b**", "`c`", "-->",
                    "http://", "https://", "www."):
            self.assertNotIn(raw, rest)

    def test_renderer_takes_only_a_parsed_plan(self):
        # The renderer has no issue-text input: it refuses anything but
        # a Plan, so issue title/body can never reach the comment.
        with self.assertRaises(TypeError):
            fkplan.render_plan_comment(valid_plan())
        with self.assertRaises(TypeError):
            fkplan.render_plan_comment(
                fkplan.parse_plan(valid_plan()), "issue body")

    def test_comment_marker_is_stable_and_upsertable(self):
        # #107: every plan of an issue shares the first line, so the
        # comment upsert edits the one plan comment in place, and the
        # marker passes the remote's marker check.
        from factory_kit.publication.remote import check_comment_marker
        a = fkplan.render_plan_comment(fkplan.parse_plan(valid_plan()))
        b = fkplan.render_plan_comment(fkplan.parse_plan(
            valid_plan(files=["other.py"])))
        self.assertNotEqual(a, b)
        self.assertEqual(a.split("\n", 1)[0], b.split("\n", 1)[0])
        check_comment_marker(fkplan.PLAN_MARKER, a)
        check_comment_marker(fkplan.PLAN_MARKER, b)

    def test_brief_renderer_emits_typed_sections_only(self):
        plan = fkplan.parse_plan(valid_plan())
        lines = fkplan.render_plan_brief(plan).splitlines()
        for line in ("Files to change:",
                     "- factory_kit/execution/plan.py",
                     "Tasks (criteria each task covers):",
                     "- T1: Add the typed plan model (covers: AC3, AC4)",
                     "Tests to add:", "- parser table tests", "Risks:"):
            self.assertIn(line, lines)
        no_risk = fkplan.render_plan_brief(
            fkplan.parse_plan(valid_plan(risks=[])))
        self.assertIn("- none stated", no_risk.splitlines())
        with self.assertRaises(TypeError):
            fkplan.render_plan_brief(valid_plan())


class TestBindingFingerprint(unittest.TestCase):

    def test_ignores_kit_labels_and_label_order(self):
        base = fkplan.binding_fingerprint("t", "b", ["bug", "ui"])
        self.assertEqual(
            base, fkplan.binding_fingerprint(
                "t", "b", ["ui", fkplan.PLAN_LABEL, "bug"]))

    def test_extra_kit_labels_are_ignored_when_given(self):
        kit = fkplan.KIT_LABELS | {"fk"}
        self.assertEqual(
            fkplan.binding_fingerprint("t", "b", ["bug"], kit_labels=kit),
            fkplan.binding_fingerprint("t", "b", ["bug", "fk"],
                                       kit_labels=kit))

    def test_title_body_and_human_labels_change_it(self):
        base = fkplan.binding_fingerprint("t", "b", ["bug"])
        self.assertNotEqual(base,
                            fkplan.binding_fingerprint("t2", "b", ["bug"]))
        self.assertNotEqual(base,
                            fkplan.binding_fingerprint("t", "b2", ["bug"]))
        self.assertNotEqual(base, fkplan.binding_fingerprint(
            "t", "b", ["bug", "priority:high"]))
        # Field boundaries are kept: moving text across them changes it.
        self.assertNotEqual(fkplan.binding_fingerprint("ab", "", []),
                            fkplan.binding_fingerprint("a", "b", []))


class TestOutOfPlan(unittest.TestCase):
    """#109 — the changed files no plan entry matches (parent AC4)."""

    def test_table(self):
        cases = [
            # (name, changed files, plan entries, out of plan)
            ("exact paths", ["a.py", "b.py"], ["a.py"], ("b.py",)),
            ("all in plan", ["a.py", "b.py"], ["b.py", "a.py"], ()),
            ("** glob", ["docs/x.md", "docs/a/b.md", "docsx.md"],
             ["docs/**"], ("docsx.md",)),
            ("leading ** glob", ["schema.py", "a/b/schema.py", "a/c.py"],
             ["**/schema*"], ("a/c.py",)),
            ("* stays in one segment", ["src/a.py", "src/x/b.py"],
             ["src/*.py"], ("src/x/b.py",)),
            ("trailing ** is not the directory itself", ["docs"],
             ["docs/**"], ("docs",)),
            ("directory entry (#108)", ["src/a.py", "src/x/b.py",
                                        "srcx/c.py"], ["src"],
             ("srcx/c.py",)),
            ("empty diff", [], ["a.py", "docs/**"], ()),
            ("empty diff, empty plan", [], [], ()),
            ("empty plan: everything is out of plan", ["b.py", "a.py"],
             [], ("a.py", "b.py")),
            # git diff --no-renames lists a rename as its old and new
            # path, and a deletion under the path that went away.
            ("rename, both sides planned", ["old.py", "new.py"],
             ["old.py", "new.py"], ()),
            ("rename, new side planned only", ["old.py", "new.py"],
             ["new.py"], ("old.py",)),
            ("deleted file not planned", ["gone.py", "a.py"], ["a.py"],
             ("gone.py",)),
            ("deleted file planned", ["gone.py"], ["gone.py"], ()),
            ("entry the glob syntax rejects matches only itself",
             ["a[1].py", "a1.py"], ["a[1].py"], ("a1.py",)),
            ("duplicates collapse, output sorted", ["c.py", "b.py",
                                                    "c.py"], [],
             ("b.py", "c.py")),
            ("matching is case-sensitive", ["A.py"], ["a.py"], ("A.py",)),
        ]
        for name, changed, entries, want in cases:
            with self.subTest(name):
                self.assertEqual(fkplan.out_of_plan(changed, entries), want)

    def test_is_pure(self):
        changed, entries = ["b.py", "a.py"], ["a.py"]
        first = fkplan.out_of_plan(changed, entries)
        self.assertEqual(fkplan.out_of_plan(changed, entries), first)
        self.assertEqual(changed, ["b.py", "a.py"])
        self.assertEqual(entries, ["a.py"])
        # Any iterable works, generators included.
        self.assertEqual(fkplan.out_of_plan(iter(changed), iter(entries)),
                         first)

    def test_a_string_is_refused_not_split(self):
        with self.assertRaises(TypeError):
            fkplan.out_of_plan("a.py", ["a.py"])
        with self.assertRaises(TypeError):
            fkplan.out_of_plan(["a.py"], "a.py")
        with self.assertRaises(TypeError):
            fkplan.out_of_plan([1], ["a.py"])
        with self.assertRaises(TypeError):
            fkplan.out_of_plan(["a.py"], [None])

    def test_finding_shape(self):
        self.assertEqual(fkplan.OUT_OF_PLAN_FINDING.format(path="b.py"),
                         "out-of-plan: b.py")


class PlanStoreFixture(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "in.db"
        self.store = durable.IntakeStore(self.path)
        self.addCleanup(lambda: self.store.close())
        self.work_key = self._work(AUTHORITY, 7, 1)
        self.plan = fkplan.parse_plan(valid_plan())
        self.binding = fkplan.binding_fingerprint("t", "b", ["bug"])

    def _work(self, authority, issue, generation):
        key = durable.work_key_for(authority, issue, generation)
        with self.store.transact() as tx:
            tx.insert_work(key, authority, "R_test", issue, generation,
                           f"task-{issue}", "pending", "f" * 64,
                           "2026-12-03T00:00:00Z", "{}", None, None)
        return key

    def _record(self, plan_id="plan-1", *, work_key=None, generation=1,
                plan=None, binding=None):
        plan = plan or self.plan
        return self.store.record_plan(
            plan_id, work_key=work_key or self.work_key,
            generation=generation,
            binding_fingerprint=binding or self.binding,
            plan_digest=fkplan.plan_digest(plan), files=list(plan.files),
            plan=plan.as_dict())


class TestPlanBinding(PlanStoreFixture):

    def test_record_stores_binding_digest_and_files(self):
        out = self._record()
        self.assertEqual(out["outcome"], "recorded")
        row = self.store.get_plan("plan-1")
        self.assertEqual(row["binding_fingerprint"], self.binding)
        self.assertEqual(row["plan_digest"], fkplan.plan_digest(self.plan))
        self.assertEqual(row["files"], list(self.plan.files))
        self.assertEqual(row["plan"], self.plan.as_dict())
        self.assertEqual(row["generation"], 1)
        self.assertEqual(row["state"], "recorded")
        self.assertIsNone(row["comment_id"])
        event = self.store.event_rows("plan_recorded")[-1]
        detail = json.loads(event["detail"])
        self.assertEqual(detail["plan_id"], "plan-1")
        self.assertEqual(detail["files_count"], 2)
        # The event carries identities and digests, never the plan text.
        self.assertNotIn("factory_kit/execution/plan.py", event["detail"])
        self.assertNotIn("Add the typed plan model", event["detail"])

    def test_live_plan_matches_generation_and_fingerprint_only(self):
        self._record()
        self.assertEqual(
            self.store.live_plan(self.work_key, generation=1,
                                 binding_fingerprint=self.binding)
            ["plan_id"], "plan-1")
        self.assertIsNone(self.store.live_plan(self.work_key,
                                               generation=2))
        stale = fkplan.binding_fingerprint("t", "edited", ["bug"])
        self.assertIsNone(self.store.live_plan(
            self.work_key, binding_fingerprint=stale))

    def test_other_generation_has_no_live_plan(self):
        self._record()
        gen2 = self._work(AUTHORITY, 7, 2)
        self.assertIsNone(self.store.live_plan(gen2))
        self.assertIsNone(self.store.live_plan(gen2, generation=2))

    def test_generation_must_match_the_work(self):
        with self.assertRaises(durable.IntakeStoreError):
            self._record(generation=2)
        with self.assertRaises(durable.IntakeStoreError):
            self._record(work_key="gh:R_test#99:g1")
        self.assertEqual(self.store.plan_rows(), [])

    def test_new_plan_supersedes_the_live_one(self):
        self._record("plan-1")
        other = fkplan.parse_plan(valid_plan(files=["other.py"]))
        out = self._record("plan-2", plan=other)
        self.assertEqual(out["superseded_plan_id"], "plan-1")
        self.assertEqual(self.store.get_plan("plan-1")["state"],
                         "superseded")
        live = self.store.plan_rows(self.work_key, state="recorded")
        self.assertEqual([r["plan_id"] for r in live], ["plan-2"])

    def test_replayed_record_is_a_duplicate(self):
        self._record("plan-1")
        again = self._record("plan-1b")
        self.assertEqual(again["outcome"], "duplicate")
        self.assertEqual(again["plan"]["plan_id"], "plan-1")
        self.assertEqual(len(self.store.plan_rows(self.work_key)), 1)

    def test_index_allows_one_live_plan_per_work(self):
        self._record("plan-1")
        with self.assertRaises(durable.IntakeStoreError) as cm:
            self.store._q(
                "INSERT INTO plan_records(plan_id,work_key,generation,seq,"
                "binding_fingerprint,plan_digest,files,state,recorded_at,"
                "updated_at) VALUES('x',?,1,99,?,?,'[]','recorded','t',"
                "'t')", (self.work_key, "a" * 64, "b" * 64))
        self.assertIsInstance(cm.exception.__cause__,
                              sqlite3.IntegrityError)

    def test_invalid_records_are_refused(self):
        bad = [dict(binding_fingerprint="not-a-digest"),
               dict(plan_digest="0" * 63),
               dict(files=[]),
               dict(files=[""]),
               dict(plan="text")]
        for kwargs in bad:
            with self.subTest(kwargs=sorted(kwargs)):
                params = dict(
                    work_key=self.work_key, generation=1,
                    binding_fingerprint=self.binding,
                    plan_digest=fkplan.plan_digest(self.plan),
                    files=list(self.plan.files), plan=None)
                params.update(kwargs)
                with self.assertRaises(durable.IntakeStoreError):
                    self.store.record_plan("p", **params)
        self.assertEqual(self.store.plan_rows(), [])

    def test_invalidate_retires_the_live_plan_with_a_typed_event(self):
        self._record()
        retired = self.store.invalidate_plan(self.work_key, "issue-edited")
        self.assertEqual(retired, "plan-1")
        row = self.store.get_plan("plan-1")
        self.assertEqual(row["state"], "invalidated")
        self.assertEqual(row["reason"], "issue-edited")
        self.assertIsNotNone(row["invalidated_at"])
        self.assertIsNone(self.store.live_plan(self.work_key))
        event = self.store.event_rows("plan_invalidated")[-1]
        self.assertEqual(event["reason"], "issue-edited")
        self.assertEqual(json.loads(event["detail"])["plan_id"], "plan-1")
        # Nothing live: a second invalidation is a no-op.
        self.assertIsNone(self.store.invalidate_plan(self.work_key,
                                                     "steered"))
        self.assertEqual(len(self.store.event_rows("plan_invalidated")), 1)

    def test_invalidation_reason_is_enumerated(self):
        self._record()
        with self.assertRaises(durable.IntakeStoreError):
            self.store.invalidate_plan(self.work_key, "because")
        self.assertEqual(self.store.get_plan("plan-1")["state"],
                         "recorded")
        check = events_schema.validate_event(
            "plan_invalidated",
            {"plan_id": "p", "work_key": "w", "reason": "because"})
        self.assertEqual(check["reason"], "invalid-value")
        for reason in events_schema.PLAN_INVALIDATION_REASONS:
            self.assertTrue(events_schema.validate_event(
                "plan_invalidated",
                {"plan_id": "p", "work_key": "w", "reason": reason})["ok"])

    def test_plan_comment_binds_once_to_a_live_plan(self):
        self._record()
        self.assertTrue(self.store.set_plan_comment("plan-1", 12345))
        self.assertEqual(self.store.get_plan("plan-1")["comment_id"],
                         "12345")
        self.assertFalse(self.store.set_plan_comment("plan-1", 999))
        self.store.invalidate_plan(self.work_key, "steered")
        self._record("plan-2", plan=fkplan.parse_plan(
            valid_plan(files=["x.py"])))
        self.store.invalidate_plan(self.work_key, "steered")
        self.assertFalse(self.store.set_plan_comment("plan-2", 1))

    def test_records_survive_a_restart(self):
        self._record()
        self.store.close()
        self.store = durable.IntakeStore(self.path)
        self.assertEqual(self.store.live_plan(self.work_key)["plan_id"],
                         "plan-1")


class TestPlanHistory(PlanStoreFixture):

    def setUp(self):
        super().setUp()
        self._record()
        self.other_key = self._work(OTHER_AUTHORITY, 7, 1)
        self._record("plan-other", work_key=self.other_key)

    def test_export_history_includes_plan_records(self):
        raw = self.store.export_history(AUTHORITY)
        ids = [r["plan_id"] for r in raw["tables"]["plan_records"]]
        self.assertEqual(ids, ["plan-1"])

    def test_default_export_drops_content_shaped_columns(self):
        out = privacy_export.history_export(self.store, AUTHORITY)
        rows = out["tables"]["plan_records"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertNotIn("plan", row)
        self.assertNotIn("files", row)
        for col in ("plan_id", "work_key", "plan_digest",
                    "binding_fingerprint", "state"):
            self.assertIn(col, row)
        self.assertNotIn("factory_kit/execution/plan.py",
                         json.dumps(out))
        self.assertEqual(out["secret_scan"], "clean")

    def test_expanded_export_brings_them_back(self):
        out = privacy_export.history_export(self.store, AUTHORITY,
                                            expanded=True)
        row = out["tables"]["plan_records"][0]
        self.assertEqual(row["plan"]["files"], list(self.plan.files))
        self.assertEqual(row["files"], list(self.plan.files))

    def test_history_deletion_removes_only_this_repo_plans(self):
        out = self.store.delete_repo_history(AUTHORITY)
        self.assertEqual(out["deleted"]["plan_records"], 1)
        self.assertIsNone(self.store.get_plan("plan-1"))
        self.assertIsNotNone(self.store.get_plan("plan-other"))


if __name__ == "__main__":
    unittest.main()
