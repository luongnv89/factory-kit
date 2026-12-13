#!/usr/bin/env python3
"""Property test for the bug fixed in 87a4244 (#116).

``setup readiness`` on a changed manifest records the drift as a pending
policy. The reviewed ``setup migrate`` that authorizes that same policy
minted the new generation but left the pending marker in place, so every
later gate request was denied ``policy-changed``.

Property (``RegistrationStore.authorize_generation`` docstring): after
a reviewed migrate to the manifest whose policy is pending, the
registration carries no pending policy and the new generation is active
— whatever the policy drift was. The published commands run as real
``python3 -m factory_kit.setup`` subprocesses, as in the upgrade recipe.

Run:  python3 -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location(
    "setup_repo", ROOT / "tests" / "fixtures" / "setup_repo.py")
fx = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fx)

READY = ROOT / "tests" / "fixtures" / "readiness" / "ready.json"
OPERATOR = "property-test-operator"
REPO_ID = "R_TEST0001"
SEED = 116
CASES = 3

#: Policy-surface edits to the fixture manifest; each case applies a
#: random non-empty subset.
_EDITS = (
    ("github_actors: [testowner]",
     lambda rng: f"github_actors: [testowner, op-{rng.randint(1, 999)}]"),
    ("telegram_users: [12345]",
     lambda rng: f"telegram_users: [12345, {rng.randint(20000, 99999)}]"),
    ("telegram_chats: [-100123]",
     lambda rng: f"telegram_chats: [-100123, -100{rng.randint(200, 999)}]"),
)


class MigrateSettlesThePendingPolicy(unittest.TestCase):

    def _cli(self, *args):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [sys.executable, "-m", "factory_kit.setup", *args],
            capture_output=True, text=True, cwd=str(ROOT), env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def _row(self, registrations):
        return json.loads(registrations.read_text())[
            "registrations"][REPO_ID]

    def _check(self, candidate_text):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        repo = fx.build_repo(work / "repo")
        manifest = work / "candidate.factory-kit.yml"
        manifest.write_text(fx.manifest_text(), encoding="utf-8")
        candidate = work / "candidate-v2.factory-kit.yml"
        candidate.write_text(candidate_text, encoding="utf-8")
        state = work / "setup-state.json"
        registrations = work / "registrations.json"
        paths = ("--state", str(state), "--registrations", str(registrations))
        # Install: plan, apply, readiness.
        self._cli("plan", "--repo", str(repo), "--manifest", str(manifest),
                  "--out", str(work / "plan.json"))
        self._cli("apply", "--repo", str(repo),
                  "--plan", str(work / "plan.json"),
                  "--accepted-by", OPERATOR, *paths)
        self._cli("readiness", "--repo", str(repo),
                  "--readings", str(READY), *paths)
        # Readiness on the changed manifest records the drift as pending.
        self._cli("readiness", "--repo", str(repo),
                  "--manifest", str(candidate),
                  "--readings", str(READY), *paths)
        self.assertIn("pending_policy", self._row(registrations))
        # The reviewed upgrade to that same manifest settles it.
        self._cli("upgrade", "--repo", str(repo),
                  "--manifest", str(candidate), *paths,
                  "--out", str(work / "upgrade.json"))
        proc = self._cli("migrate", "--repo", str(repo),
                         "--plan", str(work / "upgrade.json"),
                         "--accepted-by", OPERATOR, *paths)
        self.assertEqual(json.loads(proc.stdout)["outcome"], "upgraded")
        row = self._row(registrations)
        self.assertNotIn("pending_policy", row)
        self.assertEqual(row["active_generation"], 2)

    def test_reported_case(self):
        # #116: a second operator is added, readiness runs before migrate.
        self._check(fx.manifest_text().replace(
            "github_actors: [testowner]",
            "github_actors: [testowner, second-op]"))

    def test_any_pending_policy_drift_is_settled_by_its_migrate(self):
        rng = random.Random(SEED)
        for _ in range(CASES):
            edits = rng.sample(_EDITS, rng.randint(1, len(_EDITS)))
            text = fx.manifest_text()
            for old, new in edits:
                self.assertIn(old, text)
                text = text.replace(old, new(rng))
            with self.subTest(edits=[old for old, _ in edits]):
                self._check(text)


if __name__ == "__main__":
    unittest.main()
