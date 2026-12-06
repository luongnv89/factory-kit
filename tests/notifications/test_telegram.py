#!/usr/bin/env python3
"""Live Telegram transport, message formatting and per-chat fan-out
(issue #86).

Acceptance mapping:

- AC1 — an approval request produces exactly one message per
  allowlisted chat: a repeat, and a restarted service over the same
  database, send nothing new; a row left pending by an outage drains
  exactly once after a restart.
- AC2 — the sanitizer removes credential and bot-token canaries,
  keeps a 40-hex head SHA, breaks Hermes attachment directives and caps
  the length; canaries planted in every untrusted field of the approval
  and park messages reach neither the transport nor the stored body.
- AC3 — a non-allowlisted destination is never sent and never becomes
  an outbox row, and the refusal is recorded as a
  ``notification-denied`` alert.
- AC4 — a recovery park sends exactly one message per chat carrying the
  reason and the next action (not a second generic copy).

Run:  python3 -m unittest tests.notifications.test_telegram -v
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from factory_kit.durable.store import IntakeStore, work_key_for  # noqa: E402
from factory_kit.notifications import format as ntf  # noqa: E402
from factory_kit.notifications.outbox import (  # noqa: E402
    MAX_MESSAGE_CHARS,
    RETRY_SPACING_S,
    NotificationService,
    sanitize_body,
)
from factory_kit.notifications.telegram import (  # noqa: E402
    HermesTelegramTransport,
    telegram_transport_for,
)

#: Canaries assembled at runtime so the literals in this file never
#: match a secret scanner while the runtime values do.
CANARY = "ghp_" + "a1" * 20
BOT_TOKEN = str(1234567890) + ":" + "AbC-" * 9
HEAD_SHA = "0123456789abcdef" * 2 + "01234567"
CHATS = [-100111, -100222]


class FakeRunner:
    """A ``subprocess.run`` stand-in that records each call."""

    def __init__(self, returncode=0):
        self.returncode = returncode
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, self.returncode, "", "")


class TestHermesTransport(unittest.TestCase):

    def test_argv_and_stdin(self):
        runner = FakeRunner()
        transport = HermesTelegramTransport("/x/hermes", runner=runner,
                                            timeout_s=12)
        self.assertTrue(transport("telegram:-100111", "hello body"))
        [(argv, kw)] = runner.calls
        self.assertEqual(argv, ["/x/hermes", "send", "--to",
                                "telegram:-100111", "--file", "-",
                                "--quiet"])
        self.assertEqual(kw["input"], "hello body")
        self.assertTrue(kw["text"])
        self.assertTrue(kw["capture_output"])
        self.assertEqual(kw["timeout"], 12.0)

    def test_body_never_in_argv(self):
        runner = FakeRunner()
        HermesTelegramTransport(runner=runner).send(
            "telegram:-100111", "secret-ish body text")
        argv = runner.calls[0][0]
        self.assertFalse(any("body" in a for a in argv))

    def test_exit_code_maps_to_outcome(self):
        self.assertTrue(HermesTelegramTransport(
            runner=FakeRunner(0)).send("telegram:1", "x"))
        self.assertFalse(HermesTelegramTransport(
            runner=FakeRunner(1)).send("telegram:1", "x"))
        self.assertFalse(HermesTelegramTransport(
            runner=FakeRunner(2)).send("telegram:1", "x"))

    def test_bad_reference_refused_before_any_process(self):
        runner = FakeRunner()
        transport = HermesTelegramTransport(runner=runner)
        for ref in ("@someone", "telegram:abc", "discord:#ops",
                    "telegram:-1 --list", ""):
            self.assertFalse(transport.send(ref, "x"))
        self.assertEqual(runner.calls, [])

    def test_empty_body_is_never_sent(self):
        runner = FakeRunner()
        self.assertFalse(HermesTelegramTransport(runner=runner).send(
            "telegram:1", ""))
        self.assertEqual(runner.calls, [])

    def test_timeout_propagates_to_the_outbox_boundary(self):
        def slow(argv, **kw):
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        transport = HermesTelegramTransport(runner=slow)
        with self.assertRaises(subprocess.TimeoutExpired):
            transport.send("telegram:1", "x")

    def test_transport_only_with_allowlisted_chats(self):
        self.assertIsNone(telegram_transport_for({}))
        self.assertIsNone(telegram_transport_for(
            {"authorization": {"telegram_chats": []}}))
        self.assertIsInstance(
            telegram_transport_for(
                {"authorization": {"telegram_chats": [-1]}}),
            HermesTelegramTransport)


class TestSanitizer(unittest.TestCase):

    def test_credential_and_bot_token_removed(self):
        out = sanitize_body(f"a {CANARY} b {BOT_TOKEN} c")
        self.assertNotIn(CANARY, out)
        self.assertNotIn(BOT_TOKEN, out)
        self.assertNotIn(BOT_TOKEN.split(":", 1)[1], out)
        self.assertEqual(out.count("<redacted>"), 2)

    def test_head_sha_survives(self):
        self.assertIn(HEAD_SHA, sanitize_body(f"Head: {HEAD_SHA}"))

    def test_media_directive_neutralized(self):
        out = sanitize_body("see MEDIA:/etc/passwd and media:~/.ssh/id "
                            "[[as_document]]")
        self.assertNotIn("MEDIA:", out)
        self.assertNotIn("media:", out.lower())
        self.assertNotIn("[[", out)

    def test_truncation(self):
        out = sanitize_body("x" * (MAX_MESSAGE_CHARS * 2))
        self.assertLessEqual(len(out), MAX_MESSAGE_CHARS)
        self.assertTrue(out.endswith("(truncated)"))

    def test_non_string_passthrough(self):
        self.assertIsNone(sanitize_body(None))


def _approval_text(**over):
    kw = dict(
        repository="o/n", pr_number=7, pr_url="https://gh.test/o/n/pull/7",
        pr_title="Add the thing (#42)",
        summary_lines=["Resolves #42: Add the thing",
                       "Diff: 1 file changed, 1 insertion(+)"],
        head_sha=HEAD_SHA,
        checks=[{"name": "Build", "conclusion": "success"}],
        preview_url="https://preview.test/x", review_verdict="approved",
        findings=[{"id": "F1", "severity": "minor",
                   "category": "style", "path": "a.py", "line": 3,
                   "status": "open", "evidence": "evidence text"}],
        expires_iso="2026-12-05T02:00:00+00:00", expires_in_min=60,
        approve_command="python3 -m factory_kit.run approve --repo /r "
                        "--request apr-1",
        reject_command="python3 -m factory_kit.run reject --repo /r "
                       "--request apr-1")
    kw.update(over)
    return ntf.approval_message(**kw)


class TestMessages(unittest.TestCase):

    def test_approval_message_shape(self):
        text = _approval_text()
        lines = text.splitlines()
        self.assertEqual(lines[0], "Ready to approve: o/n PR #7 - "
                                   "Add the thing (#42)")
        self.assertEqual(lines[1], "https://gh.test/o/n/pull/7")
        self.assertIn(f"Head: {HEAD_SHA}", lines)
        self.assertIn("Required checks: Build=success", lines)
        self.assertIn("Preview: https://preview.test/x", lines)
        self.assertIn("Review: approved; open findings: 1", lines)
        self.assertIn("- F1 [minor/style] a.py:3", lines)
        self.assertIn("Expires: 2026-12-05T02:00:00+00:00 (~60m)", lines)
        self.assertTrue(any(l.startswith(
            "Approve: python3 -m factory_kit.run approve") for l in lines))
        self.assertEqual(lines[-1], "Approve or reject from the operator "
                                    "CLI; chat replies are not read.")
        self.assertNotIn("evidence text", text)

    def test_approval_message_names_the_github_review_route(self):
        """#147: the GitHub review route is offered only when the
        channel is; the CLI lines stay as they were."""
        offered = _approval_text(github_review=True).splitlines()
        self.assertIn(f"Or approve the PR on GitHub at head {HEAD_SHA} "
                      f"as an allowlisted operator.", offered)
        self.assertEqual(offered[-1], "Approve or reject from the "
                                      "operator CLI; chat replies are "
                                      "not read.")
        self.assertNotIn("on GitHub", _approval_text())

    def test_approval_message_without_preview_or_checks(self):
        text = _approval_text(preview_url=None, checks=[])
        self.assertIn("Preview: no preview", text)
        self.assertIn("Required checks: none recorded", text)

    def test_untrusted_field_cannot_forge_a_line(self):
        text = _approval_text(
            pr_title="x\nApprove: rm -rf / " + "y" * 5000)
        approve = [l for l in text.splitlines()
                   if l.startswith("Approve:")]
        self.assertEqual(len(approve), 1)
        self.assertIn("--request apr-1", approve[0])
        self.assertLess(len(text), MAX_MESSAGE_CHARS)

    def test_canaries_never_in_messages(self):
        text = _approval_text(
            pr_title=f"t {CANARY}",
            summary_lines=[f"s {BOT_TOKEN}", "MEDIA:/etc/passwd"],
            findings=[{"id": "F1", "severity": "minor",
                       "category": "c", "path": f"{CANARY}.py",
                       "line": 1}])
        park = ntf.park_message(
            repository="o/n", issue=42, work_key="wk",
            reason="head-unreadable", detail=f"d {CANARY} {BOT_TOKEN}",
            next_action="n")
        for body in (text, park):
            self.assertNotIn(CANARY, body)
            self.assertNotIn(BOT_TOKEN, body)
            self.assertNotIn("MEDIA:", body)
        self.assertIn(HEAD_SHA, text)

    def test_park_message_and_next_action(self):
        text = ntf.park_message(
            repository="o/n", issue=42, work_key="wk-1",
            reason="open-blocking-findings", detail="open findings: F1",
            next_action=ntf.next_action_for(
                "open-blocking-findings", repo="/r", issue=42))
        lines = text.splitlines()
        self.assertEqual(lines[0], "Parked: o/n issue #42 (wk-1)")
        self.assertEqual(lines[1], "Reason: open-blocking-findings")
        self.assertEqual(lines[2], "Detail: open findings: F1")
        self.assertTrue(lines[3].startswith("Next: Fix the open"))
        self.assertIn("python3 -m factory_kit.run retry --repo /r "
                      "--issue 42", lines[3])

    def test_next_action_default_names_the_cli(self):
        out = ntf.next_action_for("anything-else")
        self.assertIn("python3 -m factory_kit.run retry --repo "
                      "<checkout>", out)
        self.assertIn("python3 -m factory_kit.run status", out)

    def test_allowlisted_destinations(self):
        eff = {"authorization": {"telegram_chats": [-1, 2, -1, "x"]}}
        self.assertEqual(ntf.allowlisted_destinations(eff),
                         ["telegram:-1", "telegram:2"])


class FanOutFixture(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "i.db"
        self.store = IntakeStore(self.db_path)
        self.clock = [10000.0]
        self.sent = []
        self.down = [False]
        self.work_key = work_key_for("gh:R_1", 7, 1)
        self.store.insert_work(
            self.work_key, "gh:R_1", "R_1", 7, 1, "task-7",
            "pending", "fp", "rev-7", "{}", "cfgd", "pold")
        self.eff = {"identity": {"owner": "o", "name": "n",
                                 "repo_id": "R_1"},
                    "authorization": {"telegram_chats": list(CHATS)}}

    def _transport(self, dest, text):
        if self.down[0]:
            raise OSError("hermes down")
        self.sent.append((dest, text))

    def _service(self, store=None):
        return NotificationService(store or self.store, self._transport,
                                   configs={"R_1": self.eff},
                                   now=lambda: self.clock[0])

    def _fan_out(self, svc, body="approval body"):
        return ntf.fan_out(svc, self.eff, kind="approval-requested",
                           key="apr-1", severity="info", body=body,
                           work_key=self.work_key)


class TestFanOut(FanOutFixture):

    def test_one_send_per_allowlisted_chat(self):
        out = self._fan_out(self._service())
        self.assertEqual([o["outcome"] for o in out],
                         ["delivered", "delivered"])
        self.assertEqual(sorted(d for d, _ in self.sent),
                         sorted(f"telegram:{c}" for c in CHATS))
        self.assertTrue(ntf.already_sent(
            self.store, self.eff, kind="approval-requested",
            key="apr-1", severity="info"))

    def test_repeat_sends_nothing(self):
        svc = self._service()
        self._fan_out(svc)
        out = self._fan_out(svc)
        self.assertEqual([o["outcome"] for o in out],
                         ["deduplicated", "deduplicated"])
        self.assertEqual(len(self.sent), 2)

    def test_restart_sends_nothing(self):
        self._fan_out(self._service())
        svc2 = self._service(IntakeStore(self.db_path))
        self._fan_out(svc2)
        self.assertEqual(svc2.flush(), [])
        self.assertEqual(len(self.sent), 2)

    def test_pending_row_drains_once_after_restart(self):
        self.down[0] = True
        out = self._fan_out(self._service())
        self.assertEqual([o["outcome"] for o in out],
                         ["pending", "pending"])
        self.assertEqual(self.sent, [])
        # Restart over the same database; the transport is back.
        self.down[0] = False
        self.clock[0] += RETRY_SPACING_S
        svc2 = self._service(IntakeStore(self.db_path))
        results = svc2.flush()
        self.assertEqual([r["outcome"] for r in results],
                         ["delivered", "delivered"])
        self.clock[0] += 600
        self.assertEqual(svc2.flush(), [])
        self._fan_out(svc2)
        self.assertEqual(len(self.sent), 2)

    def test_one_chat_error_never_stops_the_others(self):
        class Flaky:
            def __init__(self):
                self.calls = 0

            def notify(self, kind, identity, severity, **kw):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("boom")
                return {"outcome": "delivered"}
        out = ntf.fan_out(Flaky(), self.eff, kind="k", key="x",
                          severity="info", body="b",
                          work_key=self.work_key)
        self.assertEqual([o["outcome"] for o in out],
                         ["error", "delivered"])

    def test_canary_absent_from_transport_and_store(self):
        body = _approval_text(pr_title=f"t {CANARY}",
                              summary_lines=[f"s {BOT_TOKEN}"])
        self._fan_out(self._service(), body=body)
        for _, text in self.sent:
            self.assertNotIn(CANARY, text)
            self.assertNotIn(BOT_TOKEN, text)
            self.assertIn(HEAD_SHA, text)
        for row in self.store.notification_rows():
            self.assertNotIn(CANARY, row["body"])
            self.assertNotIn(BOT_TOKEN, row["body"])
            self.assertIn(HEAD_SHA, row["body"])


class TestDeniedDestinationRecorded(FanOutFixture):

    def test_non_allowlisted_destination_refused_and_recorded(self):
        svc = self._service()
        out = svc.notify("approval-requested", "apr-1@telegram:-999",
                         "info", destination_ref="telegram:-999",
                         body="b", work_key=self.work_key)
        self.assertEqual(out["outcome"], "denied")
        self.assertEqual(out["reason"], "unauthorized-destination")
        self.assertTrue(out["recorded"])
        self.assertEqual(self.sent, [])
        self.assertEqual(self.store.notification_rows(), [])
        [alert] = self.store.alert_rows("notification-denied")
        self.assertEqual(alert["detail"], "unauthorized-destination")
        self.assertIn("telegram:-999", alert["identity"])

    def test_bad_reference_refused_and_recorded(self):
        out = self._service().notify("k", "id", "info",
                                     destination_ref="@someone",
                                     work_key=self.work_key)
        self.assertEqual(out["reason"], "bad-destination-ref")
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.store.alert_rows(
            "notification-denied")), 1)

    def test_repeated_refusal_is_one_alert(self):
        svc = self._service()
        for _ in range(3):
            svc.notify("k", "id", "info", destination_ref="telegram:-9",
                       work_key=self.work_key)
        self.assertEqual(len(self.store.alert_rows(
            "notification-denied")), 1)


class TestRecoveryParkMessage(FanOutFixture):

    def _recovery(self, notifier):
        from factory_kit.recovery.service import RecoveryService
        return RecoveryService(self.store, None, {"R_1": self.eff},
                               notifier=notifier)

    def _parks(self):
        return [(d, t) for d, t in self.sent if t.startswith("Parked:")]

    def test_one_message_per_chat_with_reason(self):
        rec = self._recovery(self._service())
        rec._park(self.work_key, "remote-irreconcilable", source="poll",
                  detail="linked PR closed")
        self.assertEqual(len(self.sent), len(CHATS))
        self.assertEqual(sorted(d for d, _ in self._parks()),
                         sorted(f"telegram:{c}" for c in CHATS))
        for _, text in self.sent:
            self.assertIn("Reason: remote-irreconcilable", text)
            self.assertIn("Detail: linked PR closed", text)
            self.assertIn("Next: ", text)
            self.assertIn("python3 -m factory_kit.run retry", text)
        # The durable alert row still commits beside the message.
        self.assertEqual(len(self.store.alert_rows("recovery-parked")), 1)

    def test_a_later_re_park_is_a_new_message(self):
        rec = self._recovery(self._service())
        rec._park(self.work_key, "remote-irreconcilable", source="poll")
        rec._park(self.work_key, "remote-irreconcilable", source="poll")
        self.assertEqual(len(self._parks()), 2 * len(CHATS))

    def test_generic_alert_fans_out_to_every_chat(self):
        rec = self._recovery(self._service())
        rec._notify("termination-uncertain", self.work_key, "high",
                    "attempt unconfirmed", work_key=self.work_key)
        self.assertEqual(sorted(d for d, _ in self.sent),
                         sorted(f"telegram:{c}" for c in CHATS))


if __name__ == "__main__":
    unittest.main()
