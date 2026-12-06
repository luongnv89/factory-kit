#!/usr/bin/env python3
"""``operator_permit`` checks the allowlisted spelling, not the presented one (#125).

The allowlist match ignores case, so the CFG02 check that follows must
be asked about the ``github_actors`` entry that matched. It used to be
asked about the presented login, which needs an exact-case match: an
allowlist spelling that differs in case from the credential's login
had every approve, reject and run retry denied ``not-authorized``.

Run:  python3 -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.approval.service import operator_permit


def effective(*actors, opt_in=True):
    return {"authorization": {"execution_opt_in": opt_in,
                              "github_actors": list(actors)}}


class OperatorPermitCase(unittest.TestCase):

    def test_an_allowlist_spelling_in_another_case_permits(self):
        eff = effective("LuongNV89")
        for login in ("luongnv89", "LUONGNV89", "LuongNV89"):
            with self.subTest(login=login):
                self.assertIsNone(operator_permit(eff, login, login))

    def test_the_verified_login_may_differ_in_case_too(self):
        self.assertIsNone(
            operator_permit(effective("LuongNV89"), "luongnv89",
                            "LUONGNV89"))

    def test_no_opt_in_is_still_not_authorized(self):
        self.assertEqual(
            operator_permit(effective("LuongNV89", opt_in=False),
                            "luongnv89", "luongnv89"),
            "not-authorized")

    def test_a_login_off_the_allowlist_is_still_forged(self):
        self.assertEqual(
            operator_permit(effective("LuongNV89"), "mallory", "mallory"),
            "forged-actor")

    def test_a_mismatched_verified_login_is_still_forged(self):
        self.assertEqual(
            operator_permit(effective("LuongNV89"), "luongnv89", "alice"),
            "forged-actor")

    def test_no_config_is_still_forged(self):
        self.assertEqual(operator_permit(None, "luongnv89", "luongnv89"),
                         "forged-actor")



class PublicationIdentityPermitCase(unittest.TestCase):
    """#144: the declared publication login never passes the operator
    rule — operator_permit keys on github_actors, which validation keeps
    it off."""

    def test_the_publication_login_is_never_an_operator(self):
        eff = effective("LuongNV89")
        eff["publication"] = {"github_login": "factory-bot",
                              "token": "env:FACTORY_KIT_PUBLICATION_TOKEN"}
        self.assertEqual(
            operator_permit(eff, "factory-bot", "factory-bot"),
            "forged-actor")
        self.assertIsNone(operator_permit(eff, "luongnv89", "luongnv89"))

if __name__ == "__main__":
    unittest.main()
