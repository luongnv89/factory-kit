"""Opt-in sterile offline Pi lab — issue #220 experimental surface only."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

# Namespace-package safe imports when run as ``python3 -m`` from the checkout.
from factory_kit.execution.worker import DispatchContext, WorkerError
from factory_kit.execution.workspace import Workspace
from tools.experimental.pi_worker import (
    NAMESPACE_FLAGS,
    PiLabOwnership,
    PiWorker,
    validate_wall_seconds,
)

GIT = "/usr/bin/git"
UNSHARE = "/usr/bin/unshare"
_RUNTIME_TOP = {"bin", "lib", "lib64", "pi", "usr"}
_SYSTEM_TREES = (
    Path("/bin"),
    Path("/boot"),
    Path("/dev"),
    Path("/etc"),
    Path("/home"),
    Path("/lib"),
    Path("/lib64"),
    Path("/proc"),
    Path("/root"),
    Path("/sys"),
    Path("/usr"),
)
_UNSHARE_FLAGS = (
    "--user",
    "--map-current-user",
    "--net",
    "--mount",
    "--pid",
    "--fork",
    "--kill-child",
    "--ipc",
    "--uts",
    "--root",
    "--wd",
)


def _inside(path, parent):
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _runtime_root(path):
    candidate = Path(path)
    if not candidate.is_absolute() or candidate.is_symlink():
        raise WorkerError("Pi runtime root must be an absolute non-symlink path")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise WorkerError("Pi runtime root is unreadable") from exc
    if resolved != candidate:
        raise WorkerError("Pi runtime root must not contain symlink indirection")
    if resolved == Path("/"):
        raise WorkerError("Pi runtime root must not be the host root")
    home = Path.home().resolve()
    if _inside(resolved, home):
        raise WorkerError("Pi runtime must not come from a home directory")
    for system in _SYSTEM_TREES:
        if _inside(resolved, system):
            raise WorkerError("Pi runtime must not come from a system tree")
    if not resolved.is_dir():
        raise WorkerError("Pi runtime root is not a directory")
    return resolved


def _scan_runtime_tree(root, *, private_copy=False):
    entries = sorted(root.iterdir(), key=lambda p: p.name)
    names = {entry.name for entry in entries}
    unexpected = names - _RUNTIME_TOP
    if unexpected:
        raise WorkerError("Pi runtime contains unexpected top-level entries")
    if stat.S_IMODE(root.lstat().st_mode) & (stat.S_IWGRP | stat.S_IWOTH):
        raise WorkerError("Pi runtime root is writable by others")

    def check(entry):
        mode = entry.lstat().st_mode
        if stat.S_ISLNK(mode) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise WorkerError("Pi runtime contains a symlink or special file")
        permissions = stat.S_IMODE(mode)
        if permissions & (stat.S_IWGRP | stat.S_IWOTH):
            raise WorkerError("Pi runtime is writable by others")
        if permissions & (stat.S_ISUID | stat.S_ISGID):
            raise WorkerError("Pi runtime contains setuid or setgid files")
        if stat.S_ISREG(mode) and entry.lstat().st_nlink != 1:
            raise WorkerError("Pi runtime contains hardlinked files")
        if stat.S_ISDIR(mode):
            if private_copy:
                entry.chmod(permissions | stat.S_IRWXU, follow_symlinks=False)
            for child in sorted(entry.iterdir(), key=lambda p: p.name):
                check(child)

    for entry in entries:
        if not stat.S_ISDIR(entry.lstat().st_mode):
            raise WorkerError("Pi runtime allowlist entries must be directories")
        check(entry)
    for required in (
        root / "bin" / "node",
        root / "pi" / "dist" / "bundle" / "cli.js",
        root / "pi" / "package.json",
    ):
        if required.is_symlink() or not required.is_file():
            raise WorkerError("Pi runtime is incomplete")
    if not os.access(root / "bin" / "node", os.X_OK):
        raise WorkerError("Pi runtime node binary is not executable")
    try:
        package = json.loads((root / "pi" / "package.json").read_text())
    except (OSError, ValueError) as exc:
        raise WorkerError("Pi package manifest is unreadable") from exc
    if not isinstance(package, dict):
        raise WorkerError("Pi package manifest is malformed")
    if (
        package.get("name") != "@earendil-works/pi-coding-agent"
        or package.get("version") != "1.9.0"
    ):
        raise WorkerError("Pi runtime is not exactly pi-coding-agent 1.9.0")
    return entries


def _isolation_supported():
    binary = Path(UNSHARE)
    if sys.platform != "linux" or os.geteuid() == 0:
        return False
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return False
    try:
        proc = subprocess.run(
            [UNSHARE, "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            env={"PATH": "/usr/bin", "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0 or not all(flag in proc.stdout for flag in _UNSHARE_FLAGS):
        return False
    try:
        proc = subprocess.run(
            [UNSHARE, *NAMESPACE_FLAGS, "--", "/usr/bin/true"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            env={"PATH": "/usr/bin", "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def validate_runtime_root(path):
    """Validate the operator-provisioned sterile tree without copying it."""
    root = _runtime_root(path)
    _scan_runtime_tree(root)
    return root


class PiLab:
    """Private temporary lab: synthetic Git repo plus a fresh chroot tree.

    The runtime root is an operator-provisioned trust boundary. It must be
    a sterile offline copy, never a home or system installation tree. The
    lab copies only the allowlisted runtime directories into its private
    jail and never mounts proc/sys/dev or copies host credentials.
    """

    def __init__(self, runtime_root, *, experimental=False, wall_seconds=30.0):
        if experimental is not True:
            raise WorkerError("experimental Pi lab requires explicit opt-in")
        self.runtime_root = Path(runtime_root)
        self.wall_seconds = validate_wall_seconds(wall_seconds)
        self.root = None
        self.repo = None
        self.jail = None
        self.work = None
        self.workspace = None
        self.initial_checkout = None
        self._workers = []
        self._pi_ownership = PiLabOwnership()
        self._cleaned = False

    def __enter__(self):
        if self.root is not None or self.workspace is not None or self._cleaned:
            raise WorkerError("Pi lab cannot be re-entered")
        validate_wall_seconds(self.wall_seconds)
        if not _isolation_supported():
            raise WorkerError("required Linux unshare isolation is unavailable")
        try:
            validate_runtime_root(self.runtime_root)
        except OSError as exc:
            raise WorkerError("Pi runtime root is unreadable") from exc
        try:
            root = Path(tempfile.mkdtemp(prefix="pi-lab-"))
        except OSError as exc:
            raise WorkerError("cannot create Pi lab") from exc
        self.root = root
        try:
            self._open()
        except Exception as exc:
            raise WorkerError(f"cannot create Pi lab; preserved {root}") from exc
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._cleaned:
            return False
        for worker in self._workers:
            try:
                worker._terminate_active()
            except Exception:
                worker._quarantined = True
        try:
            self.close()
        except Exception as cleanup_error:
            diagnostic = f"Pi lab cleanup failed; preserved {self.root}"
            if exc is None:
                raise WorkerError(diagnostic) from cleanup_error
            exc.add_note(diagnostic)
            if isinstance(exc, WorkerError):
                raise WorkerError(f"{exc}; {diagnostic}") from exc
        return False

    def _git_env(self):
        return {
            "PATH": "/usr/bin",
            "LC_ALL": "C",
            "HOME": str(self.root / "git-home"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }

    def _git_runner(self, argv, *, env=None, timeout=30, cwd=None):
        if argv[0] != GIT:
            raise WorkerError("lab git runner refused a non-fixed git path")
        clean = self._git_env()
        for key in ("GIT_NO_REPLACE_OBJECTS", "GIT_NO_LAZY_FETCH", "GIT_LFS_SKIP_SMUDGE"):
            if env and key in env:
                clean[key] = env[key]
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            env=clean,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )

    def _git(self, *args):
        proc = self._git_runner([GIT, "-c", "core.hooksPath=/dev/null", *args])
        if proc.returncode:
            raise WorkerError("cannot initialize synthetic Pi git repository")
        return proc.stdout.strip()

    def _open(self):
        self.repo = self.root / "repo"
        self.jail = None
        self.work = self.root / "work"
        self.repo.mkdir()
        (self.root / "git-home").mkdir()
        self._git("-C", str(self.repo), "init", "--template=", "-b", "main")
        self._git(
            "-C",
            str(self.repo),
            "-c",
            "user.name=Pi Lab",
            "-c",
            "user.email=pi-lab@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "synthetic empty base",
        )
        self.workspace = Workspace(
            repo=str(self.repo),
            path=str(self.work),
            work_key="local:pi",
            task_id="pi-smoke",
            git_bin=GIT,
            runner=self._git_runner,
        )
        self.initial_checkout = self.workspace.prepare()
        self.workspace.prepare(create=False)
        for name in ("root", "repo", "work"):
            path = getattr(self, name)
            info = path.lstat()
            self._pi_ownership.binding[name] = (info.st_dev, info.st_ino)

    def _new_jail(self):
        jail = None
        try:
            try:
                runtime = validate_runtime_root(self.runtime_root)
                jail = Path(tempfile.mkdtemp(dir=self.root, prefix="jail-"))
                for entry in sorted(runtime.iterdir(), key=lambda p: p.name):
                    if entry.name in _RUNTIME_TOP:
                        shutil.copytree(entry, jail / entry.name, symlinks=True)
                _scan_runtime_tree(jail, private_copy=True)
                (jail / "work").mkdir(mode=0o700)
                bindings = {}
                try:
                    for name, path in (("jail", jail), ("jail_work", jail / "work")):
                        info = path.lstat()
                        bindings[name] = (info.st_dev, info.st_ino)
                except OSError as exc:
                    raise WorkerError("cannot bind sterile Pi jail") from exc
            except WorkerError:
                raise
            except (OSError, shutil.Error) as exc:
                raise WorkerError("cannot create sterile Pi jail") from exc
        except BaseException:
            if jail is not None:
                shutil.rmtree(jail, ignore_errors=True)
            raise
        self._pi_ownership.binding.update(bindings)
        self.jail = jail
        return jail

    def new_context(self, *, generation=1):
        if self.workspace is None:
            raise WorkerError("Pi lab is not open")
        if not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
            raise WorkerError("Pi generation must be positive")
        return DispatchContext(
            work_key="local:pi",
            task_id="pi-smoke",
            issue=0,
            generation=generation,
            attempt_id=f"pi-attempt-{secrets.token_hex(8)}",
            role="implementation",
            session_id=f"pi-session-{secrets.token_hex(8)}",
            runtime="pi",
            model="offline-missing-auth",
            skills={},
            config_digest="pi-local-config",
            policy_digest="pi-local-policy",
            workspace=str(self.work),
            limits={"wall_seconds": self.wall_seconds},
            acceptance_ref="local:pi-protocol",
            tools_allow=(),
            runtime_role="implementation",
        )

    def worker(self):
        if self.workspace is None:
            raise WorkerError("Pi lab is not open")
        return PiWorker(self, experimental=True)

    def _validate_binding(self):
        def identity(path):
            try:
                info = path.lstat()
            except OSError as exc:
                raise WorkerError("Pi lab binding is unreadable") from exc
            if not stat.S_ISDIR(info.st_mode):
                raise WorkerError("Pi lab binding is unsafe")
            return info

        for name in ("root", "repo", "work"):
            path = getattr(self, name)
            if path is None:
                raise WorkerError("Pi lab binding is unsafe")
            info = identity(path)
            current = (info.st_dev, info.st_ino)
            if self._pi_ownership.binding.get(name) != current:
                raise WorkerError("Pi lab binding changed")
        if self.jail is not None:
            for name, path in (("jail", self.jail), ("jail_work", self.jail / "work")):
                info = identity(path)
                current = (info.st_dev, info.st_ino)
                if self._pi_ownership.binding.get(name) != current:
                    raise WorkerError("Pi lab binding changed")
                if name == "jail_work":
                    try:
                        with os.scandir(path) as entries:
                            dirty = next(entries, None)
                    except OSError as exc:
                        raise WorkerError("Pi child work is unreadable") from exc
                    if dirty is not None:
                        raise WorkerError("Pi child work is dirty")

    def close(self):
        if self._cleaned:
            return
        if any(worker._active is not None for worker in self._workers):
            raise WorkerError(f"Pi lab process is still active; preserved {self.root}")
        if any(worker.quarantined for worker in self._workers):
            raise WorkerError(f"Pi lab is quarantined; preserved {self.root}")
        if self.workspace is None or self.root is None:
            raise WorkerError("Pi lab is not open")
        self._validate_binding()
        try:
            checkout = self.workspace.prepare(create=False)
            if checkout.head != self.initial_checkout.head:
                raise WorkerError("Pi workspace head changed")
            self.workspace.cleanup(checkout.head)
        except WorkerError as exc:
            raise WorkerError(f"Pi workspace cleanup refused; preserved {self.root}") from exc
        try:
            shutil.rmtree(self.root)
        except OSError as exc:
            raise WorkerError(f"Pi lab cleanup failed; preserved {self.root}") from exc
        self._cleaned = True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--experimental-pi", action="store_true", required=True)
    parser.add_argument("--runtime-root", required=True)
    args = parser.parse_args(argv)
    try:
        with PiLab(args.runtime_root, experimental=args.experimental_pi) as lab:
            worker = lab.worker()
            handle = worker.start(lab.new_context(generation=1))
            result = worker.collect(handle)
        print(f"pi experimental result: {result.verdict}")
        return 0 if result.verdict == "completed" else 1
    except WorkerError as exc:
        print(f"pi experimental refused: {exc}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
