#!/usr/bin/env python3
"""``factorykit discover-harnesses`` against fake tools (issue #243).

- AC1 — the command discovers the harnesses on the machine: every
  probe runs against a fake :class:`discover_harnesses.Probes` (fake
  ``which`` and ``run``), never the machine's PATH or Hermes. While a
  test runs, the real ``subprocess.run`` and ``shutil.which`` raise, so
  a probe that slips past the seam fails on every machine.
- AC2 — each discovered harness is identified distinctly: every record
  carries its own ``runtime`` name, ``binary``, ``path``, ``version``
  and ``usable`` flag, and the text/JSON output keeps one line per
  harness.
- AC3 — the proposal uses only discovered harnesses: a usable harness
  yields a ``runtime.name`` fragment, a harness that is missing or below
  its minimum version is never named, and when none is usable the
  proposal is ``null`` and the command exits 1.
- ``discover-harnesses --help`` exits 0 without importing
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
from factory_kit.cli.commands import discover_harnesses as dh  # noqa: E402
from factory_kit.setup import readiness  # noqa: E402

from tests.cli.test_main import _env  # noqa: E402

#: Shaped like the first line real Hermes prints for --version.
HERMES_OUT = (
    "Hermes Agent v{} (2026.11.30) · stable · local 0d11464\n"
    "Install directory: /opt/hermes"
)

#: Shaped like real Vibe prints for --version.
VIBE_OUT = "vibe {}\n"


def _ok(out):
    return {"ok": True, "code": 0, "out": out}


def _failed(out, code=1):
    return {"ok": False, "code": code, "out": out}


class FakeTools:
    """A fake machine: tools on a fake PATH and scripted command results
    keyed by ``"tool arg ..."``."""

    def __init__(self, *, tools=("hermes", "vibe"), **results):
        self.tools = set(tools)
        self.results = {
            ("hermes", "--version"): _ok(HERMES_OUT.format("0.21.5")),
            ("vibe", "--version"): _ok(VIBE_OUT.format("3.2.7")),
        }
        self.results.update({tuple(k.split()): v for k, v in results.items()})
        self.ran = []

    def which(self, name):
        return f"/fake/bin/{name}" if name in self.tools else None

    def run(self, argv):
        self.ran.append(argv)
        tool = os.path.basename(argv[0])
        return self.results[(tool, *argv[1:])]

    def probes(self):
        return dh.Probes(which=self.which, run=self.run)


def _probes(**kwargs):
    return FakeTools(**kwargs).probes()


def _real_tool(*args, **kwargs):
    raise AssertionError(f"a discover-harnesses test reached the machine: {args!r}")


class FakedMachine(unittest.TestCase):
    """The real tools raise; only the fake probes read the machine."""

    def setUp(self):
        for patch in (
            mock.patch("subprocess.run", side_effect=_real_tool),
            mock.patch("shutil.which", side_effect=_real_tool),
        ):
            patch.start()
            self.addCleanup(patch.stop)


class Discover(FakedMachine):
    """AC1/AC2 — one distinct record per known harness."""

    def test_one_record_per_known_harness_in_order(self):
        records = dh.discover(_probes())
        self.assertEqual(
            [r["runtime"] for r in records], [s.runtime for s in dh.KNOWN_HARNESSES]
        )
        self.assertEqual(
            [r["binary"] for r in records], [s.binary for s in dh.KNOWN_HARNESSES]
        )

    def test_hermes_at_or_above_the_pin_is_usable(self):
        for version in ("0.21.5", "0.22.0", "1.0.3"):
            with self.subTest(version=version):
                record = dh.discover(
                    _probes(**{"hermes --version": _ok(HERMES_OUT.format(version))})
                )[0]
                self.assertTrue(record["found"])
                self.assertTrue(record["usable"])
                self.assertEqual(record["version"], version)
                self.assertEqual(record["path"], "/fake/bin/hermes")
                self.assertEqual(record["detail"], f"hermes {version}")

    def test_hermes_below_the_pin_is_found_but_not_usable(self):
        record = dh.discover(
            _probes(**{"hermes --version": _ok(HERMES_OUT.format("0.21.4"))})
        )[0]
        self.assertTrue(record["found"])
        self.assertFalse(record["usable"])
        self.assertEqual(record["version"], "0.21.4")
        self.assertEqual(record["detail"], "hermes 0.21.4; need >= 0.21.5")

    def test_hermes_with_no_parseable_version_is_not_usable(self):
        record = dh.discover(
            _probes(
                **{"hermes --version": _ok("Hermes Agent (dev build)\nbased on 0.22.0")}
            )
        )[0]
        self.assertTrue(record["found"])
        self.assertFalse(record["usable"])
        self.assertIsNone(record["version"])
        self.assertEqual(record["detail"], "hermes --version printed no version")

    def test_a_failing_version_command_is_not_usable(self):
        record = dh.discover(
            _probes(**{"hermes --version": _failed("hermes: broken install\nmore")})
        )[0]
        self.assertTrue(record["found"])
        self.assertFalse(record["usable"])
        self.assertEqual(record["detail"], "hermes: broken install")

    def test_hermes_missing_is_not_found_and_not_run(self):
        tools = FakeTools(tools=())
        record = dh.discover(tools.probes())[0]
        self.assertFalse(record["found"])
        self.assertFalse(record["usable"])
        self.assertIsNone(record["path"])
        self.assertIsNone(record["version"])
        self.assertEqual(record["detail"], "hermes not found on PATH")
        self.assertEqual(tools.ran, [])

    def test_the_pin_is_read_from_readiness(self):
        self.assertEqual(readiness.HERMES_MIN_VERSION, (0, 21, 5))
        self.assertEqual(dh._min_versions()["hermes-kanban"], (0, 21, 5))


class ProposeConfig(FakedMachine):
    """AC3 — the proposal names only usable discovered harnesses."""

    def test_a_usable_harness_yields_a_runtime_fragment(self):
        records = dh.discover(_probes())
        self.assertEqual(
            dh.propose_config(records), {"runtime": {"name": "hermes-kanban"}}
        )

    def test_no_usable_harness_proposes_nothing(self):
        for tools in (
            FakeTools(tools=()),
            FakeTools(
                tools=("hermes", "vibe"),
                **{
                    "hermes --version": _ok(HERMES_OUT.format("0.21.4")),
                    "vibe --version": _failed("vibe: broken"),
                },
            ),
        ):
            with self.subTest(tools=tools.tools):
                records = dh.discover(tools.probes())
                self.assertIsNone(dh.propose_config(records))

    def test_a_found_but_unusable_harness_is_never_named(self):
        # The constraint: a harness below its pin is on the machine but
        # must not be proposed as the runtime. Vibe is absent here so
        # nothing else is usable either.
        records = dh.discover(
            _probes(
                tools=("hermes",),
                **{"hermes --version": _ok(HERMES_OUT.format("0.20.0"))},
            )
        )
        self.assertTrue(records[0]["found"])
        self.assertIsNone(dh.propose_config(records))

    def test_the_first_usable_harness_in_order_is_proposed(self):
        records = [
            {"runtime": "a", "usable": False},
            {"runtime": "b", "usable": True},
            {"runtime": "c", "usable": True},
        ]
        self.assertEqual(dh.propose_config(records), {"runtime": {"name": "b"}})


class Render(unittest.TestCase):
    RECORDS = [
        {
            "runtime": "hermes-kanban",
            "binary": "hermes",
            "found": True,
            "path": "/fake/bin/hermes",
            "version": "0.21.5",
            "usable": True,
            "detail": "hermes 0.21.5",
        },
    ]

    def test_plain_records_are_one_runtime_level_detail_per_line(self):
        proposal = dh.propose_config(self.RECORDS)
        self.assertEqual(
            dh.render(self.RECORDS, proposal, style.PLAIN),
            [
                "hermes-kanban\tok\thermes 0.21.5",
                "proposed\tok\truntime.name: hermes-kanban",
            ],
        )

    def test_plain_records_when_nothing_is_usable(self):
        records = [
            dict(
                self.RECORDS[0],
                found=False,
                usable=False,
                path=None,
                version=None,
                detail="hermes not found on PATH",
            )
        ]
        self.assertEqual(
            dh.render(records, None, style.PLAIN),
            [
                "hermes-kanban\tfail\thermes not found on PATH",
                "proposed\tfail\tno usable harness found; nothing proposed",
            ],
        )

    def test_styled_lines_use_the_ok_warn_fail_symbols(self):
        mode = style.Mode(styled=True, tier="none", glyphs="unicode", width=80)
        proposal = dh.propose_config(self.RECORDS)
        lines = dh.render(self.RECORDS, proposal, mode)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("● ok"))
        self.assertIn("hermes-kanban", lines[0])
        self.assertTrue(lines[1].startswith("● ok"))
        self.assertIn("runtime.name: hermes-kanban", lines[1])

    def test_a_found_but_unusable_harness_renders_warn(self):
        mode = style.Mode(styled=True, tier="none", glyphs="unicode", width=80)
        records = [
            dict(
                self.RECORDS[0],
                usable=False,
                version="0.21.4",
                detail="hermes 0.21.4; need >= 0.21.5",
            )
        ]
        lines = dh.render(records, None, mode)
        self.assertTrue(lines[0].startswith("▲ warn"))
        self.assertTrue(lines[1].startswith("✗ fail"))


class CatalogConsistency(FakedMachine):
    """The known-harness catalog stays in sync with the config schema.

    KNOWN_HARNESSES, _min_versions() and config.schema.SUPPORTED_RUNTIMES
    are maintained side by side; these tests keep them from drifting, so a
    runtime is never discovered but unpinned (unusable) or proposed while
    the schema rejects it.
    """

    def test_known_harnesses_match_supported_runtimes(self):
        from factory_kit.config.schema import SUPPORTED_RUNTIMES

        self.assertEqual(
            {s.runtime for s in dh.KNOWN_HARNESSES}, set(SUPPORTED_RUNTIMES)
        )

    def test_every_known_harness_has_a_version_pin(self):
        pins = dh._min_versions()
        for spec in dh.KNOWN_HARNESSES:
            with self.subTest(runtime=spec.runtime):
                self.assertIn(spec.runtime, pins)
                self.assertIsInstance(pins[spec.runtime], tuple)


class DefaultProbes(unittest.TestCase):
    """The real seam, wired but never called."""

    def test_default_probes_are_the_machine(self):
        probes = dh.default_probes()
        self.assertIs(probes.which, shutil.which)
        self.assertIs(probes.run, readiness._run)


class DiscoverHarnessesCommand(FakedMachine):
    """``cli_main.main(["discover-harnesses", ...])`` over fake tools."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.tools = FakeTools()
        for patch in (
            mock.patch.object(cli_main, "COMMANDS", [dh.register]),
            mock.patch.object(
                dh, "default_probes", side_effect=lambda: self.tools.probes()
            ),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def factorykit(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli_main.main(
                ["discover-harnesses", "--repo", str(self.repo), *extra]
            )
        return code, out.getvalue(), err.getvalue()

    def test_json_lists_each_harness_and_the_proposal_and_exits_0(self):
        code, text, err = self.factorykit("--format", "json")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(text)
        self.assertEqual(sorted(payload), ["harnesses", "proposed_config"])
        self.assertEqual(len(payload["harnesses"]), len(dh.KNOWN_HARNESSES))
        record = payload["harnesses"][0]
        self.assertEqual(record["runtime"], "hermes-kanban")
        self.assertTrue(record["usable"])
        self.assertEqual(
            payload["proposed_config"], {"runtime": {"name": "hermes-kanban"}}
        )
        self.assertEqual(text, json.dumps(payload, indent=2, sort_keys=True) + "\n")

    def test_no_usable_harness_exits_1_with_a_null_proposal(self):
        self.tools.tools.discard("hermes")
        self.tools.tools.discard("vibe")
        code, text, err = self.factorykit("--json")
        self.assertEqual((code, err), (1, ""))
        payload = json.loads(text)
        self.assertIsNone(payload["proposed_config"])
        self.assertFalse(payload["harnesses"][0]["found"])

    def test_piped_text_is_one_record_per_line(self):
        code, text, _ = self.factorykit()
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", text)
        records = [line.split("\t") for line in text.splitlines()]
        self.assertEqual(records[0], ["hermes-kanban", "ok", "hermes 0.21.5"])
        self.assertEqual(records[1], ["vibe", "ok", "vibe 3.2.7"])
        self.assertEqual(records[2], ["proposed", "ok", "runtime.name: hermes-kanban"])

    def test_force_color_styles_the_lines(self):
        with mock.patch.dict(os.environ, {"FORCE_COLOR": "1"}):
            code, text, _ = self.factorykit()
            no_color = self.factorykit("--no-color")[1]
        self.assertEqual(code, 0)
        self.assertIn("\x1b[", text)
        self.assertNotIn("\x1b", no_color)
        self.assertEqual(style.strip_sgr(text), no_color)


class DiscoverHarnessesSubprocess(unittest.TestCase):
    """``python3 -m factory_kit discover-harnesses --help`` stays light."""

    def test_help_exits_0_without_loading_readiness(self):
        script = (
            "import sys\n"
            "from factory_kit.cli import main\n"
            "from factory_kit.cli.commands import discover_harnesses\n"
            "main.COMMANDS[:] = [discover_harnesses.register]\n"
            "try:\n"
            "    main.main(['discover-harnesses', '--help'])\n"
            "except SystemExit as exc:\n"
            "    code = exc.code\n"
            "print('LOADED', code,\n"
            "      'factory_kit.setup.readiness' in sys.modules)\n"
        )
        with tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                cwd=cwd,
                env=_env(),
                timeout=60,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("usage: factorykit discover-harnesses", proc.stdout)
        self.assertEqual(proc.stdout.splitlines()[-1], "LOADED 0 False")


if __name__ == "__main__":
    unittest.main(verbosity=2)
