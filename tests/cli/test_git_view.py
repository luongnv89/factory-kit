#!/usr/bin/env python3
"""The dashboard git snapshot against disposable local repositories.

Every fixture is initialized without a remote. The probes must describe
unborn, staged, clean, dirty, conflicted, binary, detached and linked
worktree states; redact and control-escape repository-controlled text;
leave refs and the index untouched; and fail section-by-section rather
than consulting the working directory, a network or inherited ``GIT_*``
overrides.
"""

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

from factory_kit.cli import git_view  # noqa: E402

CANARY = "ghp_abcdefghijklmnopqrstuv"


def git(repo, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(repo), *args], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=check, timeout=10)


class RepoCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.init_repo()

    def init_repo(self):
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Test User")

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit_all(self, subject):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", subject)

    def commit_one(self, name="file.txt", text="one\n",
                   subject="initial"):
        self.write(name, text)
        self.commit_all(subject)

    def git_state(self):
        head = git(self.repo, "rev-parse", "HEAD",
                   check=False).stdout.strip()
        index = self.repo / ".git" / "index"
        refs = []
        refs_root = self.repo / ".git" / "refs"
        if refs_root.exists():
            refs = sorted((str(path.relative_to(refs_root)),
                           path.read_bytes())
                          for path in refs_root.rglob("*") if path.is_file())
        packed = self.repo / ".git" / "packed-refs"
        return {
            "head": head,
            "index": index.read_bytes() if index.exists() else None,
            "refs": refs,
            "packed": packed.read_bytes() if packed.exists() else None,
        }


class SnapshotStates(RepoCase):

    def test_unborn_repo_is_known_empty_not_unavailable(self):
        snap = git_view.snapshot(str(self.repo))
        self.assertEqual(snap["version"], 1)
        self.assertEqual(snap["head"], {"branch": "main", "sha": None})
        self.assertEqual(snap["commits"], [])
        self.assertEqual(snap["changes"], [])
        self.assertEqual(snap["diff"],
                         {"added": 0, "deleted": 0, "binary": 0})
        self.assertEqual(len(snap["worktrees"]), 1)
        worktree = snap["worktrees"][0]
        self.assertEqual(worktree["name"], self.repo.name)
        self.assertEqual(worktree["branch"], "main")
        self.assertIsNone(worktree["sha"])
        self.assertTrue(worktree["current"])

    def test_staged_file_in_an_unborn_repo_is_index_scoped(self):
        self.write("staged.txt", "one\ntwo\n")
        git(self.repo, "add", "staged.txt")
        snap = git_view.snapshot(str(self.repo))
        self.assertEqual(snap["head"]["sha"], None)
        self.assertEqual(snap["commits"], [])
        self.assertEqual(snap["changes"],
                         [{"status": "A.", "path": "staged.txt"}])
        self.assertEqual(snap["diff"],
                         {"added": 2, "deleted": 0, "binary": 0})

    def test_clean_commit_has_zero_diff_and_newest_subject(self):
        self.commit_one()
        before = self.git_state()
        snap = git_view.snapshot(str(self.repo))
        self.assertEqual(self.git_state(), before)
        self.assertEqual(snap["head"]["branch"], "main")
        self.assertEqual(snap["head"]["sha"], snap["commits"][0]["sha"])
        self.assertEqual(snap["commits"],
                         [{"sha": snap["head"]["sha"], "subject": "initial"}])
        self.assertEqual(snap["changes"], [])
        self.assertEqual(snap["diff"],
                         {"added": 0, "deleted": 0, "binary": 0})

    def test_dirty_odd_markup_secret_and_invalid_utf8_paths_are_safe(self):
        self.commit_one("tracked.txt", "one\n",
                        f"initial <script> {CANARY}")
        self.write("tracked.txt", "one\ntwo\n")
        odd = f"odd <script> {CANARY}\nline.txt"
        self.write(odd, "new\n")
        fd = os.open(os.fsencode(self.repo) + b"/bad\xff.txt",
                     os.O_CREAT | os.O_WRONLY)
        os.close(fd)

        snap = git_view.snapshot(str(self.repo))
        encoded = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn(CANARY, encoded)
        self.assertIn("[redacted]", encoded)
        self.assertNotIn("\nline.txt", encoded)
        self.assertIn("\\nline.txt", encoded)
        self.assertIn("bad\ufffd.txt", encoded)
        self.assertIn({"status": ".M", "path": "tracked.txt"},
                      snap["changes"])
        statuses = {item["path"]: item["status"] for item in snap["changes"]}
        self.assertEqual(statuses["odd <script> [redacted]\\nline.txt"],
                         "??")
        self.assertEqual(statuses["bad\ufffd.txt"], "??")
        self.assertEqual(snap["commits"][0]["subject"],
                         "initial <script> [redacted]")
        self.assertEqual(snap["diff"],
                         {"added": 1, "deleted": 0, "binary": 0})

    def test_binary_numstat_counts_files_not_lines(self):
        path = self.repo / "blob.bin"
        path.write_bytes(b"\x00\x01\x02")
        self.commit_all("binary")
        path.write_bytes(b"\x00\x01\x02\x03\x00")
        snap = git_view.snapshot(str(self.repo))
        self.assertEqual(snap["diff"],
                         {"added": 0, "deleted": 0, "binary": 1})
        self.assertEqual(snap["changes"],
                         [{"status": ".M", "path": "blob.bin"}])

    def test_unmerged_path_with_spaces_uses_fixed_field_split(self):
        self.commit_one("conflict me.txt", "base\n", "base")
        git(self.repo, "checkout", "-qb", "side")
        self.write("conflict me.txt", "side\n")
        self.commit_all("side")
        git(self.repo, "checkout", "-q", "main")
        self.write("conflict me.txt", "main\n")
        self.commit_all("main")
        merge = git(self.repo, "merge", "side", check=False)
        self.assertNotEqual(merge.returncode, 0)
        snap = git_view.snapshot(str(self.repo))
        self.assertIn({"status": "UU", "path": "conflict me.txt"},
                      snap["changes"])

    def test_detached_head_is_labelled_by_shape(self):
        self.commit_one()
        sha = git_view.snapshot(str(self.repo))["head"]["sha"]
        git(self.repo, "checkout", "-q", "--detach", "HEAD")
        snap = git_view.snapshot(str(self.repo))
        self.assertEqual(snap["head"], {"branch": None, "sha": sha})
        self.assertIsNone(snap["worktrees"][0]["branch"])
        self.assertEqual(snap["worktrees"][0]["sha"], sha)

    def test_linked_worktree_has_basename_only_and_one_current(self):
        self.commit_one()
        linked = self.root / "linked checkout"
        git(self.repo, "worktree", "add", "-q", "-b", "side",
            str(linked), "HEAD")
        snap = git_view.snapshot(str(self.repo))
        self.assertEqual(len(snap["worktrees"]), 2)
        self.assertEqual(sum(w["current"] for w in snap["worktrees"]), 1)
        current = [w for w in snap["worktrees"] if w["current"]][0]
        other = [w for w in snap["worktrees"] if not w["current"]][0]
        self.assertEqual(current["name"], self.repo.name)
        self.assertEqual(other["name"], linked.name)
        self.assertEqual(other["branch"], "side")
        for worktree in snap["worktrees"]:
            self.assertEqual(worktree["name"],
                             os.path.basename(worktree["name"]))
        encoded = json.dumps(snap)
        self.assertNotIn(str(self.repo), encoded)
        self.assertNotIn(str(linked), encoded)

    def test_escaped_paths_and_directional_controls_are_distinct(self):
        self.commit_one(subject="name\u202e.txt")
        self.write("a\nb", "one")
        self.write(r"a\nb", "two")
        snap = git_view.snapshot(str(self.repo))
        self.assertEqual({c["path"] for c in snap["changes"]},
                         {r"a\nb", r"a\\nb"})
        self.assertEqual(snap["commits"][0]["subject"], r"name\u202e.txt")

    def test_log_output_encoding_does_not_hide_history(self):
        self.commit_one(subject="first")
        self.commit_one(text="two\n", subject="second")
        git(self.repo, "config", "i18n.logOutputEncoding", "UTF-16")
        snap = git_view.snapshot(str(self.repo))
        self.assertEqual([c["subject"] for c in snap["commits"]],
                         ["second", "first"])

    def test_snapshot_refreshes_after_commit_and_edit(self):
        self.commit_one(subject="first")
        first = git_view.snapshot(str(self.repo))
        self.write("file.txt", "one\ntwo\n")
        dirty = git_view.snapshot(str(self.repo))
        self.assertEqual(dirty["commits"][0]["subject"], "first")
        self.assertEqual(dirty["changes"],
                         [{"status": ".M", "path": "file.txt"}])
        self.commit_all("second")
        clean = git_view.snapshot(str(self.repo))
        self.assertEqual(clean["commits"][0]["subject"], "second")
        self.assertNotEqual(clean["head"]["sha"], first["head"]["sha"])
        self.assertEqual(clean["changes"], [])


class FailureAndIsolation(RepoCase):

    def test_missing_git_makes_sections_independently_unavailable(self):
        empty = self.root / "empty-path"
        empty.mkdir()
        self.commit_one()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            snap = git_view.snapshot(str(self.repo))
        self.assertEqual(snap["version"], 1)
        for key in ("head", "commits", "changes", "diff", "worktrees"):
            self.assertIsNone(snap[key], key)

    def test_clean_process_filters_and_fsmonitor_stay_inert(self):
        self.write("filtered.txt", "base\n")
        self.write(".gitattributes", "filtered.txt filter=canary\n")
        self.commit_all("base")
        canary = self.root / "filter-ran"
        command = f"echo ran > {canary}; cat"
        git(self.repo, "config", "filter.canary.clean", command)
        git(self.repo, "config", "filter.canary.process", command)
        git(self.repo, "config", "filter.canary.required", "true")
        git(self.repo, "config", "core.fsmonitor", command)
        self.write("filtered.txt", "changed\n")

        snap = git_view.snapshot(str(self.repo))
        self.assertFalse(canary.exists())
        self.assertEqual(snap["diff"],
                         {"added": 1, "deleted": 1, "binary": 0})

    def test_failing_diff_does_not_sink_other_sections(self):
        self.commit_one()
        real = git_view._run

        def fake(repo, args, *, filters=()):
            if args and args[0] == "diff":
                return None
            return real(repo, args, filters=filters)

        with mock.patch.object(git_view, "_run", side_effect=fake):
            snap = git_view.snapshot(str(self.repo))
        self.assertIsNone(snap["diff"])
        self.assertIsNotNone(snap["head"])
        self.assertEqual(snap["changes"], [])
        self.assertEqual(snap["commits"][0]["subject"], "initial")
        self.assertEqual(len(snap["worktrees"]), 1)

    def test_config_probe_failure_skips_status_and_diff_only(self):
        self.commit_one()
        real = git_view._run
        calls = []

        def fake(repo, args, *, filters=()):
            calls.append((list(args), filters))
            if args and args[0] == "config":
                return None
            return real(repo, args, filters=filters)

        with mock.patch.object(git_view, "_run", side_effect=fake):
            snap = git_view.snapshot(str(self.repo))
        self.assertIsNone(snap["head"])
        self.assertIsNone(snap["changes"])
        self.assertIsNone(snap["diff"])
        self.assertEqual(snap["commits"][0]["subject"], "initial")
        self.assertEqual(len(snap["worktrees"]), 1)
        kinds = [args[0] for args, _ in calls if args]
        self.assertIn("config", kinds)
        self.assertNotIn("status", kinds)
        self.assertNotIn("diff", kinds)
        for args, filters in calls:
            if args and args[0] in ("log", "worktree"):
                self.assertEqual(filters, ())

    def test_core_abbrev_four_still_reports_recent_commit(self):
        self.commit_one()
        git(self.repo, "config", "core.abbrev", "4")
        snap = git_view.snapshot(str(self.repo))
        self.assertEqual(snap["commits"],
                         [{"sha": snap["head"]["sha"], "subject": "initial"}])
        self.assertEqual(len(snap["commits"][0]["sha"]), 7)

    def test_refs_index_and_offline_guards_survive_inherited_git_env(self):
        self.commit_one()
        other = self.root / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "other")
        git(other, "config", "user.email", "other@example.invalid")
        git(other, "config", "user.name", "Other")
        (other / "other.txt").write_text("other\n", encoding="utf-8")
        git(other, "add", "other.txt")
        git(other, "commit", "-qm", "other")
        before = self.git_state()
        calls = []
        real_run = subprocess.run

        def spy(command, *args, **kwargs):
            calls.append((command, kwargs.get("env") or {}))
            return real_run(command, *args, **kwargs)

        inherited = {
            "GIT_DIR": str(other / ".git"),
            "GIT_WORK_TREE": str(other),
            "GIT_INDEX_FILE": str(other / ".git" / "index"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": str(self.root),
        }
        with mock.patch.dict(os.environ, inherited), \
                mock.patch.object(git_view.subprocess, "run",
                                  side_effect=spy):
            snap = git_view.snapshot(str(self.repo))
        self.assertEqual(self.git_state(), before)
        self.assertEqual(snap["head"]["branch"], "main")
        self.assertEqual(snap["commits"][0]["subject"], "initial")
        self.assertTrue(calls)
        forbidden = {"fetch", "pull", "push", "clone", "remote",
                     "ls-remote", "cat-file"}
        for command, env in calls:
            self.assertFalse(forbidden.intersection(command), command)
            for key in inherited:
                self.assertNotIn(key, env)
            self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
            self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            self.assertIn("core.hooksPath=/dev/null", command)
            self.assertIn("core.fsmonitor=false", command)


if __name__ == "__main__":
    unittest.main()
