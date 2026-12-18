#!/usr/bin/env python3
"""Opt-in standalone Telegram Bot API adapter (issue #224).

The adapter polls Telegram directly — no browser, webhook, Hermes
gateway, or third-party package. It is intentionally separate from the
legacy Hermes notification transport. The token is read lazily from the
process environment inside :class:`BotAPI` and is never accepted as a
constructor argument, written to the store, logged, or included in an
exception message.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import http.client
from contextlib import contextmanager
from hashlib import sha256
import json
import os
import socket
import time
from pathlib import Path

from factory_kit.config import schema
from factory_kit.config.registration import RegistrationStore
from factory_kit.config.schema import is_execution_authorized
from factory_kit.control import ControlService
from factory_kit.control.conversation import Actor, ConversationService
from factory_kit.durable.store import _utcnow
from factory_kit.notifications.outbox import (
    DESTINATION_REF_RE,
    AmbiguousSendError,
    NotificationService,
)

__all__ = [
    "BOT_TOKEN_ENV",
    "BotAPI",
    "BotAPIError",
    "PollerConflict",
    "TelegramBot",
    "main",
]

BOT_TOKEN_ENV = "FACTORYKIT_TELEGRAM_BOT_TOKEN"


class BotAPIError(RuntimeError):
    """A sanitized Bot API failure; transport details never carry secrets."""


class PollerConflict(RuntimeError):
    """Another process holds this bot's polling lock."""


class BotAPI:
    """Minimal synchronous Bot API client over ``api.telegram.org``.

    ``connection_factory`` is the test seam. Production uses one
    :class:`http.client.HTTPSConnection` per POST and the host is fixed —
    redirects and caller-supplied endpoints are deliberately impossible.
    """

    host = "api.telegram.org"

    def __init__(
        self,
        *,
        token_env=BOT_TOKEN_ENV,
        environ=None,
        connection_factory=None,
        timeout_s=35.0,
    ):
        self.token_env = token_env
        self._environ = environ if environ is not None else os.environ
        self._factory = connection_factory
        self.timeout_s = float(timeout_s)

    def _token(self):
        token = self._environ.get(self.token_env, "")
        if not token.strip():
            raise BotAPIError(f"environment variable {self.token_env} is not set")
        return token.strip()

    def _connection(self):
        if self._factory is not None:
            return self._factory(self.host, timeout=self.timeout_s)
        return http.client.HTTPSConnection(self.host, timeout=self.timeout_s)

    def _post(self, method, payload, *, ambiguous=False):
        path = f"/bot{self._token()}/{method}"
        body = json.dumps(payload, separators=(",", ":")).encode()
        conn = None
        try:
            conn = self._connection()
            conn.request(
                "POST",
                path,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                },
            )
            response = conn.getresponse()
            status = int(response.status)
            raw = response.read()
        except (OSError, ValueError, http.client.HTTPException, socket.timeout, TimeoutError):
            if ambiguous:
                raise AmbiguousSendError("send outcome uncertain") from None
            raise BotAPIError("telegram api unreachable") from None
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if ambiguous and status >= 500:
            raise AmbiguousSendError("send outcome uncertain") from None
        if status != 200:
            raise BotAPIError(f"telegram api http {status}") from None
        try:
            answer = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            if ambiguous:
                raise AmbiguousSendError("send outcome uncertain") from None
            raise BotAPIError("telegram api malformed response") from None
        if (not isinstance(answer, dict)
                or type(answer.get("ok")) is not bool):
            if ambiguous:
                raise AmbiguousSendError("send outcome uncertain") from None
            raise BotAPIError("telegram api malformed response") from None
        if answer["ok"] is not True:
            code = answer.get("error_code")
            suffix = f" {code}" if isinstance(code, int) else ""
            raise BotAPIError(f"telegram api refused{suffix}") from None
        return answer.get("result")

    def get_me(self):
        result = self._post("getMe", {})
        if not isinstance(result, dict) or type(result.get("id")) is not int:
            raise BotAPIError("telegram api malformed bot identity")
        return result

    def get_updates(self, *, offset=None, timeout_s=30):
        payload = {
            "timeout": int(timeout_s),
            "allowed_updates": ["message"],
        }
        if offset is not None:
            payload["offset"] = int(offset)
        result = self._post("getUpdates", payload)
        if not isinstance(result, list):
            raise BotAPIError("telegram api malformed updates")
        return result

    def send_message(self, chat_id, text):
        return self._post(
            "sendMessage",
            {"chat_id": int(chat_id), "text": text, "disable_web_page_preview": True},
            ambiguous=True,
        )

    def send(self, destination_ref, text):
        """Outbox transport seam: definitive refusal is False; ambiguity raises."""
        destination_ref = str(destination_ref or "").strip()
        if not DESTINATION_REF_RE.match(destination_ref):
            return False
        if not isinstance(text, str) or not text.strip():
            return False
        try:
            result = self.send_message(int(destination_ref.split(":", 1)[1]), text)
        except BotAPIError:
            return False
        if not isinstance(result, dict) or type(result.get("message_id")) is not int:
            raise AmbiguousSendError("send outcome uncertain") from None
        return True

    __call__ = send


class TelegramBot:
    """Long-polling control adapter bound to one repo, operator and chat."""

    def __init__(
        self,
        *,
        api,
        store,
        control,
        notifier,
        repo_id,
        github_actor,
        telegram_user,
        destination_chat,
        lock_path=None,
        enabled=True,
        effective_loader=None,
    ):
        self.api = api
        self.store = store
        self.control = control
        self.notifier = notifier
        self.repo_id = repo_id
        self.github_actor = github_actor
        self.telegram_user = telegram_user
        self.destination_chat = destination_chat
        self.lock_path = lock_path
        self.enabled = enabled
        self._bot_id = None
        effective = control.configs.get(repo_id)
        if effective is None:
            raise ValueError("unregistered repo")
        self._startup_policy_digest = schema.policy_digest(effective)
        self._effective_loader = effective_loader
        if control.registrations.get(repo_id) is None:
            raise ValueError("unregistered repo")
        auth = effective.get("authorization") or {}
        if type(telegram_user) is not int:
            raise ValueError("telegram user must be an integer")
        if telegram_user not in auth.get("telegram_users", []):
            raise ValueError("telegram user is not allowlisted")
        if type(destination_chat) is not int:
            raise ValueError("destination chat must be an integer")
        if destination_chat not in auth.get("telegram_chats", []):
            raise ValueError("destination chat is not allowlisted")
        if github_actor not in auth.get("github_actors", []):
            raise ValueError("operator is not allowlisted")
        if not is_execution_authorized(effective, github_actor=github_actor):
            raise ValueError("operator is not execution-authorized")
        self.conversation = ConversationService(
            control, source="telegram", authenticate=self._authenticate
        )

    def _registration_authorized(self):
        try:
            current = RegistrationStore(
                self.control.registrations.path
            ).get(self.repo_id)
        except Exception:
            return False
        if (current is None
                or current != self.control.registrations.get(self.repo_id)):
            return False
        readiness = current.get("readiness") or {}
        if (readiness.get("verdict") != "ready"
                or readiness.get("dispatch") != "allowed"):
            return False
        if any(current.get(k)
               for k in ("tombstone", "removal", "upgrade", "pending_policy")):
            return False
        generations = current.get("generations")
        if not isinstance(generations, list) or not generations:
            return False
        latest = generations[-1]
        if current.get("active_generation") != latest.get("generation"):
            return False
        return latest.get("policy_digest") == self._startup_policy_digest

    def _fresh_policy_digest(self):
        try:
            if self._effective_loader is None:
                fresh = self.control.configs.get(self.repo_id)
            else:
                fresh = self._effective_loader()
            if not isinstance(fresh, dict):
                return None
            return schema.policy_digest(fresh)
        except Exception:
            return None

    def _operator_authorized(self):
        if not self._registration_authorized():
            return False
        if self._fresh_policy_digest() != self._startup_policy_digest:
            return False
        effective = self.control.configs.get(self.repo_id) or {}
        return is_execution_authorized(
            effective,
            github_actor=self.github_actor,
            telegram_user=self.telegram_user,
            telegram_chat=self.destination_chat,
        )

    def _authenticate(self, context):
        if not isinstance(context, dict) or context.get("repo_id") != self.repo_id:
            return None
        if not self._operator_authorized():
            return None
        user = context.get("user_id")
        chat = context.get("chat_id")
        effective = self.control.configs.get(self.repo_id) or {}
        auth = effective.get("authorization") or {}
        users = {u for u in auth.get("telegram_users", []) if type(u) is int}
        chats = {c for c in auth.get("telegram_chats", []) if type(c) is int}
        if (
            type(user) is int
            and type(chat) is int
            and user == self.telegram_user
            and user in users
            and chat == self.destination_chat
            and chat in chats
        ):
            return Actor(self.repo_id, self.github_actor)
        return None

    def _identity(self):
        if self._bot_id is None:
            self._bot_id = int(self.api.get_me()["id"])
        return self._bot_id

    def _offset_key(self):
        return f"telegram-bot-next-offset:{self._identity()}"

    def _receipt_id(self, update_id):
        return f"bot:{self._identity()}:{int(update_id)}"

    def _next_offset(self):
        row = self.store._q(
            "SELECT v FROM meta WHERE k=?", (self._offset_key(),)
        ).fetchone()
        return None if row is None else int(row[0])

    def _advance_offset(self, update_id):
        wanted = int(update_id) + 1
        with self.store.transact() as tx:
            key = self._offset_key()
            row = tx._q("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
            current = None if row is None else int(row[0])
            if current is None or wanted > current:
                tx._q(
                    "INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)",
                    (key, wanted),
                )

    def _database_path(self):
        rows = self.store._q("PRAGMA database_list").fetchall()
        for row in rows:
            if len(row) >= 3 and row[1] == "main" and row[2]:
                return os.path.realpath(row[2])
        raise ValueError("telegram bot requires a file-backed store")

    def _canonical_lock_path(self, bot_id):
        return (
            f"{self._database_path()}.telegram-bot-{int(bot_id)}.lock"
        )

    @staticmethod
    def _lock_fd(path):
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise PollerConflict(
                    "another telegram poller holds the lock"
                ) from None
            raise
        return fd

    @contextmanager
    def _polling_locks(self):
        paths = [self._canonical_lock_path(self._identity())]
        if self.lock_path:
            optional = os.path.realpath(self.lock_path)
            if optional not in {os.path.realpath(path) for path in paths}:
                paths.append(optional)
        fds = []
        try:
            for path in paths:
                fds.append(self._lock_fd(path))
            yield
        finally:
            for fd in reversed(fds):
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(fd)

    def poll_once(self, *, poll_timeout_s=30):
        """Poll once under the canonical bot/database lock.

        Disabled is an explicit no-op: no token lookup and no connection.
        A poll failure leaves the durable offset untouched.
        """
        if not self.enabled:
            return {"outcome": "disabled", "processed": 0, "updates": []}
        try:
            with self._polling_locks():
                return self._poll_once(poll_timeout_s=poll_timeout_s)
        except BotAPIError as exc:
            return {
                "outcome": "poll-failed",
                "processed": 0,
                "updates": [],
                "reason": str(exc),
            }

    def _poll_once(self, *, poll_timeout_s=30):
        if not self.enabled:
            return {"outcome": "disabled", "processed": 0, "updates": []}
        try:
            offset = self._next_offset()
            updates = self.api.get_updates(offset=offset, timeout_s=poll_timeout_s)
        except BotAPIError as exc:
            return {
                "outcome": "poll-failed",
                "processed": 0,
                "updates": [],
                "reason": str(exc),
            }
        results = []
        for update in updates:
            results.append(self._process_update(update))
        # Retry only this bot's response rows, and only while its operator
        # mapping remains authorized. The shared outbox may contain
        # approval/park traffic owned by the live driver or rows for another
        # bot sharing this chat; polling must never drain those.
        if self._operator_authorized():
            self.notifier.flush(
                kind="telegram-bot-response",
                destination_ref=f"telegram:{self.destination_chat}",
                identity_prefix=f"bot:{self._identity()}:",
            )
        return {"outcome": "polled", "processed": len(results), "updates": results}

    def _process_update(self, update):
        if not isinstance(update, dict) or type(update.get("update_id")) is not int:
            return {"outcome": "ignored", "reason": "malformed-update"}
        update_id = update["update_id"]
        offset = self._next_offset()
        if offset is not None and update_id < offset:
            return {
                "outcome": "rejected",
                "reason": "replayed-update",
                "update_id": update_id,
            }
        result = self._handle_message(update)
        self._advance_offset(update_id)
        result["update_id"] = update_id
        return result

    @staticmethod
    def _message_context(update):
        message = update.get("message")
        if not isinstance(message, dict):
            return None, "not-a-message"
        if message.get("sender_chat") is not None:
            return None, "sender-chat-rejected"
        sender = message.get("from")
        chat = message.get("chat")
        if not isinstance(sender, dict) or sender.get("is_bot") is not False:
            return None, "bot-or-anonymous-sender"
        user = sender.get("id")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        text = message.get("text")
        if type(user) is not int or type(chat_id) is not int:
            return None, "anonymous-or-noninteger-sender"
        if not isinstance(text, str) or not text.strip():
            return None, "no-text"
        return {
            "repo_id": None,
            "user_id": user,
            "chat_id": chat_id,
            "text": text.strip(),
        }, None

    def _handle_message(self, update):
        context, reason = self._message_context(update)
        if context is None:
            return {"outcome": "ignored", "reason": reason}
        context["repo_id"] = self.repo_id
        if self._authenticate(context) is None:
            return {"outcome": "ignored", "reason": "unauthorized-sender"}
        text = context["text"]
        if text.startswith("/select") and (
            text == "/select" or text[len("/select")].isspace()
        ):
            return self._select(context, update["update_id"], text)
        if text == "/status":
            return self._control(context, update["update_id"], "status")
        action = next(
            (
                verb
                for verb in ("pause", "resume", "cancel", "retry")
                if text == "/" + verb
            ),
            None,
        )
        if action:
            return self._control(context, update["update_id"], action)
        if text == "/steer" or text.startswith("/steer "):
            criteria = text[len("/steer") :].strip()
            return self._control(
                context, update["update_id"], "steer", text=criteria
            )
        if text.startswith("/"):
            return self._reply(
                context,
                update["update_id"],
                "Unsupported command. Approval and rejection are not available "
                "through Telegram; use the operator CLI.",
                reason="unsupported-action",
            )
        return self._note(context, update["update_id"])

    @staticmethod
    def _scope_ref(kind, value):
        return sha256(f"telegram-{kind}:{int(value)}".encode()).hexdigest()

    def _selection_row(self, context):
        row = self.store._q(
            "SELECT work_key,revision,attempt_id,actions FROM "
            "telegram_bot_selections WHERE bot_id=? AND repo_id=? AND "
            "user_ref=? AND chat_ref=?",
            (
                str(self._identity()),
                self.repo_id,
                self._scope_ref("user", context["user_id"]),
                self._scope_ref("chat", context["chat_id"]),
            ),
        ).fetchone()
        if row is None:
            return None
        try:
            actions = json.loads(row[3])
        except ValueError:
            actions = []
        return {
            "work_key": row[0],
            "revision": row[1],
            "attempt_id": row[2],
            "actions": actions if isinstance(actions, list) else [],
        }

    def _save_selection(self, context, selection):
        with self.store.transact() as tx:
            tx._q(
                "INSERT OR REPLACE INTO telegram_bot_selections "
                "(bot_id,repo_id,user_ref,chat_ref,work_key,revision,"
                "attempt_id,actions,seq,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    str(self._identity()),
                    self.repo_id,
                    self._scope_ref("user", context["user_id"]),
                    self._scope_ref("chat", context["chat_id"]),
                    selection["work_key"],
                    selection["revision"],
                    selection.get("attempt"),
                    json.dumps(selection.get("actions") or []),
                    tx.next_seq(),
                    _utcnow(),
                ),
            )

    def _select(self, context, update_id, text):
        parts = text.split()
        if len(parts) != 2:
            return self._reply(
                context,
                update_id,
                "Usage: /select <work_key>",
                reason="invalid-selection",
            )
        work_key = parts[1]
        selected = self.conversation.selection(
            context, repo_id=self.repo_id, work_key=work_key
        )
        if selected is None:
            return self._reply(
                context,
                update_id,
                "Selection rejected: unknown, unauthorized, or stale work.",
                reason="selection-rejected",
            )
        selected["work_key"] = work_key
        self._save_selection(context, selected)
        actions = ",".join(selected.get("actions") or []) or "none"
        return self._reply(
            context,
            update_id,
            f"Selected {work_key}. State: {selected['state']}; actions: {actions}.",
            reason="selected",
            work_key=work_key,
        )

    def _note(self, context, update_id):
        selected = self._selection_row(context)
        if selected is None:
            return self._reply(
                context,
                update_id,
                "No task selected. Use /select <work_key> first.",
                reason="no-selection",
            )
        action = next(
            (a for a in ("message", "follow-up") if a in selected["actions"]),
            None,
        )
        if action is None or not selected.get("attempt_id"):
            return self._reply(
                context,
                update_id,
                "The selected task is not accepting replies; select it again "
                "or use /status.",
                reason="reply-unavailable",
                work_key=selected["work_key"],
            )
        result = self.conversation.handle(
            context,
            self._receipt_id(update_id),
            repo_id=self.repo_id,
            work_key=selected["work_key"],
            action=action,
            attempt_id=selected["attempt_id"],
            text=context["text"],
            expected_revision=selected["revision"],
        )
        return self._reply(
            context,
            update_id,
            self._result_text(result),
            reason=result.get("reason") or result.get("outcome"),
            work_key=selected["work_key"],
        )

    def _control(self, context, update_id, action, *, text=None):
        selected = self._selection_row(context)
        if selected is None:
            return self._reply(
                context,
                update_id,
                "No task selected. Use /select <work_key> first.",
                reason="no-selection",
            )
        if action == "steer" and not text:
            return self._reply(
                context,
                update_id,
                "Usage: /steer <revised acceptance criteria>",
                reason="invalid-text",
                work_key=selected["work_key"],
            )
        kwargs = {}
        if action != "status":
            kwargs["expected_revision"] = selected["revision"]
        if action == "steer":
            kwargs["attempt_id"] = selected.get("attempt_id")
            kwargs["text"] = text
        result = self.conversation.handle(
            context,
            self._receipt_id(update_id),
            repo_id=self.repo_id,
            work_key=selected["work_key"],
            action=action,
            **kwargs,
        )
        return self._reply(
            context,
            update_id,
            self._result_text(result),
            reason=result.get("reason") or result.get("outcome"),
            work_key=selected["work_key"],
        )

    @staticmethod
    def _result_text(result):
        if isinstance(result.get("text"), str) and result["text"].strip():
            return result["text"]
        outcome = result.get("outcome", "rejected")
        reason = result.get("reason")
        return f"{outcome}" + (f": {reason}" if reason else "")

    def _reply(self, context, update_id, text, *, reason, work_key=None):
        if not self._operator_authorized():
            return {
                "outcome": "ignored",
                "reason": "unauthorized-sender",
                "delivery": "not-attempted",
            }
        outcome = self.notifier.notify(
            "telegram-bot-response",
            self._receipt_id(update_id),
            "low",
            destination_ref=f"telegram:{self.destination_chat}",
            body=text,
            work_key=work_key,
        )
        return {
            "outcome": "handled",
            "reason": reason,
            "delivery": outcome.get("outcome"),
        }

    def run(self, *, interval_s=1.0, poll_timeout_s=30, iterations=None, stop_event=None):
        """Poll under the canonical and optional flocks for their lifetime."""
        if not self.enabled:
            return {"outcome": "disabled", "polls": 0, "processed": 0}
        try:
            with self._polling_locks():
                polls = processed = failures = 0
                while iterations is None or polls < iterations:
                    if stop_event is not None and stop_event.is_set():
                        break
                    result = self._poll_once(poll_timeout_s=poll_timeout_s)
                    polls += 1
                    processed += int(result.get("processed", 0))
                    failures += int(result.get("outcome") == "poll-failed")
                    if iterations is None or polls < iterations:
                        time.sleep(interval_s)
                outcome = "poll-failed" if failures and failures == polls else "stopped"
                return {
                    "outcome": outcome,
                    "polls": polls,
                    "processed": processed,
                    "poll_failures": failures,
                }
        except BotAPIError as exc:
            return {
                "outcome": "poll-failed",
                "polls": 0,
                "processed": 0,
                "poll_failures": 1,
                "reason": str(exc),
            }


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m factory_kit.notifications.telegram_bot",
        description="Opt-in direct Telegram Bot API long-polling adapter.",
    )
    parser.add_argument("--repo", required=True, help="registered checkout path")
    parser.add_argument("--board", default=None, help="Hermes board override")
    parser.add_argument("--profile", default="default")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--github-actor", required=True,
                        help="allowlisted GitHub operator mapped to the Telegram user")
    parser.add_argument("--telegram-user", required=True, type=int,
                        help="one allowlisted numeric Telegram user ID")
    parser.add_argument("--chat", required=True, type=int,
                        help="one allowlisted Telegram chat; all replies stay here")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--poll-timeout", type=int, default=30)
    parser.add_argument("--once", action="store_true", help="poll once and exit")
    parser.add_argument("--lock-file", default=None)
    return parser


def main(argv=None):
    """CLI entry point. The driver supplies the registered control lane."""
    args = build_parser().parse_args(argv)
    from factory_kit.run import cli as run_cli

    try:
        driver = run_cli.build(args, recover=False)
    except run_cli.Refusal as exc:
        print(f"telegram bot refused: {exc.reason}: {exc.detail or exc}")
        return 1
    repo_id = driver.effective["identity"]["repo_id"]
    api = BotAPI(timeout_s=max(5.0, float(args.poll_timeout) + 5.0))
    notifier = NotificationService(
        driver.store, api, configs={repo_id: driver.effective}
    )
    control = ControlService(
        driver.store,
        driver.services.lane,
        driver.registrations,
        {repo_id: driver.effective},
        preview=driver.services.preview,
    )
    state_lock = args.lock_file or str(
        Path(run_cli._state_dir(args)) / "telegram-bot.lock"
    )
    try:
        bot = TelegramBot(
            api=api,
            store=driver.store,
            control=control,
            notifier=notifier,
            repo_id=repo_id,
            github_actor=args.github_actor,
            telegram_user=args.telegram_user,
            destination_chat=args.chat,
            lock_path=state_lock,
            effective_loader=lambda: run_cli._manifest(
                os.path.abspath(args.repo), run_cli._state_dir(args)
            ),
        )
        result = bot.run(
            interval_s=args.interval,
            poll_timeout_s=args.poll_timeout,
            iterations=1 if args.once else None,
        )
    except (ValueError, PollerConflict) as exc:
        print(f"telegram bot refused: {exc}")
        return 1
    finally:
        driver.store.close()
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("outcome") != "poll-failed" else 4


if __name__ == "__main__":
    raise SystemExit(main())
