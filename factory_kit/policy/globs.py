#!/usr/bin/env python3
"""Globs over repo-relative POSIX paths: the kit's one path matcher.

Issue #98 (part 1 of #89). ``flow.gates.<id>.paths`` uses it, and so
does #85's ``review.path_rules`` (:mod:`factory_kit.policy.review_rules`)
rather than grow a second matcher. Everything here is a pure function:
no I/O, no clock, no environment, stdlib only.

:mod:`fnmatch` is deliberately not used. Its ``*`` crosses ``/``
(``fnmatch("a/b/c.py", "a/*")`` is true) and :func:`fnmatch.fnmatch`
folds case on case-insensitive platforms, so the same policy would
match different files on different machines.

Pattern syntax. A pattern is segments joined by ``/``:

- ``**`` as a whole segment matches zero or more path segments.
  ``**/schema*`` matches ``schema.py`` and ``a/b/schema.py``;
  ``a/**/b`` matches ``a/b``, ``a/x/b`` and ``a/x/y/b``. A trailing
  ``a/**`` matches every path under ``a`` but not ``a`` itself, as in
  ``.gitignore``: a changed file is a file, never the directory.
- ``*`` matches any run of characters inside one segment and ``?``
  exactly one character. Neither crosses ``/``. Both match a leading
  dot, so ``.github/**`` and ``**/*.yml`` see dotfiles.
- Every other character is literal. Matching is case-sensitive.

:func:`lint_glob` rejects anything outside that syntax rather than
guess a meaning: an empty pattern, a leading or trailing ``/``, an
empty, ``.`` or ``..`` segment, ``**`` inside a segment (``a**b``),
character classes (``[`` ``]``), braces (``{`` ``}``) and backslashes.

Paths are what ``git diff --name-only`` prints: repo-relative, ``/``
separated, with no leading ``/`` and no empty, ``.`` or ``..`` segment.
:func:`match` raises :class:`ValueError` for any other path, and for a
pattern :func:`lint_glob` rejects. It never answers "no match" for an
input it cannot read.
"""

from __future__ import annotations

import functools
import re

__all__ = ["check_path", "could_match_under", "lint_glob", "match",
           "match_any", "matched_paths"]

_UNSUPPORTED = (("[", "character classes"), ("]", "character classes"),
                ("{", "brace expansion"), ("}", "brace expansion"),
                ("\\", "backslashes"))


def lint_glob(pattern):
    """The problem with ``pattern`` as a string, or ``None`` when it is
    a valid glob."""
    if not isinstance(pattern, str) or not pattern:
        return "must be a non-empty string"
    if pattern.startswith("/"):
        return "must be repo-relative: remove the leading '/'"
    if pattern.endswith("/"):
        return "must not end with '/': use 'dir/**' for everything under dir"
    for char, what in _UNSUPPORTED:
        if char in pattern:
            return (f"{char!r} is not supported ({what}): a glob takes "
                    "*, ? and **")
    for segment in pattern.split("/"):
        if segment in ("", ".", ".."):
            return "must not contain an empty, '.' or '..' segment"
        if "**" in segment and segment != "**":
            return "'**' must be a whole path segment, as in 'a/**/b'"
    return None


def check_path(path):
    """``path`` split into its segments. Raises :class:`ValueError`
    unless it is a repo-relative POSIX path."""
    if not isinstance(path, str) or not path:
        raise ValueError(f"path must be a non-empty string, got {path!r}")
    if path.startswith("/"):
        raise ValueError(f"path must be repo-relative, got {path!r}")
    segments = tuple(path.split("/"))
    if any(seg in ("", ".", "..") for seg in segments):
        raise ValueError(f"path must not contain an empty, '.' or '..' "
                         f"segment, got {path!r}")
    return segments


def _segment_regex(segment):
    out = []
    for char in segment:
        if char == "*":
            out.append(".*")
        elif char == "?":
            out.append(".")
        else:
            out.append(re.escape(char))
    return re.compile("".join(out), re.DOTALL)


@functools.lru_cache(maxsize=1024)
def _compile(pattern):
    problem = lint_glob(pattern)
    if problem is not None:
        raise ValueError(f"invalid glob {pattern!r}: {problem}")
    return tuple(None if seg == "**" else _segment_regex(seg)
                 for seg in pattern.split("/"))


def _match_segments(parts, segments):
    """Whether compiled ``parts`` (``None`` is ``**``) match
    ``segments``."""
    memo = {}

    def go(i, j):
        if (i, j) in memo:
            return memo[(i, j)]
        if i == len(parts):
            result = j == len(segments)
        elif parts[i] is None:
            if i == len(parts) - 1:
                # A trailing ** needs at least one segment under it.
                result = j < len(segments)
            else:
                result = any(go(i + 1, k)
                             for k in range(j, len(segments) + 1))
        else:
            result = (j < len(segments)
                      and parts[i].fullmatch(segments[j]) is not None
                      and go(i + 1, j + 1))
        memo[(i, j)] = result
        return result

    return go(0, 0)


def match(pattern, path):
    """Whether ``path`` matches ``pattern``. Raises :class:`ValueError`
    for an invalid pattern or path."""
    return _match_segments(_compile(pattern), check_path(path))


def could_match_under(pattern, path):
    """Whether some path strictly under ``path`` (``path`` taken as a
    directory) could match ``pattern``: ``path``'s segments are consumed
    by a prefix of the pattern's parts and at least one part is left
    over, or a ``**`` is reached, which absorbs what remains. A plan
    (#108) may list a directory, so a gate on ``src/**/*.py`` must apply
    to a plan entry ``src``. Raises :class:`ValueError` as :func:`match`
    does."""
    parts, segments = _compile(pattern), check_path(path)

    def go(i, j):
        if j == len(segments):
            return i < len(parts)
        if i == len(parts):
            return False
        if parts[i] is None:
            return True
        return parts[i].fullmatch(segments[j]) is not None and \
            go(i + 1, j + 1)

    return go(0, 0)


def match_any(patterns, path):
    """Whether ``path`` matches at least one of ``patterns``."""
    if isinstance(patterns, str):
        raise TypeError("patterns must be a collection of globs, not a "
                        "string")
    segments = check_path(path)
    return any(_match_segments(_compile(p), segments) for p in patterns)


def matched_paths(patterns, paths):
    """The sorted, de-duplicated ``paths`` that match any of
    ``patterns``. No paths match nothing."""
    if isinstance(paths, str):
        raise TypeError("paths must be a collection of paths, not a "
                        "string")
    patterns = tuple(patterns)
    return tuple(sorted({p for p in paths if match_any(patterns, p)}))
