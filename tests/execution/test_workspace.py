"""Exercise both workspace policies with real Git registrations."""

import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from factory_kit.execution.worker import WorkerError
from factory_kit.execution.workspace import Workspace


def git(repo, *args):
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.test",
            *args,
        ],
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


class WorkspaceParity(unittest.TestCase):
    def policies(self):
        for branch in (None, "fk/issue-7-g1"):
            with tempfile.TemporaryDirectory() as d:
                repo = Path(d) / "repo"
                repo.mkdir()
                git(repo, "init", "-b", "main")
                git(repo, "commit", "--allow-empty", "-m", "initial")
                git(repo, "remote", "add", "origin", str(repo))
                yield Workspace(str(repo), str(Path(d) / "ws"), "owner", "task", branch)

    def denied(self, ws, head):
        with self.assertRaises(WorkerError):
            ws.prepare()
        with self.assertRaises(WorkerError):
            ws.cleanup(head)
        self.assertTrue(Path(ws.path).is_dir())

    def test_restart_and_cleanup(self):
        for ws in self.policies():
            original = ws.prepare()
            self.assertEqual(replace(ws).prepare(), original)
            with self.assertRaises(WorkerError):
                ws.cleanup("unverified")
            replace(ws).cleanup(original.head)
            self.assertFalse(Path(ws.path).exists())

    def test_absolute_links_when_git_prefers_relative_paths(self):
        def run(argv, **kwargs):
            proc = subprocess.run(argv, capture_output=True, text=True, **kwargs)
            # Emulate relative backlinks on Git versions predating the setting.
            if not proc.returncode and "worktree" in argv:
                i = argv.index("worktree")
                if argv[i + 1] == "add" and argv[i - 2 : i] != [
                    "-c",
                    "worktree.useRelativePaths=false",
                ]:
                    path = Path(argv[-2])
                    admin = Path(git(path, "rev-parse", "--absolute-git-dir"))
                    (admin / "gitdir").write_text(
                        os.path.relpath(path / ".git", admin) + "\n"
                    )
            return proc

        for ws in self.policies():
            with self.subTest(branch=ws.branch):
                original = replace(ws, runner=run).prepare()
                admin = Path(git(ws.path, "rev-parse", "--absolute-git-dir"))
                self.assertEqual(
                    (Path(ws.path) / ".git").read_text().strip(), f"gitdir: {admin}"
                )
                self.assertEqual(replace(ws).prepare(create=False), original)
                ws.cleanup(original.head)
                self.assertFalse(Path(ws.path).exists())
                self.assertFalse(admin.exists())

    def test_worktree_add_offline_flags_detached_only(self):
        captured = []

        def run(argv, **kwargs):
            captured.append((list(argv), dict(kwargs.get("env") or {})))
            return subprocess.run(argv, capture_output=True, text=True, **kwargs)

        for ws in self.policies():
            with self.subTest(branch=ws.branch):
                captured.clear()
                original = replace(ws, runner=run).prepare()
                adds = [
                    env
                    for argv, env in captured
                    if "worktree" in argv
                    and argv[argv.index("worktree") + 1] == "add"
                ]
                self.assertTrue(adds)
                env = adds[0]
                self.assertEqual(env.get("GIT_NO_REPLACE_OBJECTS"), "1")
                if ws.branch is None:
                    self.assertEqual(env.get("GIT_NO_LAZY_FETCH"), "1")
                    self.assertEqual(env.get("GIT_LFS_SKIP_SMUDGE"), "1")
                else:
                    self.assertNotIn("GIT_NO_LAZY_FETCH", env)
                    self.assertNotIn("GIT_LFS_SKIP_SMUDGE", env)
                ws.cleanup(original.head)
                self.assertFalse(Path(ws.path).exists())

    def test_wrong_owner_task_repository_or_base_ref(self):
        for ws in self.policies():
            head = ws.prepare().head
            other = Path(ws.repo).parent / "other"
            git(ws.repo, "clone", ws.repo, str(other))
            for change in (
                dict(work_key="other"),
                dict(task_id="other"),
                dict(repo=str(other)),
                dict(base_ref="main"),
            ):
                self.denied(replace(ws, **change), head)

    def test_wrong_branch_and_wrong_base(self):
        for ws in self.policies():
            base = ws.prepare().base
            git(ws.path, "switch", "-c", "other")
            self.denied(ws, base)
            if ws.branch:
                git(ws.path, "switch", ws.branch)
            else:
                git(ws.path, "switch", "--detach")
            tree = git(ws.path, "rev-parse", "HEAD^{tree}")
            foreign = git(ws.path, "commit-tree", tree, "-m", "foreign")
            git(ws.path, "update-ref", "HEAD", foreign)
            self.denied(ws, foreign)

    def test_same_path_branch_and_commit_replacement_not_adopted(self):
        for ws in self.policies():
            head = ws.prepare().head
            git(ws.repo, "worktree", "remove", ws.path)
            args = [ws.path, ws.branch] if ws.branch else ["--detach", ws.path, head]
            git(ws.repo, "worktree", "add", *args)
            self.denied(ws, head)
            self.assertEqual(git(ws.path, "rev-parse", "HEAD"), head)

    def test_unbound_linked_checkout_never_adopted(self):
        for ws in self.policies():
            args = ["-b", ws.branch] if ws.branch else ["--detach"]
            git(ws.repo, "worktree", "add", *args, ws.path, "HEAD")
            self.denied(ws, git(ws.path, "rev-parse", "HEAD"))

    def test_dirty_worktree_kept(self):
        for ws in self.policies():
            head = ws.prepare().head
            note = Path(ws.path) / "note"
            note.write_text("keep")
            with self.assertRaises(WorkerError):
                ws.cleanup(head)
            self.assertEqual(note.read_text(), "keep")

    def test_changed_gitdir_backlink_refuses_reuse_and_cleanup(self):
        for ws in self.policies():
            head = ws.prepare().head
            admin = Path(git(ws.path, "rev-parse", "--absolute-git-dir"))
            (admin / "gitdir").write_text(str(Path(ws.repo) / ".git") + "\n")
            self.denied(ws, head)

    def test_fixture_import_does_not_load_adapter(self):
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, factory_kit.run.local; "
                "assert 'factory_kit.execution.hermes' not in sys.modules",
            ],
            check=True,
        )
