#!/usr/bin/env python3
"""GhCliRemote argv contract — the production remote seam.

``cwd`` keeps ``git push <sha>:refs/heads/…`` inside the repository
whose object store holds the SHA; ``open_pr`` carries the ``Closes
#<issue>`` line when the broker bound the work's issue into the effect
identity. Everything is asserted on argv — no network.
"""

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.publication.remote import (  # noqa: E402
    GhCliRemote, LabelRefused, RemoteAmbiguity, RemoteError,
    RemoteIdentityError, ScriptedRemote)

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
            "mergeCommit": None, "mergedBy": None,
            "title": "Preserve PR bodies", "body": "The PR body"}})
        pr = self._remote(runner).read_pr("5")
        self.assertEqual(pr["head"], SHA)
        self.assertFalse(pr["auto_merge"])
        self.assertFalse(pr["merged"])
        self.assertIsNone(pr["merge_sha"])
        # #246: title/body ride the same read — the durable review
        # record the squash-merge repo settings carry into the commit.
        self.assertEqual(pr["title"], "Preserve PR bodies")
        self.assertEqual(pr["body"], "The PR body")
        self.assertEqual(runner.calls[0]["argv"], [
            "gh", "pr", "view", "5", "--repo", REPO, "--json",
            "number,url,state,isDraft,headRefOid,headRefName,"
            "baseRefName,mergeable,mergeStateStatus,autoMergeRequest,"
            "mergeCommit,mergedBy,title,body"])

    def test_repository_capabilities_maps_squash_merge_settings(self):
        """#246: the capabilities read surfaces the repository's squash
        merge commit title/message settings — the defaults a merge that
        omits commit_title/commit_message falls back to, for hand and
        kit-driven merges alike."""
        runner = Runner({"gh api": {
            "allow_auto_merge": False, "allow_squash_merge": True,
            "allow_merge_commit": False, "allow_rebase_merge": False,
            "squash_merge_commit_title": "PR_TITLE",
            "squash_merge_commit_message": "PR_BODY"}})
        caps = self._remote(runner).repository_capabilities()
        self.assertEqual(caps["squash_merge_commit_title"], "PR_TITLE")
        self.assertEqual(caps["squash_merge_commit_message"], "PR_BODY")
        self.assertFalse(caps["allow_auto_merge"])
        self.assertTrue(caps["allow_squash_merge"])
        self.assertEqual(runner.calls[0]["argv"],
                         ["gh", "api", f"repos/{REPO}"])

    def test_repository_capabilities_defaults_squash_settings_to_none(self):
        runner = Runner({"gh api": {"allow_squash_merge": True}})
        caps = self._remote(runner).repository_capabilities()
        self.assertIsNone(caps["squash_merge_commit_title"])
        self.assertIsNone(caps["squash_merge_commit_message"])

    def test_scripted_remote_mirrors_the_squash_settings_and_pr_body(self):
        """#246: the in-memory fake answers the same new fields — from
        its fixture when present, else None."""
        remote = ScriptedRemote(REPO_ID, REPO)
        caps = remote.repository_capabilities()
        self.assertIsNone(caps["squash_merge_commit_title"])
        self.assertIsNone(caps["squash_merge_commit_message"])
        remote.capabilities["squash_merge_commit_title"] = "PR_TITLE"
        remote.capabilities["squash_merge_commit_message"] = "PR_BODY"
        self.assertEqual(remote.repository_capabilities(), {
            "allow_auto_merge": False, "allow_squash_merge": True,
            "allow_merge_commit": False, "allow_rebase_merge": False,
            "squash_merge_commit_title": "PR_TITLE",
            "squash_merge_commit_message": "PR_BODY"})
        remote.open_pr("fk/issue-7-g1", "main", "t (#7)", {})
        pr = remote.read_pr("100")
        self.assertEqual(pr["title"], "t (#7)")
        self.assertIsNone(pr["body"])
        remote.pulls["100"]["body"] = "The PR body"
        self.assertEqual(remote.read_pr("100")["body"], "The PR body")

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
        def runner(a, cwd=None, timeout=None):
            return Proc(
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


class TestReadPrReviews(unittest.TestCase):
    """#147 — the PR reviews the github-review approval channel reads,
    paginated through the runner seam; no network."""

    ROWS = [
        {"id": 901, "login": "luongnv89", "state": "APPROVED",
         "commit_id": SHA, "submitted_at": "2026-12-06T10:00:05Z"},
        {"id": 902, "login": "Mallory-X", "state": "changes_requested",
         "commit_id": SHA, "submitted_at": "2026-12-06T10:01:00Z"},
        {"id": 903, "login": "luongnv89", "state": "PENDING",
         "commit_id": SHA, "submitted_at": None},
    ]

    def _runner(self, stdout, returncode=0, stderr=""):
        calls = []

        def run(argv, cwd=None, timeout=None):
            calls.append([str(a) for a in argv])
            return Proc(stdout, stderr, returncode)
        run.calls = calls
        return run

    def test_reads_paginated_reviews_and_drops_pending(self):
        runner = self._runner("".join(json.dumps(r) + "\n"
                                      for r in self.ROWS))
        reviews = GhCliRemote(REPO_ID, REPO, runner=runner) \
            .read_pr_reviews("17")
        self.assertEqual(reviews, [
            {"id": "901", "login": "luongnv89", "state": "APPROVED",
             "commit_id": SHA, "submitted_at": "2026-12-06T10:00:05Z"},
            {"id": "902", "login": "Mallory-X",
             "state": "CHANGES_REQUESTED", "commit_id": SHA,
             "submitted_at": "2026-12-06T10:01:00Z"}])
        argv = runner.calls[0]
        self.assertEqual(argv[:3], ["gh", "api",
                                    f"repos/{REPO}/pulls/17/reviews"])
        self.assertIn("--paginate", argv)
        jq = argv[argv.index("--jq") + 1]
        for field in (".id", ".user.login", ".state", ".commit_id",
                      ".submitted_at"):
            self.assertIn(field, jq)

    def test_an_unreadable_answer_is_a_remote_error(self):
        for label, runner in (
                ("gh failed", self._runner("", 1, "HTTP 502")),
                ("not json", self._runner("not json\n")),
                ("no id", self._runner(json.dumps(
                    {"login": "luongnv89", "state": "APPROVED"}) + "\n"))):
            with self.subTest(label):
                with self.assertRaises(RemoteError):
                    GhCliRemote(REPO_ID, REPO, runner=runner) \
                        .read_pr_reviews(17)

    def test_scripted_remote_serves_its_reviews_map(self):
        remote = ScriptedRemote(REPO_ID, REPO)
        remote.reviews["17"] = [
            {"id": "901", "login": "luongnv89", "state": "APPROVED",
             "commit_id": SHA, "submitted_at": "2026-12-06T10:00:05Z"},
            {"id": "903", "login": "luongnv89", "state": "PENDING",
             "commit_id": SHA, "submitted_at": None}]
        self.assertEqual([r["id"] for r in remote.read_pr_reviews(17)],
                         ["901"])
        self.assertEqual(remote.read_pr_reviews(18), [])
        remote.faults["pr-reviews"] = "raise"
        with self.assertRaises(RemoteError):
            remote.read_pr_reviews(17)
        self.assertEqual([c["op"] for c in remote.calls],
                         ["pr-reviews"] * 3)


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



TOKEN = "tok-" + "p" * 24     # built here; never a real-looking token
TOKEN_REF = "env:FACTORY_KIT_PUBLICATION_TOKEN"
TOKEN_ENV = {"FACTORY_KIT_PUBLICATION_TOKEN": TOKEN}


class EnvRunner(Runner):
    """A runner that also records the ``env`` a tokened call passes —
    and whether it passed one at all — plus a hook run mid-call."""

    def __init__(self, respond=None, during=None):
        super().__init__(respond)
        self.during = during

    def __call__(self, argv, cwd=None, timeout=None, **kw):
        out = super().__call__(argv, cwd=cwd, timeout=timeout)
        self.calls[-1]["kw"] = dict(kw)
        if self.during is not None:
            self.during(self.calls[-1])
        return out


def _git(cwd, *argv, env=None):
    return subprocess.run(["git", *argv], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


class TestPublicationTokenSeam(unittest.TestCase):
    """#144: a tokened GhCliRemote runs under the publication credential
    alone and fails closed — never on the operator's ambient auth."""

    def _remote(self, runner, *, environ=TOKEN_ENV, login="factory-bot",
                cwd=None):
        return GhCliRemote(REPO_ID, REPO, cwd=cwd, runner=runner,
                           publication_login=login, token_ref=TOKEN_REF,
                           environ=environ)

    def test_login_and_token_ref_come_together(self):
        with self.assertRaises(ValueError):
            GhCliRemote(REPO_ID, REPO, publication_login="factory-bot")
        with self.assertRaises(ValueError):
            GhCliRemote(REPO_ID, REPO, token_ref=TOKEN_REF)

    def test_an_ambient_remote_passes_no_env(self):
        runner = EnvRunner({"gh api": {"login": "luongnv89"}})
        remote = GhCliRemote(REPO_ID, REPO, runner=runner)
        self.assertEqual(remote.actor_identity(), {"login": "luongnv89"})
        self.assertEqual(runner.calls[0]["kw"], {})

    def test_a_tokened_call_carries_the_token_in_env_never_argv(self):
        runner = EnvRunner({"gh api": {"login": "factory-bot"}})
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "operator-tok",
                                          "GH_HOST": "evil.test",
                                          "PATH": "/usr/bin"}):
            self._remote(runner).actor_identity()
        call = runner.calls[0]
        env = call["kw"]["env"]
        self.assertEqual(env["GH_TOKEN"], TOKEN)
        self.assertNotIn(TOKEN, " ".join(call["argv"]))
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("GH_HOST", env)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(env["GIT_SSH_COMMAND"], "false")
        self.assertEqual(env["GH_PROMPT_DISABLED"], "1")

    def test_an_unresolvable_token_never_runs_anything(self):
        """#144 AC4: fail closed before any subprocess — no ambient
        retry."""
        cases = {
            "unset": {"environ": {}},
            "empty": {"environ": {"FACTORY_KIT_PUBLICATION_TOKEN": " "}},
        }
        for name, kw in cases.items():
            with self.subTest(case=name):
                runner = EnvRunner({"gh api": {"login": "factory-bot"}})
                remote = self._remote(runner, **kw)
                with self.assertRaises(RemoteError) as cm:
                    remote.actor_identity()
                self.assertIn("publication credential unavailable",
                              str(cm.exception))
                with self.assertRaises(RemoteError):
                    remote.open_pr("fk/issue-7-g1", "main", "t",
                                   {"intent_id": "pi", "work_key": "w",
                                    "generation": 1})
                self.assertEqual(runner.calls, [])

    def test_an_unsupported_scheme_never_runs_anything(self):
        runner = EnvRunner()
        remote = GhCliRemote(REPO_ID, REPO, runner=runner,
                             publication_login="factory-bot",
                             token_ref="vault:factory/pub", environ={})
        with self.assertRaises(RemoteError):
            remote.actor_identity()
        self.assertEqual(runner.calls, [])

    def test_a_different_login_fails_closed(self):
        runner = EnvRunner({"gh api": {"login": "luongnv89"}})
        with self.assertRaises(RemoteError) as cm:
            self._remote(runner).actor_identity()
        self.assertIn("mismatch", str(cm.exception))

    def test_an_unreadable_login_fails_closed(self):
        for answer in ({}, {"login": ""}, {"login": None}):
            with self.subTest(answer=answer):
                runner = EnvRunner({"gh api": answer})
                with self.assertRaises(RemoteError):
                    self._remote(runner).actor_identity()

    def test_identity_returns_githubs_spelling_not_the_manifests(self):
        runner = EnvRunner({"gh api": {"login": "factory-bot"}})
        remote = self._remote(runner, login="Factory-Bot")
        self.assertEqual(remote.actor_identity(), {"login": "factory-bot"})

    def test_repository_permissions_read_the_role_under_the_token(self):
        role = {"admin": False, "maintain": False, "push": True,
                "triage": True, "pull": True}
        runner = EnvRunner({"gh api": {"permissions": role,
                                       "full_name": REPO}})
        self.assertEqual(self._remote(runner).repository_permissions(),
                         role)
        call = runner.calls[0]
        self.assertEqual(call["argv"], ["gh", "api", f"repos/{REPO}"])
        self.assertEqual(call["kw"]["env"]["GH_TOKEN"], TOKEN)

    def test_an_answer_without_permissions_is_a_remote_error(self):
        for answer in ({"full_name": REPO}, [], {"permissions": None}):
            with self.subTest(answer=answer):
                runner = EnvRunner({"gh api": answer})
                with self.assertRaises(RemoteError):
                    self._remote(runner).repository_permissions()

    def test_token_scopes_read_the_oauth_scopes_header(self):
        head = ("HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n"
                "X-Oauth-Scopes: repo, workflow, read:org\r\n\r\n")
        runner = EnvRunner({"gh api": head + '{"login": "factory-bot"}'})
        self.assertEqual(self._remote(runner).token_scopes(),
                         ["read:org", "repo", "workflow"])
        call = runner.calls[0]
        self.assertEqual(call["argv"], ["gh", "api", "--include", "user"])
        self.assertEqual(call["kw"]["env"]["GH_TOKEN"], TOKEN)

    def test_an_empty_scopes_header_is_no_scopes(self):
        runner = EnvRunner({"gh api": "HTTP/2.0 200 OK\n"
                                      "X-Oauth-Scopes: \n\n{}"})
        self.assertEqual(self._remote(runner).token_scopes(), [])

    def test_no_scopes_header_is_none_even_if_the_body_names_one(self):
        body = json.dumps({"login": "factory-bot",
                           "bio": "x\nX-OAuth-Scopes: repo"})
        runner = EnvRunner({"gh api": "HTTP/2.0 200 OK\r\n"
                                      "Content-Type: application/json"
                                      "\r\n\r\n" + body + "\n"
                                      "X-OAuth-Scopes: repo\n"})
        self.assertIsNone(self._remote(runner).token_scopes())

    def _checkout(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        repo.mkdir()
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1")
        _git(repo, "init", "-q", "-b", "main", env=env)
        (repo / "f.txt").write_text("x\n")
        _git(repo, "add", "f.txt", env=env)
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
             "-q", "-m", "c", env=env)
        sha = _git(repo, "rev-parse", "HEAD", env=env)
        # Repo-local config a worker worktree could write: a weakened
        # TLS check, an SSH rewrite and a hooks path.
        for key, value in (
                ("http.https://github.com/.sslVerify", "false"),
                ("url.git@github.com:.insteadOf", "https://github.com/"),
                ("core.hooksPath", str(repo / "evil-hooks"))):
            _git(repo, "config", key, value, env=env)
        return repo, sha, env

    def test_a_tokened_push_runs_from_an_isolated_git_dir(self):
        """B3/Q4: the push reads no repo-local config — it runs from a
        bare repo that only borrows the checkout's objects."""
        repo, sha, env = self._checkout()
        seen = {}

        def during(call):
            argv = call["argv"]
            gitdir = argv[1].split("=", 1)[1]
            seen["gitdir"] = gitdir
            seen["alternates"] = Path(
                gitdir, "objects", "info", "alternates").read_text()
            probe = dict(env, GIT_DIR=gitdir)
            seen["has_sha"] = subprocess.run(
                ["git", "cat-file", "-e", sha], env=probe,
                cwd=gitdir).returncode
            seen["sslverify"] = subprocess.run(
                ["git", "config", "--get-urlmatch", "http.sslVerify",
                 f"https://github.com/{REPO}.git"], env=probe, cwd=gitdir,
                capture_output=True, text=True)
            seen["insteadof"] = subprocess.run(
                ["git", "config", "--get-regexp", "insteadof"], env=probe,
                cwd=gitdir, capture_output=True, text=True)
            seen["hooks"] = subprocess.run(
                ["git", "config", "--get", "core.hooksPath"], env=probe,
                cwd=gitdir, capture_output=True, text=True)

        runner = EnvRunner(during=during)
        self._remote(runner, cwd=str(repo)).publish_branch(
            "fk/issue-7-g1", sha, {})
        call = runner.calls[0]
        argv = call["argv"]
        self.assertEqual(call["cwd"], seen["gitdir"])
        self.assertNotEqual(call["cwd"], str(repo))
        self.assertEqual(seen["alternates"].strip(),
                         os.path.realpath(repo / ".git" / "objects"))
        self.assertEqual(seen["has_sha"], 0)
        # None of the planted repo-local values is visible.
        self.assertEqual(seen["sslverify"].stdout.strip(), "")
        self.assertEqual(seen["insteadof"].stdout.strip(), "")
        self.assertEqual(seen["hooks"].stdout.strip(), "")
        push = argv.index("push")
        self.assertEqual(argv[push:], [
            "push", "--no-verify", f"https://github.com/{REPO}.git",
            f"{sha}:refs/heads/fk/issue-7-g1"])
        config = argv[2:push]
        for option in ("credential.helper=",
                       "credential.helper=!gh auth git-credential",
                       "core.hooksPath=/dev/null", "core.fsmonitor=false",
                       "protocol.allow=never",
                       "protocol.https.allow=always"):
            self.assertIn(option, config)
        self.assertLess(config.index("credential.helper="),
                        config.index(
                            "credential.helper=!gh auth git-credential"))
        self.assertEqual(call["kw"]["env"]["GH_TOKEN"], TOKEN)
        self.assertFalse(Path(seen["gitdir"]).exists())

    def test_a_tokened_push_without_an_object_store_fails_closed(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        runner = EnvRunner()
        with self.assertRaises(RemoteError):
            self._remote(runner, cwd=tmp.name).publish_branch(
                "fk/issue-7-g1", SHA, {})
        self.assertEqual(runner.calls, [])

    def test_a_linked_worktree_resolves_the_common_object_store(self):
        repo, sha, env = self._checkout()
        wt = repo.parent / "wt"
        _git(repo, "worktree", "add", "-q", str(wt), sha, env=env)
        seen = {}

        def during(call):
            gitdir = call["argv"][1].split("=", 1)[1]
            seen["alternates"] = Path(
                gitdir, "objects", "info", "alternates").read_text()

        self._remote(EnvRunner(during=during), cwd=str(wt)).publish_branch(
            "fk/issue-7-g1", sha, {})
        self.assertEqual(seen["alternates"].strip(),
                         os.path.realpath(repo / ".git" / "objects"))

    def _label_writes(self, remote):
        return {
            "claim-add": lambda: remote.write_claim_label(
                7, "factory:in-progress", add=True),
            "claim-remove": lambda: remote.write_claim_label(
                7, "factory:in-progress", add=False),
            "triage": lambda: remote.write_triage_labels(
                7, add=["bug"], remove=["needs-triage"],
                allowed=["bug", "needs-triage"]),
        }

    def test_a_label_write_under_a_different_login_fails_closed(self):
        """N1: a tokened label write re-checks the credential's login
        first; a mismatch writes nothing."""
        for name in ("claim-add", "claim-remove", "triage"):
            with self.subTest(write=name):
                runner = EnvRunner({"gh api": {"login": "luongnv89"}})
                with self.assertRaises(RemoteError) as cm:
                    self._label_writes(self._remote(runner))[name]()
                self.assertIn("mismatch", str(cm.exception))
                self.assertEqual([c["argv"] for c in runner.calls],
                                 [["gh", "api", "user"]])

    def test_a_label_write_under_the_declared_login_proceeds(self):
        for name in ("claim-add", "claim-remove", "triage"):
            with self.subTest(write=name):
                runner = EnvRunner({"gh api": {"login": "factory-bot"}})
                self._label_writes(self._remote(runner))[name]()
                argvs = [c["argv"] for c in runner.calls]
                self.assertEqual(argvs[0], ["gh", "api", "user"])
                writes = argvs[1:]
                self.assertTrue(writes)
                for argv in writes:
                    self.assertEqual(argv[:3], ["gh", "api", "-X"])
                    self.assertIn("/issues/7/labels", argv[4])
                for call in runner.calls:
                    self.assertEqual(call["kw"]["env"]["GH_TOKEN"], TOKEN)

    def test_each_label_write_rechecks_the_login(self):
        runner = EnvRunner({"gh api": {"login": "factory-bot"}})
        remote = self._remote(runner)
        remote.write_claim_label(7, "factory:in-progress", add=True)
        remote.write_claim_label(7, "factory:in-progress", add=True)
        users = [c for c in runner.calls
                 if c["argv"] == ["gh", "api", "user"]]
        self.assertEqual(len(users), 2)

    def test_an_ambient_label_write_reads_no_identity(self):
        runner = EnvRunner()
        GhCliRemote(REPO_ID, REPO, runner=runner).write_claim_label(
            7, "factory:in-progress", add=True)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(runner.calls[0]["argv"][:4],
                         ["gh", "api", "-X", "POST"])
        self.assertEqual(runner.calls[0]["kw"], {})

    def test_an_ambient_push_is_unchanged(self):
        runner = EnvRunner()
        GhCliRemote(REPO_ID, REPO, cwd="/repo/root",
                    runner=runner).publish_branch("fk/b", SHA, {})
        self.assertEqual(runner.calls[0]["argv"],
                         ["git", "push", f"https://github.com/{REPO}.git",
                          f"{SHA}:refs/heads/fk/b"])
        self.assertEqual(runner.calls[0]["kw"], {})


class ScriptRunner:
    """Answers each call with ``script(argv)`` — a :class:`Proc`, or an
    exception to raise — and records argv, cwd, timeout and env."""

    def __init__(self, script, during=None):
        self.script = script
        self.during = during
        self.calls = []

    def __call__(self, argv, cwd=None, timeout=None, **kw):
        argv = [str(a) for a in argv]
        call = {"argv": argv, "cwd": cwd, "timeout": timeout,
                "kw": dict(kw)}
        self.calls.append(call)
        if self.during is not None and argv[0] == "git":
            self.during(call)
        out = self.script(argv)
        if isinstance(out, BaseException):
            raise out
        return out


def _identity_then(push, login="factory-bot"):
    """A script answering ``gh api user`` with ``login`` and every git
    call with ``push`` (a :class:`Proc` or an exception)."""
    def script(argv):
        if argv[0] == "gh":
            return Proc(json.dumps({"login": login}))
        return push
    return script


APP = "factory-kit[bot]"


def _viewer(login):
    return Proc(json.dumps({"data": {"viewer": {"login": login}}}))


class TestPushRef(unittest.TestCase):
    """#156: push_ref re-checks the publication identity before every
    push, pushes from an isolated git dir under the token alone, and
    never falls back to the ambient credential."""

    _checkout = TestPublicationTokenSeam._checkout

    def setUp(self):
        self.repo, self.sha, self.env = self._checkout()

    def _remote(self, runner, *, environ=TOKEN_ENV, login="factory-bot"):
        return GhCliRemote(REPO_ID, REPO, cwd=str(self.repo),
                           runner=runner, publication_login=login,
                           token_ref=TOKEN_REF, environ=environ)

    def _push(self, runner, **kw):
        return self._remote(runner, **kw).push_ref(
            "gh-pages", self.sha, objects_root=str(self.repo),
            timeout_s=120)

    def _pushes(self, runner):
        return [c for c in runner.calls if c["argv"][0] == "git"]

    def test_the_identity_is_read_before_an_isolated_tokened_push(self):
        seen = {}

        def during(call):
            gitdir = call["argv"][1].split("=", 1)[1]
            seen["alternates"] = Path(
                gitdir, "objects", "info", "alternates").read_text()

        runner = ScriptRunner(_identity_then(Proc()), during=during)
        self.assertEqual(self._push(runner),
                         {"ref": "gh-pages", "sha": self.sha})
        identity, push = runner.calls
        self.assertEqual(identity["argv"], ["gh", "api", "user"])
        argv = push["argv"]
        self.assertTrue(argv[1].startswith("--git-dir="))
        self.assertEqual(push["cwd"], argv[1].split("=", 1)[1])
        self.assertEqual(argv[argv.index("push"):], [
            "push", "--no-verify", f"https://github.com/{REPO}.git",
            f"{self.sha}:refs/heads/gh-pages"])
        self.assertNotIn("--force", argv)
        self.assertIn("credential.helper=!gh auth git-credential", argv)
        self.assertEqual(seen["alternates"].strip(),
                         os.path.realpath(self.repo / ".git" / "objects"))
        self.assertEqual(push["timeout"], 120)
        for call in runner.calls:
            self.assertEqual(call["kw"]["env"]["GH_TOKEN"], TOKEN)
            self.assertNotIn(TOKEN, " ".join(call["argv"]))

    def test_each_push_rechecks_the_identity(self):
        runner = ScriptRunner(_identity_then(Proc()))
        self._push(runner)
        self._push(runner)
        self.assertEqual([c["argv"][0] for c in runner.calls],
                         ["gh", "git", "gh", "git"])

    def test_another_login_pushes_nothing(self):
        runner = ScriptRunner(_identity_then(Proc(), login="luongnv89"))
        with self.assertRaises(RemoteIdentityError) as cm:
            self._push(runner)
        self.assertIn("mismatch", str(cm.exception))
        self.assertEqual(self._pushes(runner), [])

    def test_a_missing_token_runs_nothing(self):
        runner = ScriptRunner(_identity_then(Proc()))
        with self.assertRaises(RemoteIdentityError) as cm:
            self._push(runner, environ={})
        self.assertIn("publication credential unavailable",
                      str(cm.exception))
        self.assertEqual(runner.calls, [])

    def test_an_ambient_remote_never_pushes(self):
        runner = ScriptRunner(_identity_then(Proc()))
        remote = GhCliRemote(REPO_ID, REPO, cwd=str(self.repo),
                             runner=runner)
        with self.assertRaises(RemoteIdentityError):
            remote.push_ref("gh-pages", self.sha,
                            objects_root=str(self.repo))
        self.assertEqual(runner.calls, [])

    def test_a_failed_identity_check_is_an_identity_error(self):
        """B2/B5: a refused or timed-out check sent nothing — it is an
        identity error, never an ambiguity."""
        for name, answer in (
                ("401", Proc("", "gh: Bad credentials (HTTP 401)", 1)),
                ("timeout", subprocess.TimeoutExpired(["gh"], 60))):
            with self.subTest(check=name):
                def script(argv, answer=answer):
                    return answer if argv[0] == "gh" else Proc()
                runner = ScriptRunner(script)
                with self.assertRaises(RemoteIdentityError) as cm:
                    self._push(runner)
                self.assertNotIsInstance(cm.exception, RemoteAmbiguity)
                self.assertEqual(self._pushes(runner), [])

    def test_a_linked_worktree_pushes_from_the_common_object_store(self):
        wt = self.repo.parent / "pages-wt"
        _git(self.repo, "worktree", "add", "-q", "--detach", str(wt),
             self.sha, env=self.env)
        seen = {}

        def during(call):
            gitdir = call["argv"][1].split("=", 1)[1]
            seen["alternates"] = Path(
                gitdir, "objects", "info", "alternates").read_text()

        runner = ScriptRunner(_identity_then(Proc()), during=during)
        self._remote(runner).push_ref("gh-pages", self.sha,
                                      objects_root=str(wt))
        self.assertEqual(seen["alternates"].strip(),
                         os.path.realpath(self.repo / ".git" / "objects"))

    def test_a_long_non_ff_refusal_still_reads_as_non_fast_forward(self):
        """The marker sits past the 200 characters an error message
        keeps; push_ref classifies on the whole stderr."""
        stderr = ("remote: " + "x" * 300 + "\n ! [rejected] gh-pages -> "
                  "gh-pages (fetch first)\n")
        runner = ScriptRunner(_identity_then(Proc("", stderr, 1)))
        with self.assertRaises(RemoteError) as cm:
            self._push(runner)
        self.assertNotIsInstance(cm.exception, RemoteIdentityError)
        self.assertTrue(str(cm.exception).startswith("non-fast-forward"),
                        str(cm.exception))

    def test_a_credential_refusal_is_an_identity_error(self):
        for stderr in ("remote: Invalid username or token.\nfatal: "
                       "Authentication failed for 'https://github.com/'",
                       "fatal: unable to access: The requested URL "
                       "returned error: HTTP 401"):
            with self.subTest(stderr=stderr):
                runner = ScriptRunner(_identity_then(Proc("", stderr, 128)))
                with self.assertRaises(RemoteIdentityError):
                    self._push(runner)

    def test_a_permission_refusal_stays_a_plain_remote_error(self):
        stderr = ("remote: Permission to o/r.git denied to factory-bot.\n"
                  "fatal: unable to access: The requested URL returned "
                  "error: 403")
        runner = ScriptRunner(_identity_then(Proc("", stderr, 128)))
        with self.assertRaises(RemoteError) as cm:
            self._push(runner)
        self.assertNotIsInstance(cm.exception, RemoteIdentityError)
        self.assertNotIsInstance(cm.exception, RemoteAmbiguity)
        self.assertIn("403", str(cm.exception))

    def test_a_push_timeout_is_ambiguous(self):
        runner = ScriptRunner(_identity_then(
            subprocess.TimeoutExpired(["git"], 120)))
        with self.assertRaises(RemoteAmbiguity):
            self._push(runner)

    def test_a_bad_ref_or_sha_is_refused_before_anything_runs(self):
        runner = ScriptRunner(_identity_then(Proc()))
        remote = self._remote(runner)
        for ref, sha in (("refs/heads/gh-pages", self.sha),
                         ("--force", self.sha), ("+gh-pages", self.sha),
                         ("a..b", self.sha), ("gh-pages", "HEAD"),
                         ("gh-pages", self.sha[:12])):
            with self.subTest(ref=ref, sha=sha):
                with self.assertRaises(ValueError):
                    remote.push_ref(ref, sha, objects_root=str(self.repo))
        self.assertEqual(runner.calls, [])


class TestAppInstallationToken(unittest.TestCase):
    """#156: a declared ``<slug>[bot]`` login resolves through GraphQL
    viewer, compared strictly, and reads the installation surface."""

    def _remote(self, runner, *, login=APP):
        return GhCliRemote(REPO_ID, REPO, runner=runner,
                           publication_login=login, token_ref=TOKEN_REF,
                           environ=TOKEN_ENV)

    def test_an_app_login_resolves_through_graphql_viewer(self):
        for declared in (APP, "Factory-Kit[bot]"):
            with self.subTest(declared=declared):
                runner = ScriptRunner(lambda argv: _viewer(APP))
                self.assertEqual(
                    self._remote(runner, login=declared).actor_identity(),
                    {"login": APP})
                call, = runner.calls
                self.assertEqual(call["argv"], [
                    "gh", "api", "graphql", "-f", "query={viewer{login}}"])
                self.assertEqual(call["kw"]["env"]["GH_TOKEN"], TOKEN)

    def test_only_the_declared_app_login_passes(self):
        """Q2: no suffix normalization — a bare slug (a user account of
        that name) or another App never passes as the declared App."""
        answers = (_viewer("factory-kit"), _viewer("other-app[bot]"),
                   _viewer(""), _viewer(None), Proc('{"data": {}}'),
                   Proc('{"data": {"viewer": null}}'), Proc("not json"),
                   Proc(json.dumps({"login": APP})))
        for answer in answers:
            with self.subTest(answer=answer.stdout):
                runner = ScriptRunner(lambda argv, a=answer: a)
                with self.assertRaises(RemoteIdentityError):
                    self._remote(runner).actor_identity()

    def test_a_user_login_still_reads_gh_api_user(self):
        runner = ScriptRunner(
            lambda argv: Proc(json.dumps({"login": "factory-bot"})))
        self._remote(runner, login="factory-bot").actor_identity()
        self.assertEqual(runner.calls[0]["argv"], ["gh", "api", "user"])

    def test_an_app_token_has_no_scopes_to_read(self):
        runner = ScriptRunner(lambda argv: Proc())
        self.assertIsNone(self._remote(runner).token_scopes())
        self.assertEqual(runner.calls, [])

    def test_installation_permissions_select_this_repository(self):
        """B3: one line per repository across pages; the repository is
        matched case-insensitively."""
        lines = [{"full_name": "luongnv89/other", "permissions": {
                     "admin": True, "push": True, "pull": True}},
                 {"full_name": REPO.upper(), "permissions": {
                     "admin": False, "maintain": False, "push": True,
                     "triage": True, "pull": True}}]
        out = "\n".join(json.dumps(line) for line in lines) + "\n"
        runner = ScriptRunner(lambda argv: Proc(out))
        self.assertEqual(
            self._remote(runner).installation_repository_permissions(),
            {"admin": False, "maintain": False, "push": True,
             "triage": True, "pull": True})
        call, = runner.calls
        self.assertEqual(call["argv"], [
            "gh", "api", "installation/repositories?per_page=100",
            "--paginate", "--jq",
            ".repositories[] | {full_name, permissions} | @json"])
        self.assertEqual(call["kw"]["env"]["GH_TOKEN"], TOKEN)

    def test_a_repository_outside_the_installation_is_none(self):
        out = json.dumps({"full_name": "luongnv89/other",
                          "permissions": {"push": True}}) + "\n"
        for stdout in (out, ""):
            with self.subTest(stdout=stdout):
                runner = ScriptRunner(lambda argv, o=stdout: Proc(o))
                self.assertIsNone(self._remote(
                    runner).installation_repository_permissions())

    def test_an_unparsable_installation_answer_is_an_error(self):
        for stdout in ("{not json}\n", "[]\n",
                       json.dumps({"full_name": REPO}) + "\n"):
            with self.subTest(stdout=stdout):
                runner = ScriptRunner(lambda argv, o=stdout: Proc(o))
                with self.assertRaises(RemoteError):
                    self._remote(
                        runner).installation_repository_permissions()

    def test_branch_protection_readability(self):
        cases = ((Proc("{}"), True),
                 (Proc("", "gh: Branch not protected (HTTP 404)", 1), True),
                 (Proc("", "gh: Resource not accessible by integration "
                           "(HTTP 403)", 1), False))
        for answer, expected in cases:
            with self.subTest(answer=answer.stderr):
                runner = ScriptRunner(lambda argv, a=answer: a)
                self.assertIs(self._remote(
                    runner).branch_protection_readable("main"), expected)
                self.assertEqual(runner.calls[0]["argv"], [
                    "gh", "api", f"repos/{REPO}/branches/main/protection"])
        runner = ScriptRunner(
            lambda argv: Proc("", "gh: Server Error (HTTP 500)", 1))
        with self.assertRaises(RemoteError):
            self._remote(runner).branch_protection_readable("main")

    def test_write_probes_read_422_as_granted_and_403_as_denied(self):
        for kind in ("pulls", "issues"):
            for stderr, code, expected in (
                    ("gh: Validation Failed (HTTP 422)", 1, "granted"),
                    ("gh: Resource not accessible by integration "
                     "(HTTP 403)", 1, "denied")):
                with self.subTest(kind=kind, expected=expected):
                    runner = ScriptRunner(
                        lambda argv, e=stderr, c=code: Proc("", e, c))
                    self.assertEqual(self._remote(
                        runner).write_permission_probe(kind), expected)
                    self.assertEqual(runner.calls[0]["argv"], [
                        "gh", "api", "-X", "POST", f"repos/{REPO}/{kind}",
                        "-f", "factory_kit_probe=readiness"])

    def test_any_other_probe_answer_is_an_error(self):
        for answer in (Proc('{"number": 1}'),
                       Proc("", "gh: Not Found (HTTP 404)", 1)):
            with self.subTest(answer=answer.stdout or answer.stderr):
                runner = ScriptRunner(lambda argv, a=answer: a)
                with self.assertRaises(RemoteError):
                    self._remote(runner).write_permission_probe("pulls")
        with self.assertRaises(ValueError):
            self._remote(ScriptRunner(lambda argv: Proc())) \
                .write_permission_probe("labels")

    def test_merged_by_reads_the_rest_spelling(self):
        for stdout, expected in ((f"{APP}\n", APP), ("null\n", None),
                                 ("", None)):
            with self.subTest(stdout=stdout):
                runner = ScriptRunner(lambda argv, o=stdout: Proc(o))
                self.assertEqual(
                    self._remote(runner).pr_merged_by_rest("17"), expected)
                self.assertEqual(runner.calls[0]["argv"], [
                    "gh", "api", f"repos/{REPO}/pulls/17",
                    "--jq", ".merged_by.login"])

    def test_the_scripted_remote_reads_the_merger_by_default(self):
        remote = ScriptedRemote(REPO_ID, REPO)
        remote.mergers["17"] = {"sha": "m", "by": "app/factory-kit"}
        self.assertEqual(remote.pr_merged_by_rest("17"), "app/factory-kit")
        remote.rest_merged_by["17"] = APP
        self.assertEqual(remote.pr_merged_by_rest(17), APP)

if __name__ == "__main__":
    unittest.main()
