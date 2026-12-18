"""Owned Git worktrees shared by offline and branch-based workers.

The sibling record survives worktree removal; the matching record in
Git's private worktree directory does not. Neither alone proves ownership.
Missing, incomplete or mismatched records require manual reconciliation.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .worker import WorkerError


def workspace_path(root, work_key, task_id=None, *, allocate=False):
    path = Path(root)
    for key in (work_key, task_id):
        if key is not None:
            name = re.sub(r"[^A-Za-z0-9._-]", "-", key)
            if name in ("", ".", ".."):
                raise WorkerError("invalid workspace name")
            path /= name
    if allocate:
        path.mkdir(parents=True, exist_ok=True)
    return str(path)


@dataclass(frozen=True)
class Checkout:
    base: str
    head: str


@dataclass(frozen=True)
class Workspace:
    repo: str
    path: str
    work_key: str
    task_id: str
    branch: str | None = None
    base_ref: str = "HEAD"
    git_bin: str = "git"
    runner: Callable | None = None
    timeout: float = 30

    def _git(self, cwd, *args):
        argv = [self.git_bin, "-c", "core.hooksPath=/dev/null", "-C", str(cwd), *args]
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_NO_REPLACE_OBJECTS"] = "1"
        if self.branch is None:
            env.update(GIT_NO_LAZY_FETCH="1", GIT_LFS_SKIP_SMUDGE="1")
        if self.runner is not None:
            proc = self.runner(argv, env=env, timeout=self.timeout, cwd=None)
        else:
            proc = subprocess.run(
                argv, capture_output=True, text=True, env=env, timeout=self.timeout
            )
        if proc.returncode:
            raise WorkerError(f"workspace {args[0]} failed")
        return proc.stdout.rstrip("\n")

    def _inspect(self, path, common, base):
        dotgit = path / ".git"
        if not dotgit.is_file() or dotgit.is_symlink():
            raise WorkerError("workspace is not a linked worktree")
        top, gitdir, shared = self._git(
            path,
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-dir",
            "--git-common-dir",
        ).splitlines()
        admin = Path(gitdir).resolve(strict=True)
        if (
            Path(top).resolve() != path
            or Path(shared).resolve() != common
            or admin.parent != common / "worktrees"
            or Path(gitdir).is_symlink()
            or Path((admin / "gitdir").read_text().strip()).resolve() != dotgit
        ):
            raise WorkerError("workspace repository or gitdir mismatch")
        head = self._git(path, "rev-parse", "--verify", "HEAD^{commit}")
        expected = f"refs/heads/{self.branch}" if self.branch else "HEAD"
        if self._git(path, "rev-parse", "--symbolic-full-name", "HEAD") != expected:
            raise WorkerError("workspace branch mismatch")
        if self.branch:
            self._git(path, "merge-base", "--is-ancestor", base, head)
        elif head != base:
            raise WorkerError("detached workspace base mismatch")
        return admin, Checkout(base, head)

    def prepare(self, *, create=True, receipt=False) -> Checkout:
        try:
            return self._prepare(create and not receipt, receipt)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise WorkerError("cannot validate workspace binding") from exc

    def _prepare(self, create, receipt):
        path = Path(self.path).absolute()
        if path.resolve() != path or path.is_symlink():
            raise WorkerError("workspace must not be a symlink")
        record = path.with_name(f".{path.name}.factory-kit.json")
        common = Path(
            self._git(
                self.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
            )
        ).resolve(strict=True)
        info = common.stat()
        identity = dict(
            version=1,
            work_key=self.work_key,
            task_id=self.task_id,
            path=str(path),
            repository=[info.st_dev, info.st_ino],
            branch=self.branch,
            base_ref=self.base_ref,
        )
        if os.path.lexists(record):
            if record.is_symlink() or not record.is_file():
                raise WorkerError("invalid workspace binding")
            data = json.loads(record.read_text())
            if (
                not isinstance(data, dict)
                or not identity.items() <= data.items()
                or not isinstance(data.get("base"), str)
                or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", data["base"])
            ):
                raise WorkerError("workspace ownership mismatch")
            if not isinstance(data.get("gitdir"), str):
                raise WorkerError("missing workspace registration")
            original = Path(data["gitdir"])
            admin = common / "worktrees" / original.name
            marker = admin / "factory-kit.json"
            if (
                path.stat().st_ino != data.get("workspace_inode")
                or admin.resolve() != admin
                or marker.is_symlink()
                or not marker.is_file()
                or json.loads(marker.read_text()) != data
            ):
                raise WorkerError("workspace registration mismatch")
            if receipt and not self.branch and not os.path.lexists(original):
                # A checkout can be renamed while the offline child runs.
                # Only read its receipt; never repair Git or reuse/remove
                # through a stale link. Both ends must still match.
                dotgit = path / ".git"
                if (
                    dotgit.is_symlink()
                    or not dotgit.is_file()
                    or dotgit.read_text().strip() != f"gitdir: {original}"
                    or (admin / "gitdir").read_text().strip() != str(dotgit)
                    or (admin / "HEAD").read_text().strip() != data["base"]
                ):
                    raise WorkerError("moved workspace mismatch")
                return Checkout(data["base"], data["base"])
            actual, checkout = self._inspect(path, common, data["base"])
            if actual != admin or actual != original:
                raise WorkerError("workspace gitdir changed")
            return checkout

        if not create or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
            raise WorkerError("workspace has no ownership binding")
        path.parent.mkdir(parents=True, exist_ok=True)
        if self.branch:
            self._git(self.repo, "fetch", "origin", "--quiet")
        base = self._git(
            self.repo, "rev-parse", "--verify", f"{self.base_ref}^{{commit}}"
        )
        # Never reset a pre-existing branch or adopt an unbound checkout.
        mode = ["-b", self.branch] if self.branch else ["--detach"]
        # Ownership checks and moved-checkout receipts require absolute links.
        self._git(
            self.repo,
            "-c",
            "worktree.useRelativePaths=false",
            "worktree",
            "add",
            *mode,
            str(path),
            base,
        )
        admin, checkout = self._inspect(path, common, base)
        if checkout.head != base:
            raise WorkerError("new workspace is not at the requested base")
        data = dict(
            identity,
            base=base,
            gitdir=str(admin),
            workspace_inode=path.stat().st_ino,
            registration=secrets.token_hex(16),
        )
        for target in (admin / "factory-kit.json", record):
            with target.open("x") as handle:
                json.dump(data, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
        return checkout

    def cleanup(self, head: str) -> None:
        if self.prepare(create=False).head != head:
            raise WorkerError("workspace changed since verification")
        path = Path(self.path).absolute()
        try:
            # Git must also agree the worktree is clean and unlocked.
            if self._git(path, "status", "--porcelain", "--ignored"):
                raise WorkerError("workspace contains uncommitted files")
            self._git(self.repo, "worktree", "remove", str(path))
            path.with_name(f".{path.name}.factory-kit.json").unlink()
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorkerError("workspace cleanup failed") from exc
