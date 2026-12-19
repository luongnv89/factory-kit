#!/usr/bin/env python3
"""Harness contract and fail-closed registration seam (#218).

The lane's worker port is the lifecycle every runtime adapter must
provide. The optional seams — result re-read, workspace cleanup, live
reattach, triage and messaging — are capabilities a registration
*declares*, never methods discovery goes probing for on an adapter.
A selection names a registered harness explicitly; there is no fallback
when that selection is missing, invalid or incapable.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, NotRequired, Protocol, TypedDict, runtime_checkable

from .worker import (
    DispatchContext,
    SessionHandle,
    TriageRequest,
    WorkerError,
    WorkerResult,
)

__all__ = [
    "AttemptResult",
    "Capability",
    "Harness",
    "HarnessDescriptor",
    "HarnessRegistration",
    "HarnessRegistry",
    "LiveMessaging",
    "Recovery",
    "ResultLookup",
    "Termination",
    "Triage",
    "TriageOutcome",
    "WorkspaceCleanup",
    "WorkspaceValidator",
]

#: Termination is evidence, not intent: ``confirmed`` only when the
#: runtime-side task is known fenced, otherwise ``uncertain``.
Termination = Literal["confirmed", "uncertain"]


class Harness(Protocol):
    """The structural lifecycle every registered harness adapter provides."""

    def start(self, ctx: DispatchContext) -> SessionHandle: ...

    def heartbeat(self, handle: SessionHandle) -> None: ...

    def collect(self, handle: SessionHandle) -> WorkerResult: ...

    def terminate(self, handle: SessionHandle) -> Termination: ...

    @property
    def model_calls(self) -> int | None:
        """Known model invocations; ``None`` means unknown, never zero."""
        ...


class AttemptResult(TypedDict):
    """The adapter's persisted-shape attempt re-read."""

    kanban_task_id: NotRequired[str]
    status: object
    summary: object
    metadata: dict | None
    observed_head: str | None
    role: str | None
    result: WorkerResult


class _TriageOutcomeRequired(TypedDict):
    state: Literal["done", "failed", "pending"]
    task_id: str


class TriageOutcome(_TriageOutcomeRequired, total=False):
    """One triage round state; ``metadata``/``detail`` depend on state."""

    metadata: dict | None
    detail: str


class ResultLookup(Protocol):
    def result_for(self, attempt_id: str) -> AttemptResult | None: ...


class WorkspaceCleanup(Protocol):
    def cleanup_workspace(self, workspace: str, *, work: dict, head: str) -> None: ...


@runtime_checkable
class WorkspaceValidator(Protocol):
    """Optional read-only binding check on the workspace cleanup provider."""

    def validate_workspace(self, workspace: str, *, work: dict) -> tuple[str, str]: ...


class Recovery(Protocol):
    """Live-session reattach. Hermes deliberately does not advertise it."""

    def recover(self, handle: SessionHandle) -> SessionHandle | None: ...


class Triage(Protocol):
    def triage_session(self, request: TriageRequest) -> TriageOutcome: ...

    def cancel_triage(self, task_id: str) -> Termination: ...


class LiveMessaging(Protocol):
    def send_message(self, handle: SessionHandle, message: str) -> None: ...


class Capability(StrEnum):
    """The registration fields a harness may explicitly provide."""

    ADAPTER = "adapter"
    RESULTS = "results"
    CLEANUP = "cleanup"
    RECOVERY = "recovery"
    TRIAGE = "triage"
    MESSAGING = "messaging"


@dataclass(frozen=True)
class HarnessRegistration:
    """One admitted adapter plus the optional seams it explicitly binds.

    An adapter method's mere presence is not a capability: only a field
    bound here enters the descriptor and can satisfy a requirement.
    """

    adapter: Harness
    results: ResultLookup | None = None
    cleanup: WorkspaceCleanup | None = None
    recovery: Recovery | None = None
    triage: Triage | None = None
    messaging: LiveMessaging | None = None
    remote: bool = False


@dataclass(frozen=True)
class HarnessDescriptor:
    """Discovery output: safe registration facts, never the worker."""

    name: str
    capabilities: frozenset[Capability]
    remote: bool = False


class HarnessRegistry:
    """Copied runtime harness selections over copied registrations.

    ``runtime`` is the effective ``runtime`` mapping. A role selects
    ``runtime.roles.<role>.harness`` only when that key is explicitly
    present — even a null value is an invalid explicit selection, not a
    missing one. Otherwise it selects the copied ``runtime.name``.

    Remote opt-ins are trusted constructor input: the composing driver
    passes the exact ``(role, registration)`` pairs permitted to run
    beyond the local execution boundary. They are validated once here,
    stored immutably, and never read back from runtime configuration.
    Consent is never read from the runtime mapping at dispatch time.
    """

    def __init__(
        self,
        runtime: Mapping,
        registrations: Mapping[str, HarnessRegistration],
        *,
        remote_opt_ins: frozenset[tuple[str, str]] = frozenset(),
    ):
        if not isinstance(remote_opt_ins, frozenset) or not all(
            isinstance(pair, tuple)
            and len(pair) == 2
            and all(isinstance(part, str) and part for part in pair)
            for pair in remote_opt_ins
        ):
            raise WorkerError("invalid remote harness opt-ins")
        self._remote_opt_ins = remote_opt_ins
        self._runtime_name = (runtime or {}).get("name")
        overrides = {}
        roles = (runtime or {}).get("roles") or {}
        if isinstance(roles, Mapping):
            for role, spec in roles.items():
                if isinstance(spec, Mapping) and "harness" in spec:
                    overrides[role] = spec["harness"]
        self._overrides = dict(overrides)
        self._registrations = dict(registrations or {})

    @staticmethod
    def _capabilities(registration: HarnessRegistration) -> frozenset[Capability]:
        out = {Capability.ADAPTER}
        for capability in (
            Capability.RESULTS,
            Capability.CLEANUP,
            Capability.RECOVERY,
            Capability.TRIAGE,
            Capability.MESSAGING,
        ):
            if getattr(registration, capability.value) is not None:
                out.add(capability)
        return frozenset(out)

    def _registration_for(self, role: str | None) -> tuple[str, HarnessRegistration]:
        selected = (
            self._runtime_name
            if role is None
            else self._overrides.get(role, self._runtime_name)
        )
        if not isinstance(selected, str) or not selected:
            raise WorkerError(
                f"role {role}: invalid harness selection — set "
                "runtime.roles.<role>.harness to a registered harness "
                "name or remove the override"
            )
        if selected not in self._registrations:
            raise WorkerError(
                f"role {role}: selected harness is not registered — "
                "register it explicitly; no default fallback is used"
            )
        registration = self._registrations[selected]
        if (
            not isinstance(registration, HarnessRegistration)
            or registration.adapter is None
        ):
            raise WorkerError(f"role {role}: selected harness registration is invalid")
        if not isinstance(registration.remote, bool):
            raise WorkerError("invalid harness execution boundary")
        if registration.remote and (
            role is None or (role, selected) not in self._remote_opt_ins
        ):
            raise WorkerError(
                "remote harness requires explicit role and registration opt-in"
            )
        return selected, registration

    def resolve(
        self, role: str, *, required: Iterable[Capability] = ()
    ) -> HarnessRegistration:
        """The registration ``role`` explicitly resolves to.

        Missing capabilities and bad selections are actionable
        :class:`WorkerError` failures. Untrusted configured values are
        never echoed into the error.
        """
        _, registration = self._registration_for(role)
        supported = self._capabilities(registration)
        for capability in required:
            try:
                capability = Capability(capability)
            except ValueError as exc:
                raise WorkerError(
                    f"role {role}: unknown required harness capability"
                ) from exc
            if capability not in supported:
                raise WorkerError(
                    f"role {role}: harness lacks required capability "
                    f"{capability.value!r}; bind that seam in its "
                    "HarnessRegistration"
                )
        return registration

    def default(self) -> HarnessRegistration:
        """The registration ``runtime.name`` itself resolves to."""
        return self._registration_for(None)[1]

    def discover(self, role: str) -> HarnessDescriptor:
        """Safe facts about the selected registration — no probes or calls."""
        selected, registration = self._registration_for(role)
        return HarnessDescriptor(
            name=selected,
            capabilities=self._capabilities(registration),
            remote=registration.remote,
        )
