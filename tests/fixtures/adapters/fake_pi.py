#!/usr/bin/env python3
"""Deterministic offline fake for tests/execution/test_pi_worker.py only."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

FIXED_PROMPT = 'Return exactly {"verdict":"completed"} as JSON.'
FLAGS = [
    "--mode", "json",
    "--no-session",
    "--no-tools",
    "--no-extensions",
    "--no-mcp",
    "--no-skills",
    "--no-prompt-templates",
    "--no-themes",
    "--no-context-files",
]


def write_line(obj):
    os.write(1, (json.dumps(obj, separators=(",", ":")) + "\n").encode())


def assistant_message(text):
    return {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "stopReason": "stop",
        "usage": {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "totalTokens": 0,
            "cost": {
                "input": 0,
                "output": 0,
                "cacheRead": 0,
                "cacheWrite": 0,
                "total": 0,
            },
        },
        "timestamp": 0,
    }


def session(
    verdict="completed",
    *,
    aborted=False,
    retry=False,
    tool_event=False,
    duplicate=False,
    prompt=FIXED_PROMPT,
    payload_override=None,
    terminal_payload_override=None,
    malformed_update_type=False,
    legacy_terminal=False,
):
    payload = payload_override or json.dumps({"verdict": verdict}, separators=(",", ":"))
    user_content = (
        prompt
        if prompt != FIXED_PROMPT or legacy_terminal
        else [{"type": "text", "text": prompt}]
    )
    user = {"role": "user", "content": user_content, "timestamp": 0}
    assistant = assistant_message(payload)
    terminal_assistant = (
        assistant if terminal_payload_override is None else assistant_message(terminal_payload_override)
    )
    write_line({"type": "session", "version": 3, "id": "fake-session", "cwd": "/work"})
    write_line({"type": "agent_start"})
    write_line({"type": "turn_start"})
    write_line({"type": "message_start", "message": user})
    write_line({"type": "message_end", "message": user})
    write_line({
        "type": "message_start",
        "message": {"role": "assistant", "content": [], "stopReason": "pending", "timestamp": 0},
    })
    if malformed_update_type:
        write_line({"type": ["message_update"]})
    else:
        write_line({
            "type": "message_update",
            "usage": assistant["usage"],
            "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": payload},
        })
    write_line({"type": "message_end", "message": assistant})
    write_line({"type": "turn_end", "message": assistant, "toolResults": []})
    if duplicate:
        write_line({"type": "message_end", "message": assistant})
    if tool_event:
        write_line({
            "type": "tool_execution_start",
            "toolCallId": "fake-call",
            "toolName": "bash",
            "args": {},
        })
    terminal_messages = (
        [terminal_assistant] if legacy_terminal else [user, terminal_assistant]
    )
    write_line({"type": "agent_end", "messages": terminal_messages, "willRetry": retry})
    write_line({"type": "agent_settled", "aborted": aborted})


def valid_invocation(scenario):
    if sys.argv[1:] != [scenario, *FLAGS, FIXED_PROMPT]:
        return False
    cwd = os.getcwd()
    if cwd != "/work" and os.path.basename(cwd) != "work":
        return False
    home = os.environ.get("HOME", "")
    tmp = os.environ.get("TMPDIR", "")
    if not home.startswith("/state-") or not home.endswith("/home"):
        return False
    state = home[len("/state-"):-len("/home")].strip("/")
    if not state or "/" in state or tmp != f"/state-{state}/tmp":
        return False
    expected = {
        "HOME": home,
        "TMPDIR": tmp,
        "PATH": "/bin",
        "PI_OFFLINE": "1",
        "LC_ALL": "C",
    }
    if dict(os.environ) != expected:
        return False
    # cwd is the isolated empty work directory, not the host Git worktree;
    # cwd.parent is the jail root containing state-*.
    root = Path(cwd).parent
    for inside in (home, tmp):
        host_path = root / inside.lstrip("/")
        if host_path.is_symlink() or not host_path.is_dir() or any(host_path.iterdir()):
            return False
    sensitive = ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH")
    return not any(any(mark in key for mark in sensitive) for key in os.environ)


def main():
    if len(sys.argv) < 2:
        return 64
    scenario = sys.argv[1]
    if not valid_invocation(scenario):
        return 90
    if scenario == "success":
        session()
        return 0
    if scenario == "verdict_failed":
        session("failed")
        return 0
    if scenario == "legacy_terminal":
        session(legacy_terminal=True)
        return 0
    if scenario == "malformed":
        os.write(1, b'{"type":"session",not-json}\n')
        return 0
    if scenario == "truncated":
        os.write(1, b'{"type":"session","version":3')
        return 0
    if scenario == "aborted":
        session(aborted=True)
        return 0
    if scenario == "retry":
        session(retry=True)
        return 0
    if scenario == "error_event":
        write_line({"type": "error", "error": "synthetic"})
        return 0
    if scenario == "tool_use":
        session(tool_event=True)
        return 0
    if scenario == "unexpected_verdict":
        session("error")
        return 0
    if scenario == "duplicate_result":
        session(duplicate=True)
        return 0
    if scenario == "altered_prompt":
        session(prompt="Do something else")
        return 0
    if scenario == "duplicate_key":
        session(payload_override='{"verdict":"completed","verdict":"completed"}')
        return 0
    if scenario == "forged_result":
        session(payload_override='{"verdict":"completed","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}')
        return 0
    if scenario == "inconsistent_terminal":
        session(terminal_payload_override='{"verdict":"failed"}')
        return 0
    if scenario == "malformed_type":
        session(malformed_update_type=True)
        return 0
    if scenario == "missing_auth":
        os.write(2, b"No API key found for synthetic-provider\n")
        return 2
    if scenario == "missing_auth_json":
        write_line({"type": "error", "error": "missing-auth"})
        return 2
    if scenario == "unrelated_auth_text":
        os.write(2, b"unrelated missing auth text\n")
        return 3
    if scenario == "nonzero":
        return 3
    if scenario == "timeout":
        # The timeout fake must outlive the worker deadline.
        time.sleep(30)
        return 0
    if scenario == "oversize":
        chunk = b"x" * 65536
        for _ in range(17):
            os.write(1, chunk)
        return 0
    if scenario == "running":
        os.write(1, b"ready")
        # Stay alive after readiness so cancellation tests can fence a live process.
        time.sleep(30)
        return 0
    if scenario == "term_resistant":
        # The sleeping child proves descendant cancellation.
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def reap_child(_signum, _frame):
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass

        signal.signal(signal.SIGTERM, reap_child)
        os.write(1, b"ready\n")
        # The parent loop survives TERM to exercise escalation.
        while True:
            time.sleep(1)
    return 64


if __name__ == "__main__":
    sys.exit(main())
