#!/usr/bin/env python3
"""factory_kit.execution — the one bounded sequential IDD execution
lane (issue #9 / Task 2.4, F03).

Cooperating pieces over the durable intake tables:

- :mod:`~factory_kit.execution.preflight` — the fail-closed gate: tools,
  models, capabilities, skills and endpoint safety must verify before
  any session exists (A3).
- :mod:`~factory_kit.execution.worker` — the worker port and scripted
  test fixture. :mod:`~factory_kit.execution.hermes` implements the
  production adapter. Implementation and review run in distinct sequential
  sessions (A2); worker output is a request, never a committed
  transition (A3).
- :mod:`~factory_kit.execution.limits` — the §7.3 budget arithmetic:
  attempts / active-worker-seconds / wall-clock boundaries, warn-once
  at 80%, park at 100%, honest "unknown" usage (A4).
- :class:`~factory_kit.execution.lane.ExecutionLane` — the lane itself:
  single-lane acquisition, durable queueing with visible occupied
  reasons, monotonic attempt/generation identity, heartbeat fencing
  before replacement (A6), operator-retry generations (A5) and the
  idle audit (A7).
"""

from .harness import Capability, HarnessRegistration, HarnessRegistry
from .lane import ExecutionLane, LaneError
from .limits import LaneLimits, budget_status
from .preflight import dispatch_gate
from .worker import (
    DispatchContext,
    ScriptedWorker,
    SessionHandle,
    WorkerError,
    WorkerPort,
    WorkerResult,
    new_session_id,
)

__all__ = [
    "Capability",
    "DispatchContext",
    "ExecutionLane",
    "HarnessRegistration",
    "HarnessRegistry",
    "HermesKanbanWorker",
    "VibeWorker",
    "LaneError",
    "LaneLimits",
    "ScriptedWorker",
    "SessionHandle",
    "WorkerError",
    "WorkerPort",
    "WorkerResult",
    "budget_status",
    "dispatch_gate",
    "new_session_id",
]


def __getattr__(name):
    if name == "HermesKanbanWorker":
        from .hermes import HermesKanbanWorker

        return HermesKanbanWorker
    if name == "VibeWorker":
        from .vibe import VibeWorker

        return VibeWorker
    raise AttributeError(name)
