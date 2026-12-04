#!/usr/bin/env python3
"""The flow view behind ``run status`` (issue #90).

Acceptance mapping:

- AC1 — ``stage_view`` is pure: a temp store seeded with work in each
  lane state (queued, reviewed, awaiting-approval, parked, paused) and a
  fixed ``now`` gives the expected stage bucket, age in stage, attempts
  and last event, and reading it writes nothing.
- AC2 — each stuck rule has its own test; unmeasured values stay
  ``None`` (rendered ``unknown``), never ``0``.
- AC5 — the redaction canaries (``schema.SECRET_CANARY_RES``), issue
  text and usernames never reach the rendered text or the view.
- AC6 — a v2 flow that enables optional stages buckets in
  ``flow.order``.
- AC7 — a watermark that is not ``fresh`` puts the driver's pause line
  first.

Every store stamp comes from a patched clock so ages are exact.
"""

import copy
import json
import re
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.config import flow, schema, yamlmini  # noqa: E402
from factory_kit.diagnostics import views  # noqa: E402
from factory_kit.durable import store as durable  # noqa: E402
from factory_kit.durable.store import IntakeStore, work_key_for  # noqa: E402

MANIFEST = ROOT / "docs" / "examples" / "reference.factory-kit.yml"
NOW = 1_800_000_000.0
ANSI = re.compile("\x1b\\[")
EMOJI = re.compile("[" + chr(0x1F000) + "-" + chr(0x1FAFF) + chr(0x2600)
                   + "-" + chr(0x27BF) + chr(0x2B00) + "-" + chr(0x2BFF)
                   + chr(0xFE0F) + "]")


def _iso(epoch):
    return (datetime.fromtimestamp(epoch, timezone.utc)
            .isoformat(timespec="milliseconds"))


def _canaries():
    """One string per ``SECRET_CANARY_RES`` shape, in table order,
    built at run time so no real-looking token is ever committed."""
    return [
        "sk-" + "a" * 20,
        "sk_live_" + "b" * 16,
        "AKIA" + "C" * 16,
        "ASIA" + "D" * 16,
        "ghp_" + "e" * 24,
        "github_pat_" + "f" * 30,
        "xoxb-" + "1" * 12,
        "glpat-" + "g" * 16,
        "AIza" + "h" * 30,
        "-" * 5 + "BEGIN RSA PRIVATE KEY",
        "0123456789abcdef" * 3,
        "QUJD" * 13,
    ]


class StageFixture(unittest.TestCase):
    """A temp store whose every stamp reads the test clock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = [NOW - 7200]
        patch = mock.patch.object(durable, "_utcnow",
                                  lambda: _iso(self.clock[0]))
        patch.start()
        self.addCleanup(patch.stop)
        self.store = IntakeStore(Path(self.tmp.name) / "i.db")
        self.eff = schema.load_manifest_file(MANIFEST)

    def at(self, epoch):
        self.clock[0] = epoch
        return self

    def work(self, issue, state="pending", reason=None):
        key = work_key_for("gh:R_1", issue, 1)
        self.store.insert_work(key, "gh:R_1", "R_1", issue, 1,
                               f"task-{issue}", "pending", "fp",
                               f"rev-{issue}", "{}", "cfgd", "pold")
        if state == "active":
            self.store.activate_work(key)
        elif state != "pending":
            self.store.set_work_state(key, state, reason=reason)
        return key

    def attempt(self, key, role, started, ended=None):
        n = len(self.store.attempt_record_rows(key))
        self.store._q(
            "INSERT INTO attempt_records(attempt_id,work_key,generation,"
            "role,started,ended) VALUES(?,?,?,?,?,?)",
            (f"{key}/{role}/{n}", key, 1, role, _iso(started),
             _iso(ended) if ended is not None else None))

    def review_record(self, key, recorded):
        self.store._q(
            "INSERT INTO review_records(review_id,work_key,attempt_id,"
            "session_id,role,verdict,sha,recorded_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (f"rv-{key}", key, f"{key}/review/1", "s", "review",
             "approved", "a" * 7, _iso(recorded)))

    def published(self, key, at):
        self.at(at)
        self.store.link_pr(key, 7)
        self.store.insert_intent(f"pr-{key}", work_key=key,
                                 operation="pr-publish", state="applied")

    def verified(self, key, at):
        self.at(at)
        self.store.record_evidence(f"ev-{key}", work_key=key,
                                   status="verified")

    def preview_ok(self, key, at):
        self.at(at)
        self.store.insert_preview(f"pv-{key}", work_key=key,
                                  state="verified", observed_at=_iso(at))

    def request(self, key, at, expires, state="awaiting"):
        self.at(at)
        self.store.insert_approval_request(
            f"apr-{key}", work_key=key, action="merge", target="main",
            state=state, issued_at=_iso(at), expires_epoch=expires)

    def view(self, eff=None, **kw):
        return views.stage_view(self.store, eff or self.eff, now=NOW,
                                **kw)

    @staticmethod
    def item(view, work_key):
        for group in view["stages"]:
            for item in group["items"]:
                if item["work_key"] == work_key:
                    return item
        raise AssertionError(f"{work_key} not in any bucket")


# ---------------------------------------------------------------------------
# AC1 — stage bucket, age, attempts and last event per lane state


class TestStageBuckets(StageFixture):

    def seed(self):
        keys = {}
        # queued — accepted 300s ago, waiting for the lane.
        self.at(NOW - 300)
        keys["queued"] = self.work(11)
        self.store.enqueue_work(keys["queued"], 1, state="queued")
        self.store.record_event("work_accepted",
                                work_key=keys["queued"])
        # reviewed — implement then review attempts finished; the
        # driver has not recorded the review yet.
        self.at(NOW - 1000)
        keys["reviewed"] = self.work(12, "active")
        self.attempt(keys["reviewed"], "implementation", NOW - 1000,
                     NOW - 900)
        self.attempt(keys["reviewed"], "review", NOW - 900, NOW - 800)
        self.at(NOW - 800)
        self.store.enqueue_work(keys["reviewed"], 2, state="reviewed",
                                reason="reviewed")
        self.store.record_event("lane_finished",
                                work_key=keys["reviewed"])
        # awaiting-approval — every evidence stage done; the preview
        # verified 200s ago and the request waits for a human.
        self.at(NOW - 2000)
        keys["awaiting"] = self.work(13, "active")
        self.attempt(keys["awaiting"], "implementation", NOW - 2000,
                     NOW - 1900)
        self.attempt(keys["awaiting"], "implementation", NOW - 1900,
                     NOW - 1800)
        self.attempt(keys["awaiting"], "review", NOW - 1800, NOW - 1700)
        self.review_record(keys["awaiting"], NOW - 1650)
        self.published(keys["awaiting"], NOW - 1600)
        self.verified(keys["awaiting"], NOW - 400)
        self.preview_ok(keys["awaiting"], NOW - 200)
        self.request(keys["awaiting"], NOW - 190, NOW + 3600)
        self.store.enqueue_work(keys["awaiting"], 3,
                                state="awaiting-approval",
                                reason="approval:apr-x")
        # parked — the lane parked it 600s ago.
        self.at(NOW - 3000)
        keys["parked"] = self.work(14, "active")
        self.at(NOW - 600)
        self.store.set_work_state(keys["parked"], "parked",
                                  reason="review-verdict-missing")
        self.store.enqueue_work(keys["parked"], 4, state="parked",
                                reason="review-verdict-missing")
        self.store.record_event("work_parked", work_key=keys["parked"],
                                reason="review-verdict-missing")
        # paused — the operator paused it 120s ago.
        self.at(NOW - 3000)
        keys["paused"] = self.work(15)
        self.at(NOW - 120)
        self.store.set_pause(keys["paused"], "paused", stage="implement")
        self.store.enqueue_work(keys["paused"], 5, state="paused",
                                reason="pause-boundary")
        self.store.record_event("work_paused", work_key=keys["paused"])
        return keys

    def test_each_lane_state_lands_in_its_bucket(self):
        keys = self.seed()
        view = self.view()
        table = [
            # (key, stage, age, impl used, review used, last kind, age)
            ("queued", "implement", 300, 0, 0, "work_accepted", 300),
            ("reviewed", "review", 800, 1, 1, "lane_finished", 800),
            ("awaiting", "approve", 200, 2, 1, "evidence_checked", 400),
            ("parked", "parked", 600, 0, 0, "work_parked", 600),
            ("paused", "paused", 120, 0, 0, "work_paused", 120),
        ]
        for name, stage, age, impl, rev, kind, ev_age in table:
            with self.subTest(name):
                item = self.item(view, keys[name])
                self.assertEqual(item["stage"], stage)
                self.assertAlmostEqual(item["age_in_stage_s"], age,
                                       delta=0.01)
                self.assertEqual(
                    item["attempts"]["implementation"],
                    {"used": impl, "limit": 2})
                self.assertEqual(item["attempts"]["review"]["used"], rev)
                self.assertEqual(item["last_event"]["kind"], kind)
                self.assertAlmostEqual(item["last_event"]["age_s"],
                                       ev_age, delta=0.01)
        self.assertEqual(self.item(view, keys["parked"])["state_reason"],
                         "review-verdict-missing")

    def test_buckets_follow_the_default_flow_then_held_and_done(self):
        self.seed()
        view = self.view()
        default = [s for s in flow.DEFAULT_ORDER
                   if s not in flow.OPTIONAL_STAGES]
        self.assertEqual(view["flow"], default)
        self.assertEqual(
            [g["stage"] for g in view["stages"]],
            default + list(views.HELD_BUCKETS) +
            list(views.DONE_BUCKETS))

    def test_driver_stages_walk_the_durable_rows(self):
        """A reviewed work moves through review, publish and verify as
        its rows land; each stage is entered when the previous one's
        row was written."""
        self.at(NOW - 1000)
        key = self.work(21, "active")
        self.attempt(key, "implementation", NOW - 1000, NOW - 900)
        self.attempt(key, "review", NOW - 900, NOW - 800)
        self.store.enqueue_work(key, 1, state="reviewed")
        self.review_record(key, NOW - 700)
        item = self.item(self.view(), key)
        self.assertEqual((item["stage"], item["age_in_stage_s"]),
                         ("publish", 700))
        self.published(key, NOW - 500)
        item = self.item(self.view(), key)
        self.assertEqual((item["stage"], item["age_in_stage_s"]),
                         ("verify", 500))

    def test_open_attempt_is_its_role_stage(self):
        self.at(NOW - 400)
        key = self.work(22, "active")
        self.store.enqueue_work(key, 1, state="dispatched")
        self.attempt(key, "implementation", NOW - 400, NOW - 300)
        self.attempt(key, "review", NOW - 250)
        item = self.item(self.view(), key)
        self.assertEqual((item["stage"], item["age_in_stage_s"]),
                         ("review", 250))

    def test_done_buckets(self):
        self.at(NOW - 60)
        done = self.work(23, "completed")
        gone = self.work(24, "canceled", reason="operator-cancel")
        view = self.view()
        self.assertEqual(self.item(view, done)["stage"], "completed")
        self.assertEqual(self.item(view, gone)["stage"], "canceled")
        self.assertEqual(view["stuck"], [])

    def test_pure_no_writes_and_repeatable(self):
        self.seed()
        before = (self.store.counts(), self.store.queue_rows(),
                  self.store.work_rows())
        first = self.view()
        second = self.view()
        self.assertEqual(first, second)
        self.assertEqual(before, (self.store.counts(),
                                  self.store.queue_rows(),
                                  self.store.work_rows()))


# ---------------------------------------------------------------------------
# AC2 — one test per stuck rule; unmeasured stays None


class TestStuckRules(StageFixture):

    def stuck(self, view, key):
        return self.item(view, key)["stuck"]

    def test_parked(self):
        key = self.at(NOW - 60).work(31, "parked", reason="lane-limit")
        view = self.view()
        self.assertEqual(self.stuck(view, key), ["parked"])
        self.assertEqual(view["stuck"][0]["reasons"], ["parked"])

    def test_quarantined(self):
        key = self.at(NOW - 60).work(32, "quarantined",
                                     reason="termination-uncertain")
        self.assertEqual(self.stuck(self.view(), key), ["quarantined"])

    def _awaiting(self, issue, expires, state="awaiting"):
        self.at(NOW - 3000)
        key = self.work(issue, "active")
        self.attempt(key, "review", NOW - 2900, NOW - 2800)
        self.review_record(key, NOW - 2700)
        self.published(key, NOW - 2600)
        self.verified(key, NOW - 2500)
        self.preview_ok(key, NOW - 2400)
        self.request(key, NOW - 2300, expires, state=state)
        self.store.enqueue_work(key, 1, state="awaiting-approval")
        self.at(NOW - 30)
        self.store.record_event("approval_presented", work_key=key)
        return key

    def test_approval_expired(self):
        late = self._awaiting(33, NOW - 1)
        swept = self._awaiting(34, NOW - 100, state="expired")
        on_time = self._awaiting(35, NOW + 600)
        view = self.view()
        self.assertEqual(self.stuck(view, late), ["approval-expired"])
        self.assertEqual(self.stuck(view, swept), ["approval-expired"])
        self.assertEqual(self.stuck(view, on_time), [])
        self.assertEqual(self.item(view, late)["stage"], "approve")

    def _waiting_checks(self, issue, published_at):
        self.at(NOW - 5000)
        key = self.work(issue, "active")
        self.attempt(key, "review", NOW - 4900, NOW - 4800)
        self.review_record(key, NOW - 4700)
        self.published(key, published_at)
        self.store.enqueue_work(key, 1, state="reviewed")
        self.at(NOW - 30)
        self.store.record_event("pr_linked", work_key=key)
        return key

    def test_checks_overdue(self):
        late = self._waiting_checks(36, NOW - 901)
        on_time = self._waiting_checks(37, NOW - 100)
        view = self.view()
        self.assertEqual(self.item(view, late)["stage"], "verify")
        self.assertEqual(self.stuck(view, late), ["checks-overdue"])
        self.assertEqual(self.stuck(view, on_time), [])
        # The grace is the driver's, passed in.
        view = self.view(check_grace_s=60)
        self.assertEqual(self.stuck(view, on_time), ["checks-overdue"])
        self.assertEqual(view["rules"]["check_grace_s"], 60)

    def test_no_recent_event(self):
        self.at(NOW - 3600)
        silent = self.work(38, "active")
        chatty = self.work(39, "active")
        self.at(NOW - 16 * 60)
        self.store.record_event("attempt_started", work_key=silent)
        self.at(NOW - 14 * 60)
        self.store.record_event("attempt_started", work_key=chatty)
        view = self.view()
        self.assertEqual(self.stuck(view, silent), ["no-recent-event"])
        self.assertEqual(self.stuck(view, chatty), [])
        self.assertEqual(view["rules"]["observation_freshness_minutes"],
                         15)

    def test_unmeasured_stays_none_and_reads_unknown(self):
        """No event, no queue stamp, no attempt end: ages are None,
        no rule fires on a missing input, and the text says unknown."""
        self.at(NOW - 3600)
        key = self.work(40, "active")
        self.store._q(
            "INSERT INTO work_queue(work_key,enqueued_seq,state)"
            " VALUES(?,?,?)", (key, 1, "reviewed"))
        view = self.view()
        item = self.item(view, key)
        self.assertEqual(item["stage"], "review")
        self.assertIsNone(item["age_in_stage_s"])
        self.assertIsNone(item["last_event"])
        self.assertEqual(item["stuck"], [])
        text = views.render_stage_text(view)
        line = next(ln for ln in text.splitlines() if key in ln)
        self.assertIn("in stage unknown", line)
        self.assertIn("last event unknown", line)
        self.assertNotIn(" 0s", line)

    def test_unparseable_stamp_is_unknown_not_infinite(self):
        self.at(NOW - 60)
        key = self.work(41)
        self.store._q(
            "INSERT INTO work_queue(work_key,enqueued_seq,state,"
            "enqueued_at) VALUES(?,?,?,?)", (key, 1, "queued", "garbled"))
        self.assertIsNone(self.item(self.view(), key)["age_in_stage_s"])


# ---------------------------------------------------------------------------
# AC6 — a declared flow orders the buckets


class TestDeclaredFlow(StageFixture):

    def test_buckets_follow_flow_order(self):
        raw = copy.deepcopy(yamlmini.load_file(MANIFEST))
        raw["factory_kit"] = 2
        # plan before triage: not the default order, so the assertion
        # can tell flow.order from DEFAULT_ORDER.
        order = ["plan", "triage", "implement", "review", "publish",
                 "verify", "preview", "approve", "merge"]
        raw["flow"] = {
            "order": order,
            "stages": {"triage": {"enabled": True, "role": "review"},
                       "plan": {"enabled": True,
                                "role": "implementation"}},
        }
        with flow.registered_stage("triage", "test-stub"), \
                flow.registered_stage("plan", "test-stub"):
            eff = schema.validate(raw)
        self.at(NOW - 50)
        key = self.work(51)
        self.store.enqueue_work(key, 1, state="queued")
        view = self.view(eff)
        self.assertEqual(view["flow"], order)
        self.assertEqual([g["stage"] for g in view["stages"]][:9], order)
        self.assertEqual(self.item(view, key)["stage"], "plan")
        text = views.render_stage_text(view)
        positions = [text.index(f"Stage {name}:") for name in order]
        self.assertEqual(positions, sorted(positions))


# ---------------------------------------------------------------------------
# AC7 — the watermark banner


class TestBanner(StageFixture):

    def test_stale_banner_is_the_first_line(self):
        self.store.update_reconcile_watermark(
            remote_state="stale", last_attempt_epoch=NOW - 900,
            stale_since_epoch=NOW - 600)
        view = self.view()
        since = datetime.fromtimestamp(NOW - 600, timezone.utc) \
            .isoformat(timespec="seconds")
        expected = (f"remote stale since {since} — evidence stages "
                    f"paused until reconciliation succeeds")
        self.assertEqual(view["banner"], expected)
        self.assertEqual(
            views.render_stage_text(view).splitlines()[0], expected)

    def test_missing_watermark_is_not_fresh(self):
        view = self.view()
        self.assertTrue(view["banner"].startswith(
            "remote unknown since unknown"))
        self.assertIsNone(view["remote"])

    def test_fresh_has_no_banner(self):
        self.store.update_reconcile_watermark(
            remote_state="fresh", last_success_epoch=NOW - 30)
        view = self.view()
        self.assertIsNone(view["banner"])
        self.assertTrue(views.render_stage_text(view)
                        .startswith("FACTORY STATUS:"))

    def test_driver_logs_the_same_line(self):
        """The driver's pause log and the status banner are one
        function — byte-identical for the same watermark."""
        from factory_kit.run.driver import Driver
        self.store.update_reconcile_watermark(
            remote_state="stale", last_attempt_epoch=NOW - 900,
            stale_since_epoch=NOW - 600)
        logs = []
        driver = Driver("/x", store=self.store, registrations=None,
                        effective=self.eff, services=mock.MagicMock(),
                        worker=mock.Mock(log=None), remote=None,
                        now=lambda: NOW, log=logs.append)
        driver.tick()
        self.assertEqual(logs, [self.view()["banner"]])
        self.assertEqual(driver.stage_view()["banner"],
                         self.view()["banner"])


# ---------------------------------------------------------------------------
# AC3/AC5 — plain text, no tokens, bodies or usernames


class TestRendererPrivacy(StageFixture):

    def test_canaries_never_render(self):
        canaries = _canaries()
        self.assertEqual(len(canaries), len(schema.SECRET_CANARY_RES))
        for pattern, canary in zip(schema.SECRET_CANARY_RES, canaries):
            self.assertRegex(canary, pattern)
        for i, canary in enumerate(canaries):
            self.at(NOW - 60)
            key = self.work(100 + i, "parked",
                            reason=f"remote said {canary}")
            self.store.record_event("work_parked", work_key=key,
                                    reason=canary, detail=canary)
        view = self.view()
        text = views.render_stage_text(view)
        dumped = json.dumps(view)
        for canary in canaries:
            self.assertNotIn(canary, text)
            self.assertNotIn(canary, dumped)
        self.assertIn("[redacted]", text)

    def test_no_issue_text_or_usernames(self):
        self.at(NOW - 60)
        key = work_key_for("gh:R_1", 61, 1)
        self.store.insert_work(
            key, "gh:R_1", "R_1", 61, 1, "task-61", "pending", "fp",
            "rev", json.dumps({"actor": "octo-person"}), "cfgd", "pold")
        self.store.record_event(
            "work_accepted", work_key=key, reason="opted-in",
            detail=json.dumps({"sender": "octo-person",
                               "body": "Secret issue body text"}))
        view = self.view()
        for out in (views.render_stage_text(view), json.dumps(view)):
            self.assertNotIn("octo-person", out)
            self.assertNotIn("Secret issue body", out)

    def test_plain_text_only(self):
        self.at(NOW - 60)
        self.work(62, "parked", reason="x")
        self.store.update_reconcile_watermark(remote_state="stale")
        text = views.render_stage_text(self.view())
        self.assertIsNone(ANSI.search(text))
        self.assertNotIn("\x1b", text)
        self.assertIsNone(EMOJI.search(text))


# ---------------------------------------------------------------------------
# #100 — work a declared gate holds (awaiting-gate)


class TestGateHolds(StageFixture):
    """Parent AC3 surfaced: ``awaiting-gate`` work sits under the stage
    its gate is before, aged from its request, and a gate request past
    its expiry is reported as stuck (``gate-expired``)."""

    def gate_request(self, key, gate_id, before, at, expires,
                     state="awaiting"):
        self.at(at)
        request_id = f"gate-{key[-6:]}-{gate_id}"
        head = before not in ("triage", "plan", "implement")
        self.store.insert_gate_request(
            request_id, work_key=key, generation=1, gate_id=gate_id,
            before_stage=before, binding="head" if head else "context",
            policy_digest="pold", issued_at=_iso(at),
            expires_epoch=expires, head_sha="a" * 40 if head else None,
            context_fingerprint=None if head else "fp")
        if state != "awaiting":
            self.store.transition_gate_request(
                request_id, expect=("awaiting",), state=state,
                reason=state)
        return request_id

    def held_before_merge(self, issue, expires, state="awaiting"):
        """Every evidence stage done; the merge gate waits."""
        self.at(NOW - 3000)
        key = self.work(issue, "active")
        self.attempt(key, "review", NOW - 2900, NOW - 2800)
        self.review_record(key, NOW - 2700)
        self.published(key, NOW - 2600)
        self.verified(key, NOW - 2500)
        self.preview_ok(key, NOW - 2400)
        rid = self.gate_request(key, "release-review", "merge",
                                NOW - 500, expires, state=state)
        self.store.enqueue_work(key, 1, state="awaiting-gate",
                                reason="gate:driver:merge", detail=rid)
        self.at(NOW - 30)
        self.store.record_event("evidence_checked", work_key=key)
        return key

    def held_before_implement(self, issue, expires):
        """Accepted, never dispatched: the implement gate waits."""
        self.at(NOW - 3000)
        key = self.work(issue)
        rid = self.gate_request(key, "design-needed", "implement",
                                NOW - 700, expires)
        self.store.enqueue_work(key, 1, state="awaiting-gate",
                                reason="gate:lane:implement", detail=rid)
        return key

    def test_held_work_sits_under_its_stage(self):
        merge = self.held_before_merge(41, NOW + 3600)
        implement = self.held_before_implement(42, NOW + 3600)
        view = self.view()
        item = self.item(view, merge)
        self.assertEqual(item["stage"], "merge")
        self.assertEqual(item["queue_state"], "awaiting-gate")
        self.assertAlmostEqual(item["age_in_stage_s"], 500, delta=0.01)
        self.assertEqual(item["stuck"], [])
        item = self.item(view, implement)
        self.assertEqual(item["stage"], "implement")
        self.assertEqual(item["state"], "pending")
        self.assertAlmostEqual(item["age_in_stage_s"], 700, delta=0.01)
        self.assertEqual(item["stuck"], [])
        merge_bucket = [g for g in view["stages"]
                        if g["stage"] == "merge"][0]
        self.assertEqual([i["work_key"] for i in merge_bucket["items"]],
                         [merge])
        # The operator decides by request id: the view carries it.
        rid = self.store.queue_entry(merge)["detail"]
        self.assertEqual(self.item(view, merge)["gate_requests"], [rid])
        self.assertIn(rid, views.render_stage_text(view))

    def test_gate_expired(self):
        late = self.held_before_merge(43, NOW - 1)
        swept = self.held_before_merge(44, NOW - 100, state="expired")
        on_time = self.held_before_merge(45, NOW + 600)
        lane_late = self.held_before_implement(46, NOW - 5)
        view = self.view()
        for key in (late, swept, lane_late):
            with self.subTest(key=key):
                self.assertEqual(self.item(view, key)["stuck"],
                                 ["gate-expired"])
        self.assertEqual(self.item(view, on_time)["stuck"], [])
        self.assertIn("gate-expired", views.STUCK_RULES)
        text = views.render_stage_text(view)
        self.assertIn("gate-expired", text)

    def test_a_plan_approval_shows_as_awaiting_plan_approval(self):
        # #108: the reserved plan-approval gate, undecided, after the plan.
        self.at(NOW - 3000)
        key = self.work(47, "active")
        rid = self.gate_request(key, "plan-approval", "implement",
                                NOW - 400, NOW + 3600)
        self.store.enqueue_work(key, 1, state="awaiting-gate",
                                reason="gate:lane:implement", detail=rid)
        other = self.held_before_implement(48, NOW + 3600)
        view = self.view()
        item = self.item(view, key)
        self.assertEqual(item["stage"], "implement")
        self.assertTrue(item["awaiting_plan_approval"])
        self.assertEqual(item["gate_requests"], [rid])
        self.assertFalse(self.item(view, other)["awaiting_plan_approval"])
        lines = views.render_stage_text(view).splitlines()
        [line] = [ln for ln in lines if key in ln]
        self.assertIn("awaiting plan approval", line)
        [line] = [ln for ln in lines if other in ln]
        self.assertNotIn("awaiting plan approval", line)

    def test_an_approved_plan_approval_no_longer_awaits(self):
        self.at(NOW - 3000)
        key = self.work(49, "active")
        rid = self.gate_request(key, "plan-approval", "implement",
                                NOW - 400, NOW + 3600, state="approved")
        self.store.enqueue_work(key, 1, state="awaiting-gate",
                                reason="gate:lane:implement", detail=rid)
        item = self.item(self.view(), key)
        self.assertFalse(item["awaiting_plan_approval"])
        self.assertEqual(item["gate_requests"], [rid])


if __name__ == "__main__":
    unittest.main()
