#!/usr/bin/env python3
"""Harness registration and capability-resolution contract (#218)."""

import dataclasses
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.execution.harness import (  # noqa: E402
    AttemptResult,
    Capability,
    HarnessDescriptor,
    HarnessRegistration,
    HarnessRegistry,
    Termination,
    TriageOutcome,
)
from factory_kit.execution.vibe import registration as vibe_registration  # noqa: E402
from factory_kit.execution.worker import (  # noqa: E402
    DispatchContext,
    SessionHandle,
    TriageRequest,
    WorkerError,
    WorkerResult,
)
from factory_kit.run.cli import (  # noqa: E402
    Refusal,
    _validate_harness_contract,
)


def dispatch_ctx(attempt="task-a01", role="implementation"):
    return DispatchContext(
        work_key="gh:o/r#1:g1",
        task_id="task",
        issue=1,
        generation=1,
        attempt_id=attempt,
        role=role,
        session_id=f"sess-{attempt}",
        runtime="hermes-kanban",
        model="provider/model",
        skills={},
        config_digest="c",
        policy_digest="p",
        workspace="/tmp/workspace",
        limits={},
        acceptance_ref="acceptance",
    )


def handle_for(ctx, ref="runtime-1"):
    return SessionHandle(
        session_id=ctx.session_id,
        attempt_id=ctx.attempt_id,
        role=ctx.role,
        started_epoch=1.0,
        runtime_ref=ref,
    )


class FullHarness:
    """A typed fixture implementing the lifecycle and every optional seam."""

    def __init__(
        self, model_calls=0, terminations=None, active_seconds=None, usage=None
    ):
        self._model_calls = model_calls
        self.terminations = dict(terminations or {})
        self.active_seconds = active_seconds
        self.usage = dict(usage) if usage is not None else None
        self.events = []
        self.probe_reads = 0
        self.results = {}

    def _worker_result(self):
        return WorkerResult(
            verdict="completed",
            active_seconds=self.active_seconds,
            usage=dict(self.usage) if self.usage is not None else None,
        )

    def start(self, ctx: DispatchContext) -> SessionHandle:
        self.events.append(("start", ctx.attempt_id))
        if self._model_calls is not None:
            self._model_calls += 1
        handle = handle_for(ctx)
        self.results[ctx.attempt_id] = AttemptResult(
            kanban_task_id=str(handle.runtime_ref),
            status="done",
            summary="done",
            metadata={},
            observed_head=None,
            role=ctx.role,
            result=self._worker_result(),
        )
        return handle

    def heartbeat(self, handle: SessionHandle) -> None:
        self.events.append(("heartbeat", handle.attempt_id))

    def collect(self, handle: SessionHandle) -> WorkerResult:
        self.events.append(("collect", handle.attempt_id))
        return self._worker_result()

    def terminate(self, handle: SessionHandle) -> Termination:
        self.events.append(("terminate", handle.attempt_id))
        return self.terminations.get(handle.attempt_id, "confirmed")

    @property
    def model_calls(self) -> int | None:
        self.probe_reads += 1
        return self._model_calls

    def result_for(self, attempt_id: str) -> AttemptResult | None:
        self.events.append(("result_for", attempt_id))
        result = self.results.get(attempt_id)
        return dict(result) if result is not None else None

    def cleanup_workspace(self, workspace: str, *, work: dict, head: str) -> None:
        self.events.append(("cleanup_workspace", workspace))

    def recover(self, handle: SessionHandle) -> SessionHandle | None:
        self.events.append(("recover", handle.attempt_id))
        return handle

    def triage_session(self, request: TriageRequest) -> TriageOutcome:
        self.events.append(("triage_session", request.key))
        return TriageOutcome(
            state="done", task_id="triage-task", metadata={"answers": {}}
        )

    def cancel_triage(self, task_id: str) -> Termination:
        self.events.append(("cancel_triage", task_id))
        return "uncertain"

    def send_message(self, handle: SessionHandle, message: str) -> None:
        self.events.append(("send_message", handle.attempt_id, message))


def full_registration(worker):
    return HarnessRegistration(
        worker,
        results=worker,
        cleanup=worker,
        recovery=worker,
        triage=worker,
        messaging=worker,
    )


class LifecycleFixtureTests(unittest.TestCase):
    def test_resolved_registration_lifecycle_and_optional_seams(self):
        fixture = FullHarness(
            terminations={"task-a01": "confirmed", "task-a02": "uncertain"}
        )
        registration = full_registration(fixture)
        registry = HarnessRegistry(
            {"name": "full", "roles": {}}, {"full": registration}
        )
        resolved = registry.resolve(
            "implementation",
            required=(
                Capability.RESULTS,
                Capability.CLEANUP,
                Capability.RECOVERY,
                Capability.TRIAGE,
                Capability.MESSAGING,
            ),
        )
        worker = resolved.adapter
        results = resolved.results
        cleanup = resolved.cleanup
        recovery = resolved.recovery
        triage_port = resolved.triage
        messaging = resolved.messaging
        for interface in (results, cleanup, recovery, triage_port, messaging):
            self.assertIsNotNone(interface)

        ctx = dispatch_ctx()
        handle = worker.start(ctx)
        worker.heartbeat(handle)
        messaging.send_message(handle, "continue within the contract")
        collected = worker.collect(handle)
        self.assertEqual(collected.verdict, "completed")
        self.assertIsNone(collected.active_seconds)
        self.assertIsNone(collected.usage)
        self.assertIn(("heartbeat", ctx.attempt_id), fixture.events)

        first_read = results.result_for(ctx.attempt_id)
        second_read = results.result_for(ctx.attempt_id)
        self.assertIsNotNone(first_read)
        self.assertEqual(first_read, second_read)
        self.assertEqual(first_read["result"].verdict, "completed")
        self.assertIsNone(first_read["result"].active_seconds)
        self.assertIsNone(first_read["result"].usage)
        self.assertIs(recovery.recover(handle), handle)

        triage = triage_port.triage_session(
            TriageRequest(
                key="round-1",
                repository="o/r",
                issue=1,
                title="title",
                body="body",
                questions=(),
                role="triage",
                model="provider/model",
            )
        )
        self.assertEqual(triage["state"], "done")
        self.assertEqual(triage_port.cancel_triage("triage-task"), "uncertain")
        cleanup.cleanup_workspace(
            ctx.workspace, work={"work_key": ctx.work_key}, head="verified-sha"
        )

        self.assertEqual(worker.terminate(handle), "confirmed")
        uncertain = handle_for(dispatch_ctx("task-a02"), ref="runtime-2")
        self.assertEqual(worker.terminate(uncertain), "uncertain")
        self.assertEqual(worker.model_calls, 1)
        self.assertIn(("cleanup_workspace", ctx.workspace), fixture.events)
        self.assertIn(
            ("send_message", ctx.attempt_id, "continue within the contract"),
            fixture.events,
        )

    def test_unknown_usage_is_not_zero_usage(self):
        zero = FullHarness(model_calls=0)
        unknown = FullHarness(model_calls=None)
        self.assertEqual(zero.model_calls, 0)
        self.assertIsNone(unknown.model_calls)

    def test_explicit_measured_zero_usage_is_preserved(self):
        worker = FullHarness(active_seconds=0.0, usage={"tokens": 0})
        ctx = dispatch_ctx()
        handle = worker.start(ctx)
        collected = worker.collect(handle)
        self.assertEqual(collected.active_seconds, 0.0)
        self.assertEqual(collected.usage, {"tokens": 0})
        reread = worker.result_for(ctx.attempt_id)
        self.assertEqual(reread["result"].active_seconds, 0.0)
        self.assertEqual(reread["result"].usage, {"tokens": 0})


class RegistryResolutionTests(unittest.TestCase):
    def test_distinct_role_override_and_default_resolution(self):
        default = FullHarness()
        override = FullHarness()
        registrations = {
            "default-harness": HarnessRegistration(default),
            "override-harness": HarnessRegistration(override),
        }
        registry = HarnessRegistry(
            {
                "name": "default-harness",
                "roles": {
                    "implementation": {"harness": "override-harness"},
                    "review": {"model": "provider/model"},
                },
            },
            registrations,
        )

        self.assertIs(registry.resolve("implementation").adapter, override)
        self.assertIs(registry.resolve("review").adapter, default)
        self.assertIs(registry.default().adapter, default)
        self.assertIs(registry.resolve("planning").adapter, default)

    def test_all_registered_capabilities_resolve(self):
        worker = FullHarness()
        registration = full_registration(worker)
        registry = HarnessRegistry(
            {"name": "full", "roles": {}}, {"full": registration}
        )
        resolved = registry.resolve(
            "implementation",
            required=(
                Capability.RESULTS,
                Capability.CLEANUP,
                Capability.RECOVERY,
                Capability.TRIAGE,
                Capability.MESSAGING,
            ),
        )
        self.assertIs(resolved, registration)
        descriptor = registry.discover("implementation")
        self.assertEqual(descriptor.name, "full")
        self.assertEqual(descriptor.capabilities, frozenset(Capability))

    def test_capability_requires_registration_not_duck_typing(self):
        worker = FullHarness()
        registration = HarnessRegistration(worker)
        registry = HarnessRegistry(
            {"name": "adapter-only", "roles": {}}, {"adapter-only": registration}
        )
        with self.assertRaises(WorkerError) as caught:
            registry.resolve("implementation", required=(Capability.CLEANUP,))
        self.assertIn("cleanup", str(caught.exception))
        self.assertIn("HarnessRegistration", str(caught.exception))
        self.assertEqual(
            worker.events, [], "capability resolution must not probe the adapter"
        )

    def test_invalid_missing_and_unregistered_selections_fail(self):
        capable = HarnessRegistration(FullHarness())
        cases = [
            ({}, "invalid"),
            ({"name": None}, "invalid"),
            ({"name": "ghost"}, "not registered"),
            (
                {"name": "capable", "roles": {"implementation": {"harness": None}}},
                "invalid",
            ),
            (
                {"name": "capable", "roles": {"implementation": {"harness": "ghost"}}},
                "not registered",
            ),
        ]
        for runtime, expected in cases:
            with self.subTest(expected=expected, runtime=runtime):
                registry = HarnessRegistry(runtime, {"capable": capable})
                with self.assertRaises(WorkerError) as caught:
                    registry.resolve("implementation")
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn(
                    "ghost",
                    str(caught.exception),
                    "errors must not echo untrusted names",
                )

    def test_registered_incapable_override_gets_no_capable_default_fallback(self):
        default_adapter = FullHarness()
        capable_default = HarnessRegistration(
            default_adapter, results=default_adapter, cleanup=default_adapter
        )
        incapable_adapter = FullHarness()
        incapable_override = HarnessRegistration(
            incapable_adapter, results=incapable_adapter
        )
        registry = HarnessRegistry(
            {"name": "capable", "roles": {"implementation": {"harness": "incapable"}}},
            {"capable": capable_default, "incapable": incapable_override},
        )
        with self.assertRaises(WorkerError) as caught:
            registry.resolve(
                "implementation", required=(Capability.RESULTS, Capability.CLEANUP)
            )
        self.assertIn("cleanup", str(caught.exception))

    def test_unregistered_override_gets_no_capable_default_fallback(self):
        capable = HarnessRegistration(
            FullHarness(), results=FullHarness(), cleanup=FullHarness()
        )
        registry = HarnessRegistry(
            {"name": "capable", "roles": {"implementation": {"harness": "missing"}}},
            {"capable": capable},
        )
        with self.assertRaises(WorkerError):
            registry.resolve(
                "implementation", required=(Capability.RESULTS, Capability.CLEANUP)
            )

    def test_discovery_is_safe_frozen_and_makes_no_calls(self):
        worker = FullHarness()
        registration = HarnessRegistration(worker, cleanup=worker)
        registry = HarnessRegistry(
            {"name": "safe", "roles": {}}, {"safe": registration}
        )
        descriptor = registry.discover("review")
        self.assertIsInstance(descriptor, HarnessDescriptor)
        self.assertEqual(
            [field.name for field in dataclasses.fields(descriptor)],
            ["name", "capabilities", "remote"],
        )
        self.assertEqual(descriptor.name, "safe")
        self.assertEqual(
            descriptor.capabilities, frozenset({Capability.ADAPTER, Capability.CLEANUP})
        )
        self.assertNotIn("FullHarness", repr(descriptor))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            descriptor.name = "changed"
        self.assertEqual(worker.events, [])
        self.assertEqual(
            worker.probe_reads, 0, "discovery must not even read model_calls"
        )

    def test_runtime_and_registrations_are_copied(self):
        runtime = {"name": "one", "roles": {"review": {"harness": "two"}}}
        registrations = {
            "one": HarnessRegistration(FullHarness()),
            "two": HarnessRegistration(FullHarness()),
        }
        registry = HarnessRegistry(runtime, registrations)
        runtime["name"] = "two"
        runtime["roles"]["review"]["harness"] = "one"
        registrations.clear()
        self.assertEqual(registry.discover("implementation").name, "one")
        self.assertEqual(registry.discover("review").name, "two")


class CliHarnessContractTests(unittest.TestCase):
    def test_two_capable_but_distinct_adapters_are_rejected(self):
        default_worker = FullHarness()
        override_worker = FullHarness()
        registry = HarnessRegistry(
            {
                "name": "default",
                "roles": {"implementation": {"harness": "override"}, "review": {}},
            },
            {
                "default": full_registration(default_worker),
                "override": full_registration(override_worker),
            },
        )
        effective = {"runtime": {"roles": {"implementation": {}, "review": {}}}}
        with self.assertRaises(Refusal) as caught:
            _validate_harness_contract(effective, registry)
        self.assertIn("different harness", str(caught.exception))

    def test_missing_required_cleanup_is_a_refusal(self):
        worker = FullHarness()
        registry = HarnessRegistry(
            {"name": "default", "roles": {}},
            {"default": HarnessRegistration(worker, results=worker)},
        )
        effective = {"runtime": {"roles": {"implementation": {}, "review": {}}}}
        with self.assertRaises(Refusal) as caught:
            _validate_harness_contract(effective, registry)
        self.assertIn("cleanup", str(caught.exception))

    def test_shared_capable_adapter_is_returned(self):
        worker = FullHarness()
        registry = HarnessRegistry(
            {"name": "default", "roles": {}}, {"default": full_registration(worker)}
        )
        effective = {"runtime": {"roles": {"implementation": {}, "review": {}}}}
        ports = _validate_harness_contract(effective, registry)
        self.assertIs(ports.adapter, worker)
        self.assertIs(ports.results, worker)
        self.assertIs(ports.cleanup, worker)
        self.assertIs(ports.triage, worker)

    def test_same_adapter_incapable_overrides_are_refused_per_role(self):
        shared = FullHarness()
        capable_default = full_registration(shared)
        cases = [
            ("implementation", HarnessRegistration(shared, results=shared), "cleanup"),
            ("review", HarnessRegistration(shared, cleanup=shared), "results"),
            ("triage", HarnessRegistration(shared), "triage"),
        ]
        for role, override, missing in cases:
            with self.subTest(role=role):
                registry = HarnessRegistry(
                    {"name": "default", "roles": {role: {"harness": "override"}}},
                    {"default": capable_default, "override": override},
                )
                effective = {"runtime": {"roles": {role: {}}}}
                with self.assertRaises(Refusal) as caught:
                    _validate_harness_contract(effective, registry)
                self.assertIn(missing, str(caught.exception))

    def test_absent_core_roles_still_require_default_seams(self):
        worker = FullHarness()
        cases = [
            (HarnessRegistration(worker, results=worker), "cleanup"),
            (HarnessRegistration(worker, cleanup=worker), "results"),
        ]
        for registration, missing in cases:
            with self.subTest(missing=missing):
                registry = HarnessRegistry(
                    {"name": "default", "roles": {}}, {"default": registration}
                )
                effective = {"runtime": {"roles": {}}}
                with self.assertRaises(Refusal) as caught:
                    _validate_harness_contract(effective, registry)
                self.assertIn(missing, str(caught.exception))

    def test_absent_triage_role_and_disabled_stage_need_no_triage_seam(self):
        worker = FullHarness()
        registration = HarnessRegistration(worker, results=worker, cleanup=worker)
        registry = HarnessRegistry(
            {"name": "default", "roles": {}}, {"default": registration}
        )
        effective = {"runtime": {"roles": {"implementation": {}, "review": {}}}}
        ports = _validate_harness_contract(effective, registry)
        self.assertIs(ports.adapter, worker)
        self.assertIsNone(ports.triage)

    def test_vibe_runtime_with_triage_stage_enabled_is_refused(self):
        """#249 AC1/AC2 — runtime.name: vibe with the triage stage enabled.

        The real Vibe registration binds results+cleanup but no triage seam,
        so the contract refuses the build with a named unsupported-harness
        refusal naming the missing triage capability.
        """
        registration = vibe_registration("/tmp/repo", "owner/repo", {}, on_poll=None)
        registry = HarnessRegistry(
            {"name": "vibe", "roles": {}}, {"vibe": registration}
        )
        effective = {
            "runtime": {"name": "vibe", "roles": {}},
            "flow": {"stages": {"triage": {"enabled": True}}},
        }
        with self.assertRaises(Refusal) as caught:
            _validate_harness_contract(effective, registry)
        self.assertEqual(caught.exception.reason, "unsupported-harness")
        self.assertIn("triage", str(caught.exception))

    def test_vibe_runtime_with_triage_stage_disabled_needs_no_triage_seam(self):
        """#249 negative case — with the stage disabled the vibe build stands."""
        registration = vibe_registration("/tmp/repo", "owner/repo", {}, on_poll=None)
        registry = HarnessRegistry(
            {"name": "vibe", "roles": {}}, {"vibe": registration}
        )
        effective = {"runtime": {"name": "vibe", "roles": {}}}
        ports = _validate_harness_contract(effective, registry)
        self.assertIs(ports.adapter, registration.adapter)
        self.assertIsNone(ports.triage)


class RemoteBoundaryTests(unittest.TestCase):
    """Remote execution boundary: trusted constructor opt-in only (#221)."""

    def test_local_default_and_consented_remote_review_lifecycle(self):
        local = FullHarness()
        remote = FullHarness()
        registrations = {
            "local-harness": full_registration(local),
            "remote-harness": dataclasses.replace(
                full_registration(remote), remote=True
            ),
        }
        registry = HarnessRegistry(
            {
                "name": "local-harness",
                "roles": {"review": {"harness": "remote-harness"}},
            },
            registrations,
            remote_opt_ins=frozenset({("review", "remote-harness")}),
        )

        local_worker = registry.resolve("implementation").adapter
        self.assertIs(local_worker, local)
        local_ctx = dispatch_ctx("task-a01", role="implementation")
        local_handle = local_worker.start(local_ctx)
        local_worker.heartbeat(local_handle)
        self.assertEqual(local_worker.collect(local_handle).verdict, "completed")

        remote_worker = registry.resolve("review").adapter
        self.assertIs(remote_worker, remote)
        remote_ctx = dispatch_ctx("task-a02", role="review")
        remote_handle = remote_worker.start(remote_ctx)
        remote_worker.heartbeat(remote_handle)
        self.assertEqual(remote_worker.collect(remote_handle).verdict, "completed")

        self.assertEqual(
            local.events,
            [
                ("start", "task-a01"),
                ("heartbeat", "task-a01"),
                ("collect", "task-a01"),
            ],
        )
        self.assertEqual(
            remote.events,
            [
                ("start", "task-a02"),
                ("heartbeat", "task-a02"),
                ("collect", "task-a02"),
            ],
        )

    def test_consented_remote_discovery_is_safe_and_makes_no_calls(self):
        remote = FullHarness()
        registry = HarnessRegistry(
            {"name": "local-harness", "roles": {"review": {"harness": "remote-harness"}}},
            {
                "local-harness": HarnessRegistration(FullHarness()),
                "remote-harness": dataclasses.replace(
                    HarnessRegistration(remote), remote=True
                ),
            },
            remote_opt_ins=frozenset({("review", "remote-harness")}),
        )
        descriptor = registry.discover("review")
        self.assertEqual(descriptor.name, "remote-harness")
        self.assertIs(descriptor.remote, True)
        self.assertEqual(descriptor.capabilities, frozenset({Capability.ADAPTER}))
        self.assertEqual(registry.discover("implementation").remote, False)
        self.assertEqual(remote.events, [])
        self.assertEqual(remote.probe_reads, 0)

    def test_remote_without_opt_in_fails_closed_with_no_calls(self):
        remote = FullHarness()
        registry = HarnessRegistry(
            {"name": "local-harness", "roles": {"review": {"harness": "remote-harness"}}},
            {
                "local-harness": HarnessRegistration(FullHarness()),
                "remote-harness": dataclasses.replace(
                    HarnessRegistration(remote), remote=True
                ),
            },
        )
        for action in (
            lambda: registry.resolve("review"),
            lambda: registry.discover("review"),
        ):
            with self.assertRaises(WorkerError) as caught:
                action()
            self.assertIn(
                "remote harness requires explicit role and registration opt-in",
                str(caught.exception),
            )
            self.assertNotIn("remote-harness", str(caught.exception))
            self.assertNotIn("review", str(caught.exception).split("requires")[0])
        self.assertEqual(remote.events, [])
        self.assertEqual(remote.probe_reads, 0)

    def test_runtime_keys_are_never_read_as_consent(self):
        remote = FullHarness()
        runtime = {
            "name": "local-harness",
            "remote_opt_ins": [["review", "remote-harness"]],
            "roles": {
                "review": {"harness": "remote-harness", "remote_opt_in": True}
            },
        }
        registry = HarnessRegistry(
            runtime,
            {
                "local-harness": HarnessRegistration(FullHarness()),
                "remote-harness": dataclasses.replace(
                    HarnessRegistration(remote), remote=True
                ),
            },
        )
        with self.assertRaises(WorkerError) as caught:
            registry.resolve("review")
        self.assertIn("remote harness requires", str(caught.exception))
        self.assertEqual(remote.events, [])

    def test_wrong_role_wrong_name_and_changed_provider_are_refused(self):
        remote = FullHarness()
        other = FullHarness()

        def build(opt_ins, selected="remote-harness"):
            return HarnessRegistry(
                {"name": "local-harness", "roles": {"review": {"harness": selected}}},
                {
                    "local-harness": HarnessRegistration(FullHarness()),
                    "remote-harness": dataclasses.replace(
                        HarnessRegistration(remote), remote=True
                    ),
                    "other-remote": dataclasses.replace(
                        HarnessRegistration(other), remote=True
                    ),
                },
                remote_opt_ins=opt_ins,
            )

        cases = [
            ("wrong role", frozenset({("implementation", "remote-harness")})),
            ("wrong name", frozenset({("review", "other-remote")})),
        ]
        for label, opt_ins in cases:
            with self.subTest(label=label):
                registry = build(opt_ins)
                with self.assertRaises(WorkerError) as caught:
                    registry.resolve("review")
                self.assertIn("remote harness requires", str(caught.exception))

        with self.subTest(label="changed provider"):
            registry = build(
                frozenset({("review", "remote-harness")}), selected="other-remote"
            )
            with self.assertRaises(WorkerError) as caught:
                registry.resolve("review")
            self.assertIn("remote harness requires", str(caught.exception))
        self.assertEqual(remote.events, [])
        self.assertEqual(other.events, [])

    def test_role_less_default_is_always_refused_remote(self):
        remote = FullHarness()
        registration = dataclasses.replace(
            HarnessRegistration(remote), remote=True
        )
        registry = HarnessRegistry(
            {"name": "remote-harness", "roles": {}},
            {"remote-harness": registration},
            remote_opt_ins=frozenset({("implementation", "remote-harness")}),
        )
        with self.assertRaises(WorkerError) as caught:
            registry.default()
        self.assertIn("remote harness requires", str(caught.exception))
        self.assertEqual(remote.events, [])

    def test_remote_default_selected_by_role_still_needs_that_roles_opt_in(self):
        remote = FullHarness()
        registration = dataclasses.replace(
            HarnessRegistration(remote), remote=True
        )
        registry = HarnessRegistry(
            {"name": "remote-harness", "roles": {}},
            {"remote-harness": registration},
            remote_opt_ins=frozenset({("implementation", "remote-harness")}),
        )
        self.assertIs(registry.resolve("implementation").adapter, remote)
        with self.assertRaises(WorkerError):
            registry.resolve("review")

    def test_invalid_opt_in_shapes_are_rejected_at_construction(self):
        registrations = {"local-harness": HarnessRegistration(FullHarness())}
        runtime = {"name": "local-harness", "roles": {}}
        cases = [
            ("bare string", "review,remote-harness"),
            ("frozenset of strings", frozenset({"review,remote-harness"})),
            ("list not frozenset", [("review", "remote-harness")]),
            ("short tuple", frozenset({("review",)})),
            ("long tuple", frozenset({("review", "remote-harness", "extra")})),
            ("empty part", frozenset({("review", "")})),
            ("non-string part", frozenset({("review", 42)})),
            ("list not tuple", frozenset({frozenset({"a", "b"})})),
        ]
        for label, opt_ins in cases:
            with self.subTest(label=label):
                with self.assertRaises(WorkerError) as caught:
                    HarnessRegistry(runtime, registrations, remote_opt_ins=opt_ins)
                self.assertIn(
                    "invalid remote harness opt-ins", str(caught.exception)
                )

    def test_non_bool_remote_boundary_is_rejected(self):
        worker = FullHarness()
        registration = dataclasses.replace(
            HarnessRegistration(worker), remote="yes"
        )
        registry = HarnessRegistry(
            {"name": "harness", "roles": {}}, {"harness": registration}
        )
        with self.assertRaises(WorkerError) as caught:
            registry.resolve("implementation")
        self.assertIn("invalid harness execution boundary", str(caught.exception))
        self.assertEqual(worker.events, [])


if __name__ == "__main__":
    unittest.main()
