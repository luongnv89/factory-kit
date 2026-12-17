#!/usr/bin/env python3
"""Checkout-owned factory-kit state storage (issue #211).

Everything here is disposable: real git checkouts, worktrees and clones
under one temporary root, with HOME, HERMES_HOME and XDG_STATE_HOME
isolated from the host. The resolver itself never migrates or deletes
state, so the tests compare ownership and bytes rather than mocked moves.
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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.cli import main as cli_main  # noqa: E402
from factory_kit.cli import options as cli_options  # noqa: E402
from factory_kit.config import flow_extends, paths  # noqa: E402
from factory_kit.durable.store import IntakeStore, IntakeStoreError  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402
from factory_kit.setup import cli as setup_cli  # noqa: E402
from factory_kit.publication.remote import ScriptedRemote  # noqa: E402

from tests.fixtures import setup_repo as fx  # noqa: E402

FLOW_REPO = "testowner/factory-flows"
FLOW_PATH = "flows/default.flow.yml"
REVISION = "3c4d5e6f7a" * 4
BASE = b"""flow:
  stages:
    implement:
      role: implementation
      skill: issue-resolver
  gates:
    security-areas:
      paths: ["src/auth/**"]
      before: merge
      require: [testowner]
"""


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True)


def init_repo(root, *, commit=True):
    root = Path(root)
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)],
                   check=True)
    if commit:
        _git(root, "config", "user.email", "operator@example.test")
        _git(root, "config", "user.name", "Operator")
        (root / "file.txt").write_text("payload\n", encoding="utf-8")
        _git(root, "add", "file.txt")
        _git(root, "commit", "-qm", "initial")
    return root


def extends_manifest():
    return fx.manifest_text().replace("factory_kit: 1", "factory_kit: 2") + (
        "flow:\n"
        "  extends:\n"
        f"    source: \"{FLOW_REPO}:{FLOW_PATH}\"\n"
        f"    revision: \"{REVISION}\"\n"
        f"    digest: \"{flow_extends.digest_of(BASE)}\"\n")


class CheckoutCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.hermes = self.tmp / "hermes-home"
        self.xdg = self.tmp / "xdg"
        for directory in (self.home, self.xdg):
            directory.mkdir()
        self.env = {"PATH": os.environ.get("PATH", os.defpath),
                    "HOME": str(self.home),
                    "HERMES_HOME": str(self.hermes),
                    "XDG_STATE_HOME": str(self.xdg)}
        patch = mock.patch.object(paths, "HERMES_HOME", self.hermes)
        patch.start()
        self.addCleanup(patch.stop)

    def resolve(self, repo, profile="default", *, initialize=False, env=None):
        return paths.checkout_state(repo, profile, initialize=initialize,
                                    env=env or self.env)

    def legacy(self, profile="default"):
        return paths.profile_state_dir(profile)

    def bindings(self, repo):
        return sorted((Path(repo) / ".git").glob(".factory-kit-state-*.json"))

    def xdg_payloads(self):
        root = self.xdg / "factory-kit"
        if not root.exists():
            return []
        return [p for p in root.rglob("*") if p.is_file()]


class Resolution(CheckoutCase):

    def test_a_new_git_checkout_previews_without_writing_then_binds(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        preview = self.resolve(repo)
        self.assertEqual(preview.kind, "preview")
        self.assertIn("unbound-", preview.path.name)
        self.assertEqual(self.xdg_payloads(), [])
        self.assertEqual(self.bindings(repo), [])

        owned = self.resolve(repo, initialize=True)
        self.assertEqual(owned.kind, "checkout")
        self.assertNotEqual(owned.path, preview.path)
        self.assertTrue(owned.path.is_dir())
        self.assertEqual(len(self.bindings(repo)), 1)
        self.assertEqual(self.resolve(repo), owned)

    def test_a_worktree_shares_and_a_renamed_checkout_retains_state(self):
        repo = init_repo(self.tmp / "repo")
        owned = self.resolve(repo, initialize=True)
        worktree = self.tmp / "worktree"
        _git(repo, "worktree", "add", "-q", "-b", "wt", str(worktree))
        self.assertEqual(self.resolve(worktree), owned)

        moved = self.tmp / "moved"
        repo.rename(moved)
        self.assertEqual(self.resolve(moved), owned)

    def test_a_clone_gets_independent_state(self):
        source = init_repo(self.tmp / "source")
        first = self.resolve(source, initialize=True)
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(source), str(clone)],
                       check=True)
        second = self.resolve(clone, initialize=True)
        self.assertEqual(second.kind, "checkout")
        self.assertNotEqual(first.path, second.path)
        self.assertNotEqual(self.bindings(source), self.bindings(clone))

    def test_non_git_stays_legacy_and_an_empty_legacy_dir_is_no_evidence(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.legacy().mkdir(parents=True)
        got = self.resolve(plain, initialize=True)
        self.assertEqual(got, (self.legacy(), "legacy"))
        self.assertFalse((self.xdg / "factory-kit").exists())

    def test_broken_git_metadata_refuses_instead_of_falling_back(self):
        repo = self.tmp / "broken"
        repo.mkdir()
        (repo / ".git").write_text("gitdir: /missing/nowhere\n",
                                   encoding="utf-8")
        with self.assertRaises(paths.StateError) as caught:
            self.resolve(repo)
        self.assertIn("broken git metadata", str(caught.exception))

    def test_legacy_evidence_is_reused_in_place_without_a_binding(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        legacy = self.legacy()
        legacy.mkdir(parents=True)
        (legacy / "registrations.json").write_text(
            '{"version": 1, "registrations": {}}\n', encoding="utf-8")
        got = self.resolve(repo, initialize=True)
        self.assertEqual(got, (legacy, "legacy"))
        self.assertEqual(self.bindings(repo), [])
        self.assertFalse((self.xdg / "factory-kit").exists())

    def test_dual_ownership_fails_closed(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        self.resolve(repo, initialize=True)
        legacy = self.legacy()
        legacy.mkdir(parents=True)
        (legacy / "intake.db").write_bytes(b"legacy")
        with self.assertRaises(paths.StateError) as caught:
            self.resolve(repo)
        self.assertIn("ambiguous checkout state", str(caught.exception))

    def test_corrupt_or_symlinked_bindings_refuse(self):
        for corrupt in (True, False):
            with self.subTest(corrupt=corrupt):
                repo = init_repo(self.tmp / ("repo-json" if corrupt
                                             else "repo-link"), commit=False)
                self.resolve(repo, initialize=True)
                marker = self.bindings(repo)[0]
                if corrupt:
                    marker.write_text("not json\n", encoding="utf-8")
                else:
                    target = marker.read_text(encoding="utf-8")
                    marker.unlink()
                    (self.tmp / "binding-copy").write_text(target,
                                                           encoding="utf-8")
                    marker.symlink_to(self.tmp / "binding-copy")
                with self.assertRaises(paths.StateError):
                    self.resolve(repo)

    def test_a_changed_xdg_root_refuses_the_existing_binding(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        self.resolve(repo, initialize=True)
        other = dict(self.env, XDG_STATE_HOME=str(self.tmp / "other-xdg"))
        with self.assertRaises(paths.StateError) as caught:
            self.resolve(repo, env=other)
        self.assertIn("not the configured root", str(caught.exception))

    def test_a_writer_refuses_durable_preview_evidence_without_binding(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        preview = self.resolve(repo)
        preview.path.mkdir(parents=True)
        (preview.path / "intake.db").write_bytes(b"not ours to adopt")
        with self.assertRaises(paths.StateError) as caught:
            self.resolve(repo, initialize=True)
        self.assertIn("durable state", str(caught.exception))
        self.assertEqual(self.bindings(repo), [])

    def test_a_bound_state_symlink_or_file_refuses(self):
        for symlink in (True, False):
            with self.subTest(symlink=symlink):
                repo = init_repo(self.tmp / ("repo-link" if symlink
                                             else "repo-file"), commit=False)
                owned = self.resolve(repo, initialize=True)
                owned.path.rmdir()
                if symlink:
                    owned.path.symlink_to(self.tmp / "elsewhere")
                else:
                    owned.path.write_text("not a directory", encoding="utf-8")
                with self.assertRaises(paths.StateError):
                    self.resolve(repo)

    def test_interrupted_initialization_recreates_the_bound_directory(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        owned = self.resolve(repo, initialize=True)
        owned.path.rmdir()
        observed = self.resolve(repo)
        self.assertEqual(observed, owned)
        self.assertFalse(owned.path.exists())
        repaired = self.resolve(repo, initialize=True)
        self.assertEqual(repaired, owned)
        self.assertTrue(owned.path.is_dir())

    def test_concurrent_publication_converges_on_one_path(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        with ThreadPoolExecutor(max_workers=8) as pool:
            states = list(pool.map(
                lambda _: self.resolve(repo, initialize=True), range(8)))
        self.assertEqual(set(states), {states[0]})
        self.assertEqual(states[0].kind, "checkout")
        ids = [p for p in states[0].path.parent.iterdir() if p.is_dir()]
        self.assertEqual(ids, [states[0].path])

    def test_unified_resolution_marks_checkout_state_without_writing(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        parser = cli_main.build_parser()
        args = parser.parse_args(["--repo", str(repo), "setup", "plan"])
        opts = cli_options.resolve(args, env=self.env)
        self.assertEqual(opts.sources["state_dir"], "checkout")
        self.assertIn("unbound-", opts.state_dir)
        self.assertEqual(self.xdg_payloads(), [])
        self.assertEqual(self.bindings(repo), [])

        explicit = parser.parse_args(["--repo", str(repo), "--state-dir",
                                      str(self.tmp / "chosen"), "setup",
                                      "plan"])
        opts = cli_options.resolve(explicit, env=self.env)
        self.assertEqual((opts.state_dir, opts.sources["state_dir"]),
                         (str(self.tmp / "chosen"), "flag"))

        broken = self.tmp / "broken-explicit-files"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: /missing/nowhere\n",
                                     encoding="utf-8")
        files = parser.parse_args([
            "--repo", str(broken), "setup", "apply", "--plan", "plan.json",
            "--accepted-by", "operator", "--state", "explicit/state.json",
            "--registrations", "explicit/registrations.json"])
        opts = cli_options.resolve(files, env=self.env, cwd=self.tmp)
        self.assertEqual((opts.state_dir, opts.sources["state_dir"]),
                         (str(self.tmp / "explicit"), "flag"))

    def test_explicit_state_wins_over_broken_ownership(self):
        repo = self.tmp / "broken"
        repo.mkdir()
        (repo / ".git").write_text("gitdir: /missing/nowhere\n",
                                   encoding="utf-8")
        explicit = str(self.tmp / "explicit")
        args = argparse.Namespace(repo=str(repo), profile="default",
                                  state_dir=explicit)
        self.assertEqual(run_cli._state_dir(args), explicit)
        self.assertEqual(setup_cli._state_dir(args), explicit)


    def test_run_lock_claims_independent_state_once_and_pins_build_dir(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        args = argparse.Namespace(repo=str(repo), profile="default",
                                  state_dir=None)
        with mock.patch.dict(os.environ, self.env, clear=True):
            fd = run_cli._locked(args, None)
        try:
            owned = self.resolve(repo)
            self.assertEqual(owned.kind, "checkout")
            self.assertEqual(args.state_dir, str(owned.path))
            self.assertEqual(args.state_dir_source, "checkout-claimed")
            self.assertTrue((owned.path / "run.lock").is_file())
        finally:
            os.close(fd)


class LegacyLocks(CheckoutCase):
    """Default and named legacy profile stores keep their database and
    lock in place, including contention."""

    def test_default_and_named_legacy_locks_are_in_place_and_exclusive(self):
        repo = init_repo(self.tmp / "repo", commit=False)
        for profile in ("default", "ops"):
            with self.subTest(profile=profile):
                legacy = self.legacy(profile)
                legacy.mkdir(parents=True)
                db = IntakeStore(legacy / "intake.db")
                db.close()
                args = argparse.Namespace(repo=str(repo), profile=profile,
                                          state_dir=None)
                self.assertEqual(setup_cli._state_dir(args), str(legacy))
                setup_cli._claim_checkout_state(args)
                self.assertEqual(args.state_dir, str(legacy))
                self.assertEqual(args.state_dir_source, "legacy-claimed")
                fd = run_cli._locked(args, None)
                try:
                    self.assertEqual(args.state_dir, str(legacy))
                    self.assertEqual(args.state_dir_source, "legacy-claimed")
                    self.assertTrue((legacy / "run.lock").is_file())
                    with self.assertRaises(run_cli.Refusal) as caught:
                        run_cli._locked(args, None)
                    self.assertEqual(caught.exception.reason,
                                     "driver-already-running")
                finally:
                    os.close(fd)
                self.assertTrue((legacy / "intake.db").is_file())
                self.assertEqual(self.bindings(repo), [])


class Observation(CheckoutCase):


    def test_readonly_intake_store_refuses_a_directory_or_unreadable_path(self):
        with self.assertRaises(IntakeStoreError):
            IntakeStore(self.tmp, readonly=True)
        invalid = self.tmp / "invalid.db"
        invalid.write_bytes(b"not sqlite")
        with self.assertRaises(IntakeStoreError):
            IntakeStore(invalid, readonly=True)
        parent = self.tmp / "no-access"
        parent.mkdir()
        store_path = parent / "intake.db"
        store_path.write_bytes(b"db")
        parent.chmod(0)
        try:
            with self.assertRaises(IntakeStoreError):
                IntakeStore(store_path, readonly=True)
        finally:
            parent.chmod(0o700)

    def test_readonly_intake_store_handles_missing_and_never_writes(self):
        missing = self.tmp / "missing" / "intake.db"
        store = IntakeStore(missing, readonly=True)
        self.assertEqual(store.counts(), {
            "work": 0, "deliveries": 0, "events": 0,
            "active_attempts": 0})
        store.close()
        self.assertFalse(missing.exists())

        real = self.tmp / "real.db"
        writer = IntakeStore(real)
        writer.close()
        before = real.read_bytes()
        reader = IntakeStore(real, readonly=True)
        reader.close()
        self.assertEqual(real.read_bytes(), before)

    def test_setup_plan_reads_a_flow_base_through_memory_without_writes(self):
        repo = fx.build_repo(self.tmp / "repo")
        manifest = self.tmp / "candidate.yml"
        manifest.write_text(extends_manifest(), encoding="utf-8")
        remote = ScriptedRemote("R_TEST0001", "testowner/testrepo")
        remote.files[(FLOW_REPO, FLOW_PATH, REVISION)] = BASE
        plan = self.tmp / "plan.json"
        env = dict(os.environ, **self.env)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(setup_cli, "GhCliRemote",
                                  side_effect=lambda *a, **kw: remote):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = setup_cli.main([
                    "plan", "--repo", str(repo), "--manifest", str(manifest),
                    "--out", str(plan)])
        self.assertEqual(code, 0, err.getvalue())
        self.assertTrue(json.loads(plan.read_text())["appliable"])
        self.assertEqual(len(remote.calls), 1)
        self.assertEqual(self.xdg_payloads(), [])
        self.assertEqual(self.bindings(repo), [])
        self.assertFalse(self.hermes.exists())


class SetupApply(CheckoutCase):

    def factorykit(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = cli_main.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_plan_apply_claims_fresh_independent_state_and_preserves_it(self):
        repo = fx.build_repo(self.tmp / "repo")
        manifest = self.tmp / "candidate.yml"
        manifest.write_text(fx.manifest_text(), encoding="utf-8")
        plan = self.tmp / "plan.json"
        env = dict(os.environ, **self.env)
        with mock.patch.dict(os.environ, env, clear=True):
            code, _, err = self.factorykit(
                "--repo", str(repo), "setup", "plan", "--manifest",
                str(manifest), "--out", str(plan))
            self.assertEqual(code, 0, err)
            self.assertEqual(self.xdg_payloads(), [])
            self.assertEqual(self.bindings(repo), [])

            code, _, err = self.factorykit(
                "--repo", str(repo), "setup", "apply", "--plan", str(plan),
                "--accepted-by", "operator-1")
            self.assertEqual(code, 0, err)

        owned = self.resolve(repo)
        self.assertEqual(owned.kind, "checkout")
        self.assertTrue((owned.path / "setup-state.json").is_file())
        self.assertTrue((owned.path / "registrations.json").is_file())
        self.assertFalse(self.hermes.exists())

        # A non-destructive ownership rollback never deletes the store:
        # removing the binding leaves every byte behind for an explicit
        # --state-dir or operator-chosen recovery, and a later claim is a
        # fresh identity rather than a silent migration.
        sentinel = owned.path / "operator-notes.txt"
        sentinel.write_text("keep me\n", encoding="utf-8")
        marker = self.bindings(repo)[0]
        rolled_back = marker.with_suffix(".rolled-back")
        marker.rename(rolled_back)
        self.assertEqual(self.resolve(repo).kind, "preview")
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me\n")
        replacement = self.resolve(repo, initialize=True)
        self.assertNotEqual(replacement.path, owned.path)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me\n")


    def test_apply_caches_the_reviewed_flow_base_in_fresh_state(self):
        repo = fx.build_repo(self.tmp / "repo")
        manifest = self.tmp / "candidate.yml"
        manifest.write_text(extends_manifest(), encoding="utf-8")
        remote = ScriptedRemote("R_TEST0001", "testowner/testrepo")
        remote.files[(FLOW_REPO, FLOW_PATH, REVISION)] = BASE
        plan = self.tmp / "plan.json"
        env = dict(os.environ, **self.env)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(setup_cli, "GhCliRemote",
                                  side_effect=lambda *a, **kw: remote):
            code, _, err = self.factorykit(
                "--repo", str(repo), "setup", "plan", "--manifest",
                str(manifest), "--out", str(plan))
            self.assertEqual(code, 0, err)
            self.assertEqual(self.xdg_payloads(), [])
            code, _, err = self.factorykit(
                "--repo", str(repo), "setup", "apply", "--plan", str(plan),
                "--accepted-by", "operator-1")
            self.assertEqual(code, 0, err)
        owned = self.resolve(repo)
        cached = flow_extends.cache_reader(owned.path)(FLOW_REPO + ":" +
                                                       FLOW_PATH, REVISION)
        self.assertEqual(cached, BASE)
        self.assertEqual(len(remote.calls), 2)

    def test_an_invalid_plan_does_not_claim_checkout_state(self):
        repo = fx.build_repo(self.tmp / "repo")
        manifest = self.tmp / "candidate.yml"
        manifest.write_text(fx.manifest_text(), encoding="utf-8")
        plan = self.tmp / "plan.json"
        env = dict(os.environ, **self.env)
        with mock.patch.dict(os.environ, env, clear=True):
            code, _, err = self.factorykit(
                "--repo", str(repo), "setup", "plan", "--manifest",
                str(manifest), "--out", str(plan))
            self.assertEqual(code, 0, err)
            payload = json.loads(plan.read_text(encoding="utf-8"))
            payload["plan_digest"] = "0" * 64
            plan.write_text(json.dumps(payload), encoding="utf-8")
            code, _, err = self.factorykit(
                "--repo", str(repo), "setup", "apply", "--plan", str(plan),
                "--accepted-by", "operator-1")
            self.assertEqual(code, 1)
        self.assertEqual(self.xdg_payloads(), [])
        self.assertEqual(self.bindings(repo), [])

    def test_explicit_setup_files_win_without_claiming_a_binding(self):
        repo = fx.build_repo(self.tmp / "repo")
        manifest = self.tmp / "candidate.yml"
        manifest.write_text(fx.manifest_text(), encoding="utf-8")
        plan = self.tmp / "plan.json"
        state = self.tmp / "explicit" / "setup-state.json"
        registrations = self.tmp / "explicit" / "registrations.json"
        env = dict(os.environ, **self.env)
        with mock.patch.dict(os.environ, env, clear=True):
            code, _, err = self.factorykit(
                "--repo", str(repo), "setup", "plan", "--manifest",
                str(manifest), "--out", str(plan))
            self.assertEqual(code, 0, err)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = setup_cli.main([
                    "apply", "--repo", str(repo), "--plan", str(plan),
                    "--accepted-by", "operator-1",
                    "--state", str(state),
                    "--registrations", str(registrations)])
            self.assertEqual(code, 0, err.getvalue())
        self.assertTrue(state.is_file())
        self.assertTrue(registrations.is_file())
        self.assertEqual(self.bindings(repo), [])
        self.assertEqual(self.xdg_payloads(), [])


if __name__ == "__main__":
    unittest.main()
