#!/usr/bin/env python3
"""Plan approval and plan-bound gates before implementation — issue #108
(part 3 of #82).

Maps to the issue's acceptance criteria:

- AC1 — with ``flow.stages.plan.approval: operator`` the work parks in
  ``awaiting-gate`` (gate ``plan-approval``) after the plan is recorded,
  and no implementation attempt starts until a one-use approval
  arrives. A rejected, an expired and an edit-invalidated approval never
  start implementation; a second consume is refused.
- AC2 — the request binds the plan id, ``plan_digest`` and binding
  fingerprint; an edit or a steer kills it and the next plan asks
  again; only a verified ``github_actors`` login decides it. (Crash
  recovery: tests/recovery/test_restart.py, TestPlanApprovalRestart.)
- AC3 — ``approval: auto`` (the default) mints no request.
- AC4 — a ``paths`` gate before ``implement`` matches over the live
  plan's file list: a matching file parks, a non-matching plan
  proceeds, and a directory or pattern entry fails closed (so does
  ``max_changed_files``).
- AC5 — a plan approval request id is never a merge approval:
  ``ApprovalService.consume_tx`` and the merge guard refuse it.

Run:  python3 -m unittest discover -s tests -v
"""

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.config import schema  # noqa: E402
from factory_kit.execution import WorkerResult  # noqa: E402
from factory_kit.policy.gates import GateFacts  # noqa: E402

from tests.execution.test_lane import (  # noqa: E402
    BODY, MANIFEST, READY, VERSIONS, PlanLaneFixture, changes_requested,
    fixing, plan_metadata, resolving_review)

GATE = "plan-approval"
EDITED = BODY + "- [ ] A2. it also works offline\n"


def approval_effective(approval="operator", gates_yaml=None):
    """The reference manifest at schema 2 with the plan stage on, its
    ``approval`` (none: the key is not declared) and ``gates_yaml`` under
    ``flow.gates``."""
    text = MANIFEST.read_text(encoding="utf-8")
    text = text.replace("factory_kit: 1", "factory_kit: 2", 1)
    text += ("\nflow:\n  stages:\n    plan:\n      enabled: true\n"
             "      role: implementation\n")
    if approval is not None:
        text += f"      approval: {approval}\n"
    if gates_yaml:
        text += "  gates:\n" + gates_yaml
    return schema.load_manifest(text)


class PlanApprovalFixture(PlanLaneFixture):
    """The plan lane over a manifest with ``APPROVAL`` and ``GATES``."""

    APPROVAL = "operator"
    GATES = None

    def setUp(self):
        super().setUp()
        from factory_kit.config import registration
        from factory_kit.intake import service

        self.eff = approval_effective(self.APPROVAL, self.GATES)
        self.registrations = registration.RegistrationStore(
            Path(self.tmp.name) / "registration-108.json")
        self.registrations.register(
            self.eff, readiness=READY,
            supported_versions=VERSIONS + ["manifest/2"])
        self.service = service.IntakeService(
            self.store, self.registrations, {self.repo_id: self.eff},
            signing_secret="s", opt_in_label="factory-kit")
        self.worker.script = {"plan": WorkerResult(
            verdict="completed", metadata=plan_metadata())}

    def _requests(self, work_key, gate_id=GATE):
        return self.store.gate_request_rows(work_key, gate_id)

    def _decide(self, lane, request_id, verdict="approve",
                login="luongnv89", verified="luongnv89"):
        return lane.gates.decide_operator(
            request_id=request_id, github_login=login,
            verified_login=verified, verdict=verdict, host="t")

    def _held_after_plan(self, lane, work_key):
        """One pass: the plan runs and the plan approval holds the work.
        Returns the request row."""
        report = lane.tick()
        self.assertEqual(self._roles(), ["plan"])
        self.assertEqual([g["work_key"] for g in report["gated"]],
                         [work_key])
        [request] = self._requests(work_key)
        self.assertEqual(request["state"], "awaiting")
        return request


class TestPlanApproval(PlanApprovalFixture):
    """AC1/AC2 — the plan approval holds implementation, once."""

    def test_parks_after_the_plan_until_approved(self):
        work_key = self._accept(42)
        lane = self._plan_lane()
        request = self._held_after_plan(lane, work_key)
        live = self.store.live_plan(work_key)
        # Bound to the recorded plan (AC2).
        self.assertEqual(request["plan_id"], live["plan_id"])
        self.assertEqual(request["plan_digest"], live["plan_digest"])
        self.assertEqual(request["plan_binding_fingerprint"],
                         live["binding_fingerprint"])
        self.assertEqual(request["binding"], "context")
        self.assertEqual(request["before_stage"], "implement")
        [event] = [e for e in self.store.event_rows("gate_required")
                   if e["work_key"] == work_key]
        self.assertIn(live["plan_id"], event["detail"])
        # Held after the plan, the lane released, the work still active.
        queued = self.store.queue_entry(work_key)
        self.assertEqual(queued["state"], "awaiting-gate")
        self.assertEqual(queued["reason"], "gate:lane:implement")
        self.assertEqual(queued["detail"], request["request_id"])
        self.assertEqual(self.store.get_work(work_key)["state"], "active")
        self.assertIsNone((self.store.lane("main") or {})
                          .get("occupied_work"))
        self.assertEqual(len(self._comments()), 1)

        # Undecided: another pass starts nothing and mints nothing.
        lane.tick()
        self.assertEqual(self._roles(), ["plan"])
        self.assertEqual(len(self._requests(work_key)), 1)

        out = self._decide(lane, request["request_id"])
        self.assertEqual(out["outcome"], "approved")
        lane.tick()
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review"])
        self.assertEqual(self.store.get_gate_request(
            request["request_id"])["state"], "consumed")
        self.assertEqual(len(self.store.plan_rows(work_key)), 1)
        self.assertEqual(len(self._requests(work_key)), 1)
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")

    def test_second_consume_is_replayed(self):
        work_key = self._accept(42)
        lane = self._plan_lane()
        request = self._held_after_plan(lane, work_key)
        self._decide(lane, request["request_id"])
        lane.tick()
        self.assertEqual(self.store.get_gate_request(
            request["request_id"])["state"], "consumed")
        out = lane.gates.consume(request["request_id"])
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "replayed")
        # A replayed decision is refused as well.
        self.assertEqual(self._decide(lane, request["request_id"])
                         ["reason"], "replayed")
        self.assertEqual(
            len(self._attempts(work_key, "implementation")), 1)

    def test_rejected_plan_approval_never_implements(self):
        work_key = self._accept(42)
        lane = self._plan_lane()
        request = self._held_after_plan(lane, work_key)
        self.assertEqual(self._decide(lane, request["request_id"],
                                      "reject")["outcome"], "rejected")
        report = lane.tick()
        self.assertEqual([p["work_key"] for p in report["parked"]],
                         [work_key])
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"],
                         "gate-rejected:plan-approval")
        self.assertEqual(self._roles(), ["plan"])

    def test_expired_plan_approval_never_implements(self):
        work_key = self._accept(42)
        lane = self._plan_lane()
        request = self._held_after_plan(lane, work_key)
        minutes = self.eff["endpoint"]["merge"]["approval_expiry_minutes"]
        self.clock[0] += minutes * 60 + 1
        swept = lane.gates.sweep()
        self.assertEqual([h["request_id"] for h in swept["expired"]],
                         [request["request_id"]])
        lane.tick()
        work = self.store.get_work(work_key)
        self.assertEqual(work["state"], "parked")
        self.assertEqual(work["parked_reason"],
                         "gate-lapsed:plan-approval:expired")
        self.assertEqual(self._roles(), ["plan"])

    def test_an_approval_that_expires_before_the_lane_spends_it_parks(self):
        work_key = self._accept(42)
        lane = self._plan_lane()
        request = self._held_after_plan(lane, work_key)
        self._decide(lane, request["request_id"])
        minutes = self.eff["endpoint"]["merge"]["approval_expiry_minutes"]
        self.clock[0] += minutes * 60 + 1
        lane.tick()
        self.assertEqual(self.store.get_work(work_key)["parked_reason"],
                         "gate-lapsed:plan-approval:expired")
        self.assertEqual(self.store.get_gate_request(
            request["request_id"])["state"], "expired")
        self.assertEqual(self._roles(), ["plan"])

    def test_edit_invalidates_pending_plan_approval_and_rerequests(self):
        work_key = self._accept(42)
        lane = self._plan_lane()
        old = self._held_after_plan(lane, work_key)
        self._edit(42, EDITED, "d-edit-1")
        # The edit retired the plan and, in the same commit, its request.
        retired = self.store.get_gate_request(old["request_id"])
        self.assertEqual(retired["state"], "invalidated")
        self.assertEqual(retired["reason"], "issue-edited")
        self.assertIsNone(self.store.live_plan(work_key))
        # The old request can no longer be approved.
        self.assertEqual(self._decide(lane, old["request_id"])["reason"],
                         "state-invalidated")

        lane.tick()
        self.assertEqual(self._roles(), ["plan", "plan"])
        self.assertEqual(self._attempts(work_key, "implementation"), [])
        rows = self._requests(work_key)
        self.assertEqual(len(rows), 2)
        new = rows[-1]
        self.assertNotEqual(new["request_id"], old["request_id"])
        self.assertEqual(new["state"], "awaiting")
        live = self.store.live_plan(work_key)
        self.assertEqual(new["plan_id"], live["plan_id"])
        self.assertNotEqual(new["plan_id"], old["plan_id"])
        [rebound] = [e for e in self.store.event_rows("gate_required")
                     if new["request_id"] in (e["detail"] or "")]
        self.assertEqual(rebound["reason"], "rebound")

        self._decide(lane, new["request_id"])
        lane.tick()
        self.assertEqual(self._roles(),
                         ["plan", "plan", "implementation", "review"])

    def test_steer_at_review_replans_before_fix(self):
        from factory_kit.control import steering

        work_key = self._accept(42)
        lane = self._plan_lane()
        old = self._held_after_plan(lane, work_key)
        self._decide(lane, old["request_id"])

        def implementation(ctx):
            # A scope steer recorded while the first implementation
            # runs: it applies at the review boundary.
            if len(self._attempts(work_key, "implementation")) == 1:
                work = self.store.get_work(work_key)
                with self.store.transact() as tx:
                    self.store.record_steer(
                        "steer-108", command_id="c-108",
                        work_key=work_key,
                        authority_key=work["authority_key"],
                        repo_id=self.repo_id, issue=42, generation=1,
                        revision=1, criteria="- [ ] A1. it works better",
                        criteria_fingerprint=steering.criteria_fingerprint(
                            "- [ ] A1. it works better"),
                        actor_ref="telegram:1", seq=tx.next_seq(),
                        received_at="2026-10-05T00:00:00Z")
            return fixing(ctx)

        self.worker.script.update({
            "implementation": implementation,
            "review": changes_requested()})
        lane.tick()
        self.assertEqual(self.store.get_steer("steer-108")["state"],
                         "applied")
        # The fix is planned again and asks again; it does not run on
        # the approval of the plan the steer retired.
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review", "plan"])
        self.assertEqual(
            len(self._attempts(work_key, "implementation")), 1)
        rows = self._requests(work_key)
        self.assertEqual([r["state"] for r in rows],
                         ["consumed", "awaiting"])
        live = self.store.live_plan(work_key)
        self.assertEqual(rows[1]["plan_id"], live["plan_id"])
        self.assertEqual(self.store.plan_rows(work_key)[0]["reason"],
                         "steered")
        self.assertEqual(self.store.queue_entry(work_key)["reason"],
                         "gate:lane:implement")

        lane.tick()
        self.assertEqual(
            len(self._attempts(work_key, "implementation")), 1)

        self.worker.script["review"] = resolving_review()
        self._decide(lane, rows[1]["request_id"])
        lane.tick()
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review", "plan",
                          "implementation", "review"])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "reviewed")

    def test_changes_requested_fix_spends_no_second_approval(self):
        work_key = self._accept(42)
        lane = self._plan_lane()
        request = self._held_after_plan(lane, work_key)
        self._decide(lane, request["request_id"])
        self.worker.script["implementation"] = fixing
        self.worker.script["review"] = [changes_requested(),
                                        resolving_review()]
        lane.tick()
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review",
                          "implementation", "review"])
        self.assertEqual(len(self._requests(work_key)), 1)

    def test_supersede_retires_the_plan_bound_request(self):
        work_key = self._accept(42)
        lane = self._plan_lane()
        request = self._held_after_plan(lane, work_key)
        live = self.store.live_plan(work_key)
        self.store.record_plan(
            "plan-newer", work_key=work_key, generation=1,
            binding_fingerprint=live["binding_fingerprint"],
            plan_digest="f" * 64, files=["src/b.py"],
            plan=plan_metadata(files=("src/b.py",))["plan"])
        row = self.store.get_gate_request(request["request_id"])
        self.assertEqual(row["state"], "invalidated")
        self.assertEqual(row["reason"], "plan-superseded")

    def test_legacy_context_grant_is_not_spent_on_a_plan(self):
        work_key = self._accept(42)
        work = self.store.get_work(work_key)
        # A grant minted with no plan (as before #108), approved.
        with self.store.transact() as tx:
            tx.insert_gate_request(
                "gate-legacy", work_key=work_key, generation=1,
                gate_id=GATE, before_stage="implement", binding="context",
                policy_digest=schema.policy_digest(self.eff),
                issued_at="2026-10-05T00:00:00Z",
                expires_epoch=self.clock[0] + 3600,
                context_fingerprint=work["context_fingerprint"])
            tx.transition_gate_request("gate-legacy", expect=("awaiting",),
                                       state="approved")
        lane = self._plan_lane()
        lane.tick()
        self.assertEqual(self._roles(), ["plan"])
        legacy = self.store.get_gate_request("gate-legacy")
        self.assertEqual(legacy["state"], "invalidated")
        self.assertEqual(legacy["reason"], "plan-superseded")
        rows = self._requests(work_key)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["state"], "awaiting")
        self.assertEqual(rows[1]["plan_id"],
                         self.store.live_plan(work_key)["plan_id"])
        [event] = [e for e in self.store.event_rows("gate_required")
                   if rows[1]["request_id"] in (e["detail"] or "")]
        self.assertEqual(event["reason"], "rebound")

    def test_only_a_verified_listed_login_decides(self):
        work_key = self._accept(42)
        lane = self._plan_lane()
        request = self._held_after_plan(lane, work_key)
        rid = request["request_id"]
        for login, verified in (("luongnv89", "someone-else"),
                                ("octocat", "octocat")):
            with self.subTest(login=login, verified=verified):
                out = self._decide(lane, rid, login=login,
                                   verified=verified)
                self.assertEqual(out["outcome"], "denied")
                self.assertEqual(out["reason"], "forged-actor")
        self.assertEqual(self.store.get_gate_request(rid)["state"],
                         "awaiting")
        lane.tick()
        self.assertEqual(self._roles(), ["plan"])

    def test_the_reserved_gate_requires_every_github_actor(self):
        from factory_kit.config import flow

        gate = flow.gates_of(self.eff)[GATE]
        self.assertEqual(gate["require"],
                         self.eff["authorization"]["github_actors"])


class TestPlanApprovalAuto(PlanApprovalFixture):
    """AC3 — ``approval: auto`` (here not declared, the default) asks no
    one: the lane goes from the plan to implementation."""

    APPROVAL = None

    def test_auto_mints_no_request(self):
        work_key = self._accept(42)
        self.assertEqual(self.eff["flow"]["stages"]["plan"]["approval"],
                         "auto")
        self._plan_lane().tick()
        self.assertEqual(self._roles(),
                         ["plan", "implementation", "review"])
        self.assertEqual(self.store.gate_request_rows(work_key), [])
        self.assertEqual(self.store.event_rows("gate_required"), [])


class TestPlanApprovalDeclaredAuto(TestPlanApprovalAuto):
    """AC3 with ``approval: auto`` declared."""

    APPROVAL = "auto"


#: A paths gate before implement: it reads the plan's file list.
PATHS_GATE = """\
    migrations:
      paths: ["migrations/**"]
      before: implement
      require: [luongnv89]
"""

#: A size gate before implement.
FILES_GATE = """\
    big-change:
      max_changed_files: 5
      before: implement
      require: [luongnv89]
"""

#: A labels gate before implement.
LABELS_GATE = """\
    design-needed:
      labels: [needs-design]
      before: implement
      require: [luongnv89]
"""


class PlanGateFixture(PlanApprovalFixture):
    """No plan approval; each test declares its gates before implement
    (:meth:`_gated`) and each issue gets its own plan file list."""

    APPROVAL = None

    def _gated(self, gates_yaml, files):
        """Rebuild the config over ``gates_yaml``; ``files`` maps an issue
        to the file list its plan names."""
        from factory_kit.config import registration
        from factory_kit.intake import service

        self.eff = approval_effective(None, gates_yaml)
        self.registrations = registration.RegistrationStore(
            Path(self.tmp.name) / "registration-gates.json")
        self.registrations.register(
            self.eff, readiness=READY,
            supported_versions=VERSIONS + ["manifest/2"])
        self.service = service.IntakeService(
            self.store, self.registrations, {self.repo_id: self.eff},
            signing_secret="s", opt_in_label="factory-kit")
        for issue in files:
            self.issues.issues.setdefault(
                issue, {"title": "t", "body": BODY,
                        "labels": ["factory-kit"]})

        def plan(ctx):
            return WorkerResult(verdict="completed", metadata=plan_metadata(
                files=files[ctx.issue]))
        self.worker.script = {"plan": plan}
        return {issue: self._accept(issue) for issue in files}

    def _roles_of(self, work_key):
        return [r["role"] for r in self._attempts(work_key)]

    def _gate_ids(self, work_key):
        return [r["gate_id"] for r in self.store.gate_request_rows(work_key)]


class TestPlanPathsGate(PlanGateFixture):
    """AC4 — the gates before implement read the live plan's file list,
    after the plan, keeping the issue's labels."""

    def test_a_matching_plan_file_parks_and_a_non_matching_plan_proceeds(
            self):
        keys = self._gated(PATHS_GATE, {
            42: ("migrations/0002_add.sql", "src/a.py"),
            43: ("src/a.py", "tests/test_a.py")})
        matching, other = keys[42], keys[43]
        report = self._plan_lane().tick()
        # The gate held 42 after its plan, not before it.
        self.assertEqual(self._roles_of(matching), ["plan"])
        self.assertEqual(self.store.queue_entry(matching)["state"],
                         "awaiting-gate")
        [request] = self.store.gate_request_rows(matching)
        self.assertEqual(request["gate_id"], "migrations")
        self.assertEqual(request["plan_id"],
                         self.store.live_plan(matching)["plan_id"])
        self.assertEqual([g["work_key"] for g in report["gated"]],
                         [matching])
        # 43's plan touches no migration: it implements.
        self.assertEqual(self._roles_of(other),
                         ["plan", "implementation", "review"])
        self.assertEqual(self.store.gate_request_rows(other), [])

    def test_glob_and_directory_entries_fail_closed(self):
        # A plan entry that is a directory or a pattern cannot prove the
        # plan misses the gate, so the gate applies.
        files = {42: ("migrations",), 43: ("src/*.py",),
                 44: ("src/{a,b}.py",), 45: ("tests/**/test_*.py",),
                 46: ("src/a?.py",)}
        keys = self._gated(PATHS_GATE, files)
        self._plan_lane().tick()
        for issue, work_key in keys.items():
            with self.subTest(entries=files[issue]):
                self.assertEqual(self._roles_of(work_key), ["plan"])
                self.assertEqual(
                    self.store.queue_entry(work_key)["state"],
                    "awaiting-gate")
                self.assertEqual(self._gate_ids(work_key), ["migrations"])

    def test_max_changed_files_holds_on_plan_facts(self):
        # A plan's entries never vouch for a file count.
        files = {42: ("src",), 43: ("src/a.py",)}
        keys = self._gated(FILES_GATE, files)
        self._plan_lane().tick()
        for issue, work_key in keys.items():
            with self.subTest(entries=files[issue]):
                self.assertEqual(self._roles_of(work_key), ["plan"])
                self.assertEqual(self._gate_ids(work_key), ["big-change"])

    def test_labels_gate_after_plan_uses_issue_labels(self):
        keys = self._gated(LABELS_GATE, {42: ("src/a.py",),
                                         43: ("src/a.py",)})
        plain, labelled = keys[42], keys[43]
        lane = self._plan_lane()
        labels = {42: ["factory-kit"], 43: ["factory-kit", "needs-design"]}
        lane.gate_inputs = lambda work, stages, workspace=None: {
            "facts": GateFacts(labels=labels[work["issue"]])}
        lane.tick()
        self.assertEqual(self._roles_of(plain),
                         ["plan", "implementation", "review"])
        self.assertEqual(self.store.gate_request_rows(plain), [])
        self.assertEqual(self._roles_of(labelled), ["plan"])
        self.assertEqual(self._gate_ids(labelled), ["design-needed"])

    def test_an_unreadable_plan_entry_fails_closed(self):
        # A recorded plan whose entry the matchers cannot read (an empty
        # segment) leaves the files unknown: the paths gate applies.
        keys = self._gated(PATHS_GATE, {42: ("src/a.py",)})
        work_key = keys[42]
        lane = self._plan_lane()
        work = self.store.get_work(work_key)
        self.store.record_plan(
            "plan-odd", work_key=work_key, generation=1,
            binding_fingerprint=lane.plan_binding(work),
            plan_digest="e" * 64, files=["src//a.py"],
            plan=plan_metadata()["plan"], comment_id="77")
        lane.tick()
        self.assertEqual(self._roles_of(work_key), [])
        self.assertEqual(self._gate_ids(work_key), ["migrations"])
        self.assertEqual(self.store.queue_entry(work_key)["state"],
                         "awaiting-gate")


class GateRequestPlanColumnsMigration(unittest.TestCase):
    """A store created before #108 gains the gate request plan columns
    in place; an old request reads as bound to no plan."""

    def test_old_store_migrates(self):
        import sqlite3
        import tempfile

        from factory_kit.durable import store as durable

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            durable.IntakeStore(path).close()
            db = sqlite3.connect(path)
            for col in ("plan_id", "plan_digest",
                        "plan_binding_fingerprint"):
                db.execute(f"ALTER TABLE gate_requests DROP COLUMN {col}")
            db.execute(
                "INSERT INTO gate_requests(request_id, work_key, seq,"
                " generation, gate_id, before_stage, binding,"
                " policy_digest, context_fingerprint, state, issued_at,"
                " expires_epoch, created_at, updated_at) VALUES"
                " ('gate-old', 'w', 1, 1, 'g', 'implement', 'context',"
                " 'p', 'fp', 'awaiting', 't', 1.0, 't', 't')")
            db.commit()
            db.close()
            store = durable.IntakeStore(path)
            self.addCleanup(store.close)
            old = store.get_gate_request("gate-old")
            self.assertIsNone(old["plan_id"])
            self.assertIsNone(old["plan_digest"])
            self.assertIsNone(old["plan_binding_fingerprint"])
            with store.transact() as tx:
                tx.insert_gate_request(
                    "gate-new", work_key="w2", generation=1, gate_id="g",
                    before_stage="implement", binding="context",
                    policy_digest="p", issued_at="t", expires_epoch=1.0,
                    context_fingerprint="fp", plan_id="plan-1",
                    plan_digest="d" * 64,
                    plan_binding_fingerprint="b" * 64)
            self.assertEqual(store.get_gate_request("gate-new")["plan_id"],
                             "plan-1")

    def test_a_partial_plan_binding_is_refused(self):
        import tempfile

        from factory_kit.durable import store as durable

        with tempfile.TemporaryDirectory() as tmp:
            store = durable.IntakeStore(Path(tmp) / "in.db")
            self.addCleanup(store.close)
            with self.assertRaises(durable.IntakeStoreError):
                with store.transact() as tx:
                    tx.insert_gate_request(
                        "gate-half", work_key="w", generation=1,
                        gate_id="g", before_stage="implement",
                        binding="context", policy_digest="p",
                        issued_at="t", expires_epoch=1.0,
                        context_fingerprint="fp", plan_id="plan-1")
            self.assertIsNone(store.get_gate_request("gate-half"))


class TestPlanApprovalIsNotMergeAuthority(PlanApprovalFixture):
    """AC5 — a plan approval request id is never a merge approval."""

    def test_consume_tx_and_the_merge_guard_refuse_it(self):
        from factory_kit.approval import ApprovalService
        from factory_kit.merge.guard import evaluate_merge_guard

        work_key = self._accept(42)
        lane = self._plan_lane()
        rid = self._held_after_plan(lane, work_key)["request_id"]
        self._decide(lane, rid)
        approval = ApprovalService(self.store, self.registrations,
                                   {self.repo_id: self.eff},
                                   now=self._now)
        with self.store.transact() as tx:
            out = approval.consume_tx(tx, rid)
        self.assertEqual(out, {"outcome": "denied",
                               "reason": "unknown-request"})
        request = self.store.get_approval_request(rid)
        self.assertIsNone(request)
        guard = evaluate_merge_guard(
            request=request, work=self.store.get_work(work_key),
            effective=self.eff, fence=None, pause=None,
            evidence={"status": "verified", "review_id": "rv-1",
                      "head_sha": "a" * 40},
            preview=None, pr=None, base_sha=None, runs=[],
            protection=None, capabilities=None, actor_login=None,
            now=time.time(), max_smoke_age_s=600)
        self.assertFalse(guard["ok"])
        self.assertEqual(guard["reason"], "no-approved-request")
        # The plan grant is untouched and no merge approval exists.
        self.assertEqual(self.store.get_gate_request(rid)["state"],
                         "approved")
        self.assertEqual(self.store.approval_request_rows(), [])


if __name__ == "__main__":
    unittest.main()
