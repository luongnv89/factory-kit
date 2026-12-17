"""A read-only git snapshot for the local dashboard (issue #215).

The snapshot is deliberately shallow: branch/head identity, the newest
few commit subjects, porcelain path status, numstat totals and linked
worktree names. It never returns file contents, contacts a remote, runs a
hook or intentionally mutates the repository. Every git invocation is a
bounded subprocess with repository-overriding ``GIT_*`` variables
stripped and terminal/protocol escape hatches closed. Fields controlled
by the repository are redacted, control-escaped, decoded lossily and
truncated before they cross the API.
"""

import os
import re
import subprocess
from collections.abc import Sequence

from factory_kit.diagnostics.views import redact

__all__ = ["snapshot"]

_TIMEOUT_S = 2.0
_TEXT_LIMIT = 512
_NAME_LIMIT = 256
_HEX_RE = re.compile(rb"[0-9a-fA-F]{7,64}\Z")


def _environment() -> dict[str, str]:
    """The child environment without inherited git repository overrides."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GIT_")}
    env.update({
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def _run(repo: str, args: Sequence[str], *,
         filters: Sequence[bytes] = ()) -> bytes | None:
    """Run one bounded git invocation; bytes on success, ``None`` otherwise.

    stderr is deliberately discarded rather than copied into an exception:
    it can contain repository-controlled paths and process output.
    """
    command = ["git", "-c", "core.fsmonitor=false", "-c",
               "core.hooksPath=/dev/null"]
    for name in filters:
        key = os.fsdecode(name)
        command.extend([
            "-c", f"filter.{key}.clean=",
            "-c", f"filter.{key}.process=",
            "-c", f"filter.{key}.required=false",
        ])
    command.extend(["-C", repo, *args])
    try:
        proc = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=_environment(), timeout=_TIMEOUT_S,
            check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _filter_names(repo: str) -> tuple[bytes, ...] | None:
    """Configured filter driver names whose clean/process commands must be
    neutralized before any diff-like probe; ``None`` when even that
    configuration probe is unavailable."""
    out = _run(repo, ["config", "--null", "--name-only", "--list"])
    if out is None:
        return None
    names = set()
    for key in out.split(b"\0"):
        if not key.startswith(b"filter."):
            continue
        for suffix in (b".clean", b".process"):
            if key.endswith(suffix):
                names.add(key[len(b"filter."):-len(suffix)])
    return tuple(sorted(names))


def _escape_controls(text: str) -> str:
    out = []
    for char in text:
        code = ord(char)
        if char == "\\":
            out.append("\\\\")
        elif char == "\n":
            out.append("\\n")
        elif char == "\r":
            out.append("\\r")
        elif char == "\t":
            out.append("\\t")
        elif code < 32 or 127 <= code < 160:
            out.append(f"\\x{code:02x}")
        elif (code in (0x061C, 0x200E, 0x200F)
              or 0x202A <= code <= 0x202E
              or 0x2066 <= code <= 0x2069):
            out.append(f"\\u{code:04x}")
        else:
            out.append(char)
    return "".join(out)


def _text(raw: bytes, *, limit: int = _TEXT_LIMIT) -> str:
    """Lossy, redacted, control-safe untrusted text within a hard bound."""
    decoded = raw.decode("utf-8", "replace")
    cleaned = _escape_controls(redact(decoded) or "")
    if len(cleaned) > limit:
        return cleaned[:limit - 1] + "…"
    return cleaned


def _short_sha(raw: bytes) -> str | None:
    """A hex object id constrained to shape, shortened for display."""
    if not _HEX_RE.fullmatch(raw) or not raw.strip(b"0"):
        return None
    return raw[:7].decode("ascii").lower()


def _parse_status(data: bytes) -> tuple[dict[str, str | None],
                                 list[dict[str, str]]]:
    head: dict[str, str | None] = {"branch": None, "sha": None}
    changes: list[dict[str, str]] = []
    for record in data.split(b"\0"):
        if not record:
            continue
        if record.startswith(b"# branch.oid "):
            oid = record[len(b"# branch.oid "):]
            if oid != b"(initial)":
                head["sha"] = _short_sha(oid)
        elif record.startswith(b"# branch.head "):
            branch = record[len(b"# branch.head "):]
            if branch != b"(detached)":
                head["branch"] = _text(branch, limit=_NAME_LIMIT)
        elif record.startswith(b"1 "):
            fields = record.split(b" ", 8)
            if len(fields) == 9:
                changes.append({
                    "status": fields[1].decode("ascii", "replace"),
                    "path": _text(fields[8]),
                })
        elif record.startswith(b"u "):
            fields = record.split(b" ", 10)
            if len(fields) == 11:
                changes.append({
                    "status": fields[1].decode("ascii", "replace"),
                    "path": _text(fields[10]),
                })
        elif record.startswith(b"? "):
            changes.append({"status": "??", "path": _text(record[2:])})
    changes.sort(key=lambda item: (item["path"], item["status"]))
    return head, changes


def _parse_log(data: bytes) -> list[dict]:
    parts = data.split(b"\0")
    commits = []
    for index in range(0, len(parts) - 1, 2):
        sha = _short_sha(parts[index])
        if sha is not None:
            commits.append({"sha": sha, "subject": _text(parts[index + 1])})
    return commits[:5]


def _accumulate_numstat(data: bytes, totals: dict,
                        binary_paths: set[bytes]) -> None:
    for record in data.split(b"\0"):
        fields = record.split(b"\t", 2)
        if len(fields) != 3:
            continue
        added, deleted, path = fields
        if added == b"-" or deleted == b"-":
            binary_paths.add(path)
            continue
        try:
            add_count = int(added)
            delete_count = int(deleted)
        except ValueError:
            continue
        totals["added"] += add_count
        totals["deleted"] += delete_count


def _numstat(records: list[bytes]) -> dict:
    totals = {"added": 0, "deleted": 0}
    binary_paths: set[bytes] = set()
    for data in records:
        _accumulate_numstat(data, totals, binary_paths)
    return {**totals, "binary": len(binary_paths)}


def _diff_snapshot(repo: str, unborn: bool,
                   filters: Sequence[bytes]) -> dict | None:
    base = ["diff", "--numstat", "-z", "--no-ext-diff", "--no-textconv",
            "--no-renames", "--ignore-submodules=all"]
    if unborn:
        cached = _run(repo, [*base, "--cached", "--"], filters=filters)
        unstaged = _run(repo, [*base, "--"], filters=filters)
        if cached is None or unstaged is None:
            return None
        return _numstat([cached, unstaged])
    data = _run(repo, [*base, "HEAD", "--"], filters=filters)
    return None if data is None else _numstat([data])


def _parse_worktrees(data: bytes, repo: str) -> list[dict]:
    worktrees = []
    current = os.path.realpath(repo)
    for block in data.split(b"\0\0"):
        fields = [field for field in block.split(b"\0") if field]
        if not fields or not fields[0].startswith(b"worktree "):
            continue
        path_bytes = fields[0][len(b"worktree "):]
        path = os.fsdecode(path_bytes)
        sha = None
        branch = None
        detached = False
        for field in fields[1:]:
            if field.startswith(b"HEAD "):
                sha = _short_sha(field[len(b"HEAD "):])
            elif field.startswith(b"branch refs/heads/"):
                branch = _text(field[len(b"branch refs/heads/"):],
                               limit=_NAME_LIMIT)
            elif field == b"detached":
                detached = True
        if detached:
            branch = None
        name = os.path.basename(os.path.normpath(path)) or "worktree"
        worktrees.append({
            "name": _text(os.fsencode(name), limit=_NAME_LIMIT),
            "branch": branch,
            "sha": sha,
            "current": os.path.realpath(path) == current,
        })
    return worktrees


def snapshot(repo: str) -> dict:
    """The repository snapshot described by version 1 of the git API.

    Every top-level section is independently nullable: ``None`` means the
    probe needed for it was unavailable; an empty list or zero total means
    git successfully answered that there is nothing to report.
    """
    filters = _filter_names(repo)
    status_data = None
    if filters is not None:
        status_data = _run(repo, [
            "status", "--porcelain=v2", "--branch", "--no-ahead-behind",
            "-z", "--no-renames", "--untracked-files=all",
            "--ignore-submodules=all",
        ], filters=filters)
    head: dict[str, str | None] | None = None
    changes: list[dict[str, str]] | None = None
    unborn = False
    if status_data is not None:
        head, changes = _parse_status(status_data)
        unborn = head["sha"] is None

    commits: list[dict[str, str]] | None
    if head is not None and unborn:
        commits = []
    else:
        log_data = _run(repo, [
            "log", "-5", "-z", "--no-show-signature", "--no-notes",
            "--encoding=UTF-8", "--format=%H%x00%s", "HEAD", "--",
        ])
        commits = None if log_data is None else _parse_log(log_data)

    diff = None
    if head is not None and filters is not None:
        diff = _diff_snapshot(repo, unborn, filters)

    worktree_data = _run(repo, ["worktree", "list", "--porcelain", "-z"])
    worktrees = None if worktree_data is None else _parse_worktrees(
        worktree_data, repo)

    return {"version": 1, "head": head, "commits": commits,
            "changes": changes, "diff": diff, "worktrees": worktrees}
