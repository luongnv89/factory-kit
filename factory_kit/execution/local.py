#!/usr/bin/env python3
"""Local fixture worker protocol.

This module is deliberately import-free of factory-kit internals: the
supervisor executes it as a fixed script with ``python -I -S`` and an
empty environment. The task description reaches the worker only as
stdin bytes; it is digested as inert data and is never interpreted as a
shell command or written back out.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time

LOCAL_PREFIX = "local:"
DEFAULT_DURATION_S = 1.0
MAX_DURATION_S = 10.0
BEAT_INTERVAL_S = 0.05


def is_local_authority(authority_key) -> bool:
    return isinstance(authority_key, str) and \
        authority_key.startswith(LOCAL_PREFIX)


def is_local_work_key(work_key) -> bool:
    return isinstance(work_key, str) and work_key.startswith(LOCAL_PREFIX)


def local_repository_id(common_dir) -> str:
    digest = hashlib.sha256(str(common_dir).encode("utf-8")).hexdigest()
    return f"{LOCAL_PREFIX}{digest}"


def local_task_key(common_dir, task_id) -> str:
    digest = hashlib.sha256(
        (str(common_dir) + "\0" + str(task_id)).encode("utf-8")).hexdigest()
    return f"{LOCAL_PREFIX}{digest}"


def safe_name(text) -> str:
    return "".join(c if c.isalnum() or c in "._-" else "-" for c in str(text))


def atomic_write(path, data: bytes) -> None:
    """Write bytes atomically inside ``path``'s directory."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_json(path, payload) -> None:
    atomic_write(path, json.dumps(payload, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8"))


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _receipt(session_dir, handle, data_digest, started, *, canceled,
             exit_code):
    payload = {
        "version": 1,
        "attempt_id": handle["attempt_id"],
        "session_id": handle["session_id"],
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        "input_sha256": data_digest,
        "active_seconds": max(0.0, time.time() - started),
        "canceled": canceled,
        "exit_code": int(exit_code),
        "completed_epoch": time.time(),
    }
    atomic_json(os.path.join(session_dir, "receipt.json"), payload)


def fixture_main(argv=None, *, duration=DEFAULT_DURATION_S, fail=False,
                 ignore_cancel=False) -> int:
    """Run the bounded local fixture worker.

    The fixed argv is ``fixture <session-dir>``. The worker never executes
    or evals its input and never interprets control directives in it;
    it records only the input digest and its detached working directory,
    emits heartbeats while its bounded wait runs, and
    writes one completion receipt before exiting.
    """
    argv = list(sys.argv if argv is None else argv)
    if len(argv) != 2:
        return 2
    session_dir = os.path.abspath(argv[1])
    handle = read_json(os.path.join(session_dir, "handle.json"))
    if handle is None or not handle.get("attempt_id") or \
            not handle.get("session_id"):
        return 2
    data = sys.stdin.buffer.read()
    data_digest = hashlib.sha256(data).hexdigest()
    duration = min(MAX_DURATION_S, max(0.0, float(duration)))
    started = time.time()
    deadline = started + duration
    cancel_path = os.path.join(session_dir, "cancel.requested")
    beat = 0

    def write_beat():
        nonlocal beat
        beat += 1
        atomic_json(os.path.join(session_dir, "heartbeat.json"), {
            "version": 1,
            "attempt_id": handle["attempt_id"],
            "session_id": handle["session_id"],
            "pid": os.getpid(),
            "epoch": time.time(),
            "seq": beat,
        })

    write_beat()
    canceled = False
    while time.time() < deadline:
        if not ignore_cancel and os.path.exists(cancel_path):
            canceled = True
            break
        time.sleep(min(BEAT_INTERVAL_S, max(0.0, deadline - time.time())))
        write_beat()
    if not ignore_cancel and os.path.exists(cancel_path):
        canceled = True
    code = 1 if fail and not canceled else 0
    _receipt(session_dir, handle, data_digest, started,
             canceled=canceled, exit_code=code)
    return code


if __name__ == "__main__":
    raise SystemExit(fixture_main())
