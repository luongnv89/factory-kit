#!/usr/bin/env python3
"""The ``hermes cron`` wrapper ``tools/hermes/factory-kit-tick.sh`` (#72).

The real script runs under ``/bin/bash`` (Hermes runs ``.sh`` scripts
with bash), copied into a temp ``scripts`` directory the way the
operator copies it into ``~/.hermes/scripts/``. A stub ``python3`` first
on ``PATH`` records its argv, cwd and PATH, so no real tick ever runs;
the checkout, state dir, log and HOME are all temp paths.

- The tick command line: ``-m factory_kit.run [--state-dir D] [--profile
  P] tick --repo R``, from the checkout, and it parses with the real CLI.
- stdout stays empty on every path (``--no-agent`` delivers stdout).
- The tick's exit code passes through, 1 included, with a one-line
  notice on stderr; the log carries the start/exit record and the
  tick's output.
- A missing required setting, an unusable checkout or an unwritable log
  exits 2/4 without running the tick.
"""

import contextlib
import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.run import cli as run_cli  # noqa: E402

SCRIPT = ROOT / "tools" / "hermes" / "factory-kit-tick.sh"
BASH = shutil.which("bash", path="/bin:/usr/bin") or "bash"

STUB = """#!/bin/sh
out="$STUB_OUT"
pwd -P > "$out/cwd"
printf '%s' "$PATH" > "$out/path"
: > "$out/argv"
for a in "$@"; do printf '%s\\n' "$a" >> "$out/argv"; done
echo "tick says hello"
echo "tick warns" >&2
exit "${STUB_RC:-0}"
"""


class CronWrapper(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.scripts = base / "home" / ".hermes" / "scripts"
        self.scripts.mkdir(parents=True)
        self.script = self.scripts / "factory-kit-tick.sh"
        shutil.copy2(SCRIPT, self.script)
        self.home = base / "home"
        self.checkout = base / "checkout"
        self.checkout.mkdir()
        self.repo = base / "pro ject's ü"
        self.state = base / "state"
        self.log = base / "logs" / "tick.log"
        self.stub_dir = base / "stub"
        self.stub_dir.mkdir()
        stub = self.stub_dir / "python3"
        stub.write_text(STUB)
        stub.chmod(0o755)
        self.out = base / "out"
        self.out.mkdir()

    def _env(self, **extra):
        env = {"HOME": str(self.home), "STUB_OUT": str(self.out),
               "PATH": f"{self.stub_dir}:/usr/bin:/bin"}
        env.update(extra)
        return env

    def _settings(self, **over):
        settings = {"FACTORY_KIT_CHECKOUT": str(self.checkout),
                    "FACTORY_KIT_REPO": str(self.repo),
                    "FACTORY_KIT_STATE_DIR": str(self.state),
                    "FACTORY_KIT_TICK_LOG": str(self.log)}
        settings.update(over)
        return {k: v for k, v in settings.items() if v is not None}

    def _run(self, env):
        return subprocess.run([BASH, str(self.script)], env=env,
                              capture_output=True, text=True,
                              timeout=30)

    def _argv(self):
        return (self.out / "argv").read_text().splitlines()

    def test_script_parses_and_is_executable(self):
        proc = subprocess.run([BASH, "-n", str(SCRIPT)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_env_file_runs_the_tick_silently(self):
        (self.scripts / "factory-kit-tick.env").write_text("".join(
            f"{k}={shlex.quote(v)}\n"
            for k, v in self._settings().items()))
        proc = self._run(self._env())
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr),
                         (0, "", ""))
        self.assertEqual(self._argv(),
                         ["-m", "factory_kit.run", "--state-dir",
                          str(self.state), "tick", "--repo",
                          str(self.repo)])
        self.assertEqual((self.out / "cwd").read_text().strip(),
                         str(self.checkout.resolve()))
        log = self.log.read_text()
        self.assertRegex(log, r"\] factory-kit-tick: start repo=")
        self.assertIn("tick says hello\n", log)
        self.assertIn("tick warns\n", log)
        self.assertRegex(log, r"\] factory-kit-tick: exit 0\n$")

    def test_argv_parses_with_the_real_cli(self):
        proc = self._run(self._env(**self._settings(
            FACTORY_KIT_PROFILE="ops")))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = self._argv()
        self.assertEqual(argv[:2], ["-m", "factory_kit.run"])
        driver = mock.MagicMock()
        driver.tick.return_value = {"lane": None, "stages": []}
        held = []
        real_locked = run_cli._locked

        def locked(args, log):
            held.append(real_locked(args, log))
            return held[-1]

        self.addCleanup(lambda: [os.close(fd) for fd in held])
        with mock.patch.object(run_cli, "build",
                               return_value=driver) as build, \
                mock.patch.object(run_cli, "_locked", locked), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = run_cli.main(argv[2:])
        self.assertEqual(rc, 0)
        args = build.call_args.args[0]
        self.assertEqual((args.command, args.repo, args.state_dir,
                          args.profile),
                         ("tick", str(self.repo), str(self.state), "ops"))

    def test_driver_already_running_exit_passes_through(self):
        proc = self._run(self._env(STUB_RC="1", **self._settings()))
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertEqual(proc.stderr,
                         f"factory-kit-tick: tick exited 1 (see {self.log})\n")
        self.assertRegex(self.log.read_text(),
                         r"\] factory-kit-tick: exit 1\n$")

    def test_no_optional_settings(self):
        proc = self._run(self._env(**self._settings(
            FACTORY_KIT_STATE_DIR=None, FACTORY_KIT_TICK_LOG=None)))
        self.assertEqual((proc.returncode, proc.stdout), (0, ""),
                         proc.stderr)
        self.assertEqual(self._argv(), ["-m", "factory_kit.run", "tick",
                                        "--repo", str(self.repo)])
        default_log = self.home / ".hermes" / "logs" / \
            "factory-kit-tick.log"
        self.assertIn("tick says hello", default_log.read_text())

    def test_factory_kit_path_sets_the_tick_path(self):
        wanted = f"{self.stub_dir}:/usr/bin:/bin"
        env = self._env(FACTORY_KIT_PATH=wanted, **self._settings())
        env["PATH"] = "/usr/bin:/bin"
        proc = self._run(env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.out / "path").read_text(), wanted)

    def test_python_setting_picks_the_interpreter(self):
        alt = self.stub_dir / "alt-python"
        shutil.copy2(self.stub_dir / "python3", alt)
        (self.stub_dir / "python3").unlink()
        proc = self._run(self._env(FACTORY_KIT_PYTHON=str(alt),
                                   **self._settings()))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._argv()[:3],
                         ["-m", "factory_kit.run", "--state-dir"])

    def test_missing_required_setting_exits_2(self):
        for name in ("FACTORY_KIT_CHECKOUT", "FACTORY_KIT_REPO"):
            with self.subTest(name=name):
                proc = self._run(self._env(**self._settings(
                    **{name: None})))
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, "")
                self.assertIn(f"missing setting: {name}", proc.stderr)
                self.assertFalse((self.out / "argv").exists())

    def test_unusable_checkout_exits_4(self):
        proc = self._run(self._env(**self._settings(
            FACTORY_KIT_CHECKOUT=str(self.checkout / "gone"))))
        self.assertEqual((proc.returncode, proc.stdout), (4, ""))
        self.assertIn("is not usable", proc.stderr)
        self.assertFalse((self.out / "argv").exists())

    def test_unwritable_log_exits_4(self):
        blocker = self.out / "a-file"
        blocker.write_text("")
        proc = self._run(self._env(**self._settings(
            FACTORY_KIT_TICK_LOG=str(blocker / "tick.log"))))
        self.assertEqual((proc.returncode, proc.stdout), (4, ""))
        self.assertIn("cannot write the log", proc.stderr)
        self.assertFalse((self.out / "argv").exists())


if __name__ == "__main__":
    unittest.main()
