"""Private per-work threads shared by trusted transport adapters.

Construct one service per source namespace (include the tenant/channel if
message IDs are only unique there). The adapter verifies transport context
and maps the sender to a manifest principal, never from the message body.
Workers without a registered live port pull notes for their exact attempt.
No worker call runs inside a DB lock.
"""

from dataclasses import dataclass
from hashlib import sha256
import json

from factory_kit.config import schema
from factory_kit.control import commands, steering
from factory_kit.durable.store import _utcnow
from factory_kit.execution.harness import Capability, HarnessRegistry
from factory_kit.execution.worker import WorkerError


@dataclass(frozen=True)
class Actor:
    repo_id: str
    github_actor: str


def _ref(*parts):
    return sha256(json.dumps(parts).encode()).hexdigest()


def _reject(reason):
    return {"ok": False, "outcome": "rejected", "reason": reason}


class ConversationService:
    """Authenticated command ingress and private mailbox.

    ``authenticate(context)`` returns an Actor or None. Only the adapter
    supplies context, source and message_id. Work commands use the existing
    control handlers; decisions remain exclusive to approval adapters.
    """

    def __init__(self, control, *, source: str, authenticate, harnesses=None):
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source required")
        self.control = control
        self.source = source
        self.authenticate = authenticate
        self.harnesses = dict(harnesses or {})

    def _project(self, repo_id):
        if not isinstance(repo_id, str):
            return None
        effective = self.control.configs.get(repo_id)
        reg = self.control.registrations.get(repo_id)
        if (
            not effective
            or not reg
            or any(reg.get(k) for k in ("tombstone", "removal", "upgrade"))
        ):
            return None
        if effective.get("authorization", {}).get("execution_opt_in") is not True:
            return None
        return effective, reg["active_generation"]

    def _authorize(self, context, repo_id):
        actor = self.authenticate(context)
        if not isinstance(actor, Actor) or actor.repo_id != repo_id:
            return None
        project = self._project(repo_id)
        if not project:
            return None
        effective, generation = project
        if not schema.is_execution_authorized(
            effective, github_actor=actor.github_actor
        ):
            return None
        return actor, effective, generation

    def _selection(self, tx, work):
        """Snapshot the control boundary, including gaps between attempts."""
        key = work["work_key"]
        active = sorted(tx.active_attempt_ids(key))
        last = tx._q(
            "SELECT attempt_id,state FROM attempt_ledger WHERE "
            "work_key=? ORDER BY rowid DESC LIMIT 1",
            (key,),
        ).fetchone()
        pause = tx.pause_info(key)
        fence = tx.fence_state(key)
        pending = tx.pending_steer(key)
        state = work["state"]
        revision = _ref(
            key,
            work["generation"],
            state,
            active,
            last,
            pause,
            fence,
            pending,
            work.get("context_fingerprint"),
        )
        actions = []
        attempt = active[0] if len(active) == 1 else None
        if not pending and len(active) <= 1:
            if not active and state in ("completed", "canceled", "parked", "blocked"):
                if not fence or tx.replacement_eligible(key):
                    actions.append("retry")
            if not (fence or {}).get("fenced"):
                if state in ("pending", "active"):
                    paused = pause["pause_state"] in ("requested", "paused")
                    actions.extend(["resume" if paused else "pause", "cancel"])
                    if attempt and state == "active":
                        actions.extend(["message", "steer"])
                elif state == "completed" and last and last[1] == "completed":
                    attempt = last[0]
                    actions.append("follow-up")
        return {
            "revision": revision,
            "state": state,
            "attempt": attempt,
            "actions": actions,
            "pause": pause["pause_state"],
        }

    def selection(self, context, *, repo_id, work_key):
        auth = self._authorize(context, repo_id)
        if auth:
            with self.control.store.transact() as tx:
                work = tx.get_work(work_key)
                if (
                    work
                    and work["repo_id"] == repo_id
                    and work["generation"] == auth[2]
                ):
                    return self._selection(tx, work)
        return None

    def handle(
        self,
        context,
        message_id: str,
        *,
        repo_id: str,
        work_key: str,
        action="message",
        attempt_id=None,
        text=None,
        expected_revision=None,
    ):
        """Submit a note, explicit follow-up, or structured control action."""
        auth = self._authorize(context, repo_id)
        if not auth:
            return _reject("not-authorized")
        actor, effective, generation = auth
        if not isinstance(work_key, str):
            return _reject("invalid-target")
        if (
            not isinstance(message_id, str)
            or not message_id.strip()
            or len(message_id) > 512
        ):
            return _reject("no-message-id")
        note = action in ("message", "follow-up")
        if not note and action not in (
            "status",
            "pause",
            "resume",
            "cancel",
            "retry",
            "steer",
        ):
            return _reject("unsupported-action")
        if note or action == "steer":
            if not isinstance(attempt_id, str) or not attempt_id:
                return _reject("attempt-required")
            if (
                not isinstance(text, str)
                or not text.strip()
                or len(text) > commands.CRITERIA_MAX_CHARS
            ):
                return _reject("invalid-text")
        elif attempt_id is not None or text is not None:
            return _reject("unexpected-fields")

        receipt = "thread:" + _ref(self.source, message_id)
        actor_ref = "actor:" + _ref(actor.github_actor)

        def current(tx, key):
            row = tx.get_work(key)
            if key != work_key or not row or not self._authorize(context, repo_id):
                return False
            target = self._selection(tx, row)
            return (
                target["revision"] == expected_revision
                and action in target["actions"]
                and self._project(repo_id)[1] == generation
            )

        with self.control.store.transact() as tx:
            work = tx.get_work(work_key)
            if not work or work["repo_id"] != repo_id:
                return _reject("invalid-target")
            prior = tx._q(
                "SELECT work_key,attempt_id,actor_ref,action,state FROM "
                "conversation_receipts WHERE receipt=?",
                (receipt,),
            ).fetchone()
            if prior:
                if prior[:4] != (work_key, attempt_id, actor_ref, action):
                    return _reject("message-conflict")
                state = prior[4]
                return {
                    "ok": state
                    not in ("dispatching", "rejected", "sending", "uncertain"),
                    "outcome": "duplicate",
                    "recorded_outcome": state,
                }

            if work["generation"] != generation:
                return _reject("invalid-target")
            if expected_revision is not None and not current(tx, work_key):
                return _reject("stale-target")
            if attempt_id and not self._target(
                tx, work, attempt_id, follow_up=action == "follow-up"
            ):
                return _reject("stale-attempt")
            # Reserve commands before dispatch too: even after a crash
            # between a lane effect and its control record, a retry must
            # not repeat that effect. An unresolved dispatch is uncertain.
            state = (
                "follow-up"
                if action == "follow-up"
                else "queued"
                if note
                else "dispatching"
            )
            live = (
                self._live_port(effective, attempt_id) if action == "message" else None
            )
            if live:
                state = "sending"
            tx._q(
                "INSERT INTO conversation_receipts "
                "(receipt,work_key,attempt_id,actor_ref,action,state,received,seq)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (
                    receipt,
                    work_key,
                    attempt_id,
                    actor_ref,
                    action,
                    state,
                    self.control._now(),
                    tx.next_seq(),
                ),
            )
            if note:
                tx._q("INSERT INTO conversation_private VALUES (?,?)", (receipt, text))
                if not live:
                    return {"ok": True, "outcome": state, "receipt": receipt}

        if live:
            # The durable send claim is the delivery boundary. An ambiguous
            # failure (including a crash) must never fall back to a second
            # delivery on the next turn.
            port, handle = live
            try:
                port.send_message(handle, text)
            except Exception:
                state = "uncertain"
            else:
                state = "live"
            with self.control.store.transact() as tx:
                tx._q(
                    "UPDATE conversation_receipts SET state=? "
                    "WHERE receipt=? AND state='sending'",
                    (state, receipt),
                )
            return {"ok": state == "live", "outcome": state, "receipt": receipt}

        check = commands._typed(
            {
                "action": action,
                "repo_id": repo_id,
                "issue": work["issue"],
                "generation": generation,
                "criteria": text,
            },
            receipt,
            actor_ref,
            "source:" + _ref(self.source),
        )
        if not check["ok"]:
            return _reject(check["reason"])
        cmd = check["value"]
        cmd["conversation"] = True
        if expected_revision is not None:
            cmd["target_guard"] = current
        if attempt_id:
            cmd["attempt_id"] = attempt_id
        return self.control._dispatch(cmd, effective, _utcnow())

    def _live_port(self, effective, attempt_id):
        lane = self.control.lane
        if not lane or not self.harnesses or not steering.live_supported(effective):
            return None
        handle = lane._handles.get(attempt_id)
        if not handle or handle.attempt_id != attempt_id:
            return None
        registry = HarnessRegistry(effective["runtime"], self.harnesses)
        try:
            ports = registry.resolve(handle.role, required=[Capability.MESSAGING])
        except WorkerError:
            return None
        if ports.adapter is not lane.worker or ports.messaging is None:
            return None
        return ports.messaging, handle

    @staticmethod
    def _target(tx, work, attempt_id, *, follow_up=False):
        key = work["work_key"]
        if (tx.fence_state(key) or {}).get("fenced") or tx.pending_steer(key):
            return False
        if follow_up:
            last = tx._q(
                "SELECT attempt_id,state FROM attempt_ledger "
                "WHERE work_key=? ORDER BY rowid DESC LIMIT 1",
                (key,),
            ).fetchone()
            return work["state"] == "completed" and last == (attempt_id, "completed")
        return work["state"] == "active" and attempt_id in tx.active_attempt_ids(key)

    def take(self, *, repo_id, work_key, attempt_id):
        """Trusted runtime port: take notes once at this attempt's next turn."""
        project = self._project(repo_id)
        if not project or not isinstance(work_key, str):
            return []
        _, generation = project
        with self.control.store.transact() as tx:
            work = tx.get_work(work_key)
            if (
                not work
                or work["repo_id"] != repo_id
                or work["generation"] != generation
                or not self._target(tx, work, attempt_id)
            ):
                return []
            rows = tx._q(
                "SELECT receipt,body FROM conversation_receipts JOIN "
                "conversation_private USING(receipt) WHERE work_key=? "
                "AND attempt_id=? AND state='queued' ORDER BY seq",
                (work_key, attempt_id),
            ).fetchall()
            tx._q(
                "UPDATE conversation_receipts SET state='next-turn' WHERE "
                "work_key=? AND attempt_id=? AND state='queued'",
                (work_key, attempt_id),
            )
            return [{"receipt": key, "text": text} for key, text in rows]

    def thread(self, context, *, repo_id, work_key):
        """Read retained conversation in commit order, never across repos."""
        auth = self._authorize(context, repo_id)
        if not auth or not isinstance(work_key, str):
            return []
        with self.control.store.transact() as tx:
            work = tx.get_work(work_key)
            if not work or work["repo_id"] != repo_id:
                return []
            return [
                {"attempt_id": attempt, "state": state, "text": text}
                for attempt, state, text in tx._q(
                    "SELECT attempt_id,state,body FROM conversation_receipts "
                    "JOIN conversation_private USING(receipt) "
                    "WHERE work_key=? ORDER BY seq",
                    (work_key,),
                ).fetchall()
            ]
