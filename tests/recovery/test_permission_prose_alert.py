#!/usr/bin/env python3
"""A permission-prose denial reaches the operator (issue #69).

Maps to the issue's acceptance criteria:

- AC1 — with the triage stage disabled, an opted-in issue the
  permission-prose filter denies raises one operator alert, and one
  outbox notification when a notifier and an allowlisted chat are wired.
  Both name the issue and the matched rule, never the matched text. An
  unchanged issue re-denied on every poll alerts once, even when its
  ``updated_at`` moves (comments, labels). An edit that hits a rule
  again alerts again. With triage enabled the triage comment names the
  rule (#105), so no intake alert is raised.
- AC2 — the same copy in a fenced or quoted block is accepted, with no
  alert.

Driven end to end through the reconcile poll (``ScriptedIssueSource``).

Run:  python3 -m unittest discover -s tests -v
"""

import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from factory_kit.notifications.outbox import NotificationService  # noqa: E402
from factory_kit.recovery import RecoveryService  # noqa: E402

from tests.execution.test_lane import BODY  # noqa: E402
from tests.triage.test_backstop import (  # noqa: E402
    BODY_69, COPY_69, BackstopWorld)

KIND = "intake-permission-prose"
CHAT = -100123

BODY_QUOTED = BODY + "\nLanding page copy:\n\n> " + COPY_69 + ".\n"
BODY_FENCED = BODY + "\nLanding page copy:\n\n```\n" + COPY_69 + "\n```\n"
BODY_DISABLE = BODY + "\nOperators never disable the security gates.\n"


class _AlertWorld(BackstopWorld):

    def setUp(self):
        super().setUp()
        self.sent = []
        cfg = copy.deepcopy(self.eff)
        cfg.setdefault("authorization", {})["telegram_chats"] = [CHAT]
        self.recovery_cfgs = {self.repo_id: cfg}
        self.notifier = NotificationService(
            self.store, lambda dest, text: self.sent.append((dest, text)),
            configs=self.recovery_cfgs, now=lambda: self.clock[0])

    def recovery(self):
        return RecoveryService(
            self.store, self.registrations, self.recovery_cfgs,
            intake=self.intake, issue_source=self.source,
            triage=self.triage, notifier=self.notifier,
            now=lambda: self.clock[0])

    def alerts(self):
        return self.store.alert_rows(KIND)

    def notifications(self):
        return [r for r in self.store._rows("notification_outbox")
                if r["kind"] == KIND]


class TriageDisabledAlerts(_AlertWorld):

    ENABLED = False

    def test_a_denial_alerts_once_with_the_rule_name_only(self):
        self.open_issue(69, BODY_69)
        first = self.poll()
        self.assertEqual(first["denied"],
                         [{"reason": "permission-prose",
                           "outcome": "denied", "rule": "bypass"}])
        [alert] = self.alerts()
        self.assertEqual(alert["severity"], "medium")
        self.assertIn("#69", alert["detail"])
        self.assertIn("`bypass`", alert["detail"])
        self.assertTrue(alert["identity"].startswith(
            f"{self.repo_id}#69:bypass:"))
        [note] = self.notifications()
        self.assertEqual(note["destination_ref"], f"telegram:{CHAT}")
        self.assertIsNone(note["work_key"])
        self.assertEqual(note["body"], alert["detail"])
        self.assertEqual(len(self.sent), 1)
        for text in (alert["detail"], alert["identity"], note["body"],
                     self.sent[0][1]):
            self.assertNotIn(COPY_69, text)
            self.assertNotIn("cannot bypass", text)
            self.assertNotIn("required checks", text)
        self.assertEqual(self.store.work_rows(), [])

    def test_repeated_polls_and_a_bumped_revision_do_not_re_alert(self):
        self.open_issue(69, BODY_69)
        self.poll()
        self.poll()
        self.open_issue(69, BODY_69, updated="2026-12-02T10:00:00Z")
        self.poll()
        self.assertEqual(self.rejections(), ["permission-prose"] * 3)
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(len(self.notifications()), 1)
        self.assertEqual(len(self.sent), 1)

    def test_rephrase_then_hit_again_alerts_again(self):
        self.open_issue(69, BODY_69)
        self.poll()
        self.open_issue(69, BODY_QUOTED, updated="2026-12-02T10:00:00Z")
        self.poll()
        self.assertIsNotNone(self.work_key_of(69))
        self.open_issue(69, BODY_DISABLE, updated="2026-12-03T10:00:00Z")
        self.poll()
        rules = sorted(a["identity"].split(":")[1] for a in self.alerts())
        self.assertEqual(rules, ["bypass", "disable-gates"])
        self.assertEqual(len(self.notifications()), 2)

    def test_an_edit_on_pending_work_alerts_once(self):
        self.open_issue(70, BODY)
        self.poll()
        self.assertIsNotNone(self.work_key_of(70))
        self.assertEqual(self.alerts(), [])
        # Step a (open-issue poll) and step b (known-work
        # re-observation) both see the edit; one alert row results.
        self.open_issue(70, BODY_69, updated="2026-12-02T10:00:00Z")
        self.poll()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(len(self.notifications()), 1)

    def test_quoted_and_fenced_copy_is_accepted_without_alert(self):
        self.open_issue(71, BODY_QUOTED)
        self.open_issue(72, BODY_FENCED)
        report = self.poll()
        self.assertEqual(report["denied"], [])
        self.assertIsNotNone(self.work_key_of(71))
        self.assertIsNotNone(self.work_key_of(72))
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.rejections(), [])

    def test_no_destination_still_records_the_alert(self):
        self.recovery_cfgs[self.repo_id]["authorization"][
            "telegram_chats"] = []
        self.open_issue(69, BODY_69)
        self.poll()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.notifications(), [])

    def test_an_ack_with_a_foreign_rule_raises_nothing(self):
        recovery = self.recovery()
        for ack in ({"outcome": "denied", "reason": "permission-prose",
                     "rule": "cannot bypass required checks",
                     "repo_id": self.repo_id, "issue": 1,
                     "digest": "0" * 64},
                    {"outcome": "denied", "reason": "permission-prose"},
                    {"outcome": "denied", "reason": "not-opted-in",
                     "rule": "bypass", "repo_id": self.repo_id,
                     "issue": 1, "digest": "0" * 64}):
            with self.subTest(ack=ack):
                self.assertIsNone(recovery._alert_permission_prose(ack))
        self.assertEqual(self.alerts(), [])


class TriageEnabledNoIntakeAlert(_AlertWorld):

    def test_triage_names_the_rule_so_intake_does_not_alert(self):
        self.open_issue(69, BODY_69)
        first = self.poll()
        self.assertEqual(self.rejections(), ["permission-prose"])
        self.assertEqual(first["triage"]["triaged"][0]["verdict"],
                         "needs-human")
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.notifications(), [])


if __name__ == "__main__":
    unittest.main()
