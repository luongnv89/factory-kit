"""The per-checkout dashboard singleton used by ``factorykit serve``.

One default-port server owns one private lock file under the operator's
cache directory. The file is both the exclusive lock and the small
publication record ``[port, access-code-file]``; it never contains the
access code itself. A contender reads that record only while the owner
holds the flock, so a stale file is never trusted as a live server.
"""

import fcntl
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .exitcodes import UnableError

__all__ = ["session"]

_LIMIT = 4096


def _unable(message: str) -> UnableError:
    return UnableError(
        message,
        hint="retry after startup or check dashboard cache permissions")


def _cache_root() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    if xdg and os.path.isabs(xdg):
        return Path(xdg) / "factory-kit" / "dashboard"
    return Path.home() / ".cache" / "factory-kit" / "dashboard"


def _owned_dir(path: Path) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise _unable(f"cannot inspect dashboard cache {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or \
            st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise _unable(
            f"dashboard cache {path} is not a private owned directory")


def _private_dir(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = os.lstat(path)
    except OSError as exc:
        raise _unable(f"cannot prepare dashboard cache {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise _unable(f"dashboard cache {path} is not a directory")
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise _unable(f"dashboard cache {path} is not private to this user")


def _lock_path(repo: str, state_dir: str) -> Path:
    key = json.dumps([os.path.realpath(repo), os.path.realpath(state_dir)],
                     separators=(",", ":"))
    return _cache_root() / hashlib.sha256(key.encode("utf-8")).hexdigest()


def _open_lock(path: Path) -> int:
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise _unable(f"cannot open dashboard lock {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or \
                st.st_nlink != 1 or st.st_mode & 0o077:
            raise _unable(
                f"dashboard lock {path} is not a private regular file")
        return fd
    except Exception:
        os.close(fd)
        raise


def _read_publication(fd: int) -> tuple[int, str]:
    try:
        raw = os.pread(fd, _LIMIT + 1, 0)
    except OSError as exc:
        raise _unable(f"cannot read dashboard publication: {exc}") from exc
    if not raw or len(raw) > _LIMIT:
        raise _unable(
            "the running dashboard has not finished publishing yet")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _unable(
            "the running dashboard publication is incomplete") from exc
    if not isinstance(value, list) or len(value) != 2:
        raise _unable("the running dashboard publication is malformed")
    port, key = value
    if type(port) is not int or not 1 <= port <= 65535 or \
            not isinstance(key, str) or not key:
        raise _unable("the running dashboard publication is malformed")
    return port, key


@dataclass
class DashboardSession:
    """One acquired default-port dashboard session."""

    owner: bool
    port: int | None = None
    key_file: str | None = None
    _fd: int | None = None

    def publish(self, port: int, key_file: str) -> None:
        """Publish the owning server's port and access-code-file path."""
        if self._fd is None:
            return
        payload = json.dumps([port, key_file], separators=(",", ":"))
        data = payload.encode("utf-8")
        try:
            incomplete = len(data) > _LIMIT or \
                os.pwrite(self._fd, data, 0) != len(data)
            if incomplete:
                raise _unable("cannot publish the dashboard endpoint")
            os.fsync(self._fd)
        except OSError as exc:
            raise _unable("cannot publish the dashboard endpoint") from exc


@contextmanager
def session(repo: str, state_dir: str) -> Iterator[DashboardSession]:
    """The singleton session for one ``(repo, state_dir)`` pair.

    The owner keeps an exclusive non-blocking flock for the whole
    context. A contender never waits: it reads the owner's bounded JSON
    publication and receives ``owner=False``. The lock file is never
    unlinked; a stale unlocked file is safely overwritten by its next
    owner, while normal exits truncate the publication before release.
    """
    root = _cache_root()
    try:
        root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise _unable(
            f"cannot prepare dashboard cache {root.parent}: {exc}") from exc
    _owned_dir(root.parent)
    _private_dir(root)
    path = _lock_path(repo, state_dir)
    fd = _open_lock(path)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            port, key = _read_publication(fd)
            yield DashboardSession(owner=False, port=port, key_file=key)
            return
        except OSError as exc:
            raise _unable(f"cannot lock dashboard lock {path}: {exc}") from exc
        try:
            # Any bytes visible before this lock was taken are stale: no
            # live owner could have held the lock. Erase them before the
            # startup window so a contender cannot confuse them with a
            # publication of the server that is starting now.
            os.ftruncate(fd, 0)
        except OSError as exc:
            raise _unable(
                f"cannot clear stale dashboard publication: {exc}") from exc
        try:
            yield DashboardSession(owner=True, _fd=fd)
        finally:
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass
    finally:
        os.close(fd)
