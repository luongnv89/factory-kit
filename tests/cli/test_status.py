#!/usr/bin/env python3
"""``factorykit status`` end to end (issue #178).

In process, over the seams tests/run/test_status_cli.py uses: a temp
``--state-dir`` with a registered, ready repo and a ``provider: none``
manifest, and only the GitHub remote and the preflight readings
patched.

- ``--format json`` prints exactly what ``python3 -m factory_kit.run status
  --json`` prints for the same store, work blocks keyed by
  ``BLOCK_KEYS``.
- Piped text (not a TTY) is the tab-separated plain form, with no ESC;
  ``FORCE_COLOR`` draws the box at ``COLUMNS``, and ``--no-color`` or a
  machine format drops every escape code.
- A refusal maps to the shared exit codes: an unreadable identity is 4,
  a mismatched identity 1, an invalid manifest 3.

As subprocesses (``python3 -m factory_kit``): a bad ``FACTORYKIT_FORMAT`` is
3, a repo without ``.factory-kit.yml`` is 3 (``manifest-missing``), and a
valid manifest over an empty state directory is 1
(``registration-not-enabled``, refused before any GitHub call). Each
error path leaves stdout empty and stderr free of ESC.
"""

import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import main as cli_main  # noqa: E402
from factory_kit.cli import style  # noqa: E402
from factory_kit.cli.commands import status as status_cmd  # noqa: E402
from factory_kit.cli.options import Options  # noqa: E402
from factory_kit.config import registration, schema  # noqa: E402
from factory_kit.durable.store import IntakeStore, work_key_for  # noqa: E402
from factory_kit.publication.remote import RemoteError  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402

from tests.cli.test_main import _env  # noqa: E402
from tests.run.test_driver import READINGS, READY, VERSIONS  # noqa: E402
from tests.run.test_no_preview import _none_manifest  # noqa: E402
from tests.run.test_status_cli import BLOCK_KEYS  # noqa: E402

RECORD_TYPES = {"banner", "stage", "work", "check", "stuck"}


class StatusCommand(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        _none_manifest(self.repo / ".factory-kit.yml")
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()
        self.eff = schema.load_manifest_file(
            self.repo / ".factory-kit.yml")
        registration.RegistrationStore(
            self.state / "registrations.json").register(
            self.eff, readiness=READY, supported_versions=VERSIONS)
        self.store = IntakeStore(self.state / "intake.db")
        self.remote = mock.Mock()
        self.remote.repository_identity.return_value = {
            "repo_id": self.eff["identity"]["repo_id"],
            "full_name": "o/r"}
        # One clock for every driver this test builds, so two runs over
        # the same store report the same ages.
        now = time.time()
        for patch in (
                mock.patch.object(run_cli, "GhCliRemote",
                                  return_value=self.remote),
                mock.patch.object(run_cli, "_preflight_readings",
                                  return_value=READINGS),
                mock.patch("time.time", return_value=now),
                mock.patch.dict(os.environ, _env(), clear=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def seed(self):
        queued = work_key_for("gh:R_1", 11, 1)
        self.store.insert_work(queued, "gh:R_1", "R_1", 11, 1, "t-11",
                               "pending", "fp", "rev", "{}", "c", "p")
        self.store.enqueue_work(queued, 1, state="queued")
        self.store.record_event("work_accepted", work_key=queued)
        parked = work_key_for("gh:R_1", 12, 1)
        self.store.insert_work(parked, "gh:R_1", "R_1", 12, 1, "t-12",
                               "pending", "fp", "rev", "{}", "c", "p")
        self.store.set_work_state(parked, "parked",
                                  reason="review-verdict-missing")
        self.store.enqueue_work(parked, 2, state="parked",
                                reason="review-verdict-missing")
        self.store.record_event("work_parked", work_key=parked,
                                reason="review-verdict-missing")
        return queued, parked

    def factorykit(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli_main.main(["status", "--repo", str(self.repo),
                                  "--state-dir", str(self.state), *extra])
        return code, out.getvalue(), err.getvalue()

    def test_json_is_the_run_status_json(self):
        self.seed()
        code, text, err = self.factorykit("--format", "json")
        self.assertEqual((code, err), (0, ""))
        run_out = io.StringIO()
        with contextlib.redirect_stdout(run_out):
            self.assertEqual(run_cli.main(
                ["--state-dir", str(self.state), "status", "--repo",
                 str(self.repo), "--json"]), 0)
        self.assertEqual(text, run_out.getvalue())
        out = json.loads(text)
        self.assertEqual(len(out["work"]), 2)
        for block in out["work"]:
            self.assertEqual(set(block), BLOCK_KEYS)

    def test_piped_text_is_one_tab_separated_record_per_line(self):
        queued, parked = self.seed()
        code, text, err = self.factorykit()
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("\x1b", text)
        lines = text.rstrip("\n").split("\n")
        self.assertEqual({line.split("\t")[0] for line in lines}
                         - RECORD_TYPES, set())
        work = [line.split("\t") for line in lines
                if line.startswith("work\t")]
        self.assertEqual(sorted((f[1], f[8]) for f in work),
                         [("11", queued), ("12", parked)])
        self.assertIn(f"stuck\t12\tparked\tparked\t{parked}", lines)

    def test_force_color_draws_the_box_at_the_columns_width(self):
        self.seed()
        with mock.patch.dict(os.environ, {"FORCE_COLOR": "1",
                                          "COLUMNS": "60"}):
            code, text, _ = self.factorykit()
            no_color = self.factorykit("--no-color")[1]
            as_json = self.factorykit("--json")[1]
            with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
                env_no_color = self.factorykit()[1]
        self.assertEqual(code, 0)
        self.assertIn("\x1b[", text)
        lines = text.rstrip("\n").split("\n")
        # StringIO has no encoding, so the glyphs are ASCII.
        self.assertTrue(style.strip_sgr(lines[0]).startswith("+-["))
        self.assertLessEqual(max(style.cell_width(line) for line in lines),
                             60)
        for other in (no_color, env_no_color, as_json):
            self.assertNotIn("\x1b", other)
        self.assertEqual(style.strip_sgr(text), no_color)
        json.loads(as_json)

    def test_an_unreadable_identity_is_exit_4(self):
        self.remote.repository_identity.side_effect = RemoteError(
            "gh: not logged in")
        code, text, err = self.factorykit()
        self.assertEqual(code, 4)
        self.assertEqual(text, "")
        self.assertIn("error: identity-unreadable: gh: not logged in", err)
        self.assertIn("hint: check 'gh auth status'", err)

    def test_a_mismatched_identity_is_exit_1(self):
        self.remote.repository_identity.return_value = {
            "repo_id": "R_other", "full_name": "o/other"}
        code, text, err = self.factorykit()
        self.assertEqual(code, 1)
        self.assertEqual(text, "")
        self.assertIn("error: identity-mismatch: remote serves 'R_other'",
                      err)
        self.assertIn("hint: identity.repo_id", err)

    def test_an_invalid_manifest_is_exit_3(self):
        (self.repo / ".factory-kit.yml").write_text(
            "factory_kit: 99\n", encoding="utf-8")
        code, text, err = self.factorykit()
        self.assertEqual(code, 3)
        self.assertEqual(text, "")
        self.assertIn("error: manifest-invalid: ", err)
        self.assertIn(f"hint: fix {self.repo}/.factory-kit.yml", err)


class StatusSubprocess(unittest.TestCase):
    """``python3 -m factory_kit status`` on its error paths."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.state = Path(tmp.name) / "state"
        self.state.mkdir()

    def run_status(self, **extra_env):
        return subprocess.run(
            [sys.executable, "-m", "factory_kit", "status",
             "--repo", str(self.repo), "--state-dir", str(self.state)],
            capture_output=True, text=True, cwd=str(self.repo),
            env=_env(**extra_env), timeout=60)

    def assert_refused(self, proc, code, needle):
        self.assertEqual(proc.returncode, code, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertNotIn("\x1b", proc.stderr)
        self.assertIn(needle, proc.stderr)

    def test_a_bad_format_variable_is_exit_3(self):
        _none_manifest(self.repo / ".factory-kit.yml")
        self.assert_refused(self.run_status(FACTORYKIT_FORMAT="xml"), 3,
                            "FACTORYKIT_FORMAT must be text or json")

    def test_a_repo_without_a_manifest_is_exit_3(self):
        proc = self.run_status()
        # The manifest loader reports a missing file as unreadable.
        self.assert_refused(proc, 3, "error: manifest-unreadable: ")
        self.assertIn("No such file or directory", proc.stderr)
        self.assertIn("hint: pass --repo <the repository root>; ",
                      proc.stderr)

    def test_an_unregistered_repo_is_exit_1(self):
        _none_manifest(self.repo / ".factory-kit.yml")
        proc = self.run_status()
        self.assert_refused(proc, 1, "error: registration-not-enabled: ")
        self.assertIn("python3 -m factory_kit.setup readiness",
                      proc.stderr)

    def test_the_readiness_hint_names_this_repo_and_state(self):
        _none_manifest(self.repo / ".factory-kit.yml")
        proc = self.run_status()
        self.assert_refused(proc, 1, "error: registration-not-enabled: ")
        hint = [line for line in proc.stderr.splitlines()
                if line.startswith("hint: ")]
        self.assertEqual(len(hint), 1, proc.stderr)
        command = hint[0].split(": ", 2)[2]
        self.assertEqual(shlex.split(command), [
            "python3", "-m", "factory_kit.setup", "readiness",
            "--repo", str(self.repo), "--state-dir", str(self.state),
            "--registrations", str(self.state / "registrations.json")])


class ReadinessHint(unittest.TestCase):
    """The ``setup readiness`` command a status hint names."""

    def opts(self, **sources):
        merged = {"profile": "default", "state_dir": "profile",
                  "repo": "flag", "format": "default", **sources}
        return Options(profile="ops", state_dir="/s/ops dir",
                       repo="/w/my repo", format="text", no_color=False,
                       verbosity=0, sources=merged)

    def test_the_repo_is_always_named_and_quoted(self):
        command = status_cmd._readiness_command(self.opts())
        self.assertIn("--repo '/w/my repo'", command)
        self.assertEqual(shlex.split(command), [
            "python3", "-m", "factory_kit.setup", "readiness",
            "--repo", "/w/my repo"])

    def test_a_chosen_profile_goes_before_readiness(self):
        for source in ("flag", "env", "manifest"):
            with self.subTest(source=source):
                argv = shlex.split(status_cmd._readiness_command(
                    self.opts(profile=source)))
                self.assertEqual(argv[3:6], ["--profile", "ops",
                                             "readiness"])
                self.assertNotIn("--state-dir", argv)

    def test_a_chosen_state_dir_is_passed_with_its_registrations(self):
        for source in ("flag", "env", "manifest"):
            with self.subTest(source=source):
                argv = shlex.split(status_cmd._readiness_command(
                    self.opts(state_dir=source)))
                self.assertEqual(argv[-4:], [
                    "--state-dir", "/s/ops dir", "--registrations",
                    "/s/ops dir/registrations.json"])

    def test_a_flow_base_refusal_hints_the_same_command(self):
        opts = self.opts(state_dir="flag")
        self.assertTrue(status_cmd._input_hint(
            sorted(schema.FLOW_BASE_CODES)[0], opts).endswith(
            status_cmd._readiness_command(opts)))


if __name__ == "__main__":
    unittest.main()
