#!/usr/bin/env python3
"""GhCliRemote argv contract — the production remote seam.

``cwd`` keeps ``git push <sha>:refs/heads/…`` inside the repository
whose object store holds the SHA; ``open_pr`` carries the ``Closes
#<issue>`` line when the broker bound the work's issue into the effect
identity. Everything is asserted on argv — no network.
"""

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.publication.remote import (  # noqa: E402
    GhCliRemote, LabelRefused, RemoteAmbiguity, RemoteError, ScriptedRemote)

REPO = "luongnv89/factory-kit-website"
REPO_ID = "R_kgDOx"
SHA = "a" * 40


class Proc:
    def __init__(self, stdout="", stderr="", returncode=0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


class Runner:
    def __init__(self, respond=None):
        self.calls = []
        self.respond = respond or {}

    def __call__(self, argv, cwd=None, timeout=None):
        argv = [str(a) for a in argv]
        self.calls.append({"argv": argv, "cwd": cwd})
        key = " ".join(argv[:2])
        out = self.respond.get(key, self.respond.get(argv[1], "{}"))
        return Proc(out if isinstance(out, str) else json.dumps(out))


class TestGhCliRemote(unittest.TestCase):

    def _remote(self, runner=None, cwd=None):
        return GhCliRemote(REPO_ID, REPO, cwd=cwd,
                           runner=runner or Runner())

    def test_push_uses_configured_cwd_and_https_remote(self):
        runner = Runner()
        remote = self._remote(runner, cwd="/repo/root")
        remote.publish_branch("fk/issue-7-g1", SHA, {})
        call = runner.calls[0]
        self.assertEqual(call["cwd"], "/repo/root")
        argv = call["argv"]
        self.assertEqual(argv[:2], ["git", "push"])
        self.assertEqual(
            argv[2], f"https://github.com/{REPO}.git")
        self.assertEqual(argv[3],
                         f"{SHA}:refs/heads/fk/issue-7-g1")

    def test_open_pr_body_closes_issue(self):
        runner = Runner()
        runner.respond["gh pr"] = \
            "https://github.test/o/r/pull/17\n"
        remote = self._remote(runner)
        out = remote.open_pr("fk/issue-7-g1", "main", "t (#7)",
                             {"intent_id": "pi-1", "work_key": "w",
                              "authority_key": "a", "generation": 1,
                              "actor_ref": "github:x", "issue": 7})
        self.assertEqual(out["number"], "17")
        argv = runner.calls[0]["argv"]
        body = argv[argv.index("--body") + 1]
        self.assertIn("Closes #7", body)
        self.assertIn("pi-1", body)
        self.assertEqual(argv[argv.index("--repo") + 1], REPO)
        self.assertEqual(argv[argv.index("--head") + 1],
                         "fk/issue-7-g1")
        self.assertEqual(argv[argv.index("--base") + 1], "main")

    def test_open_pr_without_issue_omits_closes(self):
        runner = Runner()
        runner.respond["gh pr"] = \
            "https://github.test/o/r/pull/18\n"
        remote = self._remote(runner)
        remote.open_pr("b", "main", "t",
                       {"intent_id": "pi-2", "work_key": "w",
                        "authority_key": "a", "generation": 1,
                        "actor_ref": "github:x"})
        argv = runner.calls[0]["argv"]
        body = argv[argv.index("--body") + 1]
        self.assertNotIn("Closes #", body)

    def test_read_pr_maps_merge_guard_fields(self):
        runner = Runner({"gh pr": {
            "number": 5, "url": "u", "state": "OPEN",
            "isDraft": False, "headRefOid": SHA,
            "headRefName": "b", "baseRefName": "main",
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
            "autoMergeRequest": None,
            "mergeCommit": None, "mergedBy": None}})
        pr = self._remote(runner).read_pr("5")
        self.assertEqual(pr["head"], SHA)
        self.assertFalse(pr["auto_merge"])
        self.assertFalse(pr["merged"])
        self.assertIsNone(pr["merge_sha"])

    def test_actor_identity(self):
        runner = Runner({"gh api": {"login": "luongnv89"}})
        self.assertEqual(self._remote(runner).actor_identity()
                         ["login"], "luongnv89")

    def test_nonzero_exit_is_remote_error(self):
        runner = Runner()
        runner.respond["gh repo"] = Proc("", "gh: not found", 1)
        remote = GhCliRemote(REPO_ID, REPO,
                             runner=lambda a, cwd=None, timeout=None:
                             Proc("", "denied", 1))
        with self.assertRaises(RemoteError):
            remote.repository_identity()

    def test_retry_after_parsed_from_stderr(self):
        runner = lambda a, cwd=None, timeout=None: Proc(
            "", "API rate limit — retry after 42 seconds", 1)
        remote = GhCliRemote(REPO_ID, REPO, runner=runner)
        try:
            remote.repository_identity()
        except RemoteError as exc:
            self.assertEqual(exc.retry_after, 42.0)
        else:
            self.fail("expected RemoteError")


class TestReadFileAt(unittest.TestCase):
    """#91 — a base flow is read at a pinned commit of an explicitly
    named repository through the runner seam; no network."""

    SOURCE_REPO = "luongnv89/factory-flows"
    PATH = "flows/idd default.flow.yml"
    DATA = "flow:\n  gates: {}  # café\n".encode("utf-8")

    def _answer(self, **kw):
        body = {"type": "file", "encoding": "base64",
                "content": base64.encodebytes(self.DATA).decode("ascii")}
        body.update(kw)
        return Runner({"gh api": body})

    def test_reads_the_named_repo_at_the_revision_and_decodes(self):
        runner = self._answer()
        remote = GhCliRemote(REPO_ID, REPO, cwd="/repo/root",
                             runner=runner)
        self.assertEqual(remote.read_file_at(self.SOURCE_REPO, self.PATH,
                                             SHA), self.DATA)
        self.assertEqual(runner.calls[0]["argv"], [
            "gh", "api",
            f"repos/{self.SOURCE_REPO}/contents/flows/"
            f"idd%20default.flow.yml?ref={SHA}"])

    def test_an_answer_that_is_not_a_base64_file_is_a_remote_error(self):
        for label, kw in (("directory", {"type": "dir"}),
                          ("too large to inline", {"encoding": "none"}),
                          ("no content", {"content": None}),
                          ("bad base64", {"content": "a"})):
            with self.subTest(label):
                remote = GhCliRemote(REPO_ID, REPO,
                                     runner=self._answer(**kw))
                with self.assertRaises(RemoteError):
                    remote.read_file_at(self.SOURCE_REPO, self.PATH, SHA)

    def test_a_missing_file_is_a_remote_error(self):
        remote = GhCliRemote(REPO_ID, REPO,
                             runner=lambda a, cwd=None, timeout=None:
                             Proc("", "HTTP 404: Not Found", 1))
        with self.assertRaises(RemoteError):
            remote.read_file_at(self.SOURCE_REPO, self.PATH, SHA)

    def test_scripted_remote_serves_its_files_map(self):
        remote = ScriptedRemote(REPO_ID, REPO)
        remote.files[(self.SOURCE_REPO, self.PATH, SHA)] = self.DATA
        self.assertEqual(remote.read_file_at(self.SOURCE_REPO, self.PATH,
                                             SHA), self.DATA)
        with self.assertRaises(RemoteError):
            remote.read_file_at(self.SOURCE_REPO, self.PATH, "b" * 40)
        self.assertEqual([c["op"] for c in remote.calls],
                         ["file-read", "file-read"])


MARKER = "<!-- factory-kit:triage v1 -->"
BODY = MARKER + "\n### factory-kit triage\n"


class GhApiRunner:
    """Routes ``gh api`` calls by method and path (#103)."""

    def __init__(self, comments=(), login="factory-bot", created=None,
                 fail=None):
        self.calls = []
        self.comments = list(comments)
        self.login = login
        self.created = created if created is not None else {"id": 777}
        self.fail = fail or {}

    def __call__(self, argv, cwd=None, timeout=None):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        method = argv[argv.index("-X") + 1] if "-X" in argv else "GET"
        path = argv[4] if argv[2] == "-X" else argv[2]
        if (method, path.rsplit("/", 1)[-1]) in self.fail:
            stderr = self.fail[(method, path.rsplit("/", 1)[-1])]
            return Proc("", stderr, 1)
        if path == "user":
            return Proc(json.dumps({"login": self.login}))
        if method == "GET" and path.endswith("/comments"):
            return Proc("".join(json.dumps(c) + "\n"
                                for c in self.comments))
        if method == "POST" and path.endswith("/comments"):
            return Proc(json.dumps(self.created))
        return Proc("{}")


class TestIssueWrites(unittest.TestCase):
    """#103 — the comment upsert and the triage label write."""

    def _remote(self, runner):
        return GhCliRemote(REPO_ID, REPO, runner=runner)

    def test_creates_when_no_own_marked_comment(self):
        runner = GhApiRunner(comments=[
            {"id": 1, "author": "mallory", "body": BODY},
            {"id": 2, "author": "factory-bot", "body": "hi\n" + MARKER}])
        out = self._remote(runner).upsert_issue_comment(7, MARKER, BODY)
        self.assertEqual(out, {"id": "777", "outcome": "created"})
        listing = runner.calls[1]
        self.assertEqual(listing[:3], ["gh", "api",
                                       f"repos/{REPO}/issues/7/comments"])
        self.assertIn("--paginate", listing)
        post = runner.calls[-1]
        self.assertEqual(post[:5], ["gh", "api", "-X", "POST",
                                    f"repos/{REPO}/issues/7/comments"])
        self.assertEqual(post[post.index("-f") + 1], f"body={BODY}")
        self.assertNotIn("-F", post)

    def test_edits_own_comment_in_place(self):
        runner = GhApiRunner(comments=[
            {"id": 41, "author": "factory-bot", "body": MARKER + "\nold"}])
        out = self._remote(runner).upsert_issue_comment(
            7, MARKER, BODY, comment_id="41")
        self.assertEqual(out, {"id": "41", "outcome": "updated"})
        patch = runner.calls[-1]
        self.assertEqual(patch[:5], ["gh", "api", "-X", "PATCH",
                                     f"repos/{REPO}/issues/comments/41"])
        self.assertEqual(patch[patch.index("-f") + 1], f"body={BODY}")

    def test_unchanged_body_sends_no_write(self):
        runner = GhApiRunner(comments=[
            {"id": 41, "author": "factory-bot", "body": BODY}])
        out = self._remote(runner).upsert_issue_comment(7, MARKER, BODY)
        self.assertEqual(out["outcome"], "unchanged")
        self.assertFalse(any("-X" in c for c in runner.calls))

    def test_create_without_id_is_ambiguous(self):
        runner = GhApiRunner(created={})
        with self.assertRaises(RemoteAmbiguity):
            self._remote(runner).upsert_issue_comment(7, MARKER, BODY)

    def test_marker_and_body_are_checked(self):
        remote = self._remote(GhApiRunner())
        with self.assertRaises(ValueError):
            remote.upsert_issue_comment(7, "not a marker", BODY)
        with self.assertRaises(ValueError):
            remote.upsert_issue_comment(7, MARKER, "no marker line")

    def test_label_write_argv(self):
        runner = GhApiRunner()
        allowed = ["triage:agent-ready", "triage:needs info"]
        self._remote(runner).write_triage_labels(
            7, add=["triage:agent-ready"], remove=["triage:needs info"],
            allowed=allowed)
        add, remove = runner.calls
        self.assertEqual(add, ["gh", "api", "-X", "POST",
                               f"repos/{REPO}/issues/7/labels", "-f",
                               "labels[]=triage:agent-ready"])
        self.assertEqual(remove, ["gh", "api", "-X", "DELETE",
                                  f"repos/{REPO}/issues/7/labels/"
                                  "triage%3Aneeds%20info"])

    def test_removing_an_absent_label_is_not_an_error(self):
        runner = GhApiRunner(fail={("DELETE", "triage%3Aneeds-info"):
                                   "HTTP 404: Label does not exist"})
        self._remote(runner).write_triage_labels(
            7, remove=["triage:needs-info"],
            allowed=["triage:needs-info"])

    def test_label_write_refuses_opt_in_before_any_call(self):
        runner = GhApiRunner()
        for kw in ({"add": ["factory-kit"]}, {"remove": ["Factory-Kit"]},
                   {"add": ["triage:other"]}):
            with self.assertRaises(LabelRefused):
                self._remote(runner).write_triage_labels(
                    7, allowed=["factory-kit", "triage:agent-ready"], **kw)
        self.assertEqual(runner.calls, [])


class TestClaimLabelPort(unittest.TestCase):
    """#83 — the claim label read and write the broker sends."""

    def _remote(self, runner):
        return GhCliRemote(REPO_ID, REPO, runner=runner)

    def test_read_issue_labels_argv_and_names(self):
        runner = Runner({"gh issue": {"labels": [
            {"name": "factory-kit"}, {"name": "agent:working"}]}})
        labels = self._remote(runner).read_issue_labels(7)
        self.assertEqual(labels, ["factory-kit", "agent:working"])
        self.assertEqual(runner.calls[0]["argv"],
                         ["gh", "issue", "view", "7", "--repo", REPO,
                          "--json", "labels"])

    def test_unreadable_labels_raise_never_read_as_none(self):
        for answer in ("not json", {}, {"labels": "agent:working"},
                       {"labels": [{"id": 1}]}):
            with self.subTest(answer=answer):
                with self.assertRaises(RemoteError):
                    self._remote(Runner({"gh issue": answer})) \
                        .read_issue_labels(7)

    def test_claim_label_write_argv(self):
        runner = GhApiRunner()
        remote = self._remote(runner)
        remote.write_claim_label(7, "agent:working", add=True)
        remote.write_claim_label(7, "agent:working", add=False)
        add, remove = runner.calls
        self.assertEqual(add, ["gh", "api", "-X", "POST",
                               f"repos/{REPO}/issues/7/labels", "-f",
                               "labels[]=agent:working"])
        self.assertEqual(remove, ["gh", "api", "-X", "DELETE",
                                  f"repos/{REPO}/issues/7/labels/"
                                  "agent%3Aworking"])

    def test_removing_an_absent_claim_label_is_not_an_error(self):
        runner = GhApiRunner(fail={("DELETE", "agent%3Aworking"):
                                   "HTTP 404: Label does not exist"})
        self._remote(runner).write_claim_label(7, "agent:working",
                                               add=False)

    def test_claim_write_refuses_the_opt_in_label(self):
        for remote in (self._remote(GhApiRunner()),
                       ScriptedRemote(REPO_ID, REPO)):
            with self.subTest(remote=type(remote).__name__):
                with self.assertRaises(LabelRefused):
                    remote.write_claim_label(7, "Factory-Kit", add=False)

    def test_scripted_labels_are_one_state(self):
        remote = ScriptedRemote(REPO_ID, REPO)
        remote.issue_labels[7] = ["factory-kit"]
        remote.write_claim_label(7, "agent:working", add=True)
        remote.write_claim_label(7, "agent:working", add=True)
        self.assertEqual(remote.read_issue_labels(7),
                         ["factory-kit", "agent:working"])
        remote.write_claim_label(7, "Agent:Working", add=False)
        self.assertEqual(remote.read_issue_labels(7), ["factory-kit"])


if __name__ == "__main__":
    unittest.main()
