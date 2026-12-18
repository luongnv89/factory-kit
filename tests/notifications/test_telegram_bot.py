"""Standalone direct Telegram Bot API adapter (issue #224)."""

import fcntl
import json
import os
import shutil
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from control.test_actions import CHAT, MANIFEST, USER, ControlFixture  # noqa: E402
from factory_kit.config.registration import RegistrationStore  # noqa: E402
from factory_kit.control.conversation import Actor, ConversationService  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402
from factory_kit.notifications.outbox import (  # noqa: E402
    AmbiguousSendError,
    NotificationService,
)
from factory_kit.notifications.telegram_bot import (  # noqa: E402
    BOT_TOKEN_ENV,
    BotAPI,
    BotAPIError,
    PollerConflict,
    TelegramBot,
)

TOKEN = "123456789:" + "AbC-" * 9
BOT_ID = 998877


class FakeAPI:
    def __init__(self, updates=()):
        self.updates = list(updates)
        self.me_calls = 0
        self.poll_calls = []
        self.sent = []
        self.poll_error = None
        self.send_error = None
        self.me_error = None

    def get_me(self):
        self.me_calls += 1
        if self.me_error is not None:
            raise self.me_error
        return {"id": BOT_ID, "is_bot": True, "username": "factorybot"}

    def get_updates(self, *, offset=None, timeout_s=30):
        self.poll_calls.append((offset, timeout_s))
        if self.poll_error is not None:
            raise self.poll_error
        return list(self.updates)

    def send(self, destination_ref, text):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((destination_ref, text))
        return True


def message_update(update_id, text, *, user=USER, chat=CHAT, sender=None):
    sender = {
        "id": user,
        "is_bot": False,
        "username": "operator",
    } if sender is None else sender
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id * 10,
            "from": sender,
            "chat": {"id": chat, "type": "group" if chat < 0 else "private"},
            "text": text,
        },
    }


class TelegramBotFixture(ControlFixture):
    def setUp(self):
        super().setUp()
        self.work = self._accept(1)
        self.store.activate_work(self.work)
        self.store.begin_attempt(self.work, "implementation", "one")
        self.api = FakeAPI()
        self.notifier = NotificationService(
            self.store,
            self.api,
            configs={self.repo_id: self.eff},
            now=self._now,
        )
        self.lock_path = str(Path(self.tmp.name) / "telegram.lock")
        self.repo_dir = Path(self.tmp.name) / "repo"
        self.repo_dir.mkdir()
        shutil.copyfile(MANIFEST, self.repo_dir / ".factory-kit.yml")
        self.manifest_state_dir = Path(self.tmp.name) / "manifest-state"
        self.manifest_state_dir.mkdir()
        self.effective_loader = lambda: run_cli._manifest(
            str(self.repo_dir), str(self.manifest_state_dir)
        )
        self.bot = self.make_bot()

    def make_bot(self, *, api=None, enabled=True, lock_path=None):
        return TelegramBot(
            api=api or self.api,
            store=self.store,
            control=self.control,
            notifier=self.notifier,
            repo_id=self.repo_id,
            github_actor="luongnv89",
            telegram_user=USER,
            destination_chat=CHAT,
            lock_path=self.lock_path if lock_path is None else lock_path,
            enabled=enabled,
            effective_loader=self.effective_loader,
        )

    def poll(self, updates, *, bot=None):
        api = (bot or self.bot).api
        api.updates = list(updates)
        return (bot or self.bot).poll_once(poll_timeout_s=0)

    def select(self, update_id=1):
        return self.poll([message_update(update_id, f"/select {self.work}")])


class TestDirectBotAPI(unittest.TestCase):
    def test_lazy_fixed_https_post_and_sanitized_errors(self):
        calls = []

        class Response:
            status = 200

            def read(self):
                return json.dumps({"ok": True, "result": {"id": BOT_ID}}).encode()

        class Connection:
            def __init__(self, host, timeout=None):
                calls.append(("connect", host, timeout))

            def request(self, method, path, body=None, headers=None):
                calls.append((method, path, body, headers))

            def getresponse(self):
                return Response()

            def close(self):
                pass

        env = {}
        api = BotAPI(environ=env, connection_factory=Connection)
        self.assertEqual(calls, [])
        with self.assertRaises(BotAPIError) as missing:
            api.get_me()
        self.assertNotIn(TOKEN, str(missing.exception))
        env[BOT_TOKEN_ENV] = TOKEN
        self.assertEqual(api.get_me()["id"], BOT_ID)
        self.assertEqual(calls[0][1], "api.telegram.org")
        method, path, body, headers = calls[1]
        self.assertEqual(method, "POST")
        self.assertTrue(path.startswith(f"/bot{TOKEN}/getMe"))
        self.assertEqual(json.loads(body.decode()), {})
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_api_error_is_sanitized(self):
        class Response:
            status = 403

            def read(self):
                return json.dumps({
                    "ok": False,
                    "error_code": 403,
                    "description": TOKEN,
                }).encode()

        class Connection:
            def __init__(self, host, timeout=None):
                pass

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return Response()

            def close(self):
                pass

        api = BotAPI(
            environ={BOT_TOKEN_ENV: TOKEN}, connection_factory=Connection
        )
        with self.assertRaises(BotAPIError) as raised:
            api.get_me()
        self.assertNotIn(TOKEN, str(raised.exception))
        self.assertIn("403", str(raised.exception))

    def test_nonascii_token_transport_error_is_sanitized(self):
        token = "123456789:ä" + "AbC-" * 8

        class Connection:
            def __init__(self, host, timeout=None):
                pass

            def request(self, method, path, body=None, headers=None):
                raise UnicodeEncodeError("ascii", path, 3, 8, "non-ascii")

            def close(self):
                pass

        api = BotAPI(environ={BOT_TOKEN_ENV: token}, connection_factory=Connection)
        with self.assertRaises(BotAPIError) as raised:
            api.get_me()
        self.assertNotIn(token, str(raised.exception))

    def test_malformed_send_envelope_or_success_is_uncertain(self):
        def api_returning(payload):
            class Response:
                status = 200

                def read(self):
                    return json.dumps(payload).encode()

            class Connection:
                def __init__(self, host, timeout=None):
                    pass

                def request(self, *args, **kwargs):
                    pass

                def getresponse(self):
                    return Response()

                def close(self):
                    pass

            return BotAPI(
                environ={BOT_TOKEN_ENV: TOKEN}, connection_factory=Connection
            )

        for payload in ([], {"result": {}}, {"ok": "true", "result": {}},
                        {"ok": True, "result": {}}):
            with self.subTest(payload=payload):
                with self.assertRaises(AmbiguousSendError):
                    api_returning(payload).send(f"telegram:{CHAT}", "hello")


class TestTelegramBot(TelegramBotFixture):
    def test_disabled_does_no_token_lookup_or_network(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("network used")

        api = BotAPI(environ={}, connection_factory=forbidden)
        bot = self.make_bot(api=api, enabled=False)
        self.assertEqual(bot.poll_once()["outcome"], "disabled")
        self.assertEqual(bot.run(iterations=1)["outcome"], "disabled")

    def test_bad_user_chat_bot_anonymous_and_sender_chat_do_not_dispatch(self):
        updates = [
            message_update(1, "/status", user=USER + 1),
            message_update(2, "/status", chat=CHAT + 1),
            message_update(3, "/status", sender={"id": USER, "is_bot": True}),
            message_update(4, "/status", sender={"id": USER}),
            message_update(5, "/status"),
        ]
        updates[3]["message"]["from"] = {"id": USER, "is_bot": False}
        updates[3]["message"]["sender_chat"] = {"id": CHAT}
        updates[4]["message"]["from"]["id"] = str(USER)
        result = self.poll(updates)
        self.assertEqual(result["processed"], 5)
        self.assertEqual(
            [u["outcome"] for u in result["updates"]], ["ignored"] * 5
        )
        self.assertEqual(self.store.control_rows(), [])
        self.assertEqual(self.store.notification_rows(), [])
        self.assertEqual(self.api.sent, [])

    def test_selection_and_plain_reply_share_web_thread(self):
        result = self.select()
        self.assertEqual(result["updates"][0]["reason"], "selected")
        reply = self.poll([message_update(2, "please inspect the failure")])
        self.assertEqual(reply["updates"][0]["reason"], "queued")
        web = ConversationService(
            self.control,
            source="dashboard:test",
            authenticate=lambda context: Actor(self.repo_id, "luongnv89"),
        )
        thread = web.thread(
            object(), repo_id=self.repo_id, work_key=self.work
        )
        self.assertEqual(thread[0]["text"], "please inspect the failure")
        self.assertEqual(thread[0]["attempt_id"], "one")
        self.assertEqual(self.api.sent[-1][0], f"telegram:{CHAT}")

    def test_restart_and_replayed_update_never_duplicate_effect(self):
        self.select(1)
        first = self.poll([message_update(2, "durable note")])
        self.assertEqual(first["updates"][0]["reason"], "queued")
        count = len(self.store._rows("conversation_receipts"))
        # Simulate a crash window by rewinding only the checkpoint: the
        # stable bot:update_id receipt still prevents a second effect.
        key = f"telegram-bot-next-offset:{BOT_ID}"
        with self.store.transact() as tx:
            tx._q("UPDATE meta SET v=2 WHERE k=?", (key,))
        restarted = self.make_bot(api=self.api)
        replay = self.poll([message_update(2, "durable note")], bot=restarted)
        self.assertEqual(replay["updates"][0]["reason"], "duplicate")
        self.assertEqual(len(self.store._rows("conversation_receipts")), count)
        # Once the checkpoint has advanced, Telegram's redelivery is
        # rejected before it reaches the conversation service at all.
        self.api.updates = [message_update(2, "durable note")]
        rejected = restarted.poll_once(poll_timeout_s=0)["updates"][0]
        self.assertEqual(rejected["reason"], "replayed-update")
        self.assertEqual(len(self.store._rows("conversation_receipts")), count)

    def test_revoked_user_or_chat_allowlist_stops_dispatch(self):
        self.select(1)
        self.eff["authorization"]["telegram_users"] = []
        revoked_user = self.poll([message_update(2, "/status")])
        self.assertEqual(revoked_user["updates"][0]["outcome"], "ignored")
        self.eff["authorization"]["telegram_users"] = [USER]
        self.eff["authorization"]["telegram_chats"] = []
        revoked_chat = self.poll([message_update(3, "/status")])
        self.assertEqual(revoked_chat["updates"][0]["outcome"], "ignored")
        self.assertEqual(len(self.store.control_rows()), 0)

    def test_competing_poller_is_excluded_by_lock(self):
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(PollerConflict):
            self.bot.run(iterations=1, interval_s=0)
        fcntl.flock(fd, fcntl.LOCK_UN)

    def test_poll_outage_leaves_offset_unchanged(self):
        self.select(1)
        key = f"telegram-bot-next-offset:{BOT_ID}"
        before = self.store._q("SELECT v FROM meta WHERE k=?", (key,)).fetchone()[0]
        self.api.poll_error = BotAPIError("offline")
        result = self.bot.poll_once(poll_timeout_s=0)
        self.assertEqual(result["outcome"], "poll-failed")
        after = self.store._q("SELECT v FROM meta WHERE k=?", (key,)).fetchone()[0]
        self.assertEqual(after, before)

    def test_stale_and_unauthorized_controls_fail_and_never_approve(self):
        self.select(1)
        # The selection is bound at selection time. An external pause
        # changes the control revision, so a later cancel is stale.
        self.store.set_pause(self.work, "requested", detail="external")
        stale = self.poll([message_update(2, "/cancel")])
        self.assertEqual(stale["updates"][0]["reason"], "stale-target")
        self.assertIsNone(self.store.fence_state(self.work))
        unauthorized = self.poll([
            message_update(3, "/pause", user=USER + 1),
            message_update(4, "/approve"),
        ])
        self.assertEqual(unauthorized["updates"][0]["outcome"], "ignored")
        self.assertEqual(unauthorized["updates"][1]["reason"], "unsupported-action")
        self.assertEqual(self.store.approval_decision_rows(), [])
        self.assertFalse(self.store.fence_state(self.work))

    def test_steer_and_retry_are_bound_to_the_selection(self):
        self.select(1)
        steered = self.poll([message_update(2, "/steer revised acceptance criteria")])
        self.assertEqual(steered["updates"][0]["reason"], "accepted")
        self.assertEqual(len(self.store.steer_rows()), 1)

        other = self._accept(2)
        self.store.activate_work(other)
        self.store.begin_attempt(other, "implementation", "retry-attempt")
        self.store.end_attempt("retry-attempt")
        self.store.set_work_state(other, "completed")
        self.poll([message_update(3, f"/select {other}")])
        retried = self.poll([message_update(4, "/retry")])
        self.assertEqual(retried["updates"][0]["reason"], "accepted")
        self.assertEqual(
            self.registrations.get(self.repo_id)["active_generation"], 2
        )

    def test_revoked_operator_skips_response_retry_until_reauthorized(self):
        self.api.send_error = RuntimeError("down")
        self.select(1)
        row = self.store.notification_rows()[0]
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.clock[0] += 30
        self.api.send_error = None
        actors = list(self.eff["authorization"]["github_actors"])
        self.eff["authorization"]["github_actors"] = []
        self.api.updates = [message_update(2, "/status")]
        revoked = self.bot.poll_once(poll_timeout_s=0)
        self.assertEqual(revoked["updates"][0]["outcome"], "ignored")
        row = self.store.notification_rows()[0]
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(self.api.sent, [])

        self.eff["authorization"]["github_actors"] = actors
        self.api.updates = []
        self.bot.poll_once(poll_timeout_s=0)
        row = self.store.notification_rows()[0]
        self.assertEqual(row["state"], "delivered")
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(len(self.api.sent), 1)

    def test_registration_removal_prevents_pause_and_response_retry(self):
        self.api.send_error = RuntimeError("down")
        self.select(1)
        row = self.store.notification_rows()[0]
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.clock[0] += 30
        self.api.send_error = None

        fresh = RegistrationStore(self.registrations.path)
        fresh.begin_removal(self.repo_id, removed_by="luongnv89")
        result = self.poll([message_update(2, "/pause")])
        self.assertEqual(result["updates"][0]["outcome"], "ignored")
        self.assertEqual(result["updates"][0]["reason"], "unauthorized-sender")
        self.assertEqual(self.store.control_rows(), [])
        row = self.store.notification_rows()[0]
        self.assertEqual(row["state"], "pending")
        self.assertEqual(row["attempts"], 1)
        self.assertEqual(self.api.sent, [])

    def test_external_work_drift_refreshes_without_denial(self):
        self.select(1)
        fresh = RegistrationStore(self.registrations.path)
        fresh.record_work(self.repo_id, "ext-work")
        status = self.poll([message_update(2, "/status")])
        self.assertEqual(status["updates"][0]["reason"], "answered")
        self.assertIn(
            "ext-work", self.registrations.get(self.repo_id)["work"]
        )
        paused = self.poll([message_update(3, "/pause")])
        self.assertEqual(paused["updates"][0]["reason"], "accepted")
        self.assertIn(
            "ext-work", self.registrations.get(self.repo_id)["work"]
        )

        bump = RegistrationStore(self.registrations.path)
        bump.authorize_generation(
            self.repo_id, self.eff, authorized_by="actor:external-review"
        )
        denied = self.poll([message_update(4, "/status")])
        self.assertEqual(denied["updates"][0]["outcome"], "ignored")
        self.assertEqual(denied["updates"][0]["reason"], "unauthorized-sender")

    def test_retry_flush_stops_when_first_send_revokes_registration(self):
        self.api.send_error = RuntimeError("down")
        self.select(1)
        self.poll([message_update(2, "first note")])
        rows = self.store.notification_rows()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["state"] == "pending" for row in rows))
        self.clock[0] += 30
        self.api.send_error = None
        fresh = RegistrationStore(self.registrations.path)

        original_send = self.api.send

        def removing_send(dest, text):
            fresh.begin_removal(self.repo_id, removed_by="luongnv89")
            return original_send(dest, text)

        self.api.send = removing_send
        self.api.updates = []
        self.bot.poll_once(poll_timeout_s=0)
        rows = self.store.notification_rows()
        self.assertEqual(
            sorted(row["state"] for row in rows), ["delivered", "pending"]
        )
        self.assertEqual(len(self.api.sent), 1)

    def test_independent_generation_bump_blocks_stale_pause(self):
        self.select(1)
        fresh = RegistrationStore(self.registrations.path)
        bumped = fresh.authorize_generation(
            self.repo_id, self.eff, authorized_by="actor:external-review"
        )
        self.assertEqual(bumped["generation"], 2)
        result = self.poll([message_update(2, "/pause")])
        self.assertEqual(result["updates"][0]["outcome"], "ignored")
        self.assertEqual(result["updates"][0]["reason"], "unauthorized-sender")
        self.assertEqual(self.store.control_rows(), [])

    def test_registration_removal_prevents_control_retry(self):
        other = self._accept(2)
        self.store.activate_work(other)
        self.store.begin_attempt(other, "implementation", "retry-attempt")
        self.store.end_attempt("retry-attempt")
        self.store.set_work_state(other, "completed")
        self.poll([message_update(1, f"/select {other}")])
        generation = self.registrations.get(self.repo_id)["active_generation"]

        fresh = RegistrationStore(self.registrations.path)
        fresh.begin_removal(self.repo_id, removed_by="luongnv89")
        result = self.poll([message_update(2, "/retry")])
        self.assertEqual(result["updates"][0]["outcome"], "ignored")
        self.assertEqual(result["updates"][0]["reason"], "unauthorized-sender")
        current = RegistrationStore(self.registrations.path).get(self.repo_id)
        self.assertEqual(current["active_generation"], generation)

    def test_changed_or_unreadable_live_manifest_denies_authentication(self):
        self.select(1)
        manifest = self.repo_dir / ".factory-kit.yml"
        text = manifest.read_text()
        manifest.write_text(
            text.replace("telegram_users: [123456789]", "telegram_users: []")
        )
        self.assertEqual(
            self.effective_loader()["authorization"]["telegram_users"], []
        )
        changed = self.poll([message_update(2, "/status")])
        self.assertEqual(changed["updates"][0]["outcome"], "ignored")
        self.assertEqual(changed["updates"][0]["reason"], "unauthorized-sender")

        manifest.write_text("factory_kit: 99\n")
        with self.assertRaises(run_cli.Refusal):
            self.effective_loader()
        unreadable = self.poll([message_update(3, "/status")])
        self.assertEqual(unreadable["updates"][0]["outcome"], "ignored")
        self.assertEqual(unreadable["updates"][0]["reason"], "unauthorized-sender")

    def test_overlapping_run_same_store_bot_distinct_lock_paths(self):
        class StartedAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self.started = threading.Event()

            def get_updates(self, *, offset=None, timeout_s=30):
                self.started.set()
                return []

        first_api = StartedAPI()
        first = self.make_bot(
            api=first_api,
            lock_path=str(Path(self.tmp.name) / "first.lock"),
        )
        stop = threading.Event()
        errors = []

        def run_first():
            try:
                first.run(
                    interval_s=0.01,
                    poll_timeout_s=0,
                    stop_event=stop,
                )
            except Exception as exc:  # pragma: no cover - diagnostic path
                errors.append(exc)

        thread = threading.Thread(target=run_first)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        self.addCleanup(stop.set)
        self.assertTrue(first_api.started.wait(1.0))
        second = self.make_bot(
            api=FakeAPI(),
            lock_path=str(Path(self.tmp.name) / "second.lock"),
        )
        with self.assertRaises(PollerConflict):
            second.poll_once(poll_timeout_s=0)
        with self.assertRaises(PollerConflict):
            second.run(iterations=1, interval_s=0, poll_timeout_s=0)
        stop.set()
        thread.join(2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

    def test_getme_outage_is_sanitized_poll_failure(self):
        api = FakeAPI()
        api.me_error = BotAPIError("telegram api unreachable")
        bot = self.make_bot(api=api)
        result = bot.run(iterations=1, interval_s=0, poll_timeout_s=0)
        self.assertEqual(result["outcome"], "poll-failed")
        self.assertEqual(result["polls"], 0)
        self.assertEqual(result["reason"], "telegram api unreachable")
        once = bot.poll_once(poll_timeout_s=0)
        self.assertEqual(once["outcome"], "poll-failed")
        self.assertEqual(once["reason"], "telegram api unreachable")

    def test_pause_resume_and_retry_use_selected_revision(self):
        self.select(1)
        paused = self.poll([message_update(2, "/pause")])
        self.assertEqual(paused["updates"][0]["reason"], "accepted")
        self.assertEqual(
            self.store.pause_info(self.work)["pause_state"], "requested"
        )
        # The old snapshot is now stale; selecting again rebinds it.
        stale = self.poll([message_update(3, "/resume")])
        self.assertEqual(stale["updates"][0]["reason"], "stale-target")
        self.select(4)
        resumed = self.poll([message_update(5, "/resume")])
        self.assertEqual(resumed["updates"][0]["reason"], "accepted")
        self.assertEqual(
            self.store.pause_info(self.work)["pause_state"], "resumed"
        )


class TestBotSelectionPersistence(TelegramBotFixture):
    def test_selection_survives_bot_restart_scoped_to_identity(self):
        self.select(1)
        restarted = self.make_bot(api=self.api)
        status = self.poll([message_update(2, "/status")], bot=restarted)
        self.assertEqual(status["updates"][0]["reason"], "answered")
        other_user = self.poll([message_update(3, "/status", user=USER)])
        self.assertEqual(other_user["updates"][0]["reason"], "answered")
        # A different bot identity has no selection for the same user/chat.
        other_api = FakeAPI()
        other_api.get_me = lambda: {"id": BOT_ID + 1}
        other = self.make_bot(api=other_api)
        missing = self.poll([message_update(4, "/status")], bot=other)
        self.assertEqual(missing["updates"][0]["reason"], "no-selection")


class TimeoutConnection:
    instances = []

    def __init__(self, host, timeout=None):
        self.host = host
        self.timeout = timeout
        self.instances.append(self)

    def request(self, *args, **kwargs):
        raise TimeoutError("timed out")

    def close(self):
        pass


class MalformedSuccessConnection:
    instances = []

    def __init__(self, host, timeout=None):
        self.instances.append(self)

    def request(self, *args, **kwargs):
        pass

    def getresponse(self):
        class Response:
            status = 200

            def read(self):
                return json.dumps({"ok": True, "result": {}}).encode()

        return Response()

    def close(self):
        pass


class TestUncertainDirectSend(ControlFixture):
    def test_timeout_is_terminal_uncertain_not_retried_and_redacted(self):
        api = BotAPI(
            environ={BOT_TOKEN_ENV: TOKEN}, connection_factory=TimeoutConnection
        )
        store_work = self._accept(9)
        service = NotificationService(
            self.store, api, configs={self.repo_id: self.eff}, now=self._now
        )
        out = service.notify(
            "telegram-bot-response",
            "bot:timeout",
            "low",
            destination_ref=f"telegram:{CHAT}",
            body="operator response",
            work_key=store_work,
        )
        self.assertEqual(out["outcome"], "uncertain")
        row = self.store.get_notification(out["notification_id"])
        self.assertEqual(row["state"], "uncertain")
        self.assertEqual(row["terminal_outcome"], "uncertain")
        self.assertIsNone(row["next_attempt_epoch"])
        self.assertNotIn(TOKEN, str(row))
        self.assertEqual(service.flush(), [])
        self.assertEqual(len(TimeoutConnection.instances), 1)
        events = self.store.event_rows("notification_uncertain")
        self.assertEqual(len(events), 1)
        self.assertNotIn(TOKEN, str(events))

    def test_malformed_success_is_uncertain_not_retried(self):
        api = BotAPI(
            environ={BOT_TOKEN_ENV: TOKEN},
            connection_factory=MalformedSuccessConnection,
        )
        work = self._accept(10)
        service = NotificationService(
            self.store, api, configs={self.repo_id: self.eff}, now=self._now
        )
        out = service.notify(
            "telegram-bot-response",
            "bot:malformed",
            "low",
            destination_ref=f"telegram:{CHAT}",
            body="operator response",
            work_key=work,
        )
        self.assertEqual(out["outcome"], "uncertain")
        row = self.store.get_notification(out["notification_id"])
        self.assertEqual(row["state"], "uncertain")
        self.assertIsNone(row["next_attempt_epoch"])
        self.assertEqual(service.flush(), [])
        self.assertEqual(len(MalformedSuccessConnection.instances), 1)


if __name__ == "__main__":
    unittest.main()
