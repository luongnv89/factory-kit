#!/usr/bin/env python3
"""Rejected-control evidence keeps canonical or placeholder actor refs."""

import unittest

from .test_actions import CHAT, USER, ControlFixture


class TestRejectionRefs(ControlFixture):

    def test_unsupported_action_integer_refs_persist_canonical(self):
        self._accept(25)
        msg = self._msg("detonate", issue=25)
        msg["actor"] = USER
        msg["chat"] = CHAT
        out = self.control.handle(msg)
        self.assertEqual(out["outcome"], "rejected")
        self.assertEqual(out["reason"], "unsupported-action")
        rec = self._records(out["command_id"])[0]
        self.assertEqual(rec["actor_ref"], f"telegram:{USER}")
        self.assertEqual(rec["chat_ref"], f"telegram:{CHAT}")

    def test_nonmapping_list_ref_rejects_with_placeholder(self):
        self._accept(26)
        msg = self._msg("status", issue=26)
        msg["actor"] = ["not", "a", "mapping"]
        out = self.control.handle(msg)
        self.assertEqual(out["outcome"], "rejected")
        rec = self._records(out["command_id"])[0]
        self.assertEqual(rec["actor_ref"], "-")
        self.assertEqual(rec["chat_ref"], f"telegram:{CHAT}")


if __name__ == "__main__":
    unittest.main()
