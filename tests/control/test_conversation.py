"""Transport-independent commands, private delivery and receipt lifetime."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

from control.test_actions import ControlFixture
from factory_kit.control import ControlService
from factory_kit.control.conversation import Actor, ConversationService
from factory_kit.durable.store import IntakeStore
from factory_kit.execution.harness import HarnessRegistration, LiveMessaging
from factory_kit.execution.worker import SessionHandle
from factory_kit.privacy.retention import cleanup


class TestConversation(ControlFixture):
    def setUp(self):
        super().setUp()
        self.work = self._accept(1)
        self.store.activate_work(self.work)
        self.store.begin_attempt(self.work, "implementation", "one")
        self.target = dict(repo_id=self.repo_id, work_key=self.work)
        self.context = object()
        self.channel = self.adapter("first")

    def adapter(self, source, control=None, harnesses=None):
        def authenticate(context):
            if context is self.context:
                return Actor(self.repo_id, "luongnv89")
            return None

        return ConversationService(
            control or self.control,
            source=source,
            authenticate=authenticate,
            harnesses=harnesses,
        )

    def note(self, channel=None, mid="1", **kwargs):
        fields = {**self.target, "attempt_id": "one", "text": "private note", **kwargs}
        return (channel or self.channel).handle(self.context, mid, **fields)

    def test_authentication_precedes_routing_and_replay(self):
        self.assertTrue(self.note()["ok"])
        forged = Actor(self.repo_id, "luongnv89")
        result = self.channel.handle(forged, "1", **self.target)
        self.assertEqual(result["reason"], "not-authorized")
        self.assertEqual(self.channel.thread(forged, **self.target), [])
        self.eff["authorization"]["github_actors"] = []
        self.assertEqual(self.note()["reason"], "not-authorized")
        self.assertEqual(self.channel.thread(self.context, **self.target), [])

    def test_project_and_attempt_are_not_inferred(self):
        self.assertEqual(self.note(repo_id="other")["reason"], "not-authorized")
        other = self._accept(2)
        self.assertEqual(self.note(work_key=other)["reason"], "stale-attempt")
        self.assertTrue(self.note()["ok"])
        self.assertEqual(self.note(work_key=other)["reason"], "message-conflict")
        self.store.end_attempt("one")
        self.store.begin_attempt(self.work, "implementation", "two")
        self.assertEqual(self.note(mid="2")["reason"], "stale-attempt")
        for attempt in ("one", "two"):
            self.assertEqual(self.channel.take(**self.target, attempt_id=attempt), [])

    def test_attempt_changes_between_reservation_and_control_transaction(self):
        view = self.channel.selection(self.context, **self.target)
        dispatch = self.control._dispatch

        def replace_attempt(*args):
            self.store.end_attempt("one")
            self.store.begin_attempt(self.work, "implementation", "replacement")
            return dispatch(*args)

        self.control._dispatch = replace_attempt
        result = self.channel.handle(
            self.context,
            "stop",
            **self.target,
            action="cancel",
            expected_revision=view["revision"],
        )
        self.assertEqual(result["reason"], "stale-target")
        self.assertIsNone(self.store.fence_state(self.work))
        self.assertEqual(self.store.active_attempt_ids(self.work), ["replacement"])

    def test_concurrent_channels_and_restart(self):
        db = IntakeStore(Path(self.tmp.name) / "in.db")
        self.addCleanup(db.db.close)
        controller = ControlService(
            db, None, self.registrations, {self.repo_id: self.eff}
        )
        channels = [
            self.channel,
            self.adapter("first", controller),
            self.adapter("second", controller),
        ]
        barrier = Barrier(len(channels))

        def send(channel):
            barrier.wait(timeout=5)
            return self.note(channel)["outcome"]

        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertCountEqual(
                pool.map(send, channels), ["queued", "queued", "duplicate"]
            )
        reopened = IntakeStore(Path(self.tmp.name) / "in.db")
        self.addCleanup(reopened.db.close)
        fresh = self.adapter(
            "first",
            ControlService(
                reopened, None, self.registrations, {self.repo_id: self.eff}
            ),
        )
        self.assertEqual(self.note(fresh)["outcome"], "duplicate")
        self.assertEqual(len(fresh.take(**self.target, attempt_id="one")), 2)
        self.assertEqual(self.channel.take(**self.target, attempt_id="one"), [])

    def test_live_capability_and_next_turn(self):
        handle = SessionHandle("session", "one", "implementation", self._now())
        self.lane._handles["one"] = handle
        live = Mock(spec=LiveMessaging)
        runtime = self.eff["runtime"]
        channel = self.adapter(
            "first",
            harnesses={
                runtime["name"]: HarnessRegistration(self.worker, messaging=live)
            },
        )
        self.assertEqual(self.note(channel)["outcome"], "queued")
        live.send_message.assert_not_called()
        target = dict(**self.target, attempt_id="one")
        self.assertEqual(self.channel.take(**target)[0]["text"], "private note")
        self.assertEqual(self.note()["recorded_outcome"], "next-turn")
        runtime["capabilities"] = {"allow": ["steering.live"]}
        self.assertEqual(self.note(channel, "2")["outcome"], "live")
        self.assertEqual(self.note(mid="2")["recorded_outcome"], "live")
        live.send_message.assert_called_once_with(handle, "private note")
        live.send_message.side_effect = TimeoutError()
        self.assertFalse(self.note(channel, "3")["ok"])
        self.assertEqual(self.note(channel, "3")["recorded_outcome"], "uncertain")
        self.assertEqual(live.send_message.call_count, 2)
        self.assertEqual(self.channel.take(**target), [])
        self.assertEqual(self.note(mid="4")["outcome"], "queued")

    def test_invalid_input_and_exact_private_text(self):
        self.assertEqual(self.note(mid="x" * 513)["reason"], "no-message-id")
        self.assertEqual(self.note(text=" ")["reason"], "invalid-text")
        self.assertEqual(self.note(work_key=[])["reason"], "invalid-target")
        message = "日本語: <b>don't change 'this'</b>"
        self.assertTrue(self.note(text=message)["ok"])
        self.assertEqual(
            self.channel.thread(self.context, **self.target)[0]["text"], message
        )

    def test_cancel_fences_queue_and_duplicate_command(self):
        self.note()

        def cancel():
            return self.channel.handle(
                self.context, "stop", action="cancel", **self.target
            )

        self.assertTrue(cancel()["ok"])
        self.assertEqual(cancel()["outcome"], "duplicate")
        self.assertEqual(len(self.store.control_rows()), 1)
        self.assertEqual(self.channel.take(**self.target, attempt_id="one"), [])
        self.assertFalse(self.note(mid="2", action="follow-up")["ok"])

    def test_retry_replay_after_generation_change_and_restart(self):
        self.assertTrue(
            self.channel.handle(self.context, "stop", action="cancel", **self.target)[
                "ok"
            ]
        )
        retry = self.channel.handle(
            self.context, "again", action="retry", **self.target
        )
        self.assertEqual(retry["outcome"], "accepted")
        self.assertEqual(self.registrations.get(self.repo_id)["active_generation"], 2)

        reopened = IntakeStore(Path(self.tmp.name) / "in.db")
        self.addCleanup(reopened.db.close)
        fresh = self.adapter(
            "first",
            ControlService(
                reopened, None, self.registrations, {self.repo_id: self.eff}
            ),
        )
        replay = fresh.handle(self.context, "again", action="retry", **self.target)
        self.assertEqual(
            replay, {"ok": True, "outcome": "duplicate", "recorded_outcome": "accepted"}
        )
        for action in ("retry", "cancel"):
            stale = fresh.handle(
                self.context, "new-" + action, action=action, **self.target
            )
            self.assertEqual(stale["reason"], "invalid-target")
        self.assertEqual(len(reopened.control_rows()), 2)

    def test_finished_work_explicit_follow_up_only(self):
        self.assertFalse(self.note(action="follow-up")["ok"])
        self.store.end_attempt("one")
        self.store.set_work_state(self.work, "completed")
        self.assertFalse(self.note()["ok"])
        self.assertEqual(self.note(action="follow-up")["outcome"], "follow-up")
        self.assertEqual(self.store.get_work(self.work)["state"], "completed")
        self.assertEqual(self.channel.take(**self.target, attempt_id="one"), [])
        self.assertEqual(
            self.channel.thread(self.context, **self.target)[0]["text"], "private note"
        )

    def test_retention_prunes_payload_not_receipt(self):
        self.note()
        authority = self.store.get_work(self.work)["authority_key"]
        audit = self.store.export_history(authority)
        self.assertNotIn("private note", str(audit))
        self.assertNotIn("luongnv89", str(audit["tables"]["conversation_receipts"]))
        later = self.clock[0] + 32 * 86400
        cleanup(self.store, now_epoch=later)
        self.assertEqual(len(self.channel.thread(self.context, **self.target)), 1)
        self.store.end_attempt("one")
        self.store.set_work_state(self.work, "completed")
        self.clock[0] = later
        self.note(mid="2", action="follow-up", text="recent")
        cleanup(self.store, now_epoch=later)
        thread = self.channel.thread(self.context, **self.target)
        self.assertEqual([m["text"] for m in thread], ["recent"])
        self.assertEqual(self.note()["outcome"], "duplicate")
        self.store.delete_repo_history(authority)
        self.assertEqual(self.store._rows("conversation_private"), [])

    def test_notes_are_not_commands(self):
        self.assertTrue(self.note(text="/approve repo 1 issue #1 gen 1")["ok"])
        self.assertFalse(self.note(mid="2", action="approve")["ok"])
        self.assertEqual(self.store.control_rows(), [])
        self.assertEqual(self.store.approval_decision_rows(), [])

    def test_steer_uses_existing_checkpoint(self):
        self.assertFalse(self.note(action="steer", attempt_id="old")["ok"])
        self.assertEqual(self.store.steer_rows(), [])
        self.note(action="steer", text="Revised scope")
        self.assertEqual(len(self.store.steer_rows()), 1)
        self.assertEqual(self.store.active_attempt_ids(self.work), [])
        self.assertEqual(self.note(action="steer")["outcome"], "duplicate")
