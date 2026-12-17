#!/usr/bin/env python3
"""``factorykit run`` end to end (issue #180).

In process, with the driver faked at the seams tests/run/test_cron_wrapper.py
uses: ``run_cli.build`` returns a mock driver whose ``tick`` returns
reports shaped like ``Driver.tick``'s. The run lock is the real one,
under a temp ``--state-dir``.

- AC2 — ``run watch`` appends exactly one stdout line per pass and never
  redraws: no carriage return, no escape code but SGR colors under
  ``FORCE_COLOR``, none at all when piped or under ``--no-color``;
  ``--json`` is one JSON object per line; an error text holding a
  newline still gives one line per pass; the driver log goes to stderr.
- ``--until-idle`` stops on the first pass whose lane is idle with no
  work driven; the global options resolve on either side of ``run``;
  a held run lock is ``driver-already-running``, exit 1.
- AC1 — ``python3 -m factory_kit.run`` keeps its output: ``watch
  --json`` still prints indented objects with the driver log on
  stdout, and every subcommand still parses to the same namespace.
- ``factorykit run --help`` and ``run watch --help`` exit 0, and
  building the ``factorykit`` parser never loads the driver.
"""

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import main as cli_main  # noqa: E402
from factory_kit.cli import style  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402

from tests.cli.test_main import _env  # noqa: E402

LOG_LINE = "driver says hello"


def report(outcome="idle", *, lane=True, stages=None, errors=None,
           parks=None, dispatched=()):
    """A ``Driver.tick`` report; ``lane=False`` is a pass the lane
    did not run."""
    return {
        "recovery": None,
        "lane": ({"outcome": outcome, "dispatched": list(dispatched),
                  "queued": [], "blocked": [], "gated": [], "held": []}
                 if lane else None),
        "notifications": [], "stages": stages or {},
        "errors": errors or [], "parks": parks or [], "scored": []}


class RunCommand(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.state = Path(tmp.name) / "state"
        self.driver = mock.MagicMock()
        self.driver.tick.return_value = report()
        self.built = []

        def build(ns, *, log=None, recover=True):
            self.built.append(ns)
            if log is not None:
                log(LOG_LINE)
            return self.driver

        self.build = mock.patch.object(run_cli, "build",
                                       side_effect=build).start()
        mock.patch.dict(os.environ, _env(), clear=True).start()
        self.addCleanup(mock.patch.stopall)

    def factorykit(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli_main.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def watch(self, *extra):
        return self.factorykit("run", "watch", "--repo", str(self.repo),
                               "--state-dir", str(self.state),
                               "--interval", "0", *extra)

    def hold_lock(self):
        fd = run_cli._locked(argparse.Namespace(
            state_dir=str(self.state), profile="default"), None)
        self.addCleanup(os.close, fd)

    # -- AC2: one line per pass -------------------------------------------

    def test_watch_prints_one_plain_line_per_pass(self):
        code, out, err = self.watch("--max-passes", "3")
        self.assertEqual(code, 0, err)
        lines = out.split("\n")
        self.assertEqual(lines[-1], "")
        self.assertEqual([line.split("\t")[:2] for line in lines[:-1]],
                         [["pass", "1"], ["pass", "2"], ["pass", "3"]])
        self.assertEqual(self.driver.tick.call_count, 3)
        self.assertNotIn("\r", out)
        self.assertNotIn("\x1b", out)

    def test_watch_log_lines_go_to_stderr(self):
        code, out, err = self.watch("--max-passes", "2")
        self.assertEqual(code, 0, err)
        self.assertNotIn(LOG_LINE, out)
        self.assertRegex(err, r"^\[\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\] "
                              + LOG_LINE + "\n$")

    def test_styled_watch_has_colors_but_no_cursor_codes(self):
        self.driver.tick.return_value = report(errors=[
            {"stage": "lane", "error": "RuntimeError", "detail": "boom"}])
        with mock.patch.dict(os.environ, {"FORCE_COLOR": "1",
                                          "COLUMNS": "60"}):
            code, out, err = self.watch("--max-passes", "3")
            no_color = self.watch("--max-passes", "3", "--no-color")[1]
            with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
                env_no_color = self.watch("--max-passes", "3")[1]
            as_json = self.watch("--max-passes", "3", "--json")[1]
        self.assertEqual(code, 0, err)
        lines = out.rstrip("\n").split("\n")
        self.assertEqual(len(lines), 3)
        self.assertIn("\x1b[", out)
        # Only SGR: nothing moves the cursor, erases or clears.
        self.assertNotIn("\x1b", style.strip_sgr(out))
        self.assertNotIn("\r", out)
        for line in lines:
            self.assertLessEqual(style.cell_width(line), 60)
        for other in (no_color, env_no_color, as_json):
            self.assertNotIn("\x1b", other)
            self.assertEqual(len(other.rstrip("\n").split("\n")), 3)

    def test_json_watch_is_one_object_per_line(self):
        passes = [report(), report("limited", dispatched=["wk-1"]),
                  report(lane=False)]
        self.driver.tick.side_effect = passes
        for flags in (["--json"], ["--format", "json"]):
            with self.subTest(flags=flags):
                self.driver.tick.side_effect = list(passes)
                code, out, err = self.watch("--max-passes", "3", *flags)
                self.assertEqual(code, 0, err)
                lines = out.rstrip("\n").split("\n")
                self.assertEqual(
                    [json.loads(line) for line in lines],
                    [{"pass": n, **passes[n - 1]} for n in (1, 2, 3)])
                self.assertNotIn(LOG_LINE, out)

    def test_an_error_with_a_newline_keeps_one_line_per_pass(self):
        self.driver.tick.return_value = report(errors=[
            {"work_key": "wk-1", "error": "RuntimeError",
             "detail": "boom\nsecond line\r\x1b[2J"}])
        for flags in ([], ["--json"], ["--no-color"]):
            with self.subTest(flags=flags), \
                    mock.patch.dict(os.environ, {"FORCE_COLOR": "1",
                                                 "COLUMNS": "200"}):
                code, out, err = self.watch("--max-passes", "3", *flags)
                self.assertEqual(code, 0, err)
                self.assertEqual(out.count("\n"), 3)
                self.assertNotIn("\r", out)
                self.assertNotIn("\x1b[2J", out)
                self.assertIn("second line", out)

    def test_until_idle_stops_on_an_idle_lane_with_no_work(self):
        busy = {"wk-1": [{"stage": "verify"}]}
        self.driver.tick.side_effect = [
            report("limited", stages=busy),
            report("idle", stages=busy),
            report("idle"),
        ]
        code, out, err = self.watch("--until-idle")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.driver.tick.call_count, 3)
        self.assertEqual(out.count("\n"), 3)

    def test_max_passes_stops_before_the_lane_is_idle(self):
        self.driver.tick.return_value = report("limited")
        code, out, _ = self.watch("--until-idle", "--max-passes", "2")
        self.assertEqual((code, self.driver.tick.call_count), (0, 2))

    def test_global_options_resolve_on_either_side_of_run(self):
        repo, state = str(self.repo), str(self.state)
        tail = ["--max-passes", "1", "--interval", "0"]
        for argv in (
                ["--repo", repo, "--state-dir", state, "--profile", "ops",
                 "run", "watch", *tail],
                ["run", "--repo", repo, "--profile", "ops", "watch",
                 "--state-dir", state, *tail],
                ["run", "watch", "--repo", repo, "--state-dir", state,
                 "--profile", "ops", *tail]):
            with self.subTest(argv=argv):
                self.built.clear()
                code, _, err = self.factorykit(*argv)
                self.assertEqual(code, 0, err)
                ns = self.built[0]
                self.assertEqual((ns.repo, ns.state_dir, ns.profile),
                                 (repo, state, "ops"))

    def test_a_held_run_lock_is_driver_already_running(self):
        self.hold_lock()
        for command in ("watch", "tick"):
            with self.subTest(command=command):
                code, out, err = self.factorykit(
                    "run", command, "--repo", str(self.repo),
                    "--state-dir", str(self.state))
                self.assertEqual((code, out), (1, ""))
                self.assertIn("error: driver-already-running: another "
                              f"driver holds {self.state / 'run.lock'}",
                              err)
                self.assertIn("hint: wait for the running", err)
        self.build.assert_not_called()

    def test_watch_and_tick_release_the_run_lock(self):
        self.assertEqual(self.watch("--max-passes", "1")[0], 0)
        self.assertEqual(self.factorykit(
            "run", "tick", "--repo", str(self.repo),
            "--state-dir", str(self.state))[0], 0)
        self.hold_lock()

    # -- the other subcommands ---------------------------------------------

    def test_tick_json_prints_the_report_and_logs_to_stderr(self):
        self.driver.tick.return_value = report("limited",
                                               dispatched=["wk-1"])
        code, out, err = self.factorykit(
            "--json", "run", "tick", "--repo", str(self.repo),
            "--state-dir", str(self.state))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), self.driver.tick.return_value)
        self.assertNotIn(LOG_LINE, out)
        self.assertIn(LOG_LINE, err)
        text = self.factorykit("run", "tick", "--repo", str(self.repo),
                               "--state-dir", str(self.state))
        self.assertEqual(text[:2], (0, ""))

    def test_decisions_run_the_driver_handlers(self):
        self.driver.store.get_gate_request.return_value = None
        self.driver.operator_remote.actor_identity.return_value = {
            "login": "ops"}
        self.driver.services.approval.decide_operator.return_value = {
            "outcome": "approved", "request_id": "x"}
        code, out, err = self.factorykit(
            "run", "approve", "--repo", str(self.repo), "--state-dir",
            str(self.state), "--request", "x")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out),
                         {"outcome": "approved", "request_id": "x"})
        self.driver.services.approval.decide_operator.assert_called_once_with(
            request_id="x", github_login="ops", verified_login="ops",
            verdict="approve", detail=None)
        self.assertEqual(self.build.call_args.kwargs, {"recover": False})

    def test_a_refusal_maps_to_the_shared_exit_codes(self):
        cases = (
            (run_cli.Refusal("identity-mismatch", "remote serves 'R_2'"),
             1, "error: identity-mismatch: remote serves 'R_2'"),
            (run_cli.Refusal("manifest-invalid", "bad"), 3,
             "error: manifest-invalid: bad"),
            (run_cli.Refusal("identity-unreadable", "offline"), 4,
             "error: identity-unreadable: offline"),
        )
        for refusal, want, line in cases:
            for command in (["watch"], ["retry", "--issue", "3"]):
                with self.subTest(reason=refusal.reason, command=command):
                    self.build.side_effect = refusal
                    code, out, err = self.factorykit(
                        "run", *command, "--repo", str(self.repo),
                        "--state-dir", str(self.state))
                    self.assertEqual((code, out), (want, ""))
                    self.assertIn(line, err)

    def test_a_status_observation_refusal_maps_to_the_shared_codes(self):
        cases = (
            (run_cli.Refusal("manifest-invalid", "bad"), 3,
             "error: manifest-invalid: bad"),
            (run_cli.Refusal("status-state-unreadable", "corrupt"), 1,
             "error: status-state-unreadable: corrupt"),
        )
        for refusal, want, line in cases:
            with self.subTest(reason=refusal.reason), mock.patch.object(
                    run_cli, "observe_status", side_effect=refusal):
                code, out, err = self.factorykit(
                    "run", "status", "--repo", str(self.repo),
                    "--state-dir", str(self.state))
                self.assertEqual((code, out), (want, ""))
                self.assertIn(line, err)

    def test_run_without_a_subcommand_is_a_usage_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as caught:
            cli_main.main(["run"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("required: <run-command>", err.getvalue())


class LegacyEntryPoint(unittest.TestCase):
    """``python3 -m factory_kit.run`` is unchanged by the split."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "state"
        mock.patch.dict(os.environ, _env(), clear=True).start()
        self.addCleanup(mock.patch.stopall)

    def test_watch_json_keeps_indented_objects_and_stdout_log(self):
        passes = [report("limited", dispatched=["wk-1"]), report()]
        driver = mock.MagicMock()
        driver.tick.side_effect = passes

        def build(ns, *, log=None, recover=True):
            log(LOG_LINE)
            return driver

        mock.patch.object(run_cli, "build", side_effect=build).start()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_cli.main(["--state-dir", str(self.state), "watch",
                                 "--repo", "R", "--json", "--max-passes",
                                 "2", "--interval", "0"])
        self.assertEqual(code, 0)
        log, rest = out.getvalue().split("\n", 1)
        self.assertRegex(log, r"^\[[0-9T:-]+Z\] " + LOG_LINE + "$")
        self.assertEqual(rest, "".join(
            json.dumps({"pass": n, **passes[n - 1]}, indent=2,
                       sort_keys=True) + "\n" for n in (1, 2)))

    def test_every_subcommand_parses_as_before(self):
        common = {"board": None, "profile": "default", "repo": "R",
                  "state_dir": None}
        cases = (
            (["tick", "--repo", "R", "--board", "b", "--json"],
             "cmd_tick", {"command": "tick", "board": "b", "json": True}),
            (["watch", "--repo", "R", "--interval", "5", "--max-passes",
              "3", "--until-idle", "--json"], "cmd_watch",
             {"command": "watch", "interval": 5.0, "json": True,
              "max_passes": 3, "until_idle": True}),
            (["watch", "--repo", "R"], "cmd_watch",
             {"command": "watch", "interval": 30.0, "json": False,
              "max_passes": 0, "until_idle": False}),
            (["status", "--repo", "R", "--json"], "cmd_status",
             {"command": "status", "json": True}),
            (["approve", "--repo", "R", "--request", "x", "--actor", "a"],
             "cmd_approve",
             {"command": "approve", "actor": "a", "request": "x"}),
            (["reject", "--repo", "R", "--request", "x", "--reason", "no"],
             "cmd_reject", {"command": "reject", "actor": None,
                            "reason": "no", "request": "x"}),
            (["retry", "--repo", "R", "--issue", "3"], "cmd_retry",
             {"command": "retry", "actor": None, "issue": 3}),
            (["triage-confirm", "--repo", "R", "--issue", "4"],
             "cmd_triage_confirm",
             {"command": "triage-confirm", "actor": None, "issue": 4}),
            (["override", "--repo", "R", "--issue", "5", "--skip",
              "triage,plan", "--reason", "re-run"], "cmd_override",
             {"command": "override", "actor": None, "issue": 5,
              "reason": "re-run", "skip": ["triage", "plan"]}),
            (["--profile", "p", "--state-dir", "/s", "tick", "--repo", "R"],
             "cmd_tick", {"command": "tick", "json": False,
                          "profile": "p", "state_dir": "/s"}),
        )
        for argv, handler, fields in cases:
            with self.subTest(argv=argv), \
                    mock.patch.object(run_cli, handler,
                                      return_value=0) as called:
                self.assertEqual(run_cli.main(argv), 0)
                ns = vars(called.call_args.args[0])
                self.assertIs(ns.pop("func"), called)
                self.assertEqual(ns, {**common, **fields})

    def test_help_still_lists_the_legacy_flags(self):
        for sub, usage in (
                ("watch", "--repo REPO [--board BOARD] [--interval INTERVAL]"),
                ("tick", "--repo REPO [--board BOARD] [--json]"),
                ("override", "--repo REPO [--board BOARD] --issue ISSUE")):
            out = io.StringIO()
            with self.subTest(sub=sub), contextlib.redirect_stdout(out), \
                    mock.patch.dict(os.environ, {"COLUMNS": "200"}), \
                    self.assertRaises(SystemExit) as caught:
                run_cli.main([sub, "--help"])
            self.assertEqual(caught.exception.code, 0)
            self.assertIn(f"usage: factory-run {sub} [-h] {usage}",
                          out.getvalue())


class RunSubprocess(unittest.TestCase):
    """``python3 -m factory_kit run`` help, as a subprocess."""

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, *args], capture_output=True, text=True,
            cwd=str(ROOT), env=_env(), timeout=60)

    def test_run_help_exits_zero_at_each_level(self):
        for argv, needles in (
                (["run", "--help"], ("usage: factorykit run",
                                     "watch", "triage-confirm")),
                (["run", "watch", "--help"],
                 ("usage: factorykit run watch", "--max-passes",
                  "--until-idle", "--interval", "--json"))):
            with self.subTest(argv=argv):
                proc = self.run_cli("-m", "factory_kit", *argv)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                for needle in needles:
                    self.assertIn(needle, proc.stdout)
                self.assertEqual(proc.stderr, "")

    def test_the_root_parser_does_not_load_the_driver(self):
        proc = self.run_cli("-c", (
            "import sys\n"
            "from factory_kit.cli import main\n"
            "main.build_parser()\n"
            "print(sorted(m for m in sys.modules if m in "
            "('factory_kit.run.cli', 'factory_kit.cli.render.run', "
            "'factory_kit.run.arguments')))\n"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "['factory_kit.run.arguments']\n")


if __name__ == "__main__":
    unittest.main()
