#!/usr/bin/env python3
"""factory_kit.policy — execution-authority policy surface (Task 2.4).

This package is intentionally thin: the authorization policy itself is
data — the ``runtime`` / ``skills`` / ``limits`` / ``endpoint.disabled``
blocks of the effective configuration validated by
:mod:`factory_kit.config.schema` and digested via
:func:`~factory_kit.config.schema.policy_digest`. What lives here is
the documented split of who may decide:

- **Coordinator (Hermes/kit)** — commits all state transitions:
  acquire/release the lane, begin/finish attempts, fence, park,
  authorize new generations (``RegistrationStore.authorize_generation``
  requires an explicit ``authorized_by`` principal).
- **Worker (lane session)** — may only *request*: emit heartbeats and
  return a candidate ``WorkerResult`` through
  :meth:`IntakeStore.accept_result`. It holds no controller token, no
  store handle, no ambient authority — matching the spike's
  no-privileged-intents gate (GATE-S08).

The pre-dispatch evaluator consuming the policy data is
:func:`factory_kit.execution.preflight.dispatch_gate` — colocated with
the lane that enforces it.

The two privileged side-effect surfaces added by Tasks 2.5/2.7 stay on
the coordinator side of this split:

- :class:`factory_kit.publication.intents.PublicationBroker` — the only
  path to a remote mutation; workers submit intent *requests*, never
  remote credentials.
- :class:`factory_kit.control.service.ControlService` — the only path
  that turns Telegram commands into committed control state; actors
  are numeric-ID allowlisted (CFG02) and every command persists before
  it is acknowledged.

Declared flow gates (#98, part 1 of #89) add two pure modules, with no
I/O and no import from ``factory_kit.config`` (config.flow imports
them, never the reverse):

- :mod:`factory_kit.policy.globs` — the one glob matcher over
  repo-relative POSIX paths, which #85's ``review.path_rules`` reuses.
- :mod:`factory_kit.policy.gates` — the gate matchers and
  :func:`~factory_kit.policy.gates.required_gates`, which can only add
  a gate, never satisfy or remove one.

:mod:`factory_kit.policy.review_rules` (#85) is pure in the same way: it
turns the manifest's ``review`` group into the review brief's policy
section.
"""

from factory_kit.policy import gates, globs
from factory_kit.policy.gates import GateFacts, required_gates
from factory_kit.policy.globs import lint_glob

__all__ = ["GateFacts", "gates", "globs", "lint_glob", "required_gates"]
