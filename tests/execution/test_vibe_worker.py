#!/usr/bin/env python3
"""Unit tests for the Vibe CLI harness adapter (#251).

Coverage follows the adapter's contract:

- ``parse_result_block`` — the closed result-block parser: valid block,
  missing, duplicate, unterminated, malformed JSON, wrong shape.
- ``VibeWorker._map_verdict`` — role-specific verdict mapping: review
  verdicts come from metadata, implementation/plan from the top level,
  unknown verdicts fail closed.
- ``VibeWorker._model_flags`` — the ``--model`` pin: bare alias,
  ``provider/model`` split, empty refusal.
- ``VibeWorker._usage_from_export`` — token/cost normalization; hollow
  shapes stay ``None`` (unknown, never zero).
- ``VibeWorker.start`` / ``collect`` / ``terminate`` — the process
  lifecycle over fake ``runner``/``popen`` seams: argv shape, result
  parsing from stdout, usage from export.json, SIGTERM fencing.
- ``worker_profiles`` — vibe rejects ``runtime.roles.<role>.profile``.
- ``preflight_readings`` — binary detection and model provider keying.
- ``registration`` — the HarnessRegistration binds results+cleanup
  seams, never triage (vibe triage is not yet supported).
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.execution.vibe import (  # noqa: E402
    RESULT_BEGIN,
    RESULT_END,
    VIBE_MIN_VERSION,
    VibeWorker,
    parse_result_block,
    preflight_readings,
    registration,
    worker_profiles,
)
from factory_kit.execution.worker import (  # noqa: E402
    DispatchContext,
    WorkerError,
)


def _ctx(**overrides):
    base = dict(
        work_key="wk-1",
        task_id="task-1",
        issue=42,
        generation=1,
        attempt_id="task-1-a01",
        role="implementation",
        session_id="sess-abc123",
        runtime="vibe",
        model="mistral-5-0-nano",
        skills={},
        config_digest="cfg",
        policy_digest="pol",
        workspace="/tmp/fk-test-workspace",
        limits={"active_worker_minutes": 60},
        acceptance_ref="repo#42/criteria@abc",
    )
    base.update(overrides)
    return DispatchContext(**base)


def _vibe_worker(results_dir, **kwargs):
    """A VibeWorker over a per-test results root, fake clock and sleep."""
    return VibeWorker(
        "/tmp/repo",
        "owner/repo",
        sleep=lambda _: None,
        clock=lambda: 1000.0,
        results_dir=results_dir,
        **kwargs,
    )


def _collect_attempt(
    worker,
    results_dir,
    ctx,
    *,
    stdout_text,
    role="implementation",
    output_dir=None,
    seed_output_dir=True,
):
    """Seed one finished attempt on ``worker`` and collect it (#250)."""
    if output_dir is None:
        output_dir = os.path.join(os.path.abspath(results_dir), ctx.attempt_id)
    os.makedirs(output_dir, exist_ok=True)
    stdout_path = os.path.join(output_dir, "stdout.log")
    with open(stdout_path, "w") as fh:
        fh.write(stdout_text)
    live = {
        "ctx": ctx,
        "process": _FakeProcess(exit_code=0),
        "branch": "fk/issue-42-g1",
        "stdout_path": stdout_path,
        "started_epoch": 900.0,
    }
    if seed_output_dir:
        live["output_dir"] = output_dir
    worker._live[ctx.attempt_id] = live
    from factory_kit.execution.worker import SessionHandle

    handle = SessionHandle(
        session_id=ctx.session_id,
        attempt_id=ctx.attempt_id,
        role=role,
        started_epoch=900.0,
        runtime_ref="12345",
    )
    # _remember reads the worktree head — stub it
    worker._for_context = lambda c: mock.Mock(
        prepare=lambda create=False: mock.Mock(head="abc123")
    )
    return worker.collect(handle)


class ParseResultBlock(unittest.TestCase):
    """The closed result-block parser — fail-closed on every bad shape."""

    def test_valid_block(self):
        text = (
            "Some narrative summary.\n"
            f"{RESULT_BEGIN}\n"
            '{"verdict": "completed", "summary": "did the thing", '
            '"metadata": {"head_sha": "abc123"}}\n'
            f"{RESULT_END}\n"
        )
        verdict, metadata, summary = parse_result_block(text)
        self.assertEqual(verdict, "completed")
        self.assertEqual(metadata, {"head_sha": "abc123"})
        self.assertEqual(summary, "did the thing")

    def test_valid_block_no_metadata(self):
        text = f'{RESULT_BEGIN}\n{{"verdict": "completed"}}\n{RESULT_END}'
        verdict, metadata, _ = parse_result_block(text)
        self.assertEqual(verdict, "completed")
        self.assertIsNone(metadata)

    def test_summary_falls_back_to_narrative(self):
        text = (
            "I implemented the feature and committed it.\n"
            f"{RESULT_BEGIN}\n"
            '{"verdict": "completed"}\n'
            f"{RESULT_END}"
        )
        _, _, summary = parse_result_block(text)
        self.assertIn("implemented the feature", summary)

    def test_missing_block(self):
        with self.assertRaises(WorkerError) as cm:
            parse_result_block("just some text with no block")
        self.assertIn("result-block-missing", str(cm.exception))

    def test_duplicate_block(self):
        block = f'{RESULT_BEGIN}\n{{"verdict": "completed"}}\n{RESULT_END}\n'
        with self.assertRaises(WorkerError) as cm:
            parse_result_block(block + block)
        self.assertIn("result-block-duplicate", str(cm.exception))

    def test_unterminated_block(self):
        text = f'{RESULT_BEGIN}\n{{"verdict": "completed"}}\n'
        with self.assertRaises(WorkerError) as cm:
            parse_result_block(text)
        self.assertIn("result-block-unterminated", str(cm.exception))

    def test_invalid_json(self):
        text = f"{RESULT_BEGIN}\nnot json\n{RESULT_END}"
        with self.assertRaises(WorkerError) as cm:
            parse_result_block(text)
        self.assertIn("result-block-invalid-json", str(cm.exception))

    def test_not_an_object(self):
        text = f'{RESULT_BEGIN}\n["array"]\n{RESULT_END}'
        with self.assertRaises(WorkerError) as cm:
            parse_result_block(text)
        self.assertIn("result-block-not-an-object", str(cm.exception))

    def test_verdict_missing(self):
        text = f'{RESULT_BEGIN}\n{{"metadata": {{}}}}\n{RESULT_END}'
        with self.assertRaises(WorkerError) as cm:
            parse_result_block(text)
        self.assertIn("result-block-verdict-missing", str(cm.exception))

    def test_verdict_not_a_string(self):
        text = f'{RESULT_BEGIN}\n{{"verdict": 42}}\n{RESULT_END}'
        with self.assertRaises(WorkerError) as cm:
            parse_result_block(text)
        self.assertIn("result-block-verdict-missing", str(cm.exception))

    def test_metadata_not_an_object(self):
        text = (
            f'{RESULT_BEGIN}\n{{"verdict": "completed", "metadata": "x"}}\n{RESULT_END}'
        )
        with self.assertRaises(WorkerError) as cm:
            parse_result_block(text)
        self.assertIn("result-block-metadata-not-an-object", str(cm.exception))

    def test_non_string_input(self):
        with self.assertRaises(WorkerError):
            parse_result_block(None)

    def test_extra_trailing_closers_repaired(self):
        """Smaller models sometimes emit extra trailing ``}``/``]``."""
        text = (
            f"{RESULT_BEGIN}\n"
            '{"verdict": "approved", "metadata": {"verdict": "approved", '
            '"findings": []}}}\n'
            f"{RESULT_END}"
        )
        verdict, metadata, _ = parse_result_block(text)
        self.assertEqual(verdict, "approved")
        self.assertEqual(metadata["verdict"], "approved")

    def test_extra_trailing_bracket_repaired(self):
        text = (
            f"{RESULT_BEGIN}\n"
            '{"verdict": "completed", "metadata": {"items": [1, 2]}}]\n'
            f"{RESULT_END}"
        )
        verdict, metadata, _ = parse_result_block(text)
        self.assertEqual(verdict, "completed")
        self.assertEqual(metadata["items"], [1, 2])

    def test_truly_malformed_json_still_fails(self):
        text = f"{RESULT_BEGIN}\n{{not valid json at all}}\n{RESULT_END}"
        with self.assertRaises(WorkerError) as cm:
            parse_result_block(text)
        self.assertIn("result-block-invalid-json", str(cm.exception))

    def test_missing_closers_not_repaired(self):
        """Trimming only removes trailing closers; missing ones fail."""
        text = f'{RESULT_BEGIN}\n{{"verdict": "completed"\n{RESULT_END}'
        with self.assertRaises(WorkerError) as cm:
            parse_result_block(text)
        self.assertIn("result-block-invalid-json", str(cm.exception))


class MapVerdict(unittest.TestCase):
    """Role-specific verdict mapping — the lane never guesses approval."""

    def setUp(self):
        self.worker = VibeWorker("/tmp/repo", "owner/repo")

    def test_review_approved_from_metadata(self):
        verdict, _ = self.worker._map_verdict(
            "review", "completed", {"verdict": "approved"}, "looks good"
        )
        self.assertEqual(verdict, "approved")

    def test_review_changes_requested_from_metadata(self):
        verdict, _ = self.worker._map_verdict(
            "review", "completed", {"verdict": "changes-requested"}, "fix needed"
        )
        self.assertEqual(verdict, "changes-requested")

    def test_review_rejected_from_metadata(self):
        verdict, _ = self.worker._map_verdict(
            "review", "completed", {"verdict": "rejected"}, "fundamental issues"
        )
        self.assertEqual(verdict, "rejected")

    def test_review_verdict_missing_is_failure(self):
        verdict, detail = self.worker._map_verdict("review", "completed", {}, "summary")
        self.assertEqual(verdict, "failed")
        self.assertEqual(detail, "review-verdict-missing")

    def test_review_verdict_from_top_level_when_metadata_absent(self):
        verdict, _ = self.worker._map_verdict("review", "approved", None, "ok")
        self.assertEqual(verdict, "approved")

    def test_review_unknown_top_level_is_failure(self):
        verdict, detail = self.worker._map_verdict("review", "completed", None, "")
        self.assertEqual(verdict, "failed")
        self.assertEqual(detail, "review-verdict-missing")

    def test_implementation_completed(self):
        verdict, _ = self.worker._map_verdict(
            "implementation", "completed", None, "done"
        )
        self.assertEqual(verdict, "completed")

    def test_implementation_failed(self):
        verdict, _ = self.worker._map_verdict("implementation", "failed", None, "err")
        self.assertEqual(verdict, "failed")

    def test_implementation_blocked(self):
        verdict, _ = self.worker._map_verdict("implementation", "blocked", None, "why")
        self.assertEqual(verdict, "blocked")

    def test_implementation_unknown_verdict_is_failure(self):
        verdict, detail = self.worker._map_verdict(
            "implementation", "approved", None, ""
        )
        self.assertEqual(verdict, "failed")
        self.assertIn("implementation-verdict-unknown", detail)

    def test_plan_completed(self):
        verdict, _ = self.worker._map_verdict("plan", "completed", None, "plan ready")
        self.assertEqual(verdict, "completed")

    def test_plan_blocked(self):
        verdict, _ = self.worker._map_verdict("plan", "blocked", None, "cannot plan")
        self.assertEqual(verdict, "blocked")

    def test_plan_unknown_verdict_is_failure(self):
        verdict, detail = self.worker._map_verdict("plan", "approved", None, "")
        self.assertEqual(verdict, "failed")
        self.assertIn("plan-verdict-unknown", detail)


class ModelFlags(unittest.TestCase):
    """The ``--model`` pin."""

    def setUp(self):
        self.worker = VibeWorker("/tmp/repo", "owner/repo")

    def test_bare_alias(self):
        flags = self.worker._model_flags(_ctx(model="mistral-5-0-nano"))
        self.assertEqual(flags, ["--model", "mistral-5-0-nano"])

    def test_provider_prefix_stripped(self):
        flags = self.worker._model_flags(_ctx(model="mistral/mistral-5-0-nano"))
        self.assertEqual(flags, ["--model", "mistral-5-0-nano"])

    def test_empty_model_refused(self):
        with self.assertRaises(WorkerError):
            self.worker._model_flags(_ctx(model=""))

    def test_none_model_refused(self):
        with self.assertRaises(WorkerError):
            self.worker._model_flags(_ctx(model=None))


class UsageFromExport(unittest.TestCase):
    """Token/cost normalization — hollow shapes stay unknown."""

    def setUp(self):
        self.worker = VibeWorker("/tmp/repo", "owner/repo")

    def test_tokens_and_cost(self):
        export = {
            "usage": {"total_tokens": 1500, "input_tokens": 1000, "output_tokens": 500},
            "cost_usd": 0.01,
        }
        usage = self.worker._usage_from_export(export)
        self.assertIsNotNone(usage)
        self.assertEqual(usage["tokens"], [{"kind": "total", "count": 1500}])
        self.assertEqual(usage["billed"], {"amount": 0.01, "currency": "USD"})

    def test_tokens_only(self):
        export = {"usage": {"total_tokens": 100}}
        usage = self.worker._usage_from_export(export)
        self.assertIsNotNone(usage)
        self.assertEqual(usage["tokens"], [{"kind": "total", "count": 100}])
        self.assertIsNone(usage["billed"])

    def test_cost_only(self):
        export = {"cost_usd": 0.5}
        usage = self.worker._usage_from_export(export)
        self.assertIsNotNone(usage)
        self.assertIsNone(usage["tokens"])
        self.assertEqual(usage["billed"], {"amount": 0.5, "currency": "USD"})

    def test_hollow_shape_is_none(self):
        self.assertIsNone(self.worker._usage_from_export({}))
        self.assertIsNone(self.worker._usage_from_export({"usage": {}}))
        self.assertIsNone(self.worker._usage_from_export({"usage": "not-a-dict"}))
        self.assertIsNone(self.worker._usage_from_export(None))
        self.assertIsNone(
            self.worker._usage_from_export({"usage": {"total_tokens": "lots"}})
        )

    def test_zero_tokens_is_still_measured(self):
        export = {"usage": {"total_tokens": 0}}
        usage = self.worker._usage_from_export(export)
        self.assertIsNotNone(usage)
        self.assertEqual(usage["tokens"], [{"kind": "total", "count": 0}])


class WorkerProfiles(unittest.TestCase):
    """Vibe has no profiles — a manifest that sets one is rejected."""

    def test_no_profiles_configured(self):
        effective = {
            "runtime": {
                "name": "vibe",
                "roles": {
                    "implementation": {"model": "mistral-5-0-nano"},
                    "review": {"model": "mistral-5-0-nano"},
                },
            }
        }
        self.assertEqual(worker_profiles(effective), {})

    def test_profile_configured_is_rejected(self):
        effective = {
            "runtime": {
                "name": "vibe",
                "roles": {
                    "implementation": {
                        "model": "mistral-5-0-nano",
                        "profile": "fk-impl",
                    },
                },
            }
        }
        with self.assertRaises(WorkerError) as cm:
            worker_profiles(effective)
        self.assertIn("no profiles", str(cm.exception))


class PreflightReadings(unittest.TestCase):
    """Binary detection and model provider keying."""

    def test_vibe_binary_found(self):
        with mock.patch("shutil.which", return_value="/usr/bin/vibe"):
            executable, models = preflight_readings(
                {
                    "runtime": {
                        "roles": {
                            "implementation": {"model": "mistral-5-0-nano"},
                        }
                    }
                }
            )
        self.assertEqual(executable, "/usr/bin/vibe")
        # Models are keyed the way dispatch_gate looks them up: the
        # provider part of provider/model (the full name when bare).
        self.assertIn("mistral-5-0-nano", models)
        self.assertTrue(models["mistral-5-0-nano"]["authenticated"])

    def test_vibe_binary_missing(self):
        with mock.patch("shutil.which", return_value=None):
            executable, models = preflight_readings({"runtime": {"roles": {}}})
        self.assertIsNone(executable)
        self.assertFalse(models["vibe"]["authenticated"])

    def test_provider_prefix_model(self):
        with mock.patch("shutil.which", return_value="/usr/bin/vibe"):
            _, models = preflight_readings(
                {
                    "runtime": {
                        "roles": {
                            "implementation": {"model": "mistral/mistral-5-0-nano"},
                        }
                    }
                }
            )
        self.assertIn("mistral", models)


class Registration(unittest.TestCase):
    """The HarnessRegistration binds results+cleanup, never triage."""

    def test_registration_seams(self):
        reg = registration("/tmp/repo", "owner/repo", {}, on_poll=None)
        self.assertIsNotNone(reg.adapter)
        self.assertIs(reg.results, reg.adapter)
        self.assertIs(reg.cleanup, reg.adapter)
        self.assertIsNone(reg.triage)
        self.assertIsNone(reg.recovery)
        self.assertIsNone(reg.messaging)
        self.assertFalse(reg.remote)

    def test_registration_with_review_policy(self):
        effective = {
            "verification": {"acceptance_commands": ["npm test"]},
            "review": {"rules": []},
        }
        reg = registration("/tmp/repo", "owner/repo", effective, on_poll=None)
        self.assertEqual(reg.adapter.acceptance_commands, ("npm test",))
        self.assertEqual(reg.adapter.review_policy, {"rules": []})


class _FakeProcess:
    """A fake Popen process for lifecycle tests."""

    def __init__(self, *, exit_code=0, stdout_text="", export=None):
        self._exit_code = exit_code
        self._stdout_text = stdout_text
        self._export = export
        self._poll_count = 0
        self._terminated = False
        self._killed = False
        self.pid = 12345
        self.returncode = None

    def poll(self):
        self._poll_count += 1
        # Exit on the second poll so collect's loop runs at least once.
        if self._poll_count >= 2 and not self._terminated and not self._killed:
            self.returncode = self._exit_code
        return self.returncode

    def send_signal(self, sig):
        self._terminated = True
        self.returncode = 3

    def kill(self):
        self._killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        self.returncode = self._exit_code if not self._killed else -9
        return self.returncode


class Lifecycle(unittest.TestCase):
    """start/collect/terminate over fake runner+popen seams."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.repo)
        self.workspace = os.path.join(self.tmp.name, "workspace")
        os.makedirs(self.workspace)
        self.exports = os.path.join(self.tmp.name, "exports")

    def _make_worker(self, *, process=None, issue_body=None, git_runner=None):
        issue = issue_body or {
            "number": 42,
            "title": "Test issue",
            "body": "Fix the thing",
            "url": "https://example.com/42",
            "updatedAt": "2026-01-01",
        }

        def runner(argv, env=None, timeout=None, cwd=None):
            argv = [str(a) for a in argv]
            if argv[0].endswith("gh"):
                return mock.Mock(returncode=0, stdout=json.dumps(issue), stderr="")
            if argv[0].endswith("git"):
                if git_runner:
                    return git_runner(argv)
                # Minimal git responses for workspace.prepare
                if "rev-parse" in argv:
                    return mock.Mock(returncode=0, stdout="a" * 40 + "\n", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        popen_calls = []

        def popen(argv, *, cwd=None, stdout=None, stderr=None, env=None):
            popen_calls.append({"argv": argv, "cwd": cwd})
            return process or _FakeProcess()

        worker = VibeWorker(
            self.repo,
            "owner/repo",
            runner=runner,
            popen=popen,
            sleep=lambda _: None,
            clock=lambda: 1000.0,
            results_dir=self.exports,
        )
        worker._popen_calls = popen_calls
        return worker

    def test_model_calls_counts_starts(self):
        worker = self._make_worker()
        self.assertEqual(worker.model_calls, 0)
        worker._starts = 3
        self.assertEqual(worker.model_calls, 3)

    def test_unsupported_role_refused(self):
        worker = self._make_worker()
        with self.assertRaises(WorkerError):
            worker.start(_ctx(role="triage"))

    def test_min_version_constant(self):
        self.assertEqual(VIBE_MIN_VERSION, (3, 2, 0))

    def test_result_begin_end_markers(self):
        self.assertEqual(RESULT_BEGIN, "===FACTORY-KIT-RESULT===")
        self.assertEqual(RESULT_END, "===END===")


class CollectResultParsing(unittest.TestCase):
    """collect() maps the worker's stdout + export.json to a WorkerResult."""

    def _collect_with(
        self, *, stdout_text, export=None, exit_code=0, role="implementation"
    ):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        output_dir = os.path.join(tmp.name, "out")
        os.makedirs(output_dir)
        stdout_path = os.path.join(output_dir, "stdout.log")
        with open(stdout_path, "w") as fh:
            fh.write(stdout_text)
        if export is not None:
            with open(os.path.join(output_dir, "export.json"), "w") as fh:
                json.dump(export, fh)

        proc = _FakeProcess(exit_code=exit_code)
        worker = VibeWorker(
            "/tmp/repo",
            "owner/repo",
            sleep=lambda _: None,
            clock=lambda: 1000.0,
        )
        ctx = _ctx(role=role)
        worker._live[ctx.attempt_id] = {
            "ctx": ctx,
            "process": proc,
            "branch": "fk/issue-42-g1",
            "output_dir": output_dir,
            "stdout_path": stdout_path,
            "started_epoch": 900.0,
        }
        from factory_kit.execution.worker import SessionHandle

        handle = SessionHandle(
            session_id=ctx.session_id,
            attempt_id=ctx.attempt_id,
            role=role,
            started_epoch=900.0,
            runtime_ref="12345",
        )
        return worker, handle, ctx

    def test_implementation_completed(self):
        stdout = (
            "Implemented the fix.\n"
            f"{RESULT_BEGIN}\n"
            '{"verdict": "completed", "summary": "fixed", '
            '"metadata": {"head_sha": "abc123", "acceptance": "passed"}}\n'
            f"{RESULT_END}"
        )
        worker, handle, ctx = self._collect_with(
            stdout_text=stdout,
            export={
                "usage": {"total_tokens": 500},
                "cost_usd": 0.001,
                "outcome": "finished",
            },
        )
        # _remember reads the worktree head — stub it
        worker._for_context = lambda c: mock.Mock(
            prepare=lambda create=False: mock.Mock(head="abc123")
        )
        result = worker.collect(handle)
        self.assertEqual(result.verdict, "completed")
        self.assertIsNotNone(result.usage)

    def test_review_approved(self):
        stdout = (
            f"{RESULT_BEGIN}\n"
            '{"verdict": "approved", "summary": "LGTM", '
            '"metadata": {"verdict": "approved", "reviewed_sha": "abc123", '
            '"findings": [], "structured_findings": [], "resolved_findings": []}}\n'
            f"{RESULT_END}"
        )
        worker, handle, ctx = self._collect_with(stdout_text=stdout, role="review")
        worker._for_context = lambda c: mock.Mock(
            prepare=lambda create=False: mock.Mock(head="abc123")
        )
        result = worker.collect(handle)
        self.assertEqual(result.verdict, "approved")

    def test_review_changes_requested(self):
        stdout = (
            f"{RESULT_BEGIN}\n"
            '{"verdict": "changes-requested", "summary": "issues found", '
            '"metadata": {"verdict": "changes-requested", "reviewed_sha": "abc123", '
            '"findings": ["F1: bug"], "structured_findings": [], "resolved_findings": []}}\n'
            f"{RESULT_END}"
        )
        worker, handle, ctx = self._collect_with(stdout_text=stdout, role="review")
        worker._for_context = lambda c: mock.Mock(
            prepare=lambda create=False: mock.Mock(head="abc123")
        )
        result = worker.collect(handle)
        self.assertEqual(result.verdict, "changes-requested")

    def test_missing_result_block_is_failure(self):
        worker, handle, ctx = self._collect_with(stdout_text="no block here")
        worker._for_context = lambda c: mock.Mock(
            prepare=lambda create=False: mock.Mock(head="abc123")
        )
        result = worker.collect(handle)
        self.assertEqual(result.verdict, "failed")
        self.assertIn("result-parse", result.detail)

    def test_nonzero_exit_without_output_is_failure(self):
        worker, handle, ctx = self._collect_with(
            stdout_text="",
            exit_code=1,
            export={"error": "api key invalid", "outcome": "error"},
        )
        worker._for_context = lambda c: mock.Mock(
            prepare=lambda create=False: mock.Mock(head="abc123")
        )
        result = worker.collect(handle)
        self.assertEqual(result.verdict, "failed")
        self.assertIn("vibe-exit-1", result.detail)

    def test_review_missing_verdict_is_failure(self):
        stdout = (
            f"{RESULT_BEGIN}\n"
            '{"verdict": "completed", "summary": "done", "metadata": {}}\n'
            f"{RESULT_END}"
        )
        worker, handle, ctx = self._collect_with(stdout_text=stdout, role="review")
        worker._for_context = lambda c: mock.Mock(
            prepare=lambda create=False: mock.Mock(head="abc123")
        )
        result = worker.collect(handle)
        self.assertEqual(result.verdict, "failed")
        self.assertIn("review-verdict-missing", result.detail)


class Terminate(unittest.TestCase):
    """SIGTERM fencing — confirmed only when the process provably exited."""

    def test_already_exited_is_confirmed(self):
        proc = _FakeProcess(exit_code=0)
        proc.returncode = 0
        worker = VibeWorker(
            "/tmp/repo", "owner/repo", sleep=lambda _: None, clock=lambda: 1000.0
        )
        ctx = _ctx()
        worker._live[ctx.attempt_id] = {"process": proc}
        from factory_kit.execution.worker import SessionHandle

        handle = SessionHandle(
            session_id=ctx.session_id,
            attempt_id=ctx.attempt_id,
            role="implementation",
            started_epoch=0.0,
            runtime_ref="12345",
        )
        self.assertEqual(worker.terminate(handle), "confirmed")

    def test_no_process_is_uncertain(self):
        worker = VibeWorker("/tmp/repo", "owner/repo")
        from factory_kit.execution.worker import SessionHandle

        handle = SessionHandle(
            session_id="s",
            attempt_id="nonexistent",
            role="implementation",
            started_epoch=0.0,
        )
        self.assertEqual(worker.terminate(handle), "uncertain")

    def test_sigterm_fences_running_process(self):
        proc = _FakeProcess(exit_code=0)
        worker = VibeWorker(
            "/tmp/repo", "owner/repo", sleep=lambda _: None, clock=lambda: 1000.0
        )
        ctx = _ctx()
        worker._live[ctx.attempt_id] = {"process": proc}
        from factory_kit.execution.worker import SessionHandle

        handle = SessionHandle(
            session_id=ctx.session_id,
            attempt_id=ctx.attempt_id,
            role="implementation",
            started_epoch=0.0,
            runtime_ref="12345",
        )
        result = worker.terminate(handle)
        self.assertEqual(result, "confirmed")
        self.assertTrue(proc._terminated)


class ResultFor(unittest.TestCase):
    """result_for re-reads cached results; unknown ids return None."""

    def test_cached_result(self):
        worker = VibeWorker("/tmp/repo", "owner/repo")
        worker._results["task-1-a01"] = {"result": "cached"}
        self.assertEqual(worker.result_for("task-1-a01"), {"result": "cached"})

    def test_unknown_attempt(self):
        worker = VibeWorker("/tmp/repo", "owner/repo")
        self.assertIsNone(worker.result_for("nonexistent"))


class ResultForRestart(unittest.TestCase):
    """#250: after a driver restart, result_for re-reads the persisted
    result of a previously collected attempt from the attempt's output
    directory (``<results_dir>/<attempt_id>/result.json``)."""

    def test_restart_rereads_persisted_result(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        stdout = (
            "Implemented the fix.\n"
            f"{RESULT_BEGIN}\n"
            '{"verdict": "completed", "summary": "fixed — café \\"quoted\\"", '
            '"metadata": {"head_sha": "abc123"}}\n'
            f"{RESULT_END}"
        )
        ctx = _ctx()
        worker1 = _vibe_worker(results_dir)
        _collect_attempt(worker1, results_dir, ctx, stdout_text=stdout)
        # The collecting worker still answers from its cache.
        self.assertIsNotNone(worker1.result_for(ctx.attempt_id))
        # A fresh worker over the same results_dir — a driver restart —
        # re-reads the persisted result.
        worker2 = _vibe_worker(results_dir)
        info = worker2.result_for(ctx.attempt_id)
        self.assertIsNotNone(info)
        self.assertEqual(info["result"].verdict, "completed")
        self.assertEqual(info["result"].detail, 'fixed — café "quoted"')
        self.assertEqual(info["observed_head"], "abc123")
        self.assertEqual(info["role"], "implementation")
        self.assertEqual(info["status"], "exited")

    def test_restart_rereads_review_verdict(self):
        """The issue's scenario: the post-lane review record re-reads
        the review verdict after a restart."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        stdout = (
            f"{RESULT_BEGIN}\n"
            '{"verdict": "approved", "summary": "LGTM", '
            '"metadata": {"verdict": "approved", "reviewed_sha": "abc123", '
            '"findings": [], "structured_findings": [], "resolved_findings": []}}\n'
            f"{RESULT_END}"
        )
        ctx = _ctx(role="review")
        worker1 = _vibe_worker(results_dir)
        _collect_attempt(worker1, results_dir, ctx, stdout_text=stdout, role="review")
        worker2 = _vibe_worker(results_dir)
        info = worker2.result_for(ctx.attempt_id)
        self.assertIsNotNone(info)
        self.assertEqual(info["result"].verdict, "approved")
        self.assertEqual(info["role"], "review")
        self.assertEqual(info["metadata"]["reviewed_sha"], "abc123")
        self.assertEqual(info["result"].metadata["verdict"], "approved")

    def _write_result_json(self, results_dir, attempt_id, payload):
        output_dir = os.path.join(os.path.abspath(results_dir), attempt_id)
        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, "result.json")
        with open(path, "w") as fh:
            if isinstance(payload, str):
                fh.write(payload)
            else:
                json.dump(payload, fh)
        return path

    def test_malformed_result_json_returns_none(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        self._write_result_json(results_dir, "task-1-a01", "{not json")
        worker = _vibe_worker(results_dir)
        self.assertIsNone(worker.result_for("task-1-a01"))

    def test_wrong_shape_returns_none(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        base = {
            "version": 1,
            "attempt_id": "task-1-a01",
            "record": {
                "status": "exited",
                "role": "implementation",
                "result": {"verdict": "completed", "detail": "fixed"},
            },
        }
        cases = []
        # version mismatch
        cases.append({**base, "version": 2})
        # attempt_id mismatch
        cases.append({**base, "attempt_id": "task-1-a02"})
        # record not a dict
        cases.append({**base, "record": "nope"})
        # result not a dict
        cases.append({**base, "record": {**base["record"], "result": "nope"}})
        # verdict missing
        cases.append(
            {**base, "record": {**base["record"], "result": {"detail": "fixed"}}}
        )
        # verdict wrong type
        cases.append(
            {
                **base,
                "record": {**base["record"], "result": {"verdict": 1, "detail": "x"}},
            }
        )
        # active_seconds wrong type
        cases.append(
            {
                **base,
                "record": {
                    **base["record"],
                    "result": {
                        "verdict": "completed",
                        "detail": "x",
                        "active_seconds": "fast",
                    },
                },
            }
        )
        # usage wrong type
        cases.append(
            {
                **base,
                "record": {
                    **base["record"],
                    "result": {"verdict": "completed", "detail": "x", "usage": "many"},
                },
            }
        )
        # detail wrong type
        cases.append(
            {
                **base,
                "record": {
                    **base["record"],
                    "result": {"verdict": "completed", "detail": 5},
                },
            }
        )
        # result metadata wrong type
        cases.append(
            {
                **base,
                "record": {
                    **base["record"],
                    "result": {"verdict": "completed", "detail": "x", "metadata": "x"},
                },
            }
        )
        # active_seconds bool is not a number
        cases.append(
            {
                **base,
                "record": {
                    **base["record"],
                    "result": {
                        "verdict": "completed",
                        "detail": "x",
                        "active_seconds": True,
                    },
                },
            }
        )
        # top level not a dict
        cases.append(["not", "a", "dict"])
        for payload in cases:
            with self.subTest(payload=payload):
                self._write_result_json(results_dir, "task-1-a01", payload)
                worker = _vibe_worker(results_dir)
                self.assertIsNone(worker.result_for("task-1-a01"))

    def test_record_field_coercion(self):
        """A valid result with wrongly typed record-level fields still
        re-reads — those fields coerce to None, never crash the read."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        self._write_result_json(
            results_dir,
            "task-1-a01",
            {
                "version": 1,
                "attempt_id": "task-1-a01",
                "record": {
                    "status": "exited",
                    "summary": "fixed",
                    "metadata": "not-a-dict",
                    "observed_head": 123,
                    "role": 5,
                    "result": {"verdict": "completed", "detail": "fixed"},
                },
            },
        )
        worker = _vibe_worker(results_dir)
        info = worker.result_for("task-1-a01")
        self.assertIsNotNone(info)
        self.assertIsNone(info["metadata"])
        self.assertIsNone(info["observed_head"])
        self.assertIsNone(info["role"])
        self.assertEqual(info["result"].verdict, "completed")
        self.assertIsNone(info["result"].active_seconds)

    def test_wrongly_typed_vibe_pid_status_summary_coerce_to_none(self):
        """#259: vibe_pid, status and summary coerce to None when wrongly
        typed, the same fail-closed way metadata/observed_head/role
        already do — a malformed persisted field never reaches a caller
        in a different shape than the in-memory cache would produce."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        wrong_types = [123, 1.5, True, ["exited"], {"text": "fixed"}]
        for field in ("vibe_pid", "status", "summary"):
            for wrong in wrong_types:
                with self.subTest(field=field, wrong=wrong):
                    self._write_result_json(
                        results_dir,
                        "task-1-a01",
                        {
                            "version": 1,
                            "attempt_id": "task-1-a01",
                            "record": {
                                "vibe_pid": "12345",
                                "status": "exited",
                                "summary": "fixed",
                                field: wrong,
                                "result": {"verdict": "completed", "detail": "fixed"},
                            },
                        },
                    )
                    worker = _vibe_worker(results_dir)
                    info = worker.result_for("task-1-a01")
                    self.assertIsNotNone(info)
                    self.assertIsNone(info[field])
                    self.assertEqual(info["result"].verdict, "completed")

    def test_correctly_typed_vibe_pid_status_summary_pass_through(self):
        """#259: correctly typed vibe_pid/status/summary re-read
        unchanged — the coercion refuses only the wrongly typed side."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        self._write_result_json(
            results_dir,
            "task-1-a01",
            {
                "version": 1,
                "attempt_id": "task-1-a01",
                "record": {
                    "vibe_pid": "12345",
                    "status": "exited",
                    "summary": "fixed — café",
                    "result": {"verdict": "completed", "detail": "fixed"},
                },
            },
        )
        worker = _vibe_worker(results_dir)
        info = worker.result_for("task-1-a01")
        self.assertIsNotNone(info)
        self.assertEqual(info["vibe_pid"], "12345")
        self.assertEqual(info["status"], "exited")
        self.assertEqual(info["summary"], "fixed — café")

    def test_unsafe_attempt_id_returns_none(self):
        """S7: the attempt id is joined onto the results root — any
        id that is not a single safe segment is refused, even when a
        valid payload sits exactly where the unguarded join would
        read it (the guards are load-bearing, not decoration)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        worker = _vibe_worker(results_dir)

        def plant(directory, attempt_id):
            os.makedirs(directory, exist_ok=True)
            with open(os.path.join(directory, "result.json"), "w") as fh:
                json.dump(
                    {
                        "version": 1,
                        "attempt_id": attempt_id,
                        "record": {
                            "status": "exited",
                            "role": "implementation",
                            "result": {"verdict": "completed", "detail": "x"},
                        },
                    },
                    fh,
                )

        # A valid payload outside the root, where "../escape" would read.
        plant(os.path.join(tmp.name, "escape"), "../escape")
        # A valid payload under a nested separator id inside the root.
        plant(os.path.join(os.path.abspath(results_dir), "a", "b"), "a/b")
        # A valid payload behind a symlink that escapes the root.
        plant(os.path.join(tmp.name, "elsewhere"), "link")
        os.makedirs(os.path.abspath(results_dir), exist_ok=True)
        os.symlink(
            os.path.join(tmp.name, "elsewhere"),
            os.path.join(os.path.abspath(results_dir), "link"),
        )
        for attempt_id in (
            "../escape",
            "a/b",
            "/absolute",
            "",
            ".",
            "..",
            "..\\escape",
            "link",
        ):
            with self.subTest(attempt_id=attempt_id):
                self.assertIsNone(worker.result_for(attempt_id))

    def test_no_results_dir_returns_none(self):
        """Without a configured results root the output directory is
        not derivable from the attempt id — fail-closed None."""
        worker = VibeWorker("/tmp/repo", "owner/repo")
        self.assertIsNone(worker.result_for("task-1-a01"))

    def test_unknown_attempt_with_results_dir_returns_none(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        worker = _vibe_worker(results_dir)
        self.assertIsNone(worker.result_for("task-1-a99"))


class ResultPersist(unittest.TestCase):
    """The collect-time persist is best-effort: every skip or failure
    path leaves the in-memory result intact (#250)."""

    def _stdout(self):
        return (
            f"{RESULT_BEGIN}\n"
            '{"verdict": "completed", "summary": "fixed", '
            '"metadata": {"head_sha": "abc123"}}\n'
            f"{RESULT_END}"
        )

    def _result_json_paths(self, root):
        found = []
        for dirpath, _dirnames, filenames in os.walk(root):
            if "result.json" in filenames:
                found.append(os.path.join(dirpath, "result.json"))
        return found

    def test_no_output_dir_skips_persist(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        ctx = _ctx()
        worker = _vibe_worker(results_dir)
        with mock.patch("factory_kit.execution.vibe.atomic_json") as spy:
            result = _collect_attempt(
                worker,
                results_dir,
                ctx,
                stdout_text=self._stdout(),
                seed_output_dir=False,
            )
        # The collect succeeded, the persist was skipped, and the cache
        # still answers.
        self.assertEqual(result.verdict, "completed")
        spy.assert_not_called()
        self.assertIsNotNone(worker.result_for(ctx.attempt_id))
        self.assertEqual(self._result_json_paths(tmp.name), [])

    def test_unsafe_attempt_id_skips_persist(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        ctx = _ctx(attempt_id="../evil")
        worker = _vibe_worker(results_dir)
        output_dir = os.path.join(os.path.abspath(results_dir), "attempt")
        _collect_attempt(
            worker,
            results_dir,
            ctx,
            stdout_text=self._stdout(),
            output_dir=output_dir,
        )
        self.assertIsNotNone(worker.result_for("../evil"))
        # The persist guard refused the unsafe id: no result.json written.
        self.assertEqual(self._result_json_paths(tmp.name), [])
        # The read side refuses the same id.
        fresh = _vibe_worker(results_dir)
        self.assertIsNone(fresh.result_for("../evil"))

    def test_persist_failure_is_best_effort(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        results_dir = os.path.join(tmp.name, "exports")
        messages = []
        ctx = _ctx()
        worker = _vibe_worker(results_dir, log=messages.append)
        with mock.patch(
            "factory_kit.execution.vibe.atomic_json", side_effect=OSError("disk full")
        ):
            result = _collect_attempt(
                worker,
                results_dir,
                ctx,
                stdout_text=self._stdout(),
            )
        # The collect result is unaffected — the cache is the primary path.
        self.assertEqual(result.verdict, "completed")
        self.assertIsNotNone(worker.result_for(ctx.attempt_id))
        self.assertTrue(any("result persist failed" in m for m in messages))


if __name__ == "__main__":
    unittest.main()
