#!/usr/bin/env python3
"""``factorykit doctor`` against fake tools (issue #182).

- AC1 — every check runs against a fake :class:`doctor.Probes` (fake
  ``which``, ``run``, ``version_info`` and ``access``), never the
  machine's git, gh, Hermes, interpreter version or permissions. While
  a test runs, the real ``subprocess.run``, ``shutil.which`` and
  ``os.access`` raise, so a check that slips past the seam fails on
  every machine.
- Each check has its ok and fail sides (and warn where it has one): Python
  3.14 against 3.13, git and gh missing, gh not authenticated, Hermes
  0.21.4 against the 0.21.5 pin, a state directory that is not writable
  or does not exist yet (never created), and a missing, invalid,
  unreadable or flow.extends-base-missing manifest.
- ``cli_main.main(["doctor", ...])`` exits 1 when a check fails and 0
  otherwise, warnings included; it prints the checks as JSON, plain
  tab-separated records or styled ``● ok`` / ``▲ warn`` / ``✗ fail``
  lines.
- ``doctor --help`` exits 0 without importing
  ``factory_kit.setup.readiness`` (a subprocess).
"""

import contextlib
import io
import json
import os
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

from factory_kit.cli import main as cli_main  # noqa: E402
from factory_kit.cli import style  # noqa: E402
from factory_kit.cli.commands import doctor  # noqa: E402
from factory_kit.cli.options import Options  # noqa: E402
from factory_kit.config import flow_extends, paths  # noqa: E402
from factory_kit.setup import readiness  # noqa: E402

from tests.cli.test_main import _env  # noqa: E402

REFERENCE = ROOT / "docs" / "examples" / "reference.factory-kit.yml"
NAMES = ["python", "git", "gh-auth", "hermes", "state-dir", "manifest"]

#: Shaped like the first lines real Hermes prints for --version.
HERMES_OUT = ("Hermes Agent v{} (2026.11.30) · stable · local 0d11464\n"
              "Install directory: /opt/hermes")
GH_OK = ("github.com\n  ✓ Logged in to github.com account octo\n"
         "  - Token: gho_************************************")
GH_NOT_LOGGED_IN = ("You are not logged into any GitHub hosts. To log in, "
                    "run: gh auth login")


def _ok(out):
    return {"ok": True, "code": 0, "out": out}


def _failed(out, code=1):
    return {"ok": False, "code": code, "out": out}


class FakeTools:
    """A fake machine: tools on a fake PATH, scripted command results
    keyed by ``"tool arg ..."``, an interpreter version and the paths
    that are not writable."""

    def __init__(self, *, tools=("git", "gh", "hermes"), version=(3, 14, 0),
                 not_writable=(), **results):
        self.tools = set(tools)
        self.version = version
        self.not_writable = {str(p) for p in not_writable}
        self.results = {
            ("git", "--version"): _ok("git version 2.47.1"),
            ("gh", "auth", "status"): _ok(GH_OK),
            ("hermes", "--version"): _ok(HERMES_OUT.format("0.21.5")),
        }
        self.results.update({tuple(k.split()): v
                             for k, v in results.items()})
        self.ran = []
        self.accessed = []

    def which(self, name):
        return f"/fake/bin/{name}" if name in self.tools else None

    def run(self, argv):
        self.ran.append(argv)
        tool = os.path.basename(argv[0])
        return self.results[(tool, *argv[1:])]

    def access(self, path, mode):
        self.accessed.append((path, mode))
        return str(path) not in self.not_writable

    def probes(self):
        return doctor.Probes(which=self.which, run=self.run,
                             version_info=self.version, access=self.access)


def _probes(**kwargs):
    return FakeTools(**kwargs).probes()


def _real_tool(*args, **kwargs):
    raise AssertionError(f"a doctor test reached the machine: {args!r}")


class FakedMachine(unittest.TestCase):
    """A temp repo and state root; the real tools raise."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        for patch in (mock.patch("subprocess.run", side_effect=_real_tool),
                      mock.patch("shutil.which", side_effect=_real_tool),
                      mock.patch("os.access", side_effect=_real_tool),
                      mock.patch.object(paths, "HERMES_HOME",
                                        self.root / "hermes")):
            patch.start()
            self.addCleanup(patch.stop)

    def opts(self):
        return Options(profile="default", state_dir=str(self.state),
                       repo=str(self.repo), format="text", no_color=False,
                       verbosity=0, sources={"profile": "default",
                                             "state_dir": "flag",
                                             "repo": "flag",
                                             "format": "default"})

    def write_manifest(self, text=None):
        if text is None:
            text = REFERENCE.read_text(encoding="utf-8")
        (self.repo / ".factory-kit.yml").write_text(text, encoding="utf-8")


class PythonCheck(FakedMachine):

    def test_python_3_14_and_later_is_ok(self):
        for version in ((3, 14, 0), (3, 15, 1)):
            with self.subTest(version=version):
                got = doctor.check_python(_probes(version=version))
                self.assertEqual(got["level"], "ok")
                self.assertEqual(got["detail"],
                                 "python " + ".".join(map(str, version)))

    def test_python_3_13_fails(self):
        got = doctor.check_python(_probes(version=(3, 13, 9)))
        self.assertEqual(got, {"name": "python", "level": "fail",
                               "detail": "python 3.13.9; factory-kit "
                                         "needs >= 3.14"})


class GitCheck(FakedMachine):

    def test_git_on_path_is_ok_with_its_version(self):
        tools = FakeTools()
        got = doctor.check_git(tools.probes())
        self.assertEqual(got, {"name": "git", "level": "ok",
                               "detail": "git version 2.47.1"})
        self.assertEqual(tools.ran, [["/fake/bin/git", "--version"]])

    def test_git_missing_fails_without_running_it(self):
        tools = FakeTools(tools=("gh", "hermes"))
        got = doctor.check_git(tools.probes())
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"], "git not found on PATH; install git")
        self.assertEqual(tools.ran, [])

    def test_a_failing_git_version_fails(self):
        got = doctor.check_git(_probes(**{
            "git --version": _failed("dyld: Library not loaded")}))
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"],
                         "git --version failed: dyld: Library not loaded")


class GhAuthCheck(FakedMachine):

    def test_an_authenticated_gh_is_ok(self):
        tools = FakeTools()
        got = doctor.check_gh_auth(tools.probes())
        self.assertEqual(got, {"name": "gh-auth", "level": "ok",
                               "detail": "gh is authenticated"})
        self.assertEqual(tools.ran, [["/fake/bin/gh", "auth", "status"]])

    def test_gh_auth_exit_1_fails_with_the_login_command(self):
        got = doctor.check_gh_auth(_probes(**{
            "gh auth status": _failed(GH_NOT_LOGGED_IN + "\n"
                                      "  account line: SENTINEL-gh-output")}))
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"],
                         "gh is not authenticated; run 'gh auth login'")
        self.assertNotIn("SENTINEL", json.dumps(got))

    def test_gh_that_did_not_run_fails_with_the_reason(self):
        got = doctor.check_gh_auth(_probes(**{
            "gh auth status": _failed("timed out", code=None)}))
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"],
                         "gh auth status did not run: timed out")

    def test_gh_missing_fails(self):
        tools = FakeTools(tools=("git", "hermes"))
        got = doctor.check_gh_auth(tools.probes())
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"],
                         "gh not found on PATH; install the GitHub CLI")
        self.assertEqual(tools.ran, [])


class HermesCheck(FakedMachine):

    def hermes(self, version_out):
        return doctor.check_hermes(_probes(**{
            "hermes --version": version_out}))

    def test_the_pin_is_0_21_5(self):
        self.assertEqual(readiness.HERMES_MIN_VERSION, (0, 21, 5))

    def test_hermes_at_or_above_the_pin_is_ok(self):
        for version in ("0.21.5", "0.22.0", "1.0.3"):
            with self.subTest(version=version):
                got = self.hermes(_ok(HERMES_OUT.format(version)))
                self.assertEqual(got, {"name": "hermes", "level": "ok",
                                       "detail": f"hermes {version}"})

    def test_hermes_below_the_pin_fails(self):
        for version in ("0.21.4", "0.20.9"):
            with self.subTest(version=version):
                got = self.hermes(_ok(HERMES_OUT.format(version)))
                self.assertEqual(got["level"], "fail")
                self.assertEqual(got["detail"],
                                 f"hermes {version}; upgrade Hermes to "
                                 f">= 0.21.5")

    def test_only_the_first_line_carries_the_version(self):
        got = self.hermes(_ok("Hermes Agent (dev build)\n"
                              "based on 0.22.0"))
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"], "hermes --version printed no version")

    def test_a_failing_hermes_version_fails_with_its_output(self):
        got = self.hermes(_failed("hermes: broken install\nmore"))
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"], "hermes: broken install")

    def test_hermes_missing_fails_without_running_it(self):
        tools = FakeTools(tools=("git", "gh"))
        got = doctor.check_hermes(tools.probes())
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"],
                         "hermes not found on PATH; install Hermes >= 0.21.5")
        self.assertEqual(tools.ran, [])


class StateDirCheck(FakedMachine):

    def test_a_writable_state_dir_is_ok(self):
        tools = FakeTools()
        got = doctor.check_state_dir(str(self.state), tools.probes())
        self.assertEqual(got, {"name": "state-dir", "level": "ok",
                               "detail": f"{self.state} is writable"})
        self.assertEqual(tools.accessed,
                         [(str(self.state), os.W_OK | os.X_OK)])

    def test_a_state_dir_that_is_not_writable_fails(self):
        got = doctor.check_state_dir(
            str(self.state), _probes(not_writable=[self.state]))
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"], f"{self.state} is not writable")

    def test_a_file_in_place_of_the_state_dir_fails(self):
        target = self.root / "file"
        target.write_text("x", encoding="utf-8")
        got = doctor.check_state_dir(str(target), _probes())
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"], f"{target} is not a directory")

    def test_a_missing_state_dir_warns_and_is_not_created(self):
        target = self.root / "new" / "deeper" / "state"
        tools = FakeTools()
        got = doctor.check_state_dir(str(target), tools.probes())
        self.assertEqual(got["level"], "warn")
        self.assertEqual(got["detail"], f"{target} does not exist yet; "
                                        f"{self.root} is writable")
        self.assertEqual(tools.accessed, [(str(self.root),
                                           os.W_OK | os.X_OK)])
        self.assertFalse((self.root / "new").exists())

    def test_a_missing_state_dir_under_a_read_only_parent_fails(self):
        target = self.state / "missing"
        got = doctor.check_state_dir(
            str(target), _probes(not_writable=[self.state]))
        self.assertEqual(got["level"], "fail")
        self.assertEqual(got["detail"], f"{target} does not exist and "
                                        f"{self.state} is not writable")
        self.assertFalse(target.exists())


class ManifestCheck(FakedMachine):

    def manifest(self):
        return doctor.check_manifest(self.opts())

    def test_the_reference_manifest_is_ok(self):
        self.write_manifest()
        path = self.repo / ".factory-kit.yml"
        self.assertEqual(self.manifest(),
                         {"name": "manifest", "level": "ok",
                          "detail": f"{path} is valid"})

    def test_a_missing_manifest_warns(self):
        got = self.manifest()
        self.assertEqual(got["level"], "warn")
        self.assertEqual(got["detail"],
                         f"{self.repo / '.factory-kit.yml'} does not exist")

    def test_an_invalid_manifest_fails(self):
        self.write_manifest("factory_kit: 99\n")
        got = self.manifest()
        self.assertEqual(got["level"], "fail")
        self.assertTrue(got["detail"].startswith(
            "invalid .factory-kit.yml — "), got["detail"])

    def test_an_unreadable_manifest_fails(self):
        (self.repo / ".factory-kit.yml").mkdir()
        got = self.manifest()
        self.assertEqual(got["level"], "fail")
        self.assertTrue(got["detail"].startswith("unreadable: "),
                        got["detail"])

    def test_a_missing_flow_extends_base_warns_with_the_fix(self):
        base = b"flow:\n  gates: {}\n"
        pins = {"source": "luongnv89/factory-flows:flows/default.flow.yml",
                "revision": "5e6f7a8b9c" * 4,
                "digest": flow_extends.digest_of(base)}
        self.write_manifest(
            REFERENCE.read_text(encoding="utf-8").replace(
                "factory_kit: 1", "factory_kit: 2", 1)
            + "\nflow:\n  extends:\n"
            f"    source: \"{pins['source']}\"\n"
            f"    revision: \"{pins['revision']}\"\n"
            f"    digest: \"{pins['digest']}\"\n")
        got = self.manifest()
        self.assertEqual(got["level"], "warn")
        self.assertTrue(got["detail"].startswith(
            "flow-base-missing: refresh the cached flow.extends base: "
            "python3 -m factory_kit.setup readiness --repo "), got["detail"])
        self.assertEqual(list(self.state.iterdir()), [])


class RunChecks(FakedMachine):

    def test_the_checks_run_in_order_through_the_given_probes(self):
        self.write_manifest()
        tools = FakeTools()
        checks = doctor.run_checks(self.opts(), tools.probes())
        self.assertEqual([c["name"] for c in checks], NAMES)
        self.assertEqual({c["level"] for c in checks}, {"ok"})
        self.assertEqual([os.path.basename(argv[0]) for argv in tools.ran],
                         ["git", "gh", "hermes"])

    def test_scopes_run_only_their_capability_probes(self):
        self.write_manifest()
        expectations = {
            "local": (["python", "git", "state-dir", "manifest"],
                      ["git"]),
            "execution": (["python", "git", "hermes", "state-dir",
                           "manifest"], ["git", "hermes"]),
            "publication": (["python", "git", "gh-auth", "state-dir",
                             "manifest"], ["git", "gh"]),
            "all": (NAMES, ["git", "gh", "hermes"]),
        }
        for scope, (names, ran) in expectations.items():
            with self.subTest(scope=scope):
                tools = FakeTools()
                checks = doctor.run_checks(self.opts(), tools.probes(),
                                           scope=scope)
                self.assertEqual([c["name"] for c in checks], names)
                self.assertEqual([os.path.basename(argv[0])
                                  for argv in tools.ran], ran)

    def test_scoped_missing_tools_name_the_action_and_no_authority(self):
        self.write_manifest()
        gh = [c for c in doctor.run_checks(
            self.opts(), _probes(tools=("git",)), scope="publication")
            if c["name"] == "gh-auth"][0]
        self.assertIn("install", gh["detail"])
        self.assertIn("gh auth login", gh["detail"])
        self.assertIn("do not grant merge or publication authority",
                      gh["detail"])
        hermes = [c for c in doctor.run_checks(
            self.opts(), _probes(tools=("git",)), scope="execution")
            if c["name"] == "hermes"][0]
        self.assertIn("install Hermes or fix PATH", hermes["detail"])
        self.assertIn("provider login", hermes["detail"])

    def test_without_probes_the_checks_use_default_probes(self):
        self.write_manifest()
        with mock.patch.object(doctor, "default_probes",
                               return_value=_probes()) as default:
            checks = doctor.run_checks(self.opts())
        default.assert_called_once_with()
        self.assertEqual({c["level"] for c in checks}, {"ok"})


class DefaultProbes(unittest.TestCase):
    """The real seam, wired but never called."""

    def test_default_probes_are_the_machine(self):
        probes = doctor.default_probes()
        self.assertIs(probes.which, shutil.which)
        self.assertIs(probes.run, readiness._run)
        self.assertIs(probes.access, os.access)
        self.assertEqual(probes.version_info, tuple(sys.version_info[:3]))


class DoctorCommand(FakedMachine):
    """``cli_main.main(["doctor", ...])`` in process, over fake tools."""

    def setUp(self):
        super().setUp()
        self.tools = FakeTools()
        for patch in (mock.patch.object(
                          doctor, "default_probes",
                          side_effect=lambda: self.tools.probes()),
                      mock.patch.dict(os.environ, {}, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def factorykit(self, *extra, state=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli_main.main(["doctor", "--repo", str(self.repo),
                                  "--state-dir", str(state or self.state),
                                  *extra])
        return code, out.getvalue(), err.getvalue()

    def test_json_lists_every_check_and_exits_0_when_all_pass(self):
        self.write_manifest()
        code, text, err = self.factorykit("--format", "json")
        self.assertEqual((code, err), (0, ""))
        checks = json.loads(text)
        self.assertEqual([c["name"] for c in checks], NAMES)
        for check in checks:
            self.assertEqual(sorted(check), ["detail", "level", "name"])
            self.assertEqual(check["level"], "ok")
        self.assertEqual(text, json.dumps(checks, indent=2,
                                          sort_keys=True) + "\n")

    def test_one_failing_check_exits_1_and_still_prints_all(self):
        self.write_manifest()
        self.tools.version = (3, 13, 2)
        code, text, err = self.factorykit("--json")
        self.assertEqual((code, err), (1, ""))
        levels = {c["name"]: c["level"] for c in json.loads(text)}
        self.assertEqual(levels["python"], "fail")
        self.assertEqual(len(levels), 6)

    def test_warnings_alone_exit_0(self):
        state = self.root / "not-yet"
        code, text, _ = self.factorykit("--json", state=state)
        self.assertEqual(code, 0)
        levels = {c["name"]: c["level"] for c in json.loads(text)}
        self.assertEqual((levels["state-dir"], levels["manifest"]),
                         ("warn", "warn"))
        self.assertFalse(state.exists())

    def test_piped_text_is_one_name_level_detail_record_per_check(self):
        self.write_manifest()
        self.tools.tools.discard("gh")
        code, text, _ = self.factorykit()
        self.assertEqual(code, 1)
        self.assertNotIn("\x1b", text)
        records = [line.split("\t") for line in text.splitlines()]
        self.assertEqual([r[0] for r in records], NAMES)
        self.assertEqual(records[0], ["python", "ok", "python 3.14.0"])
        self.assertEqual(records[2], ["gh-auth", "fail", "gh not found on "
                                      "PATH; install the GitHub CLI"])

    def test_force_color_styles_one_line_per_check(self):
        state = self.root / "not-yet"
        self.write_manifest("factory_kit: 99\n")
        with mock.patch.dict(os.environ, {"FORCE_COLOR": "1"}):
            code, text, _ = self.factorykit(state=state)
            no_color = self.factorykit("--no-color", state=state)[1]
            as_json = self.factorykit("--json", state=state)[1]
        self.assertEqual(code, 1)
        self.assertIn("\x1b[", text)
        lines = style.strip_sgr(text).splitlines()
        self.assertEqual(len(lines), 6)
        # StringIO has no encoding, so the glyphs are ASCII.
        self.assertTrue(lines[0].startswith("+ ok    python     python "))
        self.assertTrue(lines[4].startswith(
            f"! warn  state-dir  {state} does not exist yet"))
        self.assertTrue(lines[5].startswith(
            "x fail  manifest   invalid .factory-kit.yml"))
        self.assertNotIn("\x1b", no_color)
        self.assertEqual(style.strip_sgr(text), no_color)
        self.assertNotIn("\x1b", as_json)
        json.loads(as_json)


class Render(unittest.TestCase):

    CHECKS = [{"name": "git", "level": "ok", "detail": "git version 2"},
              {"name": "state-dir", "level": "warn", "detail": "new\tdir"},
              {"name": "manifest", "level": "fail", "detail": "bad é"}]

    def test_unicode_lines_use_the_ok_warn_fail_symbols(self):
        mode = style.Mode(styled=True, tier="none", glyphs="unicode",
                          width=80)
        self.assertEqual(doctor.render(self.CHECKS, mode), [
            "● ok    git        git version 2",
            "▲ warn  state-dir  new\\tdir",
            "✗ fail  manifest   bad é",
        ])

    def test_plain_records_escape_tabs(self):
        self.assertEqual(doctor.render(self.CHECKS, style.PLAIN), [
            "git\tok\tgit version 2",
            "state-dir\twarn\tnew\\tdir",
            "manifest\tfail\tbad é",
        ])


class DoctorSubprocess(unittest.TestCase):
    """``python3 -m factory_kit doctor --help`` stays light.

    Only doctor is mounted: ``factorykit setup`` builds its arguments
    from ``factory_kit.setup.cli`` when it is mounted (#179), so the full
    root parser loads readiness for any ``--help``; this checks that
    doctor's own mount and help load nothing heavy."""

    def test_help_exits_0_without_loading_readiness(self):
        script = (
            "import sys\n"
            "from factory_kit.cli import main\n"
            "from factory_kit.cli.commands import doctor\n"
            "main.COMMANDS[:] = [doctor.register]\n"
            "try:\n"
            "    main.main(['doctor', '--help'])\n"
            "except SystemExit as exc:\n"
            "    code = exc.code\n"
            "print('LOADED', code,\n"
            "      'factory_kit.setup.readiness' in sys.modules,\n"
            "      'factory_kit.publication.remote' in sys.modules)\n")
        with tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(
                [sys.executable, "-c", script], capture_output=True,
                text=True, cwd=cwd, env=_env(), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage: factorykit doctor", proc.stdout)
        self.assertEqual(proc.stdout.splitlines()[-1],
                         "LOADED 0 False False")


if __name__ == "__main__":
    unittest.main(verbosity=2)
