"""Experimental offline Pi worker — issue #220, never a production adapter."""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import selectors
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from factory_kit.execution.worker import (
    SessionHandle,
    WorkerError,
    WorkerPort,
    candidate_result,
)
from factory_kit.execution.workspace import Workspace

FIXED_PROMPT = 'Return exactly {"verdict":"completed"} as JSON.'
PI_FLAGS = (
    "--mode", "json",
    "--no-session",
    "--no-tools",
    "--no-extensions",
    "--no-mcp",
    "--no-skills",
    "--no-prompt-templates",
    "--no-themes",
    "--no-context-files",
)
MAX_OUTPUT_BYTES = 1024 * 1024


def validate_wall_seconds(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise WorkerError("Pi wall limit must be finite and positive") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise WorkerError("Pi wall limit must be finite and positive")
    return seconds


_LOCAL_IDS = ("local:pi", "pi-smoke")
NAMESPACE_FLAGS = (
    "--user",
    "--map-current-user",
    "--net",
    "--mount",
    "--pid",
    "--fork",
    "--kill-child=KILL",
    "--ipc",
    "--uts",
)


class PiLabOwnership:
    """Private capability created only by pi_local.PiLab."""

    def __init__(self):
        self.worker_reserved = False
        self.binding = {}


def _object_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise WorkerError("Pi JSON contains duplicate keys")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise WorkerError("Pi JSON is not strict")


def _loads_strict_json(text):
    return json.loads(
        text,
        object_pairs_hook=_object_without_duplicates,
        parse_constant=_reject_json_constant,
    )


class PiWorker(WorkerPort):
    """One-at-a-time offline protocol worker for the synthetic Pi lab.

    Construction requires the explicit local experimental opt-in. The
    class is intentionally unregistered: it implements only WorkerPort,
    never result lookup, recovery, triage or messaging.
    """

    def __init__(self, lab, *, experimental=False):
        if experimental is not True:
            raise WorkerError("experimental Pi worker requires explicit opt-in")
        ownership = getattr(lab, "_pi_ownership", None)
        if type(ownership) is not PiLabOwnership:
            raise WorkerError("Pi worker requires an initialized PiLab")
        workers = getattr(lab, "_workers", None)
        if not isinstance(workers, list):
            raise WorkerError("Pi lab worker registry is unavailable")
        if ownership.worker_reserved:
            raise WorkerError("Pi lab already has its single worker")
        self._lab = lab
        self._validate_lab_structure()
        wall_seconds = validate_wall_seconds(lab.wall_seconds)
        ownership.worker_reserved = True
        workers.append(self)
        self.workspace = lab.workspace
        self.jail = lab.jail
        self.wall_seconds = wall_seconds
        self.output_limit = MAX_OUTPUT_BYTES
        self.fence_seconds = 1.0
        self._active = None
        self._seen_ids = set()
        self._last_generation = 0
        self._quarantined = False

    @property
    def quarantined(self):
        return self._quarantined

    @property
    def model_calls(self):
        return None

    def _validate_lab_structure(self):
        lab = self._lab
        try:
            paths = {
                "root": lab.root,
                "repo": lab.repo,
                "work": lab.work,
            }
        except AttributeError as exc:
            raise WorkerError("Pi lab is not initialized") from exc
        if lab._cleaned or not isinstance(lab.workspace, Workspace) or lab.initial_checkout is None:
            raise WorkerError("Pi lab is not initialized")
        if paths["work"] != paths["root"] / "work":
            raise WorkerError("Pi lab work path mismatch")
        if Path(lab.workspace.path) != paths["work"] or Path(lab.workspace.repo) != paths["repo"]:
            raise WorkerError("Pi lab workspace binding mismatch")
        for name, path in paths.items():
            if not isinstance(path, Path) or path.is_symlink() or not path.is_dir():
                raise WorkerError(f"Pi lab {name} is missing or unsafe")

    def _validate_workspace(self, *, clean=False):
        self._validate_lab_structure()
        self._lab._validate_binding()
        checkout = self.workspace.prepare(create=False)
        if clean and self.workspace._git(
            self.workspace.path, "status", "--porcelain", "--ignored"
        ):
            raise WorkerError("Pi workspace is dirty")
        return checkout

    def _validate_context(self, ctx):
        if (ctx.work_key, ctx.task_id) != _LOCAL_IDS:
            raise WorkerError("not the synthetic local Pi task")
        if ctx.issue != 0 or ctx.runtime != "pi" or ctx.role != "implementation":
            raise WorkerError("nonlocal Pi dispatch context")
        if ctx.runtime_role not in (None, "implementation"):
            raise WorkerError("unsupported Pi runtime role")
        if ctx.tools_allow or ctx.skill is not None or ctx.plan is not None or ctx.findings:
            raise WorkerError("Pi dispatch carries unsupported authority or payload")
        if not isinstance(ctx.generation, int) or isinstance(ctx.generation, bool) or ctx.generation <= 0:
            raise WorkerError("Pi generation must be positive")
        if ctx.generation <= self._last_generation:
            raise WorkerError("stale Pi generation")
        if Path(ctx.workspace) != Path(self.workspace.path):
            raise WorkerError("Pi workspace mismatch")
        for label, value in (("session", ctx.session_id), ("attempt", ctx.attempt_id)):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value or ""):
                raise WorkerError(f"invalid Pi {label} id")
            if (label, value) in self._seen_ids:
                raise WorkerError(f"replayed Pi {label} id")

    def _build_command(self):
        return [
            "/usr/bin/unshare",
            *NAMESPACE_FLAGS,
            f"--root={self.jail}",
            "--wd=/work",
            "--",
            "/bin/node",
            "/pi/dist/bundle/cli.js",
            *PI_FLAGS,
            FIXED_PROMPT,
        ]

    def _fresh_state(self):
        try:
            state = Path(tempfile.mkdtemp(dir=self.jail, prefix="state-"))
            home = state / "home"
            tmp = state / "tmp"
            home.mkdir(mode=0o700)
            tmp.mkdir(mode=0o1777)
            home.chmod(0o700)
            tmp.chmod(0o1777)
        except OSError as exc:
            raise WorkerError("cannot create fresh Pi state") from exc
        return state.name

    @staticmethod
    def _environment(state_name):
        return {
            "HOME": f"/{state_name}/home",
            "TMPDIR": f"/{state_name}/tmp",
            "PATH": "/bin",
            "PI_OFFLINE": "1",
            "LC_ALL": "C",
        }

    def start(self, ctx):
        if self._active is not None or self._quarantined:
            raise WorkerError("Pi worker cannot start a new attempt")
        wall_seconds = min(
            validate_wall_seconds(self.wall_seconds),
            validate_wall_seconds(self._lab.wall_seconds),
        )
        self._validate_context(ctx)
        self._validate_workspace(clean=True)
        self.jail = self._lab._new_jail()
        state_name = self._fresh_state()
        handle = SessionHandle(
            session_id=ctx.session_id,
            attempt_id=ctx.attempt_id,
            role=ctx.role,
            started_epoch=time.time(),
            runtime_ref=secrets.token_hex(16),
        )
        argv = self._build_command()
        now = time.monotonic()
        attempt = {
            "ctx": ctx,
            "handle": handle,
            "started_monotonic": now,
            "deadline": now + wall_seconds,
        }
        proc = None
        # Refuse cleanup even if launch is interrupted before Popen returns ownership.
        self._quarantined = True
        try:
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=self.jail / "work",
                    env=self._environment(state_name),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError as exc:
                raise WorkerError("cannot launch isolated Pi runtime") from exc
            attempt.update(proc=proc, pgid=proc.pid)
            self._active = attempt
            self._seen_ids.update(
                {("session", ctx.session_id), ("attempt", ctx.attempt_id)}
            )
            self._last_generation = ctx.generation
            self._quarantined = False
            return handle
        except BaseException as primary:
            self._quarantined = True
            if proc is not None:
                attempt.update(proc=proc, pgid=proc.pid)
                self._active = attempt
                try:
                    self._fence_active(attempt)
                except Exception:
                    primary.add_note("Pi process fencing failed")
            raise

    def _exact_active(self, handle):
        active = self._active
        if active is None:
            raise WorkerError("Pi session is not active")
        # The caller only receives the returned immutable value; exact field
        # equality is the stale/replay fence.
        stored = active.get("handle")
        if handle != stored:
            raise WorkerError("stale or unknown Pi session handle")
        if self._quarantined:
            raise WorkerError("Pi lab is quarantined after uncertain termination")
        return active

    def heartbeat(self, handle):
        active = self._exact_active(handle)
        if time.monotonic() > active["deadline"]:
            raise WorkerError("Pi session deadline exceeded")
        try:
            exited = self._exited_nonreaping(active["proc"])
        except (OSError, WorkerError):
            self._quarantined = True
            raise
        if exited:
            raise WorkerError("Pi process is not live")

    @staticmethod
    def _exited_nonreaping(proc):
        try:
            info = os.waitid(
                os.P_PID,
                proc.pid,
                os.WEXITED | os.WNOHANG | os.WNOWAIT,
            )
        except ChildProcessError as exc:
            raise WorkerError("Pi process ownership is uncertain") from exc
        return info is not None

    def _group_exists(self, pgid):
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    @staticmethod
    def _signal_group(pgid, sig):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return True
        except (OSError, PermissionError):
            return False
        return True

    def _reap_after_signal(self, proc):
        deadline = time.monotonic() + self.fence_seconds
        while time.monotonic() < deadline and not self._exited_nonreaping(proc):
            time.sleep(0.01)
        if not self._exited_nonreaping(proc):
            return False
        try:
            proc.wait(timeout=0)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return True

    def _group_gone_after_reap(self, pgid):
        deadline = time.monotonic() + self.fence_seconds
        while time.monotonic() < deadline:
            if not self._group_exists(pgid):
                return True
            time.sleep(0.01)
        return not self._group_exists(pgid)

    def _fence_process(self, proc, pgid):
        # Signal only while the unreaped leader still reserves its process-group
        # ID. After reaping, the group is observed but never signaled again.
        if proc.returncode is not None:
            return "uncertain"
        self._exited_nonreaping(proc)
        if self._group_exists(pgid) and not self._signal_group(pgid, signal.SIGTERM):
            return "uncertain"
        deadline = time.monotonic() + self.fence_seconds
        while time.monotonic() < deadline and not self._exited_nonreaping(proc):
            time.sleep(0.01)
        if self._group_exists(pgid) and not self._signal_group(pgid, signal.SIGKILL):
            return "uncertain"
        if not self._reap_after_signal(proc):
            return "uncertain"
        return "confirmed" if self._group_gone_after_reap(pgid) else "uncertain"

    def _fence_exited_process(self, proc, pgid):
        # The leader has exited but remains unreaped, so the original group ID
        # is still reserved. Fence any pipe-holding descendants before reaping.
        if proc.returncode is not None:
            return "uncertain"
        self._exited_nonreaping(proc)
        if self._group_exists(pgid) and not self._signal_group(pgid, signal.SIGKILL):
            return "uncertain"
        if not self._reap_after_signal(proc):
            return "uncertain"
        return "confirmed" if self._group_gone_after_reap(pgid) else "uncertain"

    def _fence_active(self, active, *, exited=False):
        proc = active["proc"]
        try:
            if exited:
                fencing = self._fence_exited_process(proc, active["pgid"])
            else:
                fencing = self._fence_process(proc, active["pgid"])
            # A killed unshare supervisor cannot attest that namespace init finished
            # tearing down descendants outside its original process group.
            if fencing == "confirmed" and (
                proc.returncode is None
                or (proc.args[0] == "/usr/bin/unshare" and proc.returncode < 0)
            ):
                fencing = "uncertain"
        except BaseException:
            self._quarantined = True
            self._close_process_pipes(proc)
            raise
        if fencing != "confirmed":
            self._quarantined = True
        self._close_process_pipes(proc)
        if fencing == "confirmed" and self._active is active:
            self._active = None
        return fencing

    @staticmethod
    def _close_pipe(pipe):
        if pipe is not None and not pipe.closed:
            try:
                pipe.close()
            except OSError:
                pass

    def _close_process_pipes(self, proc):
        self._close_pipe(proc.stdout)
        self._close_pipe(proc.stderr)

    def _read_bounded(self, proc, deadline):
        streams = {proc.stdout: bytearray(), proc.stderr: bytearray()}
        timed_out = oversized = read_failed = False
        selector = selectors.DefaultSelector()
        try:
            selector.register(proc.stdout, selectors.EVENT_READ)
            selector.register(proc.stderr, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                used = sum(len(data) for data in streams.values())
                if used > self.output_limit:
                    oversized = True
                    break
                events = selector.select(min(0.05, remaining))
                for key, _ in events:
                    want = min(65536, self.output_limit + 1 - used)
                    if want <= 0:
                        oversized = True
                        continue
                    try:
                        chunk = os.read(key.fileobj.fileno(), want)
                    except OSError:
                        read_failed = True
                        break
                    if chunk:
                        streams[key.fileobj].extend(chunk)
                        used += len(chunk)
                    else:
                        selector.unregister(key.fileobj)
                if read_failed or oversized:
                    break
                if sum(len(data) for data in streams.values()) > self.output_limit:
                    oversized = True
                    break
                if self._exited_nonreaping(proc) and not selector.get_map():
                    break
        finally:
            selector.close()
        if read_failed:
            raise WorkerError("Pi output stream could not be read")
        return (
            bytes(streams[proc.stdout]),
            bytes(streams[proc.stderr]),
            timed_out,
            oversized,
        )

    @staticmethod
    def _strict_json_lines(raw):
        if not raw or b"\r" in raw or not raw.endswith(b"\n"):
            raise WorkerError("Pi session output malformed or truncated")
        lines = raw[:-1].split(b"\n")
        events = []
        for line in lines:
            if not line.startswith(b"{") or not line.endswith(b"}"):
                raise WorkerError("Pi session line is not a strict JSON object")
            try:
                event = _loads_strict_json(line.decode("utf-8"))
            except (RecursionError, UnicodeDecodeError, ValueError) as exc:
                raise WorkerError("Pi session line is malformed JSON") from exc
            if not isinstance(event, dict):
                raise WorkerError("Pi session line is not an object")
            events.append(event)
        return events

    @staticmethod
    def _assistant_payload(message):
        if (
            message.get("stopReason") != "stop"
            or message.get("errorMessage")
            or message.get("deferred")
        ):
            raise WorkerError("Pi result did not stop cleanly")
        content = message.get("content")
        if not isinstance(content, list) or len(content) != 1:
            raise WorkerError("Pi result is ambiguous")
        part = content[0]
        if (
            not isinstance(part, dict)
            or set(part) != {"type", "text"}
            or part.get("type") != "text"
            or not isinstance(part.get("text"), str)
        ):
            raise WorkerError("Pi result is not exact text")
        try:
            payload = _loads_strict_json(part["text"])
        except (RecursionError, ValueError) as exc:
            raise WorkerError("Pi result payload is malformed") from exc
        if not isinstance(payload, dict) or set(payload) != {"verdict"}:
            raise WorkerError("Pi result payload is not the exact schema")
        verdict = payload["verdict"]
        if verdict not in ("completed", "failed", "blocked"):
            raise WorkerError("Pi result verdict is unsupported")
        return verdict

    @staticmethod
    def _event_type(event):
        event_type = event.get("type")
        if not isinstance(event_type, str):
            raise WorkerError("Pi event type is missing or malformed")
        return event_type

    @staticmethod
    def _prompt_content(content):
        return content in (
            FIXED_PROMPT,
            [{"type": "text", "text": FIXED_PROMPT}],
        )

    @staticmethod
    def _user_message(event):
        message = event.get("message")
        if (
            not isinstance(message, dict)
            or message.get("role") != "user"
            or not PiWorker._prompt_content(message.get("content"))
        ):
            raise WorkerError("Pi prompt echo is missing or altered")
        return message

    @staticmethod
    def _parse_session(raw):
        events = PiWorker._strict_json_lines(raw)
        if len(events) < 10:
            raise WorkerError("Pi session is incomplete")
        session = events[0]
        if (
            PiWorker._event_type(session) != "session"
            or session.get("version") != 3
            or not isinstance(session.get("id"), str)
            or not session["id"]
            or session.get("cwd") != "/work"
        ):
            raise WorkerError("Pi session header mismatch")
        expected = {
            1: "agent_start",
            2: "turn_start",
            3: "message_start",
            4: "message_end",
            5: "message_start",
        }
        for index, event_type in expected.items():
            if PiWorker._event_type(events[index]) != event_type:
                raise WorkerError("Pi session event ordering is invalid")
        PiWorker._user_message(events[3])
        user_end = PiWorker._user_message(events[4])
        assistant_start = events[5].get("message")
        if not isinstance(assistant_start, dict) or assistant_start.get("role") != "assistant":
            raise WorkerError("Pi assistant start is missing")

        index = 6
        while index < len(events) and PiWorker._event_type(events[index]) == "message_update":
            nested = events[index].get("assistantMessageEvent")
            nested_type = nested.get("type") if isinstance(nested, dict) else None
            if not isinstance(nested_type, str) or nested_type not in {
                "start",
                "text_start",
                "text_delta",
                "text_end",
                "done",
            }:
                raise WorkerError("Pi assistant stream is unsupported or failed")
            index += 1
        if index + 4 != len(events):
            raise WorkerError("Pi session event ordering is invalid")
        message_end, turn_end, agent_end, settled = events[index:]
        if PiWorker._event_type(message_end) != "message_end":
            raise WorkerError("Pi assistant result is missing")
        if PiWorker._event_type(turn_end) != "turn_end":
            raise WorkerError("Pi turn end is missing")
        if PiWorker._event_type(agent_end) != "agent_end":
            raise WorkerError("Pi agent end is missing")
        if PiWorker._event_type(settled) != "agent_settled":
            raise WorkerError("Pi settled event is missing")

        assistant = message_end.get("message")
        if not isinstance(assistant, dict) or assistant.get("role") != "assistant":
            raise WorkerError("Pi result role mismatch")
        verdict = PiWorker._assistant_payload(assistant)
        if turn_end.get("message") != assistant or turn_end.get("toolResults") != []:
            raise WorkerError("Pi turn end is inconsistent or used tools")
        if agent_end.get("willRetry") is not False:
            raise WorkerError("Pi session retried")
        end_messages = agent_end.get("messages")
        if not isinstance(end_messages, list) or len(end_messages) not in (1, 2):
            raise WorkerError("Pi agent end is malformed or ambiguous")
        if len(end_messages) == 1:
            terminal_user = None
            terminal_assistant = end_messages[0]
        else:
            terminal_user, terminal_assistant = end_messages
            if not isinstance(terminal_user, dict) or terminal_user != user_end:
                raise WorkerError("Pi terminal prompt is inconsistent")
        if terminal_assistant != assistant:
            raise WorkerError("Pi terminal result is inconsistent")
        if PiWorker._assistant_payload(terminal_assistant) != verdict:
            raise WorkerError("Pi terminal result is inconsistent")
        if settled.get("aborted") is not False:
            raise WorkerError("Pi session aborted")
        return verdict

    @staticmethod
    def _missing_auth_output(stdout, stderr):
        if b"No API key found for " in stderr:
            return True
        stripped = stdout.strip()
        if not stripped or b"\n" in stripped:
            return False
        try:
            event = _loads_strict_json(stripped.decode("utf-8"))
        except (RecursionError, UnicodeDecodeError, ValueError, WorkerError):
            return False
        return event == {"type": "error", "error": "missing-auth"}

    def collect(self, handle):
        active = self._exact_active(handle)
        proc = active["proc"]
        try:
            stdout, stderr, timed_out, oversized = self._read_bounded(
                proc, active["deadline"]
            )
        except BaseException as primary:
            try:
                self.terminate(handle)
            except Exception:
                primary.add_note("Pi process fencing failed")
            raise
        elapsed = max(0.0, time.monotonic() - active["started_monotonic"])
        if timed_out or oversized:
            self.terminate(handle)
            if timed_out:
                raise WorkerError("Pi session timed out")
            raise WorkerError("Pi session output exceeded its bound")
        if self._fence_active(active, exited=True) != "confirmed":
            raise WorkerError("Pi descendants could not be fenced")
        checkout = self._validate_workspace(clean=True)
        rc = proc.returncode
        if rc != 0:
            missing_auth = self._missing_auth_output(stdout, stderr)
            verdict = "blocked" if missing_auth else "failed"
            detail = (
                "provider authentication unavailable"
                if missing_auth
                else "Pi runtime exited nonzero"
            )
            return candidate_result(
                active["ctx"].role,
                verdict,
                detail=detail,
                active_seconds=elapsed,
                usage=None,
                metadata={},
                observed_head=checkout.head,
            )
        verdict = self._parse_session(stdout)
        return candidate_result(
            active["ctx"].role,
            verdict,
            detail="",
            active_seconds=elapsed,
            usage=None,
            metadata={},
            observed_head=checkout.head,
        )

    def terminate(self, handle):
        active = self._active
        if active is None or handle != active.get("handle"):
            return "uncertain"
        return self._fence_active(active)

    def _terminate_active(self):
        active = self._active
        if active is None:
            return None
        return self.terminate(active["handle"])
