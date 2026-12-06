#!/usr/bin/env python3
"""Publication secret-reference resolution (#144).

``env:`` references resolve from the given environment; every other
approved scheme, an unset or empty variable, and anything that is not a
reference fail closed with :class:`SecretUnavailable`, whose message
names the reference and never a value.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.config.schema import SECRET_REF_SCHEMES  # noqa: E402
from factory_kit.publication.credentials import (  # noqa: E402
    SecretUnavailable, env_ref_name, resolve_secret_ref)

TOKEN = "tok-" + "x" * 20     # built here; no real-looking token is committed
REF = "env:FACTORY_KIT_PUBLICATION_TOKEN"


class ResolveSecretRefTests(unittest.TestCase):

    def test_an_env_reference_reads_the_environment(self):
        env = {"FACTORY_KIT_PUBLICATION_TOKEN": TOKEN}
        self.assertEqual(resolve_secret_ref(REF, env), TOKEN)

    def test_surrounding_whitespace_is_dropped(self):
        env = {"FACTORY_KIT_PUBLICATION_TOKEN": f" {TOKEN}\n"}
        self.assertEqual(resolve_secret_ref(REF, env), TOKEN)

    def test_an_unset_variable_fails_closed(self):
        with self.assertRaises(SecretUnavailable) as cm:
            resolve_secret_ref(REF, {})
        self.assertIn(REF, str(cm.exception))

    def test_an_empty_variable_fails_closed(self):
        for value in ("", "   "):
            with self.subTest(value=value):
                with self.assertRaises(SecretUnavailable):
                    resolve_secret_ref(
                        REF, {"FACTORY_KIT_PUBLICATION_TOKEN": value})

    def test_every_other_approved_scheme_fails_closed(self):
        env = {"factory/pub": TOKEN}
        for scheme in SECRET_REF_SCHEMES:
            if scheme == "env":
                continue
            with self.subTest(scheme=scheme):
                with self.assertRaises(SecretUnavailable) as cm:
                    resolve_secret_ref(f"{scheme}:factory/pub", env)
                self.assertIn("use an env: reference", str(cm.exception))

    def test_an_unapproved_scheme_or_non_reference_fails_closed(self):
        for ref in ("file:/etc/token", "no-scheme", "", None, 42):
            with self.subTest(ref=ref):
                with self.assertRaises(SecretUnavailable):
                    resolve_secret_ref(ref, {"x": TOKEN})

    def test_no_message_ever_carries_the_value(self):
        env = {"FACTORY_KIT_PUBLICATION_TOKEN": "   "}
        for ref in (REF, "vault:FACTORY_KIT_PUBLICATION_TOKEN",
                    "env:MISSING"):
            with self.subTest(ref=ref):
                with self.assertRaises(SecretUnavailable) as cm:
                    resolve_secret_ref(ref, dict(env, MISSING=None) if
                                       ref == "env:MISSING" else env)
                self.assertNotIn(TOKEN, str(cm.exception))

    def test_env_ref_name(self):
        self.assertEqual(env_ref_name(REF), "FACTORY_KIT_PUBLICATION_TOKEN")
        for ref in ("vault:x", "env:", None, 7, "plain"):
            with self.subTest(ref=ref):
                self.assertIsNone(env_ref_name(ref))


if __name__ == "__main__":
    unittest.main()
