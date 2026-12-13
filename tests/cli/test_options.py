#!/usr/bin/env python3
"""Global option resolution of the ``factorykit`` CLI (issue #175).

AC2 — precedence tests cover flag > env > .factory-kit.yml > default.
Each test resolves against a temp repo holding a real
``.factory-kit.yml`` (the reference manifest plus a ``cli:`` group),
an injected environment mapping and a patched
``config.paths.HERMES_HOME``, so no test reads the host's variables,
manifest or home directory.

- profile, state_dir and format: each tier beats the next, and
  ``sources`` names the tier that won.
- repo: flag > ``FACTORYKIT_REPO`` > the working directory (no manifest
  tier: the manifest lives in the repo).
- state_dir: derived from the resolved profile unless given; a manifest
  state_dir yields to a profile from a flag or a variable.
- The globals parse before and after a subcommand mounted with
  ``parents=[global_parent()]``; ``--json`` is ``--format json``.
- A missing or unparsable manifest falls back; a bad variable or
  ``cli:`` value raises ``OptionError``. The exit-3 subprocess test
  arrives with the first subcommand (#177/#178).
"""

import argparse
import contextlib
import dataclasses
import io
import operator
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import main as cli_main  # noqa: E402
from factory_kit.cli.options import (  # noqa: E402
    OptionError, global_parent, resolve)
from factory_kit.config import paths  # noqa: E402

REFERENCE = ROOT / "docs" / "examples" / "reference.factory-kit.yml"

ALL_ENV = {"FACTORYKIT_PROFILE": "env-profile",
           "FACTORYKIT_STATE_DIR": "/env/state",
           "FACTORYKIT_FORMAT": "text"}


def _dummy(args, opts):
    return 0


def _register_dummy(subparsers, parent):
    p = subparsers.add_parser("dummy", parents=[parent])
    p.set_defaults(func=_dummy)


class ResolveCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.hermes = self.tmp / "hermes"
        for patcher in (
                mock.patch.object(paths, "HERMES_HOME", self.hermes),
                mock.patch.object(cli_main, "COMMANDS", [_register_dummy])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def manifest(self, cli_block=""):
        text = REFERENCE.read_text(encoding="utf-8")
        (self.repo / ".factory-kit.yml").write_text(
            text + "\n" + cli_block, encoding="utf-8")

    def parse(self, *argv):
        return cli_main.build_parser().parse_args(list(argv))

    def resolve(self, *argv, env=None, cwd=None):
        return resolve(self.parse(*argv), env=env or {},
                       cwd=self.repo if cwd is None else cwd)


class FourTierPrecedence(ResolveCase):
    """flag > env > .factory-kit.yml > default, for each of profile,
    state_dir and format."""

    YML = ('cli:\n  profile: yml-profile\n  state_dir: "/yml/state"\n'
           "  format: json\n")

    def test_flag_beats_env_manifest_and_default(self):
        self.manifest(self.YML)
        opts = self.resolve("--profile", "flag-profile", "--state-dir",
                            "/flag/state", "--format", "json", "dummy",
                            env={**ALL_ENV, "FACTORYKIT_FORMAT": "text"})
        self.assertEqual((opts.profile, opts.state_dir, opts.format),
                         ("flag-profile", "/flag/state", "json"))
        self.assertEqual(dict(opts.sources), {
            "profile": "flag", "state_dir": "flag", "format": "flag",
            "repo": "cwd"})

    def test_flag_format_text_beats_env_json(self):
        opts = self.resolve("--format", "text", "dummy",
                            env={"FACTORYKIT_FORMAT": "json"})
        self.assertEqual((opts.format, opts.sources["format"]),
                         ("text", "flag"))

    def test_env_beats_manifest_and_default(self):
        self.manifest(self.YML)
        opts = self.resolve("dummy", env=ALL_ENV)
        self.assertEqual((opts.profile, opts.state_dir, opts.format),
                         ("env-profile", "/env/state", "text"))
        self.assertEqual(
            (opts.sources["profile"], opts.sources["state_dir"],
             opts.sources["format"]), ("env", "env", "env"))

    def test_env_format_json_beats_manifest_text(self):
        self.manifest("cli:\n  format: text\n")
        opts = self.resolve("dummy", env={"FACTORYKIT_FORMAT": "json"})
        self.assertEqual((opts.format, opts.sources["format"]),
                         ("json", "env"))

    def test_manifest_beats_default(self):
        self.manifest(self.YML)
        opts = self.resolve("dummy")
        self.assertEqual((opts.profile, opts.state_dir, opts.format),
                         ("yml-profile", "/yml/state", "json"))
        self.assertEqual(
            (opts.sources["profile"], opts.sources["state_dir"],
             opts.sources["format"]), ("manifest", "manifest", "manifest"))

    def test_default_when_no_tier_sets_a_value(self):
        self.manifest()
        opts = self.resolve("dummy")
        self.assertEqual((opts.profile, opts.format), ("default", "text"))
        self.assertEqual(opts.state_dir, str(self.hermes / "factory-kit"))
        self.assertEqual(
            (opts.sources["profile"], opts.sources["state_dir"],
             opts.sources["format"]), ("default", "profile", "default"))
        self.assertEqual((opts.no_color, opts.verbosity), (False, 0))

    def test_empty_variable_counts_as_unset(self):
        self.manifest("cli:\n  profile: yml-profile\n")
        opts = self.resolve("dummy", env={"FACTORYKIT_PROFILE": "",
                                          "FACTORYKIT_FORMAT": ""})
        self.assertEqual((opts.profile, opts.sources["profile"]),
                         ("yml-profile", "manifest"))
        self.assertEqual((opts.format, opts.sources["format"]),
                         ("text", "default"))


class StateDirRule(ResolveCase):
    """An explicit state_dir wins, except that a manifest one yields to
    a profile the operator gave by flag or variable."""

    def test_derived_from_a_named_profile(self):
        opts = self.resolve("--profile", "ops", "dummy")
        self.assertEqual(opts.state_dir,
                         str(self.hermes / "profiles" / "ops"
                             / "factory-kit"))

    def test_manifest_state_dir_yields_to_a_flag_profile(self):
        self.manifest('cli:\n  state_dir: "/yml/state"\n')
        opts = self.resolve("--profile", "ops", "dummy")
        self.assertEqual(
            (opts.state_dir, opts.sources["state_dir"]),
            (str(self.hermes / "profiles" / "ops" / "factory-kit"),
             "profile"))

    def test_manifest_state_dir_yields_to_an_env_profile(self):
        self.manifest('cli:\n  state_dir: "/yml/state"\n')
        opts = self.resolve("dummy", env={"FACTORYKIT_PROFILE": "ops"})
        self.assertEqual(
            opts.state_dir,
            str(self.hermes / "profiles" / "ops" / "factory-kit"))

    def test_manifest_state_dir_kept_with_a_manifest_profile(self):
        self.manifest('cli:\n  profile: ops\n  state_dir: "/yml/state"\n')
        opts = self.resolve("dummy")
        self.assertEqual((opts.profile, opts.state_dir), ("ops",
                                                          "/yml/state"))

    def test_env_state_dir_kept_with_a_flag_profile(self):
        opts = self.resolve("--profile", "ops", "dummy",
                            env={"FACTORYKIT_STATE_DIR": "/env/state"})
        self.assertEqual((opts.state_dir, opts.sources["state_dir"]),
                         ("/env/state", "env"))

    def test_relative_paths_are_anchored(self):
        """A manifest state_dir is relative to the repo, a flag one to
        the working directory."""
        self.manifest("cli:\n  state_dir: .state/fk\n")
        opts = self.resolve("dummy")
        self.assertEqual(opts.state_dir, str(self.repo / ".state" / "fk"))
        opts = self.resolve("--repo", str(self.repo), "--state-dir", "s",
                            "dummy", cwd=self.tmp)
        self.assertEqual(opts.state_dir, str(self.tmp / "s"))

    def test_unusual_text_round_trips(self):
        self.manifest("cli:\n  profile: \"équipe 'b' #1\"\n"
                      "  state_dir: \"/srv/fk #2/é\"\n")
        opts = self.resolve("dummy")
        self.assertEqual((opts.profile, opts.state_dir),
                         ("équipe 'b' #1", "/srv/fk #2/é"))


class RepoTiers(ResolveCase):
    """repo: flag > FACTORYKIT_REPO > the working directory."""

    def test_flag_beats_env_and_cwd(self):
        opts = self.resolve("--repo", "/flag/repo", "dummy",
                            env={"FACTORYKIT_REPO": "/env/repo"})
        self.assertEqual((opts.repo, opts.sources["repo"]),
                         ("/flag/repo", "flag"))

    def test_env_beats_cwd(self):
        opts = self.resolve("dummy", env={"FACTORYKIT_REPO": "/env/repo"})
        self.assertEqual((opts.repo, opts.sources["repo"]),
                         ("/env/repo", "env"))

    def test_cwd_by_default(self):
        opts = self.resolve("dummy")
        self.assertEqual((opts.repo, opts.sources["repo"]),
                         (str(self.repo), "cwd"))

    def test_relative_flag_is_anchored_to_cwd(self):
        opts = self.resolve("--repo", "repo", "dummy", cwd=self.tmp)
        self.assertEqual(opts.repo, str(self.repo))

    def test_manifest_is_read_from_the_resolved_repo(self):
        self.manifest("cli:\n  format: json\n")
        opts = self.resolve("dummy", cwd=self.tmp,
                            env={"FACTORYKIT_REPO": str(self.repo)})
        self.assertEqual((opts.format, opts.sources["format"]),
                         ("json", "manifest"))


class GlobalsAroundTheSubcommand(ResolveCase):
    """The SUPPRESS parent parser: a global works on either side of the
    subcommand, and the subcommand never resets a root value."""

    def test_before_and_after_the_subcommand(self):
        for argv in (("--format", "json", "dummy"),
                     ("dummy", "--format", "json"),
                     ("--json", "dummy"), ("dummy", "--json")):
            with self.subTest(argv=argv):
                self.assertEqual(self.resolve(*argv).format, "json")

    def test_root_value_survives_the_subcommand(self):
        opts = self.resolve("--profile", "ops", "--no-color", "-vv",
                            "dummy", "--repo", str(self.repo))
        self.assertEqual((opts.profile, opts.no_color, opts.verbosity),
                         ("ops", True, 2))

    def test_json_alias_equals_format_json(self):
        self.assertEqual(vars(self.parse("--json", "dummy")),
                         vars(self.parse("--format", "json", "dummy")))

    def test_quiet_lowers_verbosity(self):
        self.assertEqual(self.resolve("-q", "dummy").verbosity, -1)
        self.assertEqual(self.resolve("-v", "-qq", "dummy").verbosity, -1)

    def test_empty_flag_value_is_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit) as ctx:
            self.parse("--profile", "", "dummy")
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--profile: must not be empty", err.getvalue())

    def test_options_are_frozen(self):
        opts = self.resolve("dummy")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            setattr(opts, "format", "json")
        with self.assertRaises(TypeError):
            operator.setitem(opts.sources, "format", "flag")


class ManifestFallbackAndErrors(ResolveCase):
    """No usable manifest falls through to the next tier; a bad value
    the user wrote raises OptionError (exit 3 in main)."""

    def assert_defaults(self, opts):
        self.assertEqual((opts.profile, opts.format, opts.state_dir),
                         ("default", "text",
                          str(self.hermes / "factory-kit")))

    def test_missing_manifest_falls_back(self):
        self.assert_defaults(self.resolve("dummy"))

    def test_unparsable_manifest_falls_back(self):
        (self.repo / ".factory-kit.yml").write_text(
            "cli: {format: json}\n", encoding="utf-8")
        self.assert_defaults(self.resolve("dummy"))

    def test_non_utf8_manifest_falls_back(self):
        (self.repo / ".factory-kit.yml").write_bytes(
            b"cli:\n  profile: \xff\xfe\n")
        self.assert_defaults(self.resolve("dummy"))

    def test_cli_not_a_mapping_falls_back(self):
        self.manifest("cli: json\n")
        self.assert_defaults(self.resolve("dummy"))

    def test_bad_format_variable_raises(self):
        with self.assertRaises(OptionError) as ctx:
            self.resolve("dummy", env={"FACTORYKIT_FORMAT": "xml"})
        self.assertEqual(ctx.exception.message,
                         "FACTORYKIT_FORMAT must be text or json, got 'xml'")
        self.assertEqual(ctx.exception.hint,
                         "set FACTORYKIT_FORMAT to text or json, or unset "
                         "it")

    def test_bad_format_variable_ignored_under_a_flag(self):
        opts = self.resolve("--json", "dummy",
                            env={"FACTORYKIT_FORMAT": "xml"})
        self.assertEqual(opts.format, "json")

    def test_bad_manifest_format_raises(self):
        self.manifest("cli:\n  format: xml\n")
        with self.assertRaises(OptionError) as ctx:
            self.resolve("dummy")
        self.assertIn("cli.format must be text or json, got 'xml'",
                      ctx.exception.message)
        self.assertIn(".factory-kit.yml", ctx.exception.hint)

    def test_wrong_manifest_types_raise(self):
        for block, key in (("cli:\n  profile: 3\n", "cli.profile"),
                           ('cli:\n  state_dir: ""\n', "cli.state_dir"),
                           ("cli:\n  format: true\n", "cli.format")):
            with self.subTest(key=key):
                self.manifest(block)
                with self.assertRaises(OptionError) as ctx:
                    self.resolve("dummy")
                self.assertIn(key, ctx.exception.message)

    def test_bad_manifest_value_is_still_read_under_a_flag(self):
        """The manifest is the user's input even when a flag overrides
        the key: a bad value is reported, never silently skipped."""
        self.manifest("cli:\n  format: xml\n")
        with self.assertRaises(OptionError):
            self.resolve("--format", "json", "dummy")

    def test_option_error_is_a_value_error(self):
        self.assertTrue(issubclass(OptionError, ValueError))
        self.assertIsNone(OptionError("x").hint)


class ParentParser(unittest.TestCase):

    def test_parent_has_no_help_and_suppressed_defaults(self):
        parser = argparse.ArgumentParser(parents=[global_parent()])
        self.assertEqual(vars(parser.parse_args([])), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
