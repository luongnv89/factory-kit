#!/usr/bin/env python3
"""Property test for the bug fixed in b32f2f3 (#125).

``operator_permit`` matched the presented login against
``authorization.github_actors`` ignoring case, then asked the exact-case
``schema.is_execution_authorized`` about the *presented* spelling, so an
allowlisted operator typing their login in another case was refused
``not-authorized``. The fix asks about the allowlisted spelling.

Property (the function's docstring): the verdict depends on the login
only up to letter case — an allowlisted login whose case differs from the
allowlist, or from the credential's verified login, is permitted exactly
like its allowlisted spelling.

Run:  python3 -m unittest discover -s tests -v
"""

import random
import string
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.approval.service import operator_permit  # noqa: E402

SEED = 125
CASES = 300
_ALPHABET = string.ascii_letters + string.digits


def _login(rng):
    """A GitHub-shaped login with at least one letter."""
    body = "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 12)))
    return rng.choice(string.ascii_letters) + body


def _recase(rng, login):
    return "".join(rng.choice((ch.lower(), ch.upper())) for ch in login)


def _effective(actors):
    return {"authorization": {"execution_opt_in": True,
                              "github_actors": list(actors)}}


def _allowlist(rng):
    """1-5 logins, distinct ignoring case."""
    actors = {}
    while len(actors) < rng.randint(1, 5):
        login = _login(rng)
        actors.setdefault(login.lower(), login)
    return list(actors.values())


class OperatorPermitIgnoresCase(unittest.TestCase):

    def test_reported_case(self):
        # The #125 reproduction: the allowlist and the login differ in case.
        effective = _effective(["LuongNV89"])
        self.assertIsNone(
            operator_permit(effective, "luongnv89", "luongnv89"))
        self.assertIsNone(
            operator_permit(effective, "LUONGNV89", "LuongNV89"))

    def test_allowlisted_login_is_permitted_in_any_case(self):
        rng = random.Random(SEED)
        for _ in range(CASES):
            actors = _allowlist(rng)
            effective = _effective(actors)
            listed = rng.choice(actors)
            presented = _recase(rng, listed)
            verified = _recase(rng, listed)
            with self.subTest(actors=actors, presented=presented,
                              verified=verified):
                self.assertIsNone(
                    operator_permit(effective, presented, verified))

    def test_verdict_is_invariant_under_recasing(self):
        rng = random.Random(SEED + 1)
        for _ in range(CASES):
            actors = _allowlist(rng)
            effective = _effective(actors)
            # Half the logins are on the allowlist, half are strangers.
            login = rng.choice(actors) if rng.random() < 0.5 else _login(rng)
            verified = login if rng.random() < 0.7 else _login(rng)
            want = operator_permit(effective, login, verified)
            got = operator_permit(effective, _recase(rng, login),
                                  _recase(rng, verified))
            with self.subTest(actors=actors, login=login,
                              verified=verified):
                self.assertEqual(got, want)

    def test_denials_keep_their_reasons(self):
        rng = random.Random(SEED + 2)
        for _ in range(CASES):
            actors = _allowlist(rng)
            effective = _effective(actors)
            listed = rng.choice(actors)
            stranger = _login(rng)
            if stranger.lower() in {a.lower() for a in actors}:
                continue
            with self.subTest(actors=actors, stranger=stranger):
                # Off the allowlist, even when the credential agrees.
                self.assertEqual(
                    operator_permit(effective, stranger, stranger),
                    "forged-actor")
                # On the allowlist, but not the credential's login.
                self.assertEqual(
                    operator_permit(effective, _recase(rng, listed),
                                    stranger),
                    "forged-actor")
                # No verified login at all.
                self.assertEqual(
                    operator_permit(effective, _recase(rng, listed), None),
                    "forged-actor")


if __name__ == "__main__":
    unittest.main()
