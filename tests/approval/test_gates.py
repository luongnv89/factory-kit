#!/usr/bin/env python3
"""Declared flow gate approvals — issue #99 (part 2 of #89).

- AC1 (parent AC4) — a gate approval is one-use: ``consume_tx`` succeeds
  once and a second consume is refused. Each lapse invalidates an
  awaiting or an approved request with its own enumerated
  ``gate_invalidated`` reason: (a) a new head that changes the matched
  file set (the same set keeps a head-bound gate), (b) an issue edit
  under a context-bound gate, (c) a ``policy_digest`` change and
  (d) expiry after ``approval_expiry_minutes``.
- AC2 (parent AC5) — only a verified operator login in the gate's
  ``require`` list decides; a login outside it is
  ``not-required-approver``, an actor that is not the verified login is
  ``forged-actor``. Every decision and denial is one ``gate_decided``
  event and minting is one ``gate_required`` event, each with an
  enumerated reason and no free text.
- AC5 — the gate tables export and delete with the repo's history,
  their detail columns left out of the default export.
"""

import copy
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.approval import GateService  # noqa: E402
from factory_kit.config import registration, schema  # noqa: E402
from factory_kit.durable import store as durable  # noqa: E402
from factory_kit.events import schema as events_schema  # noqa: E402
from factory_kit.privacy import export as privacy_export  # noqa: E402

MANIFEST = ROOT / "docs" / "examples" / "reference.factory-kit.yml"
READY = {"verdict": "ready", "dispatch": "allowed", "blockers": [],
         "checked_at": "2026-10-05T00:00:00Z"}
VERSIONS = ["factory-kit/0.1.0", "manifest/1", "manifest/2",
            "hermes/0.21.5"]

HEAD_A = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
HEAD_B = "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222"

#: A head-bound gate (before merge) and a context-bound one (before
#: implement — a labels gate, so the plan stage is not needed).
GATED_FLOW = """
flow:
  gates:
    security-areas:
      paths: ["factory_kit/approval/**", "factory_kit/merge/**"]
      before: merge
      require: [luongnv89]
    design-needed:
      labels: [needs-design]
      before: implement
      require: [luongnv89]
"""

HEAD_GATE = "security-areas"
CONTEXT_GATE = "design-needed"

APPROVAL_FILE = "factory_kit/approval/service.py"
MERGE_FILE = "factory_kit/merge/guard.py"
OTHER_FILE = "README.md"

#: Free text an operator may type on reject — it must reach the
#: decision row's detail column and nothing else.
REJECT_TEXT = "Rejected: the schema change needs a second look"


def gated_manifest_text(require="[luongnv89]"):
    """The reference manifest at schema 2 with the two gates; alice is a
    second allowlisted actor who is not in any gate's ``require``."""
    text = MANIFEST.read_text(encoding="utf-8")
    text = text.replace("factory_kit: 1", "factory_kit: 2", 1)
    text = text.replace("github_actors: [luongnv89]",
                        "github_actors: [luongnv89, alice]", 1)
    return text + GATED_FLOW.replace("require: [luongnv89]",
                                     f"require: {require}")


class StubRegistrations:
    """A registration store whose record for any repo is fixed."""

    def __init__(self, record):
        self.record = record

    def get(self, repo_id):
        return self.record


class GateFixture(unittest.TestCase):
    """A registered gated repo, a store and the gate service."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "in.db"
        self.eff = schema.load_manifest(gated_manifest_text())
        self.repo_id = self.eff["identity"]["repo_id"]
        self.authority = f"gh:{self.repo_id}"
        self.clock = [time.time()]
        self.registrations = registration.RegistrationStore(
            Path(self.tmp.name) / "registration.json")
        self.registrations.register(self.eff, readiness=READY,
                                    supported_versions=VERSIONS)
        self.generation = \
            self.registrations.get(self.repo_id)["active_generation"]
        self.store = durable.IntakeStore(self.db_path)
        self.addCleanup(self.store.close)
        self.gates = self._service(self.eff)

    def _service(self, effective):
        return GateService(self.store, self.registrations,
                           {self.repo_id: effective}, now=self._now)

    def _now(self):
        return self.clock[0]

    def _work(self, issue=42, *, authority=None, fingerprint="fp-1"):
        authority = authority or self.authority
        key = durable.work_key_for(authority, issue, self.generation)
        self.store.insert_work(
            key, authority, self.repo_id, issue, self.generation,
            f"t-{issue}", "active", fingerprint, "rev-1", "{}",
            schema.effective_digest(self.eff),
            schema.policy_digest(self.eff))
        return key

    def _head_request(self, work_key, head=HEAD_A,
                      files=(APPROVAL_FILE, OTHER_FILE)):
        out = self.gates.request_gate(
            work_key, HEAD_GATE, head_sha=head, changed_files=list(files),
            listing_complete=True)
        self.assertEqual(out["outcome"], "requested", out)
        return out["request_id"]

    def _context_request(self, work_key):
        out = self.gates.request_gate(work_key, CONTEXT_GATE)
        self.assertEqual(out["outcome"], "requested", out)
        return out["request_id"]

    def _decide(self, request_id, verdict="approve", login="luongnv89",
                verified="luongnv89", service=None, **kw):
        return (service or self.gates).decide_operator(
            request_id=request_id, github_login=login,
            verified_login=verified, verdict=verdict, host="ops-box",
            **kw)

    def _approve(self, request_id):
        out = self._decide(request_id)
        self.assertEqual(out["outcome"], "approved", out)
        return out

    def _events(self, kind):
        return self.store.event_rows(kind)

    def _props(self, row):
        return json.loads(row["detail"]) if row.get("detail") else {}


# ---------------------------------------------------------------------------
# minting
# ---------------------------------------------------------------------------

class TestMinting(GateFixture):

    def test_head_gate_binds_head_matched_set_and_policy(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        self.assertTrue(rid.startswith("gate-"))
        row = self.store.get_gate_request(rid)
        self.assertEqual(row["state"], "awaiting")
        self.assertEqual(row["work_key"], work_key)
        self.assertEqual(row["generation"], self.generation)
        self.assertEqual(row["gate_id"], HEAD_GATE)
        self.assertEqual(row["before_stage"], "merge")
        self.assertEqual(row["binding"], "head")
        self.assertEqual(row["head_sha"], HEAD_A)
        self.assertEqual(row["matched_files"], [APPROVAL_FILE])
        self.assertTrue(row["matched_digest"])
        self.assertIsNone(row["context_fingerprint"])
        self.assertEqual(row["policy_digest"],
                         schema.policy_digest(self.eff))
        self.assertAlmostEqual(row["expires_epoch"],
                               self.clock[0] + 60 * 60.0)

    def test_context_gate_binds_the_issue_fingerprint(self):
        work_key = self._work(fingerprint="fp-ctx")
        row = self.store.get_gate_request(self._context_request(work_key))
        self.assertEqual(row["binding"], "context")
        self.assertEqual(row["before_stage"], "implement")
        self.assertEqual(row["context_fingerprint"], "fp-ctx")
        self.assertIsNone(row["head_sha"])
        self.assertIsNone(row["matched_files"])

    def test_minting_is_one_gate_required_event_without_paths(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        events = self._events("gate_required")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["reason"], "gate-applies")
        props = self._props(events[0])
        self.assertEqual(props["request_id"], rid)
        self.assertEqual(props["gate_id"], HEAD_GATE)
        self.assertEqual(props["binding"], "head")
        self.assertEqual(props["matched_count"], 1)
        self.assertIn(events[0]["reason"],
                      events_schema.GATE_REQUIRED_REASONS)
        self.assertNotIn(APPROVAL_FILE, events[0]["detail"])

    def test_repeat_request_converges_on_the_live_row(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        again = self.gates.request_gate(
            work_key, HEAD_GATE, head_sha=HEAD_A,
            changed_files=[APPROVAL_FILE], listing_complete=True)
        self.assertEqual(again["outcome"], "converged")
        self.assertEqual(again["request_id"], rid)
        self.assertEqual(len(self.store.gate_request_rows(work_key)), 1)
        self.assertEqual(len(self._events("gate_required")), 1)

    def test_one_live_request_per_work_and_gate(self):
        work_key = self._work()
        self._head_request(work_key)
        self._context_request(work_key)      # another gate: both live
        self.assertEqual(len(self.store.live_gate_requests(work_key)), 2)
        with self.assertRaises(durable.IntakeStoreError):
            with self.store.transact() as tx:
                tx.insert_gate_request(
                    "gate-dup", work_key=work_key,
                    generation=self.generation, gate_id=HEAD_GATE,
                    before_stage="merge", binding="head",
                    policy_digest="p", head_sha=HEAD_B,
                    issued_at="t", expires_epoch=self.clock[0] + 60)

    def test_denials(self):
        work_key = self._work()
        cases = [
            (("w-missing", HEAD_GATE), {}, "unknown-work"),
            ((work_key, "no-such-gate"), {}, "unknown-gate"),
            ((work_key, HEAD_GATE), {}, "head-required"),
        ]
        for args, kw, reason in cases:
            with self.subTest(reason=reason):
                out = self.gates.request_gate(*args, **kw)
                self.assertEqual(out, {"outcome": "denied",
                                       "reason": reason})
        self.assertEqual(self.store.gate_request_rows(), [])

    def test_registration_denials_mint_nothing(self):
        work_key = self._work()
        record = dict(self.registrations.get(self.repo_id))
        cases = [
            ("pending policy", dict(record, pending_policy={"p": 1}),
             "policy-changed"),
            ("stale generation",
             dict(record, active_generation=self.generation + 1),
             "stale-generation"),
            ("unregistered", None, "stale-generation"),
        ]
        for name, rec, reason in cases:
            with self.subTest(name):
                stub = StubRegistrations(rec)
                gates = GateService(self.store, stub,
                                    {self.repo_id: self.eff},
                                    now=self._now)
                for gate_id, kw in (
                        (HEAD_GATE, {"head_sha": HEAD_A,
                                     "changed_files": [APPROVAL_FILE],
                                     "listing_complete": True}),
                        (CONTEXT_GATE, {})):
                    out = gates.request_gate(work_key, gate_id, **kw)
                    self.assertEqual(out, {"outcome": "denied",
                                           "reason": reason})
        self.assertEqual(self.store.gate_request_rows(), [])
        self.assertEqual(self._events("gate_required"), [])

    def test_a_rejected_gate_is_not_re_prompted(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        self.assertEqual(self._decide(rid, "reject")["outcome"],
                         "rejected")
        out = self.gates.request_gate(
            work_key, HEAD_GATE, head_sha=HEAD_A,
            changed_files=[APPROVAL_FILE], listing_complete=True)
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "gate-rejected")
        # A head that changes the matched set is a new question.
        out = self.gates.request_gate(
            work_key, HEAD_GATE, head_sha=HEAD_B,
            changed_files=[APPROVAL_FILE, MERGE_FILE],
            listing_complete=True)
        self.assertEqual(out["outcome"], "requested")


# ---------------------------------------------------------------------------
# AC1 — one-use, and each lapse with its own reason
# ---------------------------------------------------------------------------

class TestOneUse(GateFixture):

    def test_consume_succeeds_once_then_is_refused(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        decision = self._approve(rid)
        first = self.gates.consume(rid, head_sha=HEAD_A,
                                   changed_files=[APPROVAL_FILE],
                                   listing_complete=True)
        self.assertEqual(first["outcome"], "consumed", first)
        self.assertEqual(first["decision_id"], decision["decision_id"])
        second = self.gates.consume(rid, head_sha=HEAD_A,
                                    changed_files=[APPROVAL_FILE],
                                    listing_complete=True)
        self.assertEqual(second["outcome"], "denied")
        self.assertEqual(second["reason"], "replayed")
        self.assertEqual(self.store.get_gate_request(rid)["state"],
                         "consumed")
        dec = self.store.gate_decision_rows(request_id=rid)
        self.assertEqual([d["state"] for d in dec], ["consumed"])

    def test_context_gate_consumes_once(self):
        work_key = self._work()
        rid = self._context_request(work_key)
        self._approve(rid)
        with self.store.transact() as tx:
            self.assertEqual(self.gates.consume_tx(tx, rid)["outcome"],
                             "consumed")
        with self.store.transact() as tx:
            self.assertEqual(self.gates.consume_tx(tx, rid)["reason"],
                             "replayed")

    def test_head_bound_consume_without_a_head_is_refused(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        self._approve(rid)
        out = self.gates.consume(rid)
        self.assertEqual(out, {"outcome": "denied",
                               "reason": "head-required"})
        self.assertEqual(self.store.get_gate_request(rid)["state"],
                         "approved")

    def test_awaiting_and_unknown_requests_are_not_consumable(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        self.assertEqual(self.gates.consume(rid, head_sha=HEAD_A)["reason"],
                         "state-awaiting")
        self.assertEqual(self.gates.consume("gate-none")["reason"],
                         "unknown-request")


class TestInvalidation(GateFixture):
    """Each lapse retires an awaiting and an approved request, with its
    own enumerated reason, a revoked winning decision and one
    ``gate_invalidated`` event."""

    def _assert_invalidated(self, rid, reason, approved, state=None):
        row = self.store.get_gate_request(rid)
        self.assertEqual(row["state"],
                         state or ("expired" if reason == "expired"
                                   else "invalidated"))
        self.assertEqual(row["reason"], reason)
        self.assertIn(reason, events_schema.GATE_INVALIDATION_REASONS)
        events = [e for e in self._events("gate_invalidated")
                  if self._props(e)["request_id"] == rid]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["reason"], reason)
        self.assertEqual(self._props(events[0])["prior_state"],
                         "approved" if approved else "awaiting")
        if approved:
            accepted = [d for d in self.store.gate_decision_rows(
                request_id=rid) if d["outcome"] == "approved"]
            self.assertEqual([d["state"] for d in accepted], ["revoked"])

    def _each_state(self, mint, lapse, reason):
        for issue, approved in ((101, False), (102, True)):
            with self.subTest(approved=approved):
                work_key = self._work(issue)
                rid = mint(work_key)
                if approved:
                    self._approve(rid)
                lapse(work_key, rid)
                self._assert_invalidated(rid, reason, approved)

    def test_a_new_head_that_changes_the_matched_set(self):
        def lapse(work_key, rid):
            out = self.gates.recheck(
                work_key, head_sha=HEAD_B,
                changed_files=[APPROVAL_FILE, MERGE_FILE],
                listing_complete=True)
            self.assertEqual(out["invalidated"][0]["reason"],
                             "matched-files-changed")
        self._each_state(self._head_request, lapse,
                         "matched-files-changed")

    def test_a_new_head_with_the_same_matched_set_keeps_the_gate(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        self._approve(rid)
        facts = {"head_sha": HEAD_B,
                 "changed_files": [APPROVAL_FILE, "docs/notes.md"],
                 "listing_complete": True}
        out = self.gates.recheck(work_key, **facts)
        self.assertEqual(out, {"invalidated": [], "kept": [rid]})
        again = self.gates.request_gate(work_key, HEAD_GATE, **facts)
        self.assertEqual(again["outcome"], "converged")
        self.assertEqual(self.gates.consume(rid, **facts)["outcome"],
                         "consumed")
        self.assertEqual(self._events("gate_invalidated"), [])

    def test_an_incomplete_listing_cannot_keep_a_moved_head(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        self._approve(rid)
        out = self.gates.consume(rid, head_sha=HEAD_B,
                                 changed_files=[APPROVAL_FILE],
                                 listing_complete=False)
        self.assertEqual(out, {"outcome": "denied",
                               "reason": "matched-files-changed"})
        self._assert_invalidated(rid, "matched-files-changed", True)

    def test_consume_catches_a_changed_matched_set(self):
        work_key = self._work()
        rid = self._head_request(work_key)
        self._approve(rid)
        out = self.gates.consume(rid, head_sha=HEAD_B,
                                 changed_files=[MERGE_FILE],
                                 listing_complete=True)
        self.assertEqual(out["reason"], "matched-files-changed")
        self._assert_invalidated(rid, "matched-files-changed", True)

    def test_a_new_head_mints_a_rebound_request(self):
        work_key = self._work()
        old = self._head_request(work_key)
        out = self.gates.request_gate(
            work_key, HEAD_GATE, head_sha=HEAD_B,
            changed_files=[MERGE_FILE], listing_complete=True)
        self.assertEqual(out["outcome"], "requested")
        self.assertEqual(out["reason"], "rebound")
        self._assert_invalidated(old, "matched-files-changed", False)
        self.assertEqual(
            [r["request_id"] for r in
             self.store.live_gate_requests(work_key)],
            [out["request_id"]])

    def test_an_issue_edit_under_a_context_gate(self):
        def lapse(work_key, rid):
            self.store.update_work_context(work_key, "fp-2", "rev-2")
            out = self.gates.sweep()
            self.assertEqual(out["invalidated"][0]["reason"],
                             "issue-edited")
        self._each_state(self._context_request, lapse, "issue-edited")

    def test_an_issue_edit_is_caught_at_decide_and_consume(self):
        work_key = self._work(7)
        rid = self._context_request(work_key)
        self.store.update_work_context(work_key, "fp-2", "rev-2")
        out = self._decide(rid)
        self.assertEqual(out["reason"], "issue-edited")
        self._assert_invalidated(rid, "issue-edited", False)
        work_key = self._work(8)
        rid = self._context_request(work_key)
        self._approve(rid)
        self.store.update_work_context(work_key, "fp-3", "rev-3")
        self.assertEqual(self.gates.consume(rid)["reason"], "issue-edited")
        self._assert_invalidated(rid, "issue-edited", True)

    def test_a_policy_digest_change(self):
        changed = schema.load_manifest(gated_manifest_text(
            require="[luongnv89, alice]"))
        self.assertNotEqual(schema.policy_digest(changed),
                            schema.policy_digest(self.eff))

        def lapse(work_key, rid):
            out = self._service(changed).sweep()
            self.assertEqual(out["invalidated"][0]["reason"],
                             "policy-changed")
        self._each_state(self._head_request, lapse, "policy-changed")

    def test_expiry_after_approval_expiry_minutes(self):
        def lapse(work_key, rid):
            self.clock[0] += 60 * 60 + 1
            out = self.gates.sweep()
            self.assertEqual(out["expired"][0]["request_id"], rid)
        self._each_state(self._head_request, lapse, "expired")

    def test_an_expired_grant_is_refused_at_consume(self):
        work_key = self._work()
        rid = self._context_request(work_key)
        self._approve(rid)
        self.clock[0] += 60 * 60 + 1
        self.assertEqual(self.gates.consume(rid)["reason"], "expired")
        self._assert_invalidated(rid, "expired", True)

    def test_an_unchanged_request_survives_the_sweep(self):
        work_key = self._work()
        rid = self._context_request(work_key)
        self.clock[0] += 60 * 59
        self.assertEqual(self.gates.sweep()["kept"], [rid])


# ---------------------------------------------------------------------------
# AC2 — who decides, and the typed decision trail
# ---------------------------------------------------------------------------

class TestDecisions(GateFixture):

    def setUp(self):
        super().setUp()
        self.work_key = self._work()
        self.rid = self._head_request(self.work_key)

    def _decided(self):
        return self._events("gate_decided")

    def test_required_verified_login_approves(self):
        out = self._approve(self.rid)
        row = self.store.get_gate_request(self.rid)
        self.assertEqual(row["state"], "approved")
        self.assertEqual(row["actor_ref"], "github:luongnv89")
        self.assertEqual(row["decision_id"], out["decision_id"])
        [event] = self._decided()
        props = self._props(event)
        self.assertEqual(event["reason"], "approved-by-actor")
        self.assertEqual(props["outcome"], "approved")
        self.assertEqual(props["actor_ref"], "github:luongnv89")
        self.assertEqual(props["chat_ref"], "cli:ops-box")
        self.assertEqual(props["gate_id"], HEAD_GATE)
        self.assertTrue(self.gates.status(self.work_key)["gates"]
                        [HEAD_GATE]["approved"])

    def test_required_verified_login_rejects_and_text_stays_on_the_row(self):
        out = self._decide(self.rid, "reject", detail=REJECT_TEXT)
        self.assertEqual(out["outcome"], "rejected")
        self.assertEqual(self.store.get_gate_request(self.rid)["state"],
                         "rejected")
        [dec] = self.store.gate_decision_rows(request_id=self.rid)
        self.assertEqual(dec["detail"], REJECT_TEXT)
        [event] = self._decided()
        self.assertEqual(event["reason"], "rejected-by-actor")
        self.assertNotIn(REJECT_TEXT, json.dumps(self.store.event_rows()))

    def test_denials_each_name_their_reason(self):
        no_opt_in = copy.deepcopy(self.eff)
        no_opt_in["authorization"]["execution_opt_in"] = False
        cases = [
            ("login outside require", {"login": "alice",
                                       "verified": "alice"},
             "not-required-approver"),
            ("actor differs from verified login",
             {"login": "luongnv89", "verified": "alice"}, "forged-actor"),
            ("verified login unreadable",
             {"login": "luongnv89", "verified": None}, "forged-actor"),
            ("login off github_actors",
             {"login": "mallory", "verified": "mallory"}, "forged-actor"),
            ("execution not opted in",
             {"service": self._service(no_opt_in)}, "not-authorized"),
            ("empty login", {"login": "", "verified": ""}, "no-actor"),
            ("malformed login", {"login": "-bad-", "verified": "-bad-"},
             "no-actor"),
            ("unusable host", {"host": "!!!"}, "no-chat"),
            ("unknown verdict", {"verdict": "maybe"}, "unknown-verdict"),
            ("unknown request", {"request_id": "gate-nope"},
             "unknown-request"),
        ]
        for name, kw, reason in cases:
            with self.subTest(name):
                kw = dict(kw)
                rid = kw.pop("request_id", self.rid)
                verdict = kw.pop("verdict", "approve")
                service = kw.pop("service", None)
                if "host" in kw:
                    out = self.gates.decide_operator(
                        request_id=rid, github_login="luongnv89",
                        verified_login="luongnv89", verdict=verdict,
                        host=kw["host"])
                else:
                    out = self._decide(rid, verdict, service=service,
                                       **kw)
                self.assertEqual(out["outcome"], "denied", out)
                self.assertEqual(out["reason"], reason)
                self.assertEqual(
                    self.store.get_gate_request(self.rid)["state"],
                    "awaiting")
        decisions = self.store.gate_decision_rows()
        events = self._decided()
        self.assertEqual(len(decisions), len(cases))
        self.assertEqual(len(events), len(cases))
        self.assertEqual([e["reason"] for e in events],
                         [c[2] for c in cases])
        self.assertTrue(all(d["outcome"] == "denied" for d in decisions))

    def test_replays_and_dead_requests_are_denied(self):
        self._approve(self.rid)
        self.assertEqual(self._decide(self.rid)["reason"], "replayed")
        self.assertEqual(self._decide(self.rid, "reject")["reason"],
                         "replayed")
        other = self._context_request(self.work_key)
        self._decide(other, "reject")
        self.assertEqual(self._decide(other)["reason"], "state-rejected")

    def test_every_decision_event_is_enumerated_and_text_free(self):
        self._decide(self.rid, login="alice", verified="alice",
                     detail=REJECT_TEXT)
        self._decide(self.rid, login="luongnv89", verified="alice")
        self._decide(self.rid, "reject", detail=REJECT_TEXT)
        self._decide(self.rid)
        allowed = {"request_id", "decision_id", "gate_id", "actor_ref",
                   "chat_ref", "verdict", "outcome", "decided_at"}
        events = self._decided() + self._events("gate_required")
        self.assertEqual(len(self._decided()), 4)
        for event in self._decided():
            self.assertIn(event["reason"],
                          events_schema.GATE_DECISION_REASONS)
            self.assertLessEqual(set(self._props(event)), allowed)
            self.assertIn(self._props(event)["outcome"],
                          events_schema.GATE_DECISION_OUTCOMES)
        for event in events:
            self.assertNotIn(REJECT_TEXT, event["detail"] or "")

    def test_free_text_reasons_fail_the_event_contract(self):
        for kind, props in (
                ("gate_decided", {"request_id": "g", "decision_id": "d",
                                  "actor_ref": "github:x",
                                  "outcome": "denied",
                                  "reason": "because I said so"}),
                ("gate_required", {"request_id": "g", "work_key": "w",
                                   "gate_id": "x", "before": "merge",
                                   "binding": "head",
                                   "policy_digest": "p",
                                   "reason": "free text"}),
                ("gate_invalidated", {"request_id": "g", "work_key": "w",
                                      "gate_id": "x",
                                      "reason": "something moved"})):
            with self.subTest(kind=kind):
                check = events_schema.validate_event(kind, props)
                self.assertEqual(check["reason"], "invalid-value")
        with self.assertRaises(durable.IntakeStoreError):
            with self.store.transact() as tx:
                tx.insert_gate_decision(
                    "d-x", request_id=self.rid, actor_ref="github:x",
                    outcome="denied", reason="free text",
                    state="recorded", received_at="t", decided_at="t")


# ---------------------------------------------------------------------------
# AC5 — history export and deletion
# ---------------------------------------------------------------------------

class TestGateHistory(GateFixture):

    def setUp(self):
        super().setUp()
        self.work_key = self._work()
        self.rid = self._head_request(self.work_key)
        self._decide(self.rid, "reject", detail=REJECT_TEXT)
        self.other_key = self._work(7, authority="gh:R_other")
        self.other_rid = self._context_request(self.other_key)

    def test_export_history_includes_the_gate_tables(self):
        raw = self.store.export_history(self.authority)
        self.assertEqual(
            [r["request_id"] for r in raw["tables"]["gate_requests"]],
            [self.rid])
        self.assertEqual(
            [r["request_id"] for r in raw["tables"]["gate_decisions"]],
            [self.rid])

    def test_default_export_drops_the_detail_columns(self):
        out = privacy_export.history_export(self.store, self.authority)
        [req] = out["tables"]["gate_requests"]
        [dec] = out["tables"]["gate_decisions"]
        self.assertNotIn("matched_files", req)
        self.assertNotIn("detail", dec)
        for col in ("request_id", "gate_id", "binding", "policy_digest",
                    "matched_digest", "state", "head_sha"):
            self.assertIn(col, req)
        for col in ("decision_id", "actor_ref", "outcome", "reason"):
            self.assertIn(col, dec)
        text = json.dumps(out)
        self.assertNotIn(APPROVAL_FILE, text)
        self.assertNotIn(REJECT_TEXT, text)
        self.assertEqual(out["secret_scan"], "clean")

    def test_expanded_export_brings_them_back(self):
        out = privacy_export.history_export(self.store, self.authority,
                                            expanded=True)
        self.assertEqual(out["tables"]["gate_requests"][0]
                         ["matched_files"], [APPROVAL_FILE])
        self.assertEqual(out["tables"]["gate_decisions"][0]["detail"],
                         REJECT_TEXT)

    def test_a_pre_lookup_denial_is_scoped_to_the_work(self):
        out = self._decide(self.rid, "reject", login="", verified="",
                           detail=REJECT_TEXT)
        self.assertEqual(out["reason"], "no-actor")
        raw = self.store.export_history(self.authority)
        [row] = [r for r in raw["tables"]["gate_decisions"]
                 if r["decision_id"] == out["decision_id"]]
        self.assertEqual(row["work_key"], self.work_key)
        self.assertEqual(row["gate_id"], HEAD_GATE)
        self.assertEqual(row["detail"], REJECT_TEXT)
        deleted = self.store.delete_repo_history(self.authority)
        self.assertEqual(deleted["deleted"]["gate_decisions"], 2)
        self.assertEqual(self.store.gate_decision_rows(
            request_id=self.rid), [])

    def test_history_deletion_removes_only_this_repo_gates(self):
        out = self.store.delete_repo_history(self.authority)
        self.assertEqual(out["deleted"]["gate_requests"], 1)
        self.assertEqual(out["deleted"]["gate_decisions"], 1)
        self.assertIsNone(self.store.get_gate_request(self.rid))
        self.assertEqual(self.store.gate_decision_rows(
            request_id=self.rid), [])
        self.assertIsNotNone(self.store.get_gate_request(self.other_rid))


# ---------------------------------------------------------------------------
# hold — the evaluate-and-mint helper the driver and lane call (#100)
# ---------------------------------------------------------------------------

class TestHold(GateFixture):

    def test_held_then_consumed_then_satisfied(self):
        work_key = self._work()
        out = self.gates.hold(work_key, ("implement",))
        self.assertEqual(out["outcome"], "held")
        self.assertEqual(out["stage"], "implement")
        [waiting] = out["waiting"]
        self.assertTrue(waiting["minted"])
        # A repeat hold reuses the live request.
        again = self.gates.hold(work_key, ("implement",))
        self.assertEqual(again["waiting"][0]["request_id"],
                         waiting["request_id"])
        self.assertFalse(again["waiting"][0]["minted"])
        self.assertEqual(len(self._events("gate_required")), 1)
        self._approve(waiting["request_id"])
        out = self.gates.hold(work_key, ("implement",))
        self.assertEqual(out["outcome"], "clear")
        self.assertEqual(out["consumed"], [waiting["request_id"]])
        # A spent grant is satisfied, never re-prompted.
        out = self.gates.hold(work_key, ("implement",))
        self.assertEqual(out["outcome"], "clear")
        self.assertEqual(out["satisfied"], [CONTEXT_GATE])
        self.assertEqual(len(self.store.gate_request_rows(work_key)), 1)

    def test_known_facts_that_do_not_match_are_clear(self):
        from factory_kit.policy.gates import GateFacts
        work_key = self._work()
        out = self.gates.hold(work_key, ("implement",),
                              facts=GateFacts(labels=["factory-kit"]))
        self.assertEqual(out["outcome"], "clear")
        self.assertEqual(out["applying"], [])
        self.assertEqual(self.store.gate_request_rows(work_key), [])

    def test_no_gate_before_the_stage_is_clear(self):
        work_key = self._work()
        self.assertEqual(self.gates.hold(work_key, ("verify",))["outcome"],
                         "clear")
        self.assertEqual(self.store.gate_request_rows(work_key), [])

    def test_a_live_request_past_expiry_parks_instead_of_reminting(self):
        work_key = self._work()
        rid = self.gates.hold(work_key, ("implement",))["waiting"][0][
            "request_id"]
        self.clock[0] += 61 * 60
        out = self.gates.hold(work_key, ("implement",))
        self.assertEqual(out["outcome"], "parked")
        self.assertEqual(out["reason"], f"gate-lapsed:{CONTEXT_GATE}:expired")
        self.assertEqual(self.store.get_gate_request(rid)["state"],
                         "expired")
        self.assertEqual(len(self.store.gate_request_rows(work_key)), 1)

    def test_a_rejected_request_parks(self):
        work_key = self._work()
        rid = self.gates.hold(work_key, ("implement",))["waiting"][0][
            "request_id"]
        self.assertEqual(self._decide(rid, "reject")["outcome"],
                         "rejected")
        out = self.gates.hold(work_key, ("implement",))
        self.assertEqual(out, dict(out, outcome="parked",
                                   reason=f"gate-rejected:{CONTEXT_GATE}"))

    def test_a_head_gate_without_a_head_is_denied(self):
        work_key = self._work()
        out = self.gates.hold(work_key, ("merge",))
        self.assertEqual(out["outcome"], "parked")
        self.assertEqual(out["reason"],
                         f"gate-denied:{HEAD_GATE}:head-required")

    def test_unknown_work_is_refused(self):
        self.assertEqual(self.gates.hold("nope", ("merge",))["outcome"],
                         "refused")


if __name__ == "__main__":
    unittest.main()
