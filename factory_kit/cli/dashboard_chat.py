"""Opt-in dashboard transport. Browser input never identifies a principal."""

from contextlib import closing
import hmac
import secrets
from threading import Lock

from factory_kit.approval.service import operator_permit
from factory_kit.config import schema
from factory_kit.config.registration import RegistrationStore
from factory_kit.control import ControlService
from factory_kit.control.conversation import Actor, ConversationService
from factory_kit.run import cli


class DashboardChat:
    def __init__(self, args):
        self.args = args
        self._key = secrets.token_bytes(32)
        self._lock = Lock()

    def reference(self, key):
        return hmac.digest(self._key, key.encode(), "sha256").hex()

    def __call__(self, ref, command=None):
        # Rebuild per request: fresh credential, policy, registration and
        # thread-local DB connection. Never run driver recovery or a tick.
        with self._lock:
            driver = cli.build(self.args, recover=False)
            with closing(driver.store):
                return self._request(driver, ref, command)

    def _request(self, driver, ref, command):
        effective = driver.effective
        repo = effective["identity"]["repo_id"]
        login = cli._verified_login(driver)
        if not login or operator_permit(effective, login, login):
            raise PermissionError
        actor = Actor(
            repo,
            next(
                str(a)
                for a in effective["authorization"]["github_actors"]
                if str(a).lower() == login.lower()
            ),
        )
        registration = driver.registrations.get(repo)
        if registration.get("pending_policy") or registration["generations"][-1][
            "policy_digest"
        ] != schema.policy_digest(effective):
            raise PermissionError

        def authenticate(context):
            # The registration store is a snapshot. Recheck even inside
            # the mutation transaction, before granting new authority.
            if (
                context is actor
                and RegistrationStore(driver.registrations.path).get(repo)
                == registration
            ):
                return actor
            return None

        control = ControlService(
            driver.store,
            driver.services.lane,
            driver.registrations,
            {repo: effective},
            preview=driver.services.preview,
        )
        channel = ConversationService(
            control, source="dashboard:" + repo, authenticate=authenticate
        )
        key = next(
            (
                w["work_key"]
                for w in driver.store.work_rows()
                if w["repo_id"] == repo and self.reference(w["work_key"]) == ref
            ),
            None,
        )
        if not key:
            raise PermissionError
        target = dict(repo_id=repo, work_key=key)
        view = channel.selection(actor, **target)
        if not view:
            raise PermissionError
        if command is None:
            view["actions"] = [
                a for a in view["actions"]
                if a in ("message", "follow-up", "pause", "resume", "cancel", "retry")
            ]
            view["history"] = channel.thread(actor, **target)
            for row in view["history"]:
                row["attempt_id"] = self.reference(row["attempt_id"])[:12]
            if view["attempt"]:
                view["attempt"] = self.reference(view["attempt"])[:12]
            return view

        action = command.get("action")
        if action not in ("message", "follow-up", "pause", "resume", "cancel", "retry"):
            return {"ok": False, "reason": "unsupported-action"}
        note = action in ("message", "follow-up")
        fields = {"id", "action", "revision", "confirmed"}
        if note:
            fields.add("text")
        if set(command) != fields or not isinstance(command["revision"], str):
            return {"ok": False, "reason": "invalid-fields"}
        if action != "message" and command["confirmed"] is not True:
            return {"ok": False, "reason": "confirmation-required"}
        if command["revision"] != view["revision"]:
            return {"ok": False, "reason": "stale-target"}
        result = channel.handle(
            actor,
            command["id"],
            **target,
            action=action,
            expected_revision=command["revision"],
            attempt_id=view["attempt"] if note else None,
            text=command.get("text"),
        )
        return {
            k: result[k]
            for k in ("ok", "outcome", "reason", "recorded_outcome", "termination")
            if k in result
        }
