#!/usr/bin/env python3
"""``factorykit setup`` end to end (issue #179).

In process, over the disposable repo of tests/fixtures/setup_repo.py, a
temp ``--state-dir`` and the recorded readiness readings, so nothing
probes the network or the operator's profile:

- ``--format json`` prints what ``python3 -m factory_kit.setup`` prints
  for the same command, so both entry points share one payload; only the
  wall-clock stamps differ between two runs.
- Piped text is the tab-separated plain form with no ESC; ``FORCE_COLOR``
  draws the box at ``COLUMNS``, and ``--no-color`` or JSON drops every
  escape code.
- Exit codes are the core's: 0 ready, 1 not ready, 3 an invalid
  manifest, 4 unreadable readings; an error goes to stderr as an
  ``error:`` line with stdout empty.
- The setup files land in the state directory ``factorykit status`` reads,
  never under the profile.
- The next step after plan, uninstall and upgrade is a factorykit command
  naming this repo and state directory.

As subprocesses (``python3 -m factory_kit`` from a directory that is not the
repo): each command that writes refuses to run without ``--repo`` (exit 3), with
every other argument it needs present, and runs once the repo is named.
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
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
from factory_kit.cli.commands import setup as setup_cmd  # noqa: E402
from factory_kit.config import paths  # noqa: E402
from factory_kit.config.registration import RegistrationStore  # noqa: E402
from factory_kit.setup import cli as setup_cli  # noqa: E402

from tests.cli.test_main import _env  # noqa: E402
from tests.fixtures import setup_repo as fx  # noqa: E402

READINGS = ROOT / "tests" / "fixtures" / "readiness"
#: Wall-clock stamps, the one thing two runs of one command may differ in.
_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?([+-]\d\d:\d\d|Z)?")
#: The ten commands, in the order both entry points list them.
COMMANDS = ("plan", "apply", "readiness", "status", "uninstall", "remove",
            "upgrade", "migrate", "repair", "rollback")


def _masked(text):
    return _STAMP.sub("<stamp>", text)


def _tree(root):
    """sha256 of every file under ``root`` (none when it is absent)."""
    root = Path(root)
    if not root.exists():
        return {}
    return {p.relative_to(root).as_posix():
            hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


class SetupCommand(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = fx.build_repo(self.tmp / "repo")
        self.manifest = self.tmp / "candidate.yml"
        self.manifest.write_text(fx.manifest_text(), encoding="utf-8")
        self.state = self.tmp / "state"
        self.home = self.tmp / "hermes"
        for patch in (mock.patch.object(paths, "HERMES_HOME", self.home),
                      mock.patch.dict(os.environ, _env(), clear=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def factorykit(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli_main.main(["--repo", str(self.repo), "--state-dir",
                                  str(self.state), "setup", *argv])
        return code, out.getvalue(), err.getvalue()

    def old(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = setup_cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def state_args(self):
        return ("--state", str(self.state / "setup-state.json"),
                "--registrations", str(self.state / "registrations.json"))

    def applied(self):
        plan = self.tmp / "plan.json"
        code, _, err = self.factorykit("plan", "--manifest",
                                       str(self.manifest), "--out", str(plan))
        self.assertEqual(code, 0, err)
        code, _, err = self.factorykit("apply", "--plan", str(plan),
                                       "--accepted-by", "op-1")
        self.assertEqual(code, 0, err)
        return plan

    def readiness(self, fixture, *extra):
        return self.factorykit("readiness", "--manifest", str(self.manifest),
                               "--readings",
                               str(READINGS / f"{fixture}.json"), *extra)

    # -- JSON: the old entry point's payload ------------------------------

    def test_json_plan_is_the_old_plan(self):
        code, text, err = self.factorykit("plan", "--manifest",
                                          str(self.manifest), "--json")
        old = self.old("plan", "--repo", str(self.repo), "--manifest",
                       str(self.manifest), "--state-dir", str(self.state))
        self.assertEqual((code, _masked(text)), (old[0], _masked(old[1])))
        self.assertEqual(old[2], "")
        # JSON on stdout is the plan file, so only the accept step is
        # hinted, on stderr.
        self.assertEqual(err, (
            f"hint: accept: factorykit setup apply --repo {self.repo} "
            f"--state-dir {self.state} --plan <file> --accepted-by <you>\n"))
        self.assertTrue(json.loads(text)["appliable"])

    def test_json_readiness_and_status_are_the_old_payloads(self):
        self.applied()
        code, text, err = self.readiness("ready", "--format", "json")
        self.assertEqual((code, err), (0, ""))
        old = self.old("readiness", "--repo", str(self.repo), "--manifest",
                       str(self.manifest), "--readings",
                       str(READINGS / "ready.json"), *self.state_args())
        self.assertEqual((code, _masked(text)), (old[0], _masked(old[1])))
        code, text, err = self.factorykit("status", "--json")
        old = self.old("status", "--state",
                       str(self.state / "setup-state.json"),
                       "--repo", str(self.repo))
        self.assertEqual((code, text, err), old)
        self.assertEqual(json.loads(text)["ownership_state"],
                         {".factory-kit.yml": "unchanged"})

    def test_commands_without_a_render_print_their_json_in_text(self):
        self.applied()
        code, text, err = self.factorykit("upgrade")
        old = self.old("upgrade", "--repo", str(self.repo),
                       *self.state_args(), "--state-dir", str(self.state))
        self.assertEqual((code, _masked(text)), (old[0], _masked(old[1])))
        self.assertEqual(json.loads(text)["appliable"], True)

    # -- text: plain when piped, the box under FORCE_COLOR ----------------

    def test_piped_text_is_one_tab_separated_record_per_line(self):
        self.applied()
        for argv, types in (
                (("plan", "--manifest", str(self.manifest)),
                 {"plan", "entry", "finding", "next"}),
                (("readiness", "--manifest", str(self.manifest),
                  "--readings", str(READINGS / "model-unavailable.json")),
                 {"readiness", "versions", "check", "blocker"}),
                (("status",), {"ledger", "owned", "effect", "event"})):
            with self.subTest(command=argv[0]):
                code, text, err = self.factorykit(*argv)
                self.assertNotIn("\x1b", text)
                lines = text.rstrip("\n").split("\n")
                self.assertEqual({line.split("\t")[0] for line in lines},
                                 types, text)
        self.assertEqual(code, 0)

    def test_force_color_draws_the_box_at_the_columns_width(self):
        self.applied()
        for command, title in (("plan", "setup plan"),
                               ("readiness", "setup readiness"),
                               ("status", "setup status")):
            argv = {"plan": ("plan", "--manifest", str(self.manifest)),
                    "readiness": ("readiness", "--manifest",
                                  str(self.manifest), "--readings",
                                  str(READINGS / "ready.json")),
                    "status": ("status",)}[command]
            with self.subTest(command=command), \
                    mock.patch.dict(os.environ, {"FORCE_COLOR": "1",
                                                 "COLUMNS": "60"}):
                code, text, _ = self.factorykit(*argv)
                no_color = self.factorykit("--no-color", *argv)[1]
                as_json = self.factorykit("--json", *argv)[1]
                self.assertEqual(code, 0)
                self.assertIn("\x1b[", text)
                lines = text.rstrip("\n").split("\n")
                # StringIO has no encoding, so the glyphs are ASCII.
                self.assertTrue(style.strip_sgr(lines[0])
                                .startswith(f"+-[{title}]"))
                self.assertLessEqual(
                    max(style.cell_width(line) for line in lines), 60)
                self.assertNotIn("\x1b", no_color)
                self.assertNotIn("\x1b", as_json)
                self.assertEqual(_masked(style.strip_sgr(text)),
                                 _masked(no_color))
                json.loads(as_json)

    # -- exit codes and errors --------------------------------------------

    def test_readiness_exit_codes_follow_the_verdict(self):
        self.applied()
        self.assertEqual(self.readiness("ready")[0], 0)
        code, text, err = self.readiness("model-unavailable")
        self.assertEqual((code, err), (1, ""))
        self.assertIn("blocker\tmodel-unavailable\t", text)

    def test_an_invalid_manifest_is_exit_3_with_an_error_line(self):
        bad = self.tmp / "bad.yml"
        bad.write_text("factory_kit: 99\n", encoding="utf-8")
        code, text, err = self.factorykit(
            "readiness", "--manifest", str(bad), "--readings",
            str(READINGS / "ready.json"))
        self.assertEqual((code, text), (3, ""))
        self.assertTrue(err.startswith("x error: invalid .factory-kit.yml"),
                        err)
        self.assertNotIn("\x1b", err)

    def test_unreadable_readings_are_exit_4(self):
        code, text, err = self.factorykit(
            "readiness", "--manifest", str(self.manifest), "--readings",
            str(self.tmp / "missing.json"))
        self.assertEqual((code, text), (4, ""))
        self.assertIn("error: cannot read readings ", err)

    def test_an_unreadable_plan_is_exit_3(self):
        code, text, err = self.factorykit(
            "apply", "--plan", str(self.tmp / "missing.json"),
            "--accepted-by", "op-1")
        self.assertEqual((code, text), (3, ""))
        self.assertIn("error: cannot read plan ", err)

    def test_a_bad_resolution_is_a_usage_error(self):
        self.applied()
        code, text, err = self.factorykit("uninstall", "--resolution", "x")
        self.assertEqual((code, text), (2, ""))
        self.assertIn("error: --resolution expects entry-id=value", err)

    # -- where the setup files go -----------------------------------------

    def test_setup_files_land_in_the_state_directory(self):
        self.applied()
        self.assertEqual(self.readiness("ready")[0], 0)
        self.assertEqual(sorted(p.name for p in self.state.iterdir()),
                         ["registrations.json", "setup-state.json"])
        row = RegistrationStore(
            str(self.state / "registrations.json")).get("R_TEST0001")
        self.assertEqual(row["readiness"]["verdict"], "ready")
        self.assertFalse(self.home.exists(), "nothing under the profile")

    def test_state_and_registrations_flags_still_override(self):
        other = self.tmp / "other"
        plan = self.tmp / "plan.json"
        self.factorykit("plan", "--manifest", str(self.manifest),
                        "--out", str(plan))
        code, _, err = self.factorykit(
            "apply", "--plan", str(plan), "--accepted-by", "op-1",
            "--state", str(other / "s.json"),
            "--registrations", str(other / "r.json"))
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(p.name for p in other.iterdir()),
                         ["r.json", "s.json"])
        self.assertFalse((self.state / "setup-state.json").exists())

    def test_status_reverifies_files_only_for_a_named_repo(self):
        self.applied()
        named = json.loads(self.factorykit("status", "--json")[1])
        self.assertIn("ownership_state", named)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.chdir(self.tmp):
            code = cli_main.main(["--state-dir", str(self.state), "setup",
                                  "status", "--json"])
        self.assertEqual(code, 0)
        self.assertNotIn("ownership_state", json.loads(out.getvalue()))

    def profile_intake(self):
        """An intake store under the (patched) profile; its path and bytes."""
        from factory_kit.durable.store import IntakeStore
        path = self.home / "factory-kit" / "intake.db"
        path.parent.mkdir(parents=True)
        IntakeStore(str(path)).close()
        return path, path.read_bytes()

    def test_a_state_dir_never_opens_the_profile_intake_store(self):
        self.applied()
        path, before = self.profile_intake()
        real = setup_cli.IntakeStore
        with mock.patch.object(setup_cli, "IntakeStore",
                               side_effect=real) as opened:
            code, text, err = self.factorykit("uninstall", "--json")
        self.assertEqual(code, 0, err)
        json.loads(text)
        self.assertNotIn(mock.call(str(path)), opened.call_args_list)
        self.assertEqual(opened.call_count, 0)
        self.assertEqual(path.read_bytes(), before)

    def test_the_old_entry_point_still_falls_back_to_the_profile(self):
        path, _ = self.profile_intake()
        args = argparse.Namespace(profile="default", intake_db=None)
        with mock.patch.object(setup_cli, "IntakeStore") as opened:
            setup_cli._intake_store(args)
        opened.assert_called_once_with(str(path))

    # -- the next step ----------------------------------------------------

    def test_the_plan_box_names_the_factorykit_next_step(self):
        code, text, _ = self.factorykit("plan", "--manifest",
                                        str(self.manifest))
        self.assertEqual(code, 0)
        steps = [line.split("\t", 1)[1] for line in text.split("\n")
                 if line.startswith("next\t")]
        self.assertEqual(steps, [
            f"save: factorykit setup plan --repo {self.repo} --state-dir "
            f"{self.state} --manifest {self.manifest} --out <file>",
            f"accept: factorykit setup apply --repo {self.repo} --state-dir "
            f"{self.state} --plan <file> --accepted-by <you>"])

    def test_a_written_plan_names_its_file_in_the_hint(self):
        plan = self.tmp / "plan.json"
        code, text, err = self.factorykit("plan", "--manifest",
                                          str(self.manifest), "--out",
                                          str(plan))
        self.assertEqual((code, text), (0, ""))
        self.assertEqual(err.split("\n")[1:], [
            f"hint: accept: factorykit setup apply --repo {self.repo} "
            f"--state-dir {self.state} --plan {plan} --accepted-by <you>",
            ""])
        self.assertIn(f"plan written to {plan}", err.split("\n")[0])

    def test_uninstall_and_upgrade_hint_their_factorykit_command(self):
        self.applied()
        for command, step in (
                ("uninstall", "setup remove"),
                ("upgrade", "setup migrate")):
            with self.subTest(command=command):
                code, text, err = self.factorykit(command, "--json")
                self.assertEqual(code, 0, err)
                json.loads(text)
                hints = [line for line in err.split("\n")
                         if line.startswith("hint: accept: ")]
                self.assertEqual(len(hints), 1, err)
                self.assertIn(f"factorykit {step} --repo {self.repo} "
                              f"--state-dir {self.state} --plan <file>",
                              hints[0])

    def test_uninstall_and_upgrade_have_no_save_step(self):
        # Their stdout is the plan JSON in text too, so the operator
        # saves it as printed; a rebuilt save command would drop the
        # --resolution that shaped it.
        self.applied()
        for command in ("uninstall", "upgrade"):
            with self.subTest(command=command):
                code, text, err = self.factorykit(
                    command, "--resolution",
                    "file:.factory-kit.yml=discard")
                self.assertEqual(code, 0, err)
                self.assertEqual(
                    json.loads(text)["files"][0]["resolution"], "discard")
                self.assertNotIn("save:", err)
                self.assertEqual(len(err.rstrip("\n").split("\n")), 1,
                                 err)

    def test_a_non_default_profile_is_named_before_setup(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            cli_main.main(["--profile", "ops", "--repo", str(self.repo),
                           "setup", "plan", "--manifest", str(self.manifest)])
        steps = [line for line in out.getvalue().split("\n")
                 if line.startswith("next\taccept: ")]
        self.assertEqual(len(steps), 1)
        self.assertTrue(steps[0].startswith(
            "next\taccept: factorykit --profile ops setup apply --repo "),
            steps[0])
        self.assertNotIn("--state-dir", steps[0])

    # -- the parser -------------------------------------------------------

    def test_every_command_is_mounted_with_its_own_arguments(self):
        parser = cli_main.build_parser()
        for command in COMMANDS:
            with self.subTest(command=command):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), \
                        self.assertRaises(SystemExit) as caught:
                    parser.parse_args(["setup", command, "--help"])
                self.assertEqual(caught.exception.code, 0)
                text = out.getvalue()
                self.assertTrue(text.startswith(
                    f"usage: factorykit setup {command}"))
                self.assertIn("global options:", text)
        self.assertEqual(tuple(setup_cli.CORES), COMMANDS)

    def test_setup_without_a_command_is_a_usage_error(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as caught:
            cli_main.main(["setup"])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("required: <command>", err.getvalue())


def _old_parser_shape():
    """Every option of the ``factory-setup`` parser :func:`setup_cli.main`
    builds — flags, dest, required, default, choices, help, metavar and
    action — per subcommand, in order."""
    captured = []

    def grab(parser, argv=None, namespace=None):
        captured.append(parser)
        raise SystemExit(0)

    with mock.patch.object(argparse.ArgumentParser, "parse_args", grab), \
            contextlib.suppress(SystemExit):
        setup_cli.main([])
    root = captured[0]

    def shape(parser):
        out = []
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                continue
            default = action.default
            if default == argparse.SUPPRESS:
                default = "SUPPRESS"
            out.append([list(action.option_strings), action.dest,
                        bool(action.required), default,
                        list(action.choices) if action.choices else None,
                        action.help, action.metavar,
                        type(action).__name__])
        return out

    sub = next(a for a in root._actions
               if isinstance(a, argparse._SubParsersAction))
    return {"root": shape(root), "dest": sub.dest, "required": sub.required,
            "commands": {
                name: {"help": next(c.help for c in sub._choices_actions
                                    if c.dest == name),
                       "args": shape(parser)}
                for name, parser in sub.choices.items()}}


class OldEntryPoint(unittest.TestCase):
    """``python3 -m factory_kit.setup`` prints what it printed before the
    split: its parser is the same option for option, and its stderr lines
    keep their marks."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = fx.build_repo(self.tmp / "repo")
        self.manifest = self.tmp / "candidate.yml"
        self.manifest.write_text(fx.manifest_text(), encoding="utf-8")

    def old(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = setup_cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_the_parser_is_the_one_before_the_split(self):
        # Captured from factory_kit/setup/cli.py at da03166, before #179.
        expected = json.loads((ROOT / "tests" / "cli" / "fixtures" /
                               "setup_old_parser.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(json.loads(json.dumps(_old_parser_shape())),
                         expected)

    def test_a_written_plan_is_announced_with_its_digest(self):
        out = self.tmp / "plan.json"
        code, text, err = self.old("plan", "--repo", str(self.repo),
                                   "--manifest", str(self.manifest),
                                   "--state-dir", str(self.tmp / "state"),
                                   "--out", str(out))
        digest = json.loads(out.read_text(encoding="utf-8"))["plan_digest"]
        self.assertEqual((code, text, err), (
            0, "", f"○ plan written to {out} (digest {digest[:12]}…)\n"))

    def test_an_error_is_one_marked_line_on_stderr(self):
        missing = self.tmp / "missing.json"
        code, text, err = self.old(
            "apply", "--repo", str(self.repo), "--plan", str(missing),
            "--accepted-by", "op-1", "--state", str(self.tmp / "s.json"))
        self.assertEqual((code, text), (3, ""))
        self.assertEqual(err, (
            f"✗ cannot read plan {missing}: [Errno 2] No such file or "
            f"directory: '{missing}'\n"))

    def test_json_goes_to_stdout_sorted_and_indented(self):
        code, text, err = self.old("status", "--state",
                                   str(self.tmp / "s.json"))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(text, json.dumps(json.loads(text), indent=2,
                                          sort_keys=True) + "\n")


class RepoGuard(unittest.TestCase):
    """The commands that write never take the repository from the
    working directory (python3 -m factory_kit, run from elsewhere)."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.tmp = Path(tmp.name)
        cls.repo = fx.build_repo(cls.tmp / "repo")
        cls.manifest = cls.tmp / "candidate.yml"
        cls.manifest.write_text(fx.manifest_text(), encoding="utf-8")
        cls.state = cls.tmp / "state"
        cls.elsewhere = cls.tmp / "elsewhere"
        cls.elsewhere.mkdir()
        cls.run_cli("plan", "--repo", str(cls.repo), "--manifest",
                    str(cls.manifest), "--out", str(cls.tmp / "plan.json"))
        cls.run_cli("apply", "--repo", str(cls.repo), "--plan",
                    str(cls.tmp / "plan.json"), "--accepted-by", "op-1")
        for command, out in (("uninstall", "removal.json"),
                             ("upgrade", "upgrade.json")):
            cls.run_cli(command, "--repo", str(cls.repo), "--out",
                        str(cls.tmp / out))

    @classmethod
    def run_cli(cls, *argv, **env):
        return subprocess.run(
            [sys.executable, "-m", "factory_kit", "--state-dir",
             str(cls.state), "setup", *argv],
            capture_output=True, text=True, cwd=str(cls.elsewhere),
            env=_env(HOME=str(cls.tmp / "home"), **env), timeout=120)

    def full_argv(self, command):
        """Every argument ``command`` needs except the repo, so the
        guard is the only thing that can stop it."""
        return {
            "apply": ("apply", "--plan", str(self.tmp / "plan.json"),
                      "--accepted-by", "op-1"),
            "readiness": ("readiness", "--manifest", str(self.manifest),
                          "--readings", str(READINGS / "ready.json")),
            "remove": ("remove", "--plan", str(self.tmp / "removal.json"),
                       "--history", "retain", "--accepted-by", "op-1"),
            "migrate": ("migrate", "--plan", str(self.tmp / "upgrade.json"),
                        "--accepted-by", "op-1"),
            "repair": ("repair", "--repaired-by", "op-1"),
            "rollback": ("rollback", "--rolled-back-by", "op-1"),
        }[command]

    def test_each_writing_command_refuses_without_the_repo(self):
        self.assertEqual(setup_cmd.NEEDS_REPO,
                         {"apply", "readiness", "remove", "migrate",
                          "repair", "rollback"})
        for command in sorted(setup_cmd.NEEDS_REPO):
            with self.subTest(command=command):
                before = (_tree(self.repo), _tree(self.state),
                          _tree(self.elsewhere))
                proc = self.run_cli(*self.full_argv(command))
                self.assertEqual(proc.returncode, 3, proc.stderr)
                self.assertEqual(proc.stdout, "")
                error, hint, end = proc.stderr.split("\n")
                self.assertRegex(error, f"^. error: factorykit setup "
                                        f"{command} needs the repository$")
                self.assertEqual((hint, end), (
                    "hint: pass --repo <the repository root> or set "
                    "FACTORYKIT_REPO", ""))
                self.assertEqual((_tree(self.repo), _tree(self.state),
                                  _tree(self.elsewhere)), before)

    def test_a_named_repo_gets_past_the_guard(self):
        # Readiness writes the ledger but is idempotent to re-run; the
        # same arguments that were refused above now run to a verdict.
        argv = self.full_argv("readiness")
        proc = self.run_cli(argv[0], "--repo", str(self.repo), *argv[1:])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.run_cli(*argv, FACTORYKIT_REPO=str(self.repo))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("readiness\tready\t", proc.stdout)

    def test_read_only_commands_use_the_working_directory(self):
        proc = subprocess.run(
            [sys.executable, "-m", "factory_kit", "--state-dir",
             str(self.state), "setup", "plan", "--manifest",
             str(self.manifest), "--json"],
            capture_output=True, text=True, cwd=str(self.repo),
            env=_env(HOME=str(self.tmp / "home")), timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["repo_root"],
                         str(self.repo.resolve()))


if __name__ == "__main__":
    unittest.main()
