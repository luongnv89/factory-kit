#!/usr/bin/env python3
"""Per-profile factory-kit state locations (PRD §6.3 Identity).

Hermes's ``default`` profile home is ``~/.hermes`` itself — creating
``~/.hermes/profiles/default/`` would register a phantom profile in
Hermes's namespace. The kit's per-profile state therefore lives at
``~/.hermes/factory-kit`` for ``default`` and
``~/.hermes/profiles/<profile>/factory-kit`` for named profiles.
"""

import hashlib
import re
from pathlib import Path

HERMES_HOME = Path.home() / ".hermes"

_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")


def profile_state_dir(profile) -> Path:
    """The per-profile factory-kit state directory (registration,
    intake store, setup state, driver workspaces)."""
    name = profile.name if isinstance(profile, Path) else str(profile)
    if name == "default":
        return HERMES_HOME / "factory-kit"
    return HERMES_HOME / "profiles" / name / "factory-kit"


def flow_cache_path(state_dir, source, revision) -> Path:
    """Where the base flow pinned at ``revision`` of ``source``
    (``flow.extends``, #91) is cached:
    ``<state_dir>/flows/<sha256(source)>/<revision>.yml``. The source is
    hashed and the revision must be a full commit SHA, so neither can
    lead outside the cache folder."""
    if not isinstance(revision, str) or not _REVISION_RE.match(revision):
        raise ValueError(f"not a full commit SHA: {revision!r}")
    key = hashlib.sha256(str(source).encode("utf-8")).hexdigest()
    return Path(state_dir) / "flows" / key / f"{revision}.yml"
