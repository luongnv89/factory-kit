#!/usr/bin/env python3
"""Property test for the bug fixed in 5d8bbca (#119).

``run retry`` failed open: when the credential's login could not be
read any ``--actor`` passed, and a readable login was never checked
against ``authorization.github_actors``, so an outsider could mint a new
execution generation.

Property (``ExecutionLane.operator_retry`` docstring, docs/recipes/
operations.md): the retry is authorized exactly when the presented login
(``--actor``, else the verified one) is well-formed, equals the
credential's verified login ignoring case, and is on the manifest's
operator allowlist. Every other combination exits 1, is ``denied``, and
mints no generation. The model below restates that rule; the real CLI
runs over a temp state dir with only the GitHub remote patched.

Run:  python3 -m unittest discover -s tests -v
"""

import contextlib
import io
import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.config import registration, schema  # noqa: E402
from factory_kit.durable.store import IntakeStore, work_key_for  # noqa: E402
from factory_kit.run import cli as run_cli  # noqa: E402

from tests.execution.test_lane import READINGS, READY, VERSIONS  # noqa: E402
from tests.run.test_gate_cli import gated_none_manifest  # noqa: E402

SEED = 119
CASES = 40
ISSUE = 42
OUTSIDERS = ("mallory", "eve-9")
UNREADABLE = object()


def _recase(rng, login):
    return "".join(rng.choice((ch.lower(), ch.upper())) for ch in login)


class RetryNeverFailsOpen(unittest.TestCase):

    def _world(self):
        """A registered repo with one parked work row for the issue."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "repo"
        repo.mkdir()
        gated_none_manifest(repo / ".factory-kit.yml")
        state = root / "state"
        state.mkdir()
        eff = schema.load_manifest_file(repo / ".factory-kit.yml")
        repo_id = eff["identity"]["repo_id"]
        regs = registration.RegistrationStore(state / "registrations.json")
        regs.register(eff, readiness=READY, supported_versions=VERSIONS)
        authority = regs.get(repo_id)["authority_key"]
        store = IntakeStore(state / "intake.db")
        store.insert_work(
            work_key_for(authority, ISSUE, 1), authority, repo_id, ISSUE, 1,
            "t-42", "parked", "fp-1", "rev-1", "{}",
            schema.effective_digest(eff), schema.policy_digest(eff))
        store.close()
        return repo, state, eff, repo_id

    def _retry(self, repo, state, repo_id, *, actor, verified):
        remote = mock.Mock()
        remote.repository_identity.return_value = {
            "repo_id": repo_id, "full_name": "o/r"}
        if verified is UNREADABLE:
            remote.actor_identity.side_effect = run_cli.RemoteError(
                "gh auth status failed")
        else:
            remote.actor_identity.return_value = {"login": verified}
        argv = ["--state-dir", str(state), "retry", "--repo", str(repo),
                "--issue", str(ISSUE)]
        if actor is not None:
            argv += ["--actor", actor]
        out = io.StringIO()
        with mock.patch.object(run_cli, "GhCliRemote", return_value=remote), \
                mock.patch.object(run_cli, "_preflight_readings",
                                  return_value=READINGS), \
                contextlib.redirect_stdout(out):
            code = run_cli.main(argv)
        return code, json.loads(out.getvalue())

    def _generation(self, state, repo_id):
        regs = registration.RegistrationStore(state / "registrations.json")
        return regs.get(repo_id)["active_generation"]

    def _check(self, actor, verified):
        repo, state, eff, repo_id = self._world()
        allowlist = {str(a).lower()
                     for a in eff["authorization"]["github_actors"]}
        readable = None if verified is UNREADABLE else verified
        login = actor or readable
        permitted = (login is not None and readable is not None
                     and login.lower() == readable.lower()
                     and login.lower() in allowlist)
        code, out = self._retry(repo, state, repo_id, actor=actor,
                                verified=verified)
        generation = self._generation(state, repo_id)
        if permitted:
            self.assertEqual(code, 0, out)
            self.assertNotEqual(out["outcome"], "denied", out)
            self.assertEqual(generation, 2)
        else:
            self.assertEqual(code, 1, out)
            self.assertEqual(out["outcome"], "denied", out)
            self.assertIn(out["reason"],
                          ("no-actor", "forged-actor", "not-authorized"))
            self.assertEqual(generation, 1)

    def test_reported_case(self):
        # #119: the identity cannot be read; any --actor used to pass.
        for actor in ("luongnv89", "mallory"):
            with self.subTest(actor=actor):
                self._check(actor, UNREADABLE)
        # ... and a readable outsider was never checked against the
        # allowlist.
        self._check(None, "mallory")

    def test_retry_is_authorized_only_for_a_verified_operator(self):
        rng = random.Random(SEED)
        operators = list(schema.load_manifest_file(
            ROOT / "docs" / "examples" / "reference.factory-kit.yml")[
                "authorization"]["github_actors"])
        people = operators + list(OUTSIDERS)
        for _ in range(CASES):
            verified = rng.choice(people + [UNREADABLE])
            if verified is not UNREADABLE and rng.random() < 0.3:
                verified = _recase(rng, verified)
            actor = rng.choice(people + [None, None])
            if actor is not None and rng.random() < 0.3:
                actor = _recase(rng, actor)
            shown = "unreadable" if verified is UNREADABLE else verified
            with self.subTest(actor=actor, verified=shown):
                self._check(actor, verified)


if __name__ == "__main__":
    unittest.main()
