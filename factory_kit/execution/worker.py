"""Runtime-neutral dispatch inputs, candidate results and worker port."""

from __future__ import annotations

import secrets as _secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import plan as _plan

if TYPE_CHECKING:
    from .hermes import HermesKanbanWorker


__all__ = [
    "DispatchContext",
    "SessionHandle",
    "TriageRequest",
    "WorkerResult",
    "WorkerPort",
    "HermesKanbanWorker",
    "ScriptedWorker",
]

#: Roles the lane may dispatch — the schema's REQUIRED_ROLES plus the
#: plan stage's plan-only session (#107), kept here so the port can
#: refuse an unsupported role before any subprocess starts (A2: no
#: unsupported subdelegation). A plan session runs under the runtime
#: role the stage binds (``DispatchContext.runtime_role``) but is
#: ledgered as ``plan``, so it never counts as an implementation
#: attempt. The triage session (#103) is deliberately not one: it has
#: its own entry point, outside this port, so
#: the lane can never dispatch it.
SUPPORTED_ROLES = ("implementation", "review", _plan.PLAN_ROLE)


@dataclass(frozen=True)
class DispatchContext:
    """Everything an attempt carries — the §6.4 Attempt inputs.

    Frozen: the worker cannot mutate it, and the record persisted at
    attempt start is exactly what the worker saw (monotonic
    task/attempt/fence identity, digests, pins, limits).
    """

    work_key: str
    task_id: str
    issue: int
    generation: int
    attempt_id: str
    role: str
    session_id: str
    runtime: str
    model: str
    skills: dict
    config_digest: str
    policy_digest: str
    workspace: str
    limits: dict
    acceptance_ref: str          # repository/issue criteria reference
    tools_allow: tuple = ()
    #: The ``runtime.roles`` entry whose worker profile the session
    #: runs under; ``None`` is ``role`` itself. A plan session (#107)
    #: is ledgered as ``plan`` but runs under the stage's bound role.
    runtime_role: str | None = None
    #: The skill to force-load instead of :data:`ROLE_SKILL`'s (the
    #: plan stage's configured ``skill``); ``None`` keeps the default.
    skill: str | None = None
    #: The live plan (``Plan.as_dict()``) an implementation or review
    #: brief carries (#107); ``None`` when the plan stage is off. It
    #: rides the session brief only — never the persisted attempt row.
    plan: dict | None = None
    #: The work's open review findings (#84), read by the lane from the
    #: durable store, as plain dicts with the finding's fields and its
    #: disposition so far. A fix brief must answer each one; a re-review
    #: brief checks each one. Brief only, like :attr:`plan`; ``None``
    #: when nothing is open.
    findings: tuple | None = None


@dataclass(frozen=True)
class TriageRequest:
    """One triage question round (#103) — a one-shot session with no
    repository workspace. ``key`` is the runtime idempotency key, so a
    repeat of the same round reads the same task. ``questions`` holds
    ``(question id, configured text, closed options)`` triples;
    ``title``/``body`` are the untrusted issue text the session reads."""

    key: str
    repository: str
    issue: int
    title: str
    body: str
    questions: tuple
    role: str
    model: str
    skills: tuple = ()
    max_runtime_minutes: int = 10


@dataclass(frozen=True)
class SessionHandle:
    """A live role session — one per attempt; implementation and review
    never share one (A2's "distinct sessions"). ``runtime_ref`` carries
    the runtime-side identity the adapter claims results and
    termination by."""

    session_id: str
    attempt_id: str
    role: str
    started_epoch: float
    runtime_ref: str | None = None


@dataclass(frozen=True)
class WorkerResult:
    """A worker's candidate outcome — a *request*, never a committed
    transition. ``active_seconds=None`` / ``usage=None`` report unknown;
    the lane records them honestly rather than zero-filling."""

    verdict: str                     # completed | changes-requested |
                                     # failed | blocked
    detail: str = ""
    active_seconds: float | None = None
    # Aggregate counters only — this map is persisted verbatim into the
    # durable usage row + attempt_finished event, which never carries
    # bodies, transcripts or credentials (§7.1 evidence rules).
    usage: dict | None = None        # {"tokens": …, "provider": …} etc.
    #: A plan session's reported metadata (#107) — the lane parses its
    #: ``plan`` key with :func:`factory_kit.execution.plan.parse_plan`
    #: and records only the typed result. Review and implementation
    #: results carry the findings and disposition keys (#84), which the
    #: lane parses with :mod:`factory_kit.execution.findings`. Never
    #: persisted as reported.
    metadata: dict | None = None


class WorkerPort:
    """The runtime contract the lane consumes. Implementations raise
    :class:`WorkerError` on transport failure — the lane turns that into
    a blocked/parked outcome, never a silent retry loop."""

    def start(self, ctx: DispatchContext) -> SessionHandle:
        raise NotImplementedError

    def heartbeat(self, handle: SessionHandle) -> None:
        raise NotImplementedError

    def collect(self, handle: SessionHandle) -> WorkerResult:
        raise NotImplementedError

    def terminate(self, handle: SessionHandle) -> str:
        """``confirmed`` or ``uncertain`` — never a lie: the caller maps
        ``uncertain`` to quarantine."""
        raise NotImplementedError

    @property
    def model_calls(self):
        """Model invocations this port has issued — the idle-audit
        counter (``None`` = not measurable by this runtime)."""
        return None


class WorkerError(Exception):
    """The runtime could not perform the operation."""


#: The metadata keys each role's result hands the lane (#84); the rest
#: of a review's or implementation's metadata stays with the driver's
#: ``result_for`` re-read.
_LANE_METADATA_KEYS = {
    "implementation": ("head_sha", "dispositions"),
    "review": ("verdict", "reviewed_sha", "structured_findings",
               "resolved_findings"),
}


def _result_metadata(role, metadata, observed_head=None):
    """The metadata for :attr:`WorkerResult.metadata`: a plan session's
    whole mapping (#107), the findings and disposition keys of a review
    or implementation result (#84), else none. An implementation's
    ``head_sha`` is the observed worktree head when known: the fix head
    the re-review is bound to is the commit git reports, not a claim."""
    if not isinstance(metadata, dict):
        return None
    if role == _plan.PLAN_ROLE:
        return dict(metadata)
    keys = _LANE_METADATA_KEYS.get(role)
    if keys is None:
        return None
    out = {k: metadata[k] for k in keys if k in metadata}
    if role == "implementation" and observed_head:
        out["head_sha"] = observed_head
    return out or None



def task_identity(ctx: DispatchContext) -> dict:
    """Stable input envelope; adapters supply the untrusted payload separately."""
    return {"attempt_id": ctx.attempt_id, "work_key": ctx.work_key,
            "session_id": ctx.session_id, "task_id": ctx.task_id,
            "workspace": ctx.workspace}


def candidate_result(role, verdict, *, detail="", active_seconds=None,
                     usage=None, metadata=None, observed_head=None):
    """Normalize a runtime report without committing any lane transition."""
    return WorkerResult(verdict=verdict, detail=str(detail or "")[:400],
                        active_seconds=active_seconds, usage=usage,
                        metadata=_result_metadata(role, metadata, observed_head))


class ScriptedWorker(WorkerPort):
    """Deterministic fixture port for tests and local proofs.

    ``script`` maps ``role`` → callable ``(ctx) -> WorkerResult`` (or a
    plain result / list consumed one per start). ``terminations`` maps
    ``attempt_id`` → ``"confirmed"|"uncertain"`` (default confirmed).
    Every ``start`` increments :attr:`model_calls` — the counter the
    A7 idle audit reads.
    """

    def __init__(self, script=None, *, terminations=None):
        self.script = dict(script or {})
        self.terminations = dict(terminations or {})
        self.started = []          # DispatchContext per session, in order
        self.handles = {}          # attempt_id -> SessionHandle
        self.beats = []
        self._model_calls = 0

    def start(self, ctx: DispatchContext) -> SessionHandle:
        if ctx.role not in SUPPORTED_ROLES:
            raise WorkerError(f"unsupported role {ctx.role!r}")
        handle = SessionHandle(session_id=ctx.session_id,
                               attempt_id=ctx.attempt_id,
                               role=ctx.role,
                               started_epoch=0.0)
        self.started.append(ctx)
        self.handles[ctx.attempt_id] = handle
        self._model_calls += 1
        return handle

    def heartbeat(self, handle: SessionHandle) -> None:
        self.beats.append(handle.attempt_id)

    def collect(self, handle: SessionHandle) -> WorkerResult:
        spec = self.script.get(handle.role)
        if callable(spec):
            out = spec(self.started[-1])
        elif isinstance(spec, (list, tuple)):
            idx = sum(1 for c in self.started
                      if c.role == handle.role) - 1
            out = spec[min(max(idx, 0), len(spec) - 1)] if spec else \
                WorkerResult(verdict="completed")
        else:
            out = spec if isinstance(spec, WorkerResult) else \
                WorkerResult(verdict="completed")
        if isinstance(out, WorkerResult):
            return out
        return WorkerResult(verdict=str(out))

    def terminate(self, handle: SessionHandle) -> str:
        return self.terminations.get(handle.attempt_id, "confirmed")

    @property
    def model_calls(self):
        return self._model_calls


def new_session_id() -> str:
    """A fresh session identity per attempt — the concrete mechanism
    that keeps implementation and review in distinct sessions (A2)."""
    return f"sess-{_secrets.token_hex(6)}"


def __getattr__(name):
    # Historical imports stay valid without loading an adapter for fixtures.
    if name in {"HermesKanbanWorker", "ROLE_SKILL", "TRIAGE_SKILL"}:
        from . import hermes
        return getattr(hermes, name)
    raise AttributeError(name)
