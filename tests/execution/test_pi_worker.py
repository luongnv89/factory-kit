"""Offline synthetic lifecycle tests for the experimental Pi worker (#220)."""

import contextlib
import io
import json
import math
import os
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.execution.worker import WorkerError
from factory_kit.execution.workspace import Workspace
from tools.experimental import pi_local
from tools.experimental.pi_local import PiLab
from tools.experimental.pi_worker import (
    FIXED_PROMPT,
    PI_FLAGS,
    NAMESPACE_FLAGS,
    PiWorker,
    validate_wall_seconds,
)

FAKE_PI = ROOT / "tests" / "fixtures" / "adapters" / "fake_pi.py"


def make_runtime(root):
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "node").write_text("node")
    (root / "bin" / "node").chmod(0o755)
    (root / "pi" / "dist" / "bundle").mkdir(parents=True)
    (root / "pi" / "dist" / "bundle" / "cli.js").write_text("// fake runtime")
    (root / "pi" / "package.json").write_text(json.dumps({
        "name": "@earendil-works/pi-coding-agent",
        "version": "1.9.0",
    }))
    for directory, _subdirs, _files in os.walk(root):
        Path(directory).chmod(0o755)
    (root / "pi" / "package.json").chmod(0o644)
    (root / "pi" / "dist" / "bundle" / "cli.js").chmod(0o644)


def fake_argv(scenario):
    return [
        sys.executable,
        "-I",
        "-S",
        str(FAKE_PI),
        scenario,
        *PI_FLAGS,
        FIXED_PROMPT,
    ]


class PiLabCase(unittest.TestCase):
    def make_runtime_dir(self):
        td = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(td.cleanup)
        root = Path(td.name) / "runtime"
        root.mkdir()
        make_runtime(root)
        return root

    def make_lab(self, *, wall_seconds=5.0):
        runtime = self.make_runtime_dir()
        with mock.patch.object(pi_local, "_isolation_supported", return_value=True):
            lab = PiLab(str(runtime), experimental=True, wall_seconds=wall_seconds).__enter__()
        lab.test_runtime = runtime
        self.addCleanup(self.dispose_lab, lab)
        return lab

    @contextlib.contextmanager
    def validation_spy(self, lab, worker):
        events = []
        real_binding = lab._validate_binding
        real_context = worker._validate_context
        real_validate = worker._validate_workspace
        real_prepare = Workspace.prepare
        real_git = Workspace._git
        real_cleanup = Workspace.cleanup

        def binding():
            events.append("binding")
            return real_binding()

        def context(ctx):
            events.append("context")
            return real_context(ctx)

        def validate(*args, **kwargs):
            events.append("worker-validate")
            return real_validate(*args, **kwargs)

        def prepare(workspace, *args, **kwargs):
            if workspace is worker.workspace:
                events.append("prepare")
            return real_prepare(workspace, *args, **kwargs)

        def git(workspace, cwd, *args):
            if workspace is worker.workspace:
                events.append("git")
            return real_git(workspace, cwd, *args)

        def cleanup(workspace, *args, **kwargs):
            if workspace is worker.workspace:
                events.append("cleanup")
            return real_cleanup(workspace, *args, **kwargs)

        with (
            mock.patch.object(lab, "_validate_binding", side_effect=binding),
            mock.patch.object(worker, "_validate_context", side_effect=context),
            mock.patch.object(worker, "_validate_workspace", side_effect=validate),
            mock.patch.object(Workspace, "prepare", autospec=True, side_effect=prepare),
            mock.patch.object(Workspace, "_git", autospec=True, side_effect=git),
            mock.patch.object(Workspace, "cleanup", autospec=True, side_effect=cleanup),
        ):
            yield events

    @staticmethod
    def dispose_lab(lab):
        if lab.root is None or not lab.root.exists() or lab._cleaned:
            return
        try:
            lab.close()
        except WorkerError:
            # Negative tests intentionally preserve the lab; teardown owns only
            # the disposable tree after their assertions have run.
            shutil.rmtree(lab.root, ignore_errors=True)

    @staticmethod
    def patch_fake(worker, scenario):
        return mock.patch.object(worker, "_build_command", return_value=fake_argv(scenario))

    @staticmethod
    def is_fake_invocation(argv):
        return (
            isinstance(argv, (list, tuple))
            and len(argv) > 4
            and argv[0] == sys.executable
            and argv[3] == str(FAKE_PI)
        )

    def run_scenario(self, lab, worker, scenario, *, generation=1):
        with self.patch_fake(worker, scenario):
            handle = worker.start(lab.new_context(generation=generation))
            return handle, worker.collect(handle)


class OptInAndRuntimeTests(PiLabCase):
    def test_opt_in_refusal_precedes_any_effect(self):
        runtime = self.make_runtime_dir()
        with mock.patch("tempfile.mkdtemp", side_effect=AssertionError("effect")):
            with self.assertRaises(WorkerError):
                PiLab(str(runtime), experimental=False)
        with self.assertRaises(WorkerError):
            PiWorker(object(), experimental=False)
        td = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(td.cleanup)
        sentinel = Path(td.name) / "sentinel"
        sentinel.mkdir()
        (sentinel / "keep").write_text("keep")
        with self.assertRaises(WorkerError):
            PiWorker(object(), experimental=True)
        self.assertEqual((sentinel / "keep").read_text(), "keep")
        with self.assertRaises(TypeError):
            PiWorker(object(), sentinel, experimental=True)
        self.assertEqual((sentinel / "keep").read_text(), "keep")

    def test_version_missing_mismatch_and_unsafe_runtime_refuse_without_fallback(self):
        td = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(td.cleanup)
        base = Path(td.name)
        missing = base / "missing"
        missing.mkdir()
        make_runtime(missing)
        (missing / "pi" / "package.json").unlink()
        with self.assertRaises(WorkerError):
            pi_local.validate_runtime_root(missing)

        mismatch = base / "mismatch"
        mismatch.mkdir()
        make_runtime(mismatch)
        (mismatch / "pi" / "package.json").write_text(json.dumps({
            "name": "@earendil-works/pi-coding-agent",
            "version": "1.9.1",
        }))
        with self.assertRaises(WorkerError):
            pi_local.validate_runtime_root(mismatch)

        unexpected = base / "unexpected"
        unexpected.mkdir()
        make_runtime(unexpected)
        (unexpected / "etc").mkdir()
        with self.assertRaises(WorkerError):
            pi_local.validate_runtime_root(unexpected)

        hardlinked = base / "hardlinked"
        hardlinked.mkdir()
        make_runtime(hardlinked)
        os.link(
            hardlinked / "pi" / "package.json",
            hardlinked / "pi" / "linked-package.json",
        )
        with self.assertRaises(WorkerError):
            pi_local.validate_runtime_root(hardlinked)

        setuid = base / "setuid"
        setuid.mkdir()
        make_runtime(setuid)
        (setuid / "bin" / "node").chmod(0o4755)
        with self.assertRaises(WorkerError):
            pi_local.validate_runtime_root(setuid)

        malformed = base / "malformed"
        malformed.mkdir()
        make_runtime(malformed)
        (malformed / "pi" / "package.json").write_text("[]")
        with self.assertRaises(WorkerError):
            pi_local.validate_runtime_root(malformed)

        top_writable = base / "top-writable"
        top_writable.mkdir()
        make_runtime(top_writable)
        (top_writable / "bin").chmod(0o777)
        with self.assertRaises(WorkerError):
            pi_local.validate_runtime_root(top_writable)

        linked = base / "linked"
        linked.mkdir()
        make_runtime(linked)
        os.symlink((linked / "bin" / "node"), linked / "bin" / "node-link")
        with self.assertRaises(WorkerError):
            pi_local.validate_runtime_root(linked)

        writable = base / "writable"
        writable.mkdir()
        make_runtime(writable)
        (writable / "pi" / "package.json").chmod(0o666)
        with self.assertRaises(WorkerError):
            pi_local.validate_runtime_root(writable)

    def test_isolation_failure_refuses_before_lab_effects(self):
        runtime = self.make_runtime_dir()
        with (
            mock.patch.object(pi_local, "_isolation_supported", return_value=False),
            mock.patch("tempfile.mkdtemp") as mkdtemp,
        ):
            with self.assertRaises(WorkerError):
                PiLab(str(runtime), experimental=True).__enter__()
        mkdtemp.assert_not_called()

    def test_home_runtime_is_refused(self):
        td = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(td.cleanup)
        home = Path(td.name) / "home"
        home_runtime = home / "runtime"
        home_runtime.mkdir(parents=True)
        make_runtime(home_runtime)
        with mock.patch.object(Path, "home", return_value=home):
            with self.assertRaises(WorkerError):
                pi_local.validate_runtime_root(home_runtime)


class ConstructionAndLaunchTests(PiLabCase):
    def test_direct_construction_uses_initialized_lab_and_reserves_singleton(self):
        lab = self.make_lab()
        direct = PiWorker(lab, experimental=True)
        self.assertIn(direct, lab._workers)
        with mock.patch.object(
            PiWorker, "_validate_lab_structure", side_effect=AssertionError("structure")
        ) as structure:
            with self.assertRaises(WorkerError):
                lab.worker()
        structure.assert_not_called()
        with self.assertRaises(WorkerError):
            lab.__enter__()
        lab.close()
        with self.assertRaises(WorkerError):
            lab.__enter__()

    def test_real_argv_uses_shared_isolation_flags_without_running_pi(self):
        lab = self.make_lab()
        worker = lab.worker()
        argv = worker._build_command()
        self.assertEqual(argv[0], "/usr/bin/unshare")
        for flag in NAMESPACE_FLAGS:
            self.assertIn(flag, argv)
        self.assertIn("--map-current-user", argv)
        self.assertNotIn("--map-root-user", argv)
        separator = argv.index("--")
        self.assertEqual(argv[separator + 1], "/bin/node")
        self.assertEqual(argv[separator + 2], "/pi/dist/bundle/cli.js")
        self.assertEqual(argv[-1], FIXED_PROMPT)
        self.assertIn("--map-current-user", pi_local._UNSHARE_FLAGS)
        self.assertNotIn("--map-root-user", pi_local._UNSHARE_FLAGS)

    def test_cli_missing_auth_is_nonzero_not_success(self):
        runtime = self.make_runtime_dir()
        stdout = io.StringIO()
        with (
            mock.patch.object(pi_local, "_isolation_supported", return_value=True),
            mock.patch.object(PiWorker, "_build_command", return_value=fake_argv("missing_auth")),
            contextlib.redirect_stdout(stdout),
        ):
            rc = pi_local.main(["--experimental-pi", "--runtime-root", str(runtime)])
        self.assertEqual(rc, 1)
        self.assertIn("blocked", stdout.getvalue())

    def test_context_exception_terminates_active_child_and_closes_clean_lab(self):
        runtime = self.make_runtime_dir()
        root = None
        proc = None
        with mock.patch.object(pi_local, "_isolation_supported", return_value=True):
            try:
                with PiLab(str(runtime), experimental=True) as lab:
                    root = lab.root
                    worker = lab.worker()
                    with self.patch_fake(worker, "running"):
                        handle = worker.start(lab.new_context(generation=1))
                        proc = worker._active["proc"]
                        self.assertIsNotNone(handle)
                    raise RuntimeError("synthetic body failure")
            except RuntimeError:
                pass
        self.assertIsNotNone(proc)
        self.assertIsNotNone(proc.poll())
        self.assertIsNotNone(root)
        self.assertFalse(root.exists())


class CleanupDiagnosticsTests(PiLabCase):
    def test_cli_primary_and_cleanup_failure_stay_on_stderr_without_cleanup_canary(self):
        runtime = self.make_runtime_dir()
        stdout = io.StringIO()
        stderr = io.StringIO()
        processes = []
        labs = []

        def fail_collect(worker, handle):
            processes.append(worker._active["proc"])
            raise WorkerError("primary collect failure")

        def fail_close(lab):
            labs.append(lab)
            raise RuntimeError("raw cleanup canary")

        def cleanup_lab():
            if labs and labs[0].root is not None:
                shutil.rmtree(labs[0].root, ignore_errors=True)

        self.addCleanup(cleanup_lab)
        with (
            mock.patch.object(pi_local, "_isolation_supported", return_value=True),
            mock.patch.object(PiWorker, "_build_command", return_value=fake_argv("running")),
            mock.patch.object(PiWorker, "collect", autospec=True, side_effect=fail_collect),
            mock.patch.object(PiLab, "close", autospec=True, side_effect=fail_close),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = pi_local.main(["--experimental-pi", "--runtime-root", str(runtime)])
        self.assertEqual(rc, 4)
        self.assertEqual(stdout.getvalue(), "")
        self.assertTrue(stderr.getvalue().startswith("pi experimental refused: "))
        self.assertIn("primary collect failure", stderr.getvalue())
        self.assertIn("Pi lab cleanup failed; preserved", stderr.getvalue())
        self.assertNotIn("raw cleanup canary", stderr.getvalue())
        self.assertEqual(len(processes), 1)
        self.assertIsNotNone(processes[0].returncode)
        self.assertEqual(len(labs), 1)
        self.assertIn(f"preserved {labs[0].root}", stderr.getvalue())
        self.assertTrue(labs[0].root.exists())

    def test_cli_success_is_not_printed_when_cleanup_fails(self):
        runtime = self.make_runtime_dir()
        stdout = io.StringIO()
        stderr = io.StringIO()
        labs = []

        def fail_close(lab):
            labs.append(lab)
            raise RuntimeError("raw cleanup canary")

        def cleanup_lab():
            if labs and labs[0].root is not None:
                shutil.rmtree(labs[0].root, ignore_errors=True)

        self.addCleanup(cleanup_lab)
        with (
            mock.patch.object(pi_local, "_isolation_supported", return_value=True),
            mock.patch.object(PiWorker, "_build_command", return_value=fake_argv("success")),
            mock.patch.object(PiLab, "close", autospec=True, side_effect=fail_close),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = pi_local.main(["--experimental-pi", "--runtime-root", str(runtime)])
        self.assertEqual(rc, 4)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(len(labs), 1)
        self.assertEqual(
            stderr.getvalue(),
            f"pi experimental refused: Pi lab cleanup failed; preserved {labs[0].root}\n",
        )
        self.assertNotIn("raw cleanup canary", stderr.getvalue())
        self.assertTrue(labs[0].root.exists())

    def test_worker_error_cleanup_chains_original_without_cleanup_canary(self):
        runtime = self.make_runtime_dir()
        primary = WorkerError("primary body failure")
        lab = None

        def cleanup_lab():
            if lab is not None:
                lab.__dict__.pop("close", None)
                self.dispose_lab(lab)

        self.addCleanup(cleanup_lab)
        with mock.patch.object(pi_local, "_isolation_supported", return_value=True):
            with self.assertRaises(WorkerError) as raised:
                with PiLab(str(runtime), experimental=True) as entered:
                    lab = entered
                    lab.close = mock.Mock(side_effect=RuntimeError("raw cleanup canary"))
                    raise primary
        self.assertIs(raised.exception.__cause__, primary)
        self.assertIn("primary body failure", str(raised.exception))
        self.assertIn("Pi lab cleanup failed; preserved", str(raised.exception))
        self.assertNotIn("raw cleanup canary", str(raised.exception))
        self.assertTrue(
            any("Pi lab cleanup failed; preserved" in note for note in primary.__notes__)
        )
        self.assertTrue(lab.root.exists())

    def test_keyboard_interrupt_is_preserved_with_cleanup_note(self):
        runtime = self.make_runtime_dir()
        primary = KeyboardInterrupt()
        lab = None

        def cleanup_lab():
            if lab is not None:
                lab.__dict__.pop("close", None)
                self.dispose_lab(lab)

        self.addCleanup(cleanup_lab)
        with mock.patch.object(pi_local, "_isolation_supported", return_value=True):
            with self.assertRaises(KeyboardInterrupt) as raised:
                with PiLab(str(runtime), experimental=True) as entered:
                    lab = entered
                    lab.close = mock.Mock(side_effect=RuntimeError("raw cleanup canary"))
                    raise primary
        self.assertIs(raised.exception, primary)
        self.assertTrue(
            any("Pi lab cleanup failed; preserved" in note for note in primary.__notes__)
        )
        self.assertNotIn("raw cleanup canary", str(primary))
        self.assertTrue(lab.root.exists())

    def test_successful_cleanup_preserves_original_exception_object(self):
        runtime = self.make_runtime_dir()
        primary = RuntimeError("original body failure")
        root = None
        with mock.patch.object(pi_local, "_isolation_supported", return_value=True):
            with self.assertRaises(RuntimeError) as raised:
                with PiLab(str(runtime), experimental=True) as lab:
                    root = lab.root
                    raise primary
        self.assertIs(raised.exception, primary)
        self.assertIsNotNone(root)
        self.assertFalse(root.exists())


class WallLimitTests(PiLabCase):
    def bad_wall_values(self):
        return (
            math.nan,
            math.inf,
            -math.inf,
            0,
            -0.25,
            None,
            "bad",
            10**10000,
        )

    def test_wall_validation_rejects_nonfinite_nonpositive_and_overflowing_values(self):
        for index, value in enumerate(self.bad_wall_values()):
            with self.subTest(case=index):
                with self.assertRaisesRegex(WorkerError, "finite and positive"):
                    validate_wall_seconds(value)
        self.assertEqual(validate_wall_seconds("0.25"), 0.25)

    def test_lab_constructor_and_mutation_before_entry_reject_bad_wall_without_effects(self):
        runtime = self.make_runtime_dir()
        for index, value in enumerate(self.bad_wall_values()):
            with self.subTest(case=index):
                with self.assertRaises(WorkerError):
                    PiLab(str(runtime), experimental=True, wall_seconds=value)
        lab = PiLab(str(runtime), experimental=True, wall_seconds=1.0)
        for index, value in enumerate(self.bad_wall_values()):
            with self.subTest(mutated=index):
                lab.wall_seconds = value
                with (
                    mock.patch.object(pi_local, "_isolation_supported", return_value=True),
                    mock.patch("tempfile.mkdtemp", side_effect=AssertionError("effect")) as mkdtemp,
                ):
                    with self.assertRaises(WorkerError):
                        lab.__enter__()
                mkdtemp.assert_not_called()
                self.assertIsNone(lab.root)

    def test_invalid_lab_wall_does_not_reserve_worker(self):
        lab = self.make_lab()
        lab.wall_seconds = math.nan
        with self.assertRaises(WorkerError):
            PiWorker(lab, experimental=True)
        self.assertFalse(lab._pi_ownership.worker_reserved)
        self.assertEqual(lab._workers, [])

    def test_worker_or_lab_wall_mutation_refuses_before_validation_jail_or_spawn(self):
        lab = self.make_lab()
        worker = lab.worker()
        for target in ("worker", "lab"):
            with self.subTest(target=target):
                worker.wall_seconds = 5.0
                lab.wall_seconds = 5.0
                if target == "worker":
                    worker.wall_seconds = -1.0
                else:
                    lab.wall_seconds = math.inf
                with (
                    self.validation_spy(lab, worker) as validation_events,
                    mock.patch.object(lab, "_new_jail") as new_jail,
                    mock.patch.object(subprocess, "Popen") as popen,
                ):
                    with self.assertRaisesRegex(WorkerError, "finite and positive"):
                        worker.start(lab.new_context(generation=1))
                self.assertEqual(validation_events, [])
                new_jail.assert_not_called()
                popen.assert_not_called()
                self.assertIsNone(worker._active)

    def test_numeric_string_wall_is_valid_for_successful_operation(self):
        lab = self.make_lab(wall_seconds="5")
        worker = lab.worker()
        _handle, result = self.run_scenario(lab, worker, "success", generation=1)
        self.assertEqual(result.verdict, "completed")
        self.assertEqual(worker.wall_seconds, 5.0)


class LifecycleTests(PiLabCase):
    def test_success_validates_fixed_invocation_env_and_observed_head(self):
        lab = self.make_lab()
        worker = lab.worker()
        with self.assertRaises(WorkerError):
            lab.worker()
        ctx = lab.new_context(generation=1)
        with self.patch_fake(worker, "success"), mock.patch.dict(
            os.environ, {"PI_TEST_TOKEN_CANARY": "must-not-inherit"}
        ):
            handle = worker.start(ctx)
            with self.validation_spy(lab, worker) as duplicate_events:
                with self.assertRaises(WorkerError):
                    worker.start(lab.new_context(generation=2))
            self.assertEqual(duplicate_events, [])
            real_read = worker._read_bounded
            real_fence = worker._fence_active

            def read_then_spy(*args, **kwargs):
                order_events.append("read")
                return real_read(*args, **kwargs)

            def fence_then_spy(*args, **kwargs):
                order_events.append("fence")
                return real_fence(*args, **kwargs)

            with self.validation_spy(lab, worker) as order_events:
                with (
                    mock.patch.object(worker, "_read_bounded", side_effect=read_then_spy),
                    mock.patch.object(worker, "_fence_active", side_effect=fence_then_spy),
                ):
                    result = worker.collect(handle)
        self.assertEqual(order_events[:4], ["read", "fence", "worker-validate", "binding"])
        self.assertIn("prepare", order_events)
        self.assertIn("git", order_events)
        self.assertNotIn("cleanup", order_events)
        self.assertEqual(result.verdict, "completed")
        self.assertEqual(result.detail, "")
        self.assertIsNotNone(result.active_seconds)
        self.assertIsNone(result.usage)
        self.assertEqual(result.metadata["head_sha"], lab.initial_checkout.head)
        self.assertIsNone(worker.model_calls)
        lab.close()
        self.assertFalse(lab.root.exists())

    def test_documented_legacy_terminal_shape_is_accepted(self):
        lab = self.make_lab()
        worker = lab.worker()
        _handle, result = self.run_scenario(lab, worker, "legacy_terminal")
        self.assertEqual(result.verdict, "completed")

    def test_failed_verdict_uses_exact_schema_and_not_model_head(self):
        lab = self.make_lab()
        worker = lab.worker()
        _handle, result = self.run_scenario(lab, worker, "verdict_failed")
        self.assertEqual(result.verdict, "failed")
        self.assertEqual(result.metadata["head_sha"], lab.initial_checkout.head)

    def test_malformed_truncated_aborted_retry_error_and_forged_results_refused(self):
        scenarios = (
            "malformed",
            "truncated",
            "aborted",
            "retry",
            "error_event",
            "forged_result",
            "tool_use",
            "unexpected_verdict",
            "duplicate_result",
            "altered_prompt",
            "duplicate_key",
            "inconsistent_terminal",
            "malformed_type",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                lab = self.make_lab()
                worker = lab.worker()
                with self.patch_fake(worker, scenario):
                    handle = worker.start(lab.new_context(generation=1))
                    with self.assertRaises(WorkerError) as raised:
                        worker.collect(handle)
                self.assertNotIn("aaaa", str(raised.exception))

    def test_missing_auth_is_blocked_without_output_or_secret_leak(self):
        lab = self.make_lab()
        worker = lab.worker()
        with mock.patch.dict(os.environ, {"PI_TEST_TOKEN_CANARY": "canary-value"}):
            _handle, result = self.run_scenario(lab, worker, "missing_auth")
        self.assertEqual(result.verdict, "blocked")
        self.assertEqual(result.detail, "provider authentication unavailable")
        self.assertNotIn("canary-value", repr(result))
        self.assertNotIn("missing-auth", repr(result))

    def test_exact_missing_auth_json_is_blocked(self):
        lab = self.make_lab()
        worker = lab.worker()
        _handle, result = self.run_scenario(lab, worker, "missing_auth_json")
        self.assertEqual(result.verdict, "blocked")
        self.assertEqual(result.detail, "provider authentication unavailable")

    def test_unrelated_auth_text_and_other_nonzero_are_failed_without_raw_output(self):
        for scenario in ("unrelated_auth_text", "nonzero"):
            with self.subTest(scenario=scenario):
                lab = self.make_lab()
                worker = lab.worker()
                _handle, result = self.run_scenario(lab, worker, scenario)
                self.assertEqual(result.verdict, "failed")
                self.assertEqual(result.detail, "Pi runtime exited nonzero")

    def test_timeout_is_bounded_and_fenced(self):
        lab = self.make_lab(wall_seconds=0.2)
        worker = lab.worker()
        with self.patch_fake(worker, "timeout"):
            handle = worker.start(lab.new_context(generation=1))
            started = time.monotonic()
            with self.validation_spy(lab, worker) as validation_events:
                with self.assertRaises(WorkerError):
                    worker.collect(handle)
            self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(validation_events, [])
        self.assertFalse(worker.quarantined)
        self.assertIsNone(worker._active)

    def test_oversize_output_is_bounded_and_fenced(self):
        lab = self.make_lab(wall_seconds=5.0)
        worker = lab.worker()
        worker.output_limit = 4096
        with self.patch_fake(worker, "oversize"):
            handle = worker.start(lab.new_context(generation=1))
            started = time.monotonic()
            with self.validation_spy(lab, worker) as validation_events:
                with self.assertRaises(WorkerError):
                    worker.collect(handle)
            self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(validation_events, [])
        self.assertFalse(worker.quarantined)

    def test_read_failure_fences_running_process_exactly_once(self):
        lab = self.make_lab(wall_seconds=30.0)
        worker = lab.worker()
        with self.patch_fake(worker, "running"):
            handle = worker.start(lab.new_context(generation=1))
            proc = worker._active["proc"]
            real_read = os.read

            def fail_ready_output(fd, count):
                if fd == proc.stdout.fileno():
                    raise OSError("injected read failure")
                return real_read(fd, count)

            with (
                self.validation_spy(lab, worker) as validation_events,
                mock.patch("os.read", side_effect=fail_ready_output),
                mock.patch.object(worker, "_fence_process", wraps=worker._fence_process) as fence,
            ):
                with self.assertRaisesRegex(WorkerError, "output stream could not be read"):
                    worker.collect(handle)
            fence.assert_called_once_with(proc, proc.pid)
            self.assertEqual(validation_events, [])
            self.assertIsNone(worker._active)
            self.assertIsNotNone(proc.returncode)
            self.assertFalse(worker.quarantined)

    def test_selector_registration_failure_closes_selector_and_fences_without_validation(self):
        lab = self.make_lab(wall_seconds=30.0)
        worker = lab.worker()

        class BrokenSelector:
            def __init__(self):
                self.registrations = 0
                self.closed = False

            def register(self, fileobj, events):
                self.registrations += 1
                if self.registrations == 2:
                    raise OSError("injected selector registration failure")

            def close(self):
                self.closed = True

        broken = BrokenSelector()
        with self.patch_fake(worker, "running"):
            handle = worker.start(lab.new_context(generation=1))
            proc = worker._active["proc"]
            with (
                self.validation_spy(lab, worker) as validation_events,
                mock.patch.object(selectors, "DefaultSelector", return_value=broken),
            ):
                with self.assertRaises(OSError):
                    worker.collect(handle)
        self.assertEqual(broken.registrations, 2)
        self.assertTrue(broken.closed)
        self.assertEqual(validation_events, [])
        self.assertIsNone(worker._active)
        self.assertIsNotNone(proc.returncode)
        self.assertFalse(worker.quarantined)

    def test_cancel_running_process_confirmed(self):
        lab = self.make_lab(wall_seconds=30.0)
        worker = lab.worker()
        with self.patch_fake(worker, "running"):
            handle = worker.start(lab.new_context(generation=1))
            with self.validation_spy(lab, worker) as validation_events:
                worker.heartbeat(handle)
                with self.assertRaises(WorkerError):
                    lab.close()
                self.assertEqual(worker.terminate(handle), "confirmed")
        self.assertEqual(validation_events, [])
        self.assertFalse(worker.quarantined)

    def test_heartbeat_lost_process_ownership_quarantines_even_after_retry(self):
        lab = self.make_lab(wall_seconds=30.0)
        worker = lab.worker()
        with self.patch_fake(worker, "running"):
            handle = worker.start(lab.new_context(generation=1))
            with (
                self.validation_spy(lab, worker) as validation_events,
                mock.patch("os.waitid", side_effect=ChildProcessError("lost")),
            ):
                with self.assertRaisesRegex(WorkerError, "ownership is uncertain"):
                    worker.heartbeat(handle)
            self.assertTrue(worker.quarantined)
            self.assertEqual(validation_events, [])
            self.assertEqual(worker.terminate(handle), "confirmed")
        self.assertTrue(worker.quarantined)

    def test_negative_unshare_supervisor_exit_is_uncertain_without_validation(self):
        lab = self.make_lab(wall_seconds=30.0)
        worker = lab.worker()
        with self.patch_fake(worker, "running"):
            handle = worker.start(lab.new_context(generation=1))
            proc = worker._active["proc"]
            with (
                self.validation_spy(lab, worker) as validation_events,
                mock.patch.object(proc, "args", ["/usr/bin/unshare"]),
            ):
                self.assertEqual(worker.terminate(handle), "uncertain")
                with self.assertRaises(WorkerError):
                    lab.close()
        self.assertEqual(validation_events, [])
        self.assertLess(proc.returncode, 0)
        self.assertTrue(worker.quarantined)
        self.assertIsNotNone(worker._active)
        self.assertIs(worker._active["handle"], handle)
        self.assertTrue(lab.root.exists())

    def test_uncertain_fence_during_output_failures_retains_exact_handle(self):
        cases = (
            ("timeout", (b"", b"", True, False), "timed out"),
            ("oversize", (b"", b"", False, True), "exceeded its bound"),
            ("read", WorkerError("injected read failure"), "injected read failure"),
        )
        for name, read_result, message in cases:
            with self.subTest(name=name):
                lab = self.make_lab(wall_seconds=30.0)
                worker = lab.worker()
                with self.patch_fake(worker, "running"):
                    handle = worker.start(lab.new_context(generation=1))
                    if isinstance(read_result, BaseException):
                        read_patch = mock.patch.object(
                            worker, "_read_bounded", side_effect=read_result
                        )
                    else:
                        read_patch = mock.patch.object(
                            worker, "_read_bounded", return_value=read_result
                        )
                    with self.validation_spy(lab, worker) as validation_events:
                        with (
                            read_patch,
                            mock.patch.object(worker, "_fence_process", return_value="uncertain"),
                        ):
                            with self.assertRaisesRegex(WorkerError, message):
                                worker.collect(handle)
                        self.assertTrue(worker.quarantined)
                        self.assertIsNotNone(worker._active)
                        self.assertIs(worker._active["handle"], handle)
                        self.assertEqual(worker.terminate(handle), "confirmed")
                        with self.assertRaises(WorkerError):
                            lab.close()
                self.assertEqual(validation_events, [])
                self.assertTrue(worker.quarantined)
                self.assertIsNone(worker._active)
                self.assertTrue(lab.root.exists())

    def test_read_exception_and_failed_fence_preserve_primary_and_quarantine(self):
        lab = self.make_lab(wall_seconds=30.0)
        worker = lab.worker()
        primary = WorkerError("primary read failure")
        with self.patch_fake(worker, "running"):
            handle = worker.start(lab.new_context(generation=1))
            proc = worker._active["proc"]
            with self.validation_spy(lab, worker) as validation_events:
                with (
                    mock.patch.object(worker, "_read_bounded", side_effect=primary),
                    mock.patch.object(
                        worker, "_fence_process", side_effect=RuntimeError("raw fence canary")
                    ),
                ):
                    with self.assertRaises(WorkerError) as raised:
                        worker.collect(handle)
                self.assertIs(raised.exception, primary)
                self.assertTrue(worker.quarantined)
                self.assertIsNotNone(worker._active)
                self.assertIs(worker._active["handle"], handle)
                self.assertIn("Pi process fencing failed", primary.__notes__)
                self.assertNotIn("raw fence canary", str(primary))
                self.assertNotIn(
                    "raw fence canary", " ".join(primary.__notes__)
                )
                self.assertEqual(worker.terminate(handle), "confirmed")
                with self.assertRaises(WorkerError):
                    lab.close()
        self.assertEqual(validation_events, [])
        self.assertIsNone(worker._active)
        self.assertIsNotNone(proc.returncode)
        self.assertTrue(worker.quarantined)
        self.assertTrue(lab.root.exists())

    def test_cancel_term_resistant_process_group_confirmed(self):
        lab = self.make_lab(wall_seconds=30.0)
        worker = lab.worker()
        with self.patch_fake(worker, "term_resistant"):
            handle = worker.start(lab.new_context(generation=1))
            proc = worker._active["proc"]
            selector = selectors.DefaultSelector()
            selector.register(proc.stdout, selectors.EVENT_READ)
            try:
                self.assertTrue(selector.select(timeout=2.0), "fake child readiness timed out")
                self.assertEqual(os.read(proc.stdout.fileno(), 5), b"ready")
            finally:
                selector.close()
            self.assertEqual(worker.terminate(handle), "confirmed")
        self.assertFalse(worker.quarantined)
        with self.assertRaises(WorkerError):
            worker.heartbeat(handle)
        lab.close()
        self.assertFalse(lab.root.exists())

    def test_restart_requires_higher_generation_and_stale_handles_are_rejected(self):
        lab = self.make_lab()
        worker = lab.worker()
        first_handle, first = self.run_scenario(lab, worker, "success", generation=1)
        self.assertEqual(first.verdict, "completed")
        first_ctx = lab.new_context(generation=1)
        with self.assertRaises(WorkerError):
            worker.start(first_ctx)
        second_ctx = lab.new_context(generation=2)
        replayed = replace(
            second_ctx,
            session_id=first_handle.session_id,
            attempt_id=first_handle.attempt_id,
        )
        with self.assertRaises(WorkerError):
            worker.start(replayed)
        with self.patch_fake(worker, "success"):
            second_handle = worker.start(second_ctx)
            with self.assertRaises(WorkerError):
                worker.heartbeat(first_handle)
            with self.assertRaises(WorkerError):
                worker.collect(first_handle)
            self.assertEqual(worker.terminate(first_handle), "uncertain")
            second = worker.collect(second_handle)
        self.assertEqual(second.verdict, "completed")

    def test_nonlocal_or_overprivileged_context_refused_before_launch(self):
        lab = self.make_lab()
        worker = lab.worker()
        base = lab.new_context(generation=1)
        changes = (
            {"runtime": "hermes-kanban"},
            {"role": "review"},
            {"issue": 1},
            {"tools_allow": ("shell",)},
            {"workspace": "/tmp/not-the-lab"},
            {"generation": 0},
            {"plan": {"objective": "untrusted"}},
        )
        for change in changes:
            with self.subTest(change=next(iter(change))):
                with self.assertRaises(WorkerError):
                    worker.start(replace(base, **change))
        self.assertIsNone(worker._active)



class LaunchOwnershipTests(PiLabCase):
    def test_interrupted_pid_registration_fences_process_and_permanently_quarantines(self):
        lab = self.make_lab()
        worker = lab.worker()
        real_popen = subprocess.Popen
        real_fence = worker._fence_active
        wrappers = []
        fence_results = []

        class ForwardingPopen:
            def __init__(self, proc):
                self._proc = proc
                self.interrupt = KeyboardInterrupt()
                self.interrupted = False

            def __getattr__(self, name):
                return getattr(self._proc, name)

            @property
            def pid(self):
                if not self.interrupted:
                    self.interrupted = True
                    raise self.interrupt
                return self._proc.pid

        def record_fence(active, *args, **kwargs):
            result = real_fence(active, *args, **kwargs)
            fence_results.append(result)
            return result

        with self.patch_fake(worker, "running"), self.validation_spy(lab, worker) as events:
            def conditional_popen(argv, *args, **kwargs):
                proc = real_popen(argv, *args, **kwargs)
                if not self.is_fake_invocation(argv):
                    return proc
                events.append("popen")
                wrapper = ForwardingPopen(proc)
                wrappers.append(wrapper)
                return wrapper

            with (
                mock.patch.object(worker, "_fence_active", side_effect=record_fence),
                mock.patch.object(subprocess, "Popen", side_effect=conditional_popen),
            ):
                with self.assertRaises(KeyboardInterrupt) as raised:
                    worker.start(lab.new_context(generation=1))
            self.assertEqual(fence_results, ["confirmed"])
            self.assertEqual(len(wrappers), 1)
            wrapper = wrappers[0]
            self.assertIs(raised.exception, wrapper.interrupt)
            self.assertTrue(wrapper.interrupted)
            self.assertIsNone(worker._active)
            self.assertTrue(worker.quarantined)
            self.assertIsNotNone(wrapper.returncode)
            spawn = events.index("popen")
            self.assertEqual(events[spawn + 1:], [])
            with self.assertRaises(WorkerError):
                worker.start(lab.new_context(generation=2))
            self.assertTrue(worker.quarantined)
            with self.assertRaisesRegex(WorkerError, "quarantined"):
                lab.close()
            self.assertEqual(events[spawn + 1:], [])
        self.assertTrue(lab.root.exists())

    def test_launch_interrupt_before_ownership_quarantines_without_validation(self):
        lab = self.make_lab()
        worker = lab.worker()
        real_popen = subprocess.Popen
        interrupt = KeyboardInterrupt()

        with self.patch_fake(worker, "running"), self.validation_spy(lab, worker) as events:
            def conditional_popen(argv, *args, **kwargs):
                if not self.is_fake_invocation(argv):
                    return real_popen(argv, *args, **kwargs)
                events.append("popen")
                raise interrupt

            with mock.patch.object(subprocess, "Popen", side_effect=conditional_popen):
                with self.assertRaises(KeyboardInterrupt) as raised:
                    worker.start(lab.new_context(generation=1))
            self.assertIs(raised.exception, interrupt)
            self.assertIsNone(worker._active)
            self.assertTrue(worker.quarantined)
            spawn = events.index("popen")
            self.assertEqual(events[spawn + 1:], [])
            with self.assertRaisesRegex(WorkerError, "quarantined"):
                lab.close()
            self.assertEqual(events[spawn + 1:], [])
        self.assertTrue(lab.root.exists())

    def test_launch_oserror_is_sanitized_and_quarantines(self):
        lab = self.make_lab()
        worker = lab.worker()
        real_popen = subprocess.Popen
        raw_error = OSError("raw launch canary")

        with self.patch_fake(worker, "running"), self.validation_spy(lab, worker) as events:
            def conditional_popen(argv, *args, **kwargs):
                if not self.is_fake_invocation(argv):
                    return real_popen(argv, *args, **kwargs)
                events.append("popen")
                raise raw_error

            with mock.patch.object(subprocess, "Popen", side_effect=conditional_popen):
                with self.assertRaises(WorkerError) as raised:
                    worker.start(lab.new_context(generation=1))
            self.assertEqual(str(raised.exception), "cannot launch isolated Pi runtime")
            self.assertIs(raised.exception.__cause__, raw_error)
            self.assertNotIn("raw launch canary", str(raised.exception))
            self.assertIsNone(worker._active)
            self.assertTrue(worker.quarantined)
            spawn = events.index("popen")
            self.assertEqual(events[spawn + 1:], [])
            with self.assertRaisesRegex(WorkerError, "quarantined"):
                lab.close()
            self.assertEqual(events[spawn + 1:], [])
        self.assertTrue(lab.root.exists())


class RestartAndUncertaintyTests(PiLabCase):
    def test_generation_two_gets_fresh_validated_state_and_disjoint_jail(self):
        lab = self.make_lab()
        worker = lab.worker()
        environments = []
        popen_calls = []
        original_environment = worker._environment
        original_popen = subprocess.Popen

        def capture(state_name):
            env = original_environment(state_name)
            environments.append(dict(env))
            return env

        def capture_popen(*args, **kwargs):
            popen_calls.append((args, kwargs))
            return original_popen(*args, **kwargs)

        with (
            mock.patch.object(worker, "_environment", side_effect=capture),
            mock.patch.object(subprocess, "Popen", side_effect=capture_popen),
        ):
            self.run_scenario(lab, worker, "success", generation=1)
            first_jail = worker.jail
            first_home = first_jail / environments[0]["HOME"].lstrip("/")
            first_tmp = first_jail / environments[0]["TMPDIR"].lstrip("/")
            (first_home / "poisoned-home").write_text("poison")
            (first_tmp / "poisoned-tmp").write_text("poison")
            (first_jail / "bin" / "node").write_text("poisoned-node")
            (first_jail / "pi" / "dist" / "bundle" / "cli.js").write_text("poisoned-bundle")
            self.run_scenario(lab, worker, "success", generation=2)
            second_jail = worker.jail
        self.assertEqual(len(environments), 2)
        self.assertNotEqual(environments[0]["HOME"], environments[1]["HOME"])
        self.assertIsNot(first_jail, second_jail)
        self.assertNotEqual(first_jail, second_jail)
        for env in environments:
            self.assertRegex(env["HOME"], r"^/state-[^/]+/home$")
            self.assertRegex(env["TMPDIR"], r"^/state-[^/]+/tmp$")
            self.assertEqual(env["HOME"].rsplit("/", 1)[0], env["TMPDIR"].rsplit("/", 1)[0])
        states = [path for path in second_jail.glob("state-*") if path.is_dir()]
        self.assertEqual(len(states), 1)
        second_home = second_jail / environments[1]["HOME"].lstrip("/")
        second_tmp = second_jail / environments[1]["TMPDIR"].lstrip("/")
        self.assertFalse((second_home / "poisoned-home").exists())
        self.assertFalse((second_tmp / "poisoned-tmp").exists())
        self.assertEqual((second_jail / "bin" / "node").read_text(), "node")
        self.assertEqual(
            (second_jail / "pi" / "dist" / "bundle" / "cli.js").read_text(),
            "// fake runtime",
        )
        child_calls = [
            call for call in popen_calls if call[0] and call[0][0][0] == sys.executable
        ]
        self.assertEqual(len(child_calls), 2)
        self.assertEqual(child_calls[0][1]["cwd"], first_jail / "work")
        self.assertEqual(child_calls[1][1]["cwd"], second_jail / "work")
        dotgit = lab.work / ".git"
        record = lab.work.with_name(f".{lab.work.name}.factory-kit.json")
        self.assertTrue(dotgit.is_file())
        self.assertTrue(record.is_file())
        gitdir_text = dotgit.read_text().strip()
        self.assertTrue(gitdir_text.startswith("gitdir: "))
        gitdir = Path(gitdir_text.removeprefix("gitdir: "))
        ownership = json.loads(record.read_text())
        self.assertEqual(ownership["path"], str(lab.work))
        self.assertEqual(ownership["gitdir"], str(gitdir))
        for path in (lab.work, dotgit, record, gitdir):
            self.assertFalse(path.is_relative_to(first_jail))
            self.assertFalse(path.is_relative_to(second_jail))
        self.assertEqual(list((second_jail / "work").iterdir()), [])
        (second_jail / "work" / "dirty").write_text("dirty")
        with self.patch_fake(worker, "success"):
            with self.assertRaises(WorkerError):
                worker.start(lab.new_context(generation=3))
        self.assertIsNone(worker._active)
        with self.assertRaises(WorkerError):
            lab.close()
        self.assertTrue(lab.root.exists())

    def test_invalid_trusted_runtime_source_refuses_restart_before_effects(self):
        lab = self.make_lab()
        worker = lab.worker()
        self.run_scenario(lab, worker, "success", generation=1)
        (lab.test_runtime / "pi" / "package.json").write_text(json.dumps({
            "name": "@earendil-works/pi-coding-agent",
            "version": "1.9.1",
        }))
        before = worker.jail
        with (
            self.patch_fake(worker, "success"),
            mock.patch("tempfile.mkdtemp", side_effect=AssertionError("effect")) as mkdtemp,
        ):
            with self.assertRaises(WorkerError):
                worker.start(lab.new_context(generation=2))
        mkdtemp.assert_not_called()
        self.assertIs(worker.jail, before)
        self.assertIsNone(worker._active)

    def test_uncertain_normal_exit_retains_handle_and_blocks_all_validation(self):
        lab = self.make_lab()
        worker = lab.worker()
        with self.patch_fake(worker, "success"):
            handle = worker.start(lab.new_context(generation=1))
            proc = worker._active["proc"]
            with (
                self.validation_spy(lab, worker) as validation_events,
                mock.patch.object(worker, "_fence_exited_process", return_value="uncertain"),
            ):
                with self.assertRaisesRegex(WorkerError, "descendants could not be fenced"):
                    worker.collect(handle)
        self.assertEqual(validation_events, [])
        self.assertTrue(worker.quarantined)
        self.assertIsNotNone(worker._active)
        self.assertIs(worker._active["handle"], handle)
        proc.wait(timeout=1)
        self.assertIsNotNone(proc.returncode)
        with self.validation_spy(lab, worker) as blocked_events:
            with self.assertRaises(WorkerError):
                worker.collect(handle)
            with self.assertRaises(WorkerError):
                worker.start(lab.new_context(generation=2))
            with self.assertRaises(WorkerError):
                lab.close()
            with self.assertRaises(WorkerError):
                lab.__exit__(None, None, None)
        self.assertEqual(blocked_events, [])
        self.assertTrue(worker.quarantined)
        self.assertTrue(lab.root.exists())

    def test_fence_error_quarantines_immediately_and_exact_retry_reaps(self):
        lab = self.make_lab()
        worker = lab.worker()
        with self.patch_fake(worker, "success"):
            handle = worker.start(lab.new_context(generation=1))
            with (
                self.validation_spy(lab, worker) as validation_events,
                mock.patch.object(
                    worker, "_fence_exited_process", side_effect=OSError("injected fence failure")
                ),
            ):
                with self.assertRaises(OSError):
                    worker.collect(handle)
                self.assertTrue(worker.quarantined)
                self.assertIsNotNone(worker._active)
                self.assertIs(worker._active["handle"], handle)
                self.assertEqual(worker.terminate(handle), "confirmed")
        self.assertEqual(validation_events, [])
        self.assertTrue(worker.quarantined)
        self.assertIsNone(worker._active)
        with self.assertRaises(WorkerError):
            lab.close()
        self.assertTrue(lab.root.exists())

    def test_uncertain_termination_quarantines_restart_and_cleanup(self):
        lab = self.make_lab()
        worker = lab.worker()
        with self.patch_fake(worker, "running"):
            handle = worker.start(lab.new_context(generation=1))
            proc = worker._active["proc"]
            with mock.patch.object(worker, "_group_exists", return_value=True):
                self.assertEqual(worker.terminate(handle), "uncertain")
        self.assertTrue(worker.quarantined)
        self.assertIsNotNone(worker._active)
        self.assertIs(worker._active["handle"], handle)
        self.assertIsNotNone(proc.returncode)
        with self.validation_spy(lab, worker) as validation_events:
            with self.assertRaises(WorkerError):
                worker.start(lab.new_context(generation=2))
            with self.assertRaises(WorkerError):
                lab.close()
            with (
                mock.patch.object(worker, "_fence_active", wraps=worker._fence_active) as fence,
                mock.patch.object(worker, "_signal_group") as signal_group,
            ):
                self.assertEqual(worker.terminate(handle), "uncertain")
            fence.assert_called_once()
            signal_group.assert_not_called()
        self.assertEqual(validation_events, [])
        self.assertTrue(lab.root.exists())


class RuntimeCopyAndJailBindingTests(PiLabCase):
    def test_read_only_operator_runtime_copy_is_owner_writable_and_cleanup_succeeds(self):
        runtime = self.make_runtime_dir()
        source_dist = runtime / "pi" / "dist"
        source_dist.chmod(0o555)
        self.addCleanup(source_dist.chmod, 0o755)
        with mock.patch.object(pi_local, "_isolation_supported", return_value=True):
            lab = PiLab(str(runtime), experimental=True).__enter__()
        self.addCleanup(self.dispose_lab, lab)
        worker = lab.worker()
        _handle, result = self.run_scenario(lab, worker, "success", generation=1)
        copied_dist = worker.jail / "pi" / "dist"
        copied_mode = stat.S_IMODE(copied_dist.stat().st_mode)
        self.assertEqual(result.verdict, "completed")
        self.assertEqual(stat.S_IMODE(source_dist.stat().st_mode), 0o555)
        self.assertEqual(copied_mode & stat.S_IRWXU, stat.S_IRWXU)
        lab.close()
        self.assertFalse(lab.root.exists())

    def test_failed_new_work_binding_preserves_previous_generation_and_removes_stray(self):
        lab = self.make_lab()
        worker = lab.worker()
        self.run_scenario(lab, worker, "success", generation=1)
        previous_jail = worker.jail
        previous_binding = dict(lab._pi_ownership.binding)
        previous_jails = sorted(path.name for path in lab.root.glob("jail-*"))
        real_lstat = Path.lstat
        injected = False

        def fail_new_work_lstat(path):
            nonlocal injected
            if (
                not injected
                and path.name == "work"
                and path.parent != previous_jail
                and path.parent.parent == lab.root
            ):
                injected = True
                raise OSError("injected binding failure")
            return real_lstat(path)

        with (
            self.patch_fake(worker, "success"),
            mock.patch.object(Path, "lstat", autospec=True, side_effect=fail_new_work_lstat),
        ):
            with self.assertRaisesRegex(WorkerError, "cannot bind sterile Pi jail"):
                worker.start(lab.new_context(generation=2))
        self.assertTrue(injected)
        self.assertIs(worker.jail, previous_jail)
        self.assertIs(lab.jail, previous_jail)
        self.assertEqual(lab._pi_ownership.binding, previous_binding)
        self.assertEqual(
            sorted(path.name for path in lab.root.glob("jail-*")),
            previous_jails,
        )
        self.assertIsNone(worker._active)
        lab.close()
        self.assertFalse(lab.root.exists())


class WorkspaceFenceTests(PiLabCase):
    def test_dirty_worktree_is_preserved_and_cleanup_refused(self):
        lab = self.make_lab()
        worker = lab.worker()
        self.run_scenario(lab, worker, "success")
        note = lab.work / "note.txt"
        note.write_text("preserve")
        with self.assertRaises(WorkerError) as raised:
            lab.close()
        self.assertIn("preserved", str(raised.exception))
        self.assertTrue(lab.root.exists())
        self.assertEqual(note.read_text(), "preserve")

    def test_dirty_worktree_refuses_launch_before_effects(self):
        lab = self.make_lab()
        worker = lab.worker()
        (lab.work / "preexisting.txt").write_text("dirty")
        with self.patch_fake(worker, "success"):
            with self.assertRaises(WorkerError):
                worker.start(lab.new_context(generation=1))
        self.assertIsNone(worker._active)
        with self.assertRaises(WorkerError):
            lab.close()
        self.assertTrue(lab.root.exists())

    def test_dirty_child_work_refuses_collect_restart_and_close(self):
        lab = self.make_lab()
        worker = lab.worker()
        with self.patch_fake(worker, "success"):
            handle = worker.start(lab.new_context(generation=1))
            (worker.jail / "work" / "dirty").write_text("dirty")
            with self.assertRaisesRegex(WorkerError, "child work is dirty"):
                worker.collect(handle)
            with self.assertRaises(WorkerError):
                worker.start(lab.new_context(generation=2))
        self.assertIsNone(worker._active)
        self.assertFalse(worker.quarantined)
        with self.assertRaises(WorkerError):
            lab.close()
        self.assertTrue(lab.root.exists())

    def test_jail_symlink_or_inode_substitution_refuses_launch_and_cleanup(self):
        for mode in ("symlink", "inode"):
            with self.subTest(mode=mode):
                lab = self.make_lab()
                worker = lab.worker()
                self.run_scenario(lab, worker, "success", generation=1)
                moved = lab.root / "jail-moved"
                os.rename(lab.jail, moved)
                if mode == "symlink":
                    os.symlink(moved, lab.jail)
                else:
                    lab.jail.mkdir()
                with self.patch_fake(worker, "success"):
                    with self.assertRaises(WorkerError):
                        worker.start(lab.new_context(generation=2))
                with self.assertRaises(WorkerError):
                    lab.close()
                self.assertTrue(lab.root.exists())

    def test_binding_tampering_refuses_launch_and_cleanup(self):
        lab = self.make_lab()
        worker = lab.worker()
        record = lab.work.with_name(f".{lab.work.name}.factory-kit.json")
        data = json.loads(record.read_text())
        data["work_key"] = "tampered"
        record.write_text(json.dumps(data))
        with self.patch_fake(worker, "success"):
            with self.assertRaises(WorkerError):
                worker.start(lab.new_context(generation=1))
        with self.assertRaises(WorkerError):
            lab.close()
        self.assertTrue(lab.root.exists())

    def test_clean_cleanup_removes_only_after_process_fence(self):
        lab = self.make_lab()
        worker = lab.worker()
        handle, result = self.run_scenario(lab, worker, "success")
        self.assertEqual(result.metadata["head_sha"], lab.initial_checkout.head)
        lab.close()
        self.assertFalse(lab.root.exists())
        self.assertFalse(lab.work.exists())


if __name__ == "__main__":
    unittest.main()
