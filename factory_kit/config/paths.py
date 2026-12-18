#!/usr/bin/env python3
"""Per-profile factory-kit state locations (PRD §6.3 Identity).

Hermes's ``default`` profile home is ``~/.hermes`` itself — creating
``~/.hermes/profiles/default/`` would register a phantom profile in
Hermes's namespace. The kit's per-profile state therefore lives at
``~/.hermes/factory-kit`` for ``default`` and
``~/.hermes/profiles/<profile>/factory-kit`` for named profiles.

A git checkout without legacy state can instead own an independent
checkout store under the XDG state home (:func:`checkout_state`). The
binding that joins one to the checkout lives in the git common directory,
so worktrees share it and clones never do.
"""

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import NamedTuple

HERMES_HOME = Path.home() / ".hermes"

_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")


def profile_state_dir(profile) -> Path:
    """The per-profile factory-kit state directory (registration,
    intake store, setup state, driver workspaces)."""
    name = profile.name if isinstance(profile, Path) else str(profile)
    if name == "default":
        return HERMES_HOME / "factory-kit"
    return HERMES_HOME / "profiles" / name / "factory-kit"


class StateError(ValueError):
    """Checkout state ownership is missing, malformed or ambiguous.

    The resolver fails closed rather than guessing: an operator can
    always disambiguate with an explicit ``--state-dir``.
    """


#: Files whose presence proves that the legacy per-profile directory is
#: already a live factory-kit store. An empty directory is not evidence.
_LEGACY_EVIDENCE = ("registrations.json", "setup-state.json",
                    "intake.db", "run.lock")
_GIT_ENV_KEYS = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"}
_BINDING_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _has_evidence(directory: Path) -> bool:
    for name in _LEGACY_EVIDENCE:
        try:
            os.lstat(directory / name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise StateError(
                f"cannot inspect state evidence {directory / name}: {exc}"
            ) from exc
        return True
    return False


def _git_common_dir(repo, env) -> Path | None:
    """The absolute git common directory of ``repo``.

    A missing or non-git repository returns ``None`` (the legacy
    profile location remains the compatibility answer). A directory
    that announces itself as a checkout with ``.git`` but whose git
    metadata cannot be read raises: falling back to the profile would
    silently split or merge state.
    """
    if repo is None:
        return None
    root = Path(repo)
    if not root.is_dir():
        return None
    child_env = dict(env)
    for key in _GIT_ENV_KEYS:
        child_env.pop(key, None)
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse",
             "--path-format=absolute", "--git-common-dir", "--show-toplevel"],
            env=child_env, capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        if os.path.lexists(root / ".git"):
            raise StateError(
                f"{root}: git metadata is present but git cannot run")
        return None
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StateError(
            f"{root}: cannot inspect git ownership safely: {exc}") from exc
    if proc.returncode != 0:
        if os.path.lexists(root / ".git"):
            detail = (proc.stderr or proc.stdout or "git rev-parse failed")
            raise StateError(
                f"{root}: broken git metadata, refusing to choose a "
                f"state owner: {detail.strip()}")
        return None
    lines = proc.stdout.strip().splitlines()
    common = Path(lines[0]) if lines else Path("")
    if not common.is_absolute() or not common.is_dir():
        raise StateError(
            f"{root}: git reported an unusable common directory "
            f"{str(common)!r}")
    # ``--repo`` is documented as the repository root. A plain directory
    # below some unrelated parent checkout is non-git for state ownership:
    # deriving from the parent would silently merge unrelated projects.
    if len(lines) < 2 or Path(lines[1]).resolve() != root.resolve():
        if os.path.lexists(root / ".git"):
            raise StateError(
                f"{root}: broken git metadata, refusing to choose a "
                "state owner")
        return None
    return common


def is_git_checkout(repo, env=None) -> bool:
    """Whether ``repo`` is the root of a real, readable git checkout."""
    return _git_common_dir(repo, dict(os.environ if env is None else env)) \
        is not None


def _profile_component(profile) -> str:
    text = str(profile)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    label = re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("._")[:24]
    return f"{label or 'profile'}-{digest[:16]}"


def _checkout_root(profile, env) -> Path:
    xdg = env.get("XDG_STATE_HOME", "")
    if xdg and os.path.isabs(xdg):
        base = Path(xdg)
    else:
        home = env.get("HOME")
        base = (Path(home) if home else Path.home()) / ".local" / "state"
    return base / "factory-kit" / "checkouts" / _profile_component(profile)


def _binding_path(common: Path, profile) -> Path:
    digest = hashlib.sha256(str(profile).encode("utf-8")).hexdigest()
    return common / f".factory-kit-state-{digest}.json"


def _binding_payload(marker: Path, root: Path):
    """The validated binding payload in ``marker``, or None when absent.

    A binding is trusted only as a complete, regular, non-symlink file
    naming the exact XDG root this process would use. Its ``id`` is the
    only path component consumed; no path is ever read from the marker.
    """
    try:
        mode = marker.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateError(
            f"cannot inspect checkout state binding {marker}: {exc}") from exc
    if stat.S_ISLNK(mode):
        raise StateError(f"checkout state binding {marker} is a symlink")
    if not stat.S_ISREG(mode):
        raise StateError(f"checkout state binding {marker} is not a file")
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError(
            f"checkout state binding {marker} is malformed: {exc}") from exc
    if not isinstance(payload, dict) or \
            set(payload) != {"version", "id", "root"}:
        raise StateError(f"checkout state binding {marker} is malformed")
    if type(payload["version"]) is not int or payload["version"] != 1 or \
            not isinstance(payload["id"], str) or \
            not _BINDING_ID_RE.fullmatch(payload["id"]):
        raise StateError(f"checkout state binding {marker} is malformed")
    if payload["root"] != str(root):
        raise StateError(
            f"checkout state binding {marker} names root "
            f"{payload['root']!r}, not the configured root {str(root)!r}")
    return payload


def _publish_binding(marker: Path, root: Path):
    """Atomically publish one binding, or reload the racer's winner.

    The complete JSON is written to a temporary file in the common git
    directory and published with ``os.link`` without overwrite. The
    loser of the race reads the winner rather than replacing it.
    """
    payload = {"version": 1, "id": uuid.uuid4().hex, "root": str(root)}
    fd, temp_name = tempfile.mkstemp(
        prefix=marker.name + ".", suffix=".tmp", dir=marker.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temp_name, marker)
        except FileExistsError:
            pass
        except OSError as exc:
            raise StateError(
                f"cannot publish checkout state binding {marker}: {exc}"
            ) from exc
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    return _binding_payload(marker, root)


def _validated_checkout_path(root: Path, payload) -> Path:
    """The binding-owned path, rejecting a live non-directory leaf."""
    path = root / payload["id"]
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return path
    except OSError as exc:
        raise StateError(
            f"cannot inspect checkout state directory {path}: {exc}") from exc
    if stat.S_ISLNK(mode):
        raise StateError(f"checkout state directory {path} is a symlink")
    if not stat.S_ISDIR(mode):
        raise StateError(f"checkout state path {path} is not a directory")
    return path


class CheckoutState(NamedTuple):
    """A resolved state directory plus how it is owned.

    ``kind`` is ``legacy`` (the per-profile Hermes location), ``checkout``
    (a binding-owned independent checkout directory), ``preview`` (an
    unbound read-only preview location) or ``explicit`` (operator-chosen;
    constructed by callers, never by the git resolver).
    """

    path: Path
    kind: str


def checkout_state(repo, profile, *, initialize: bool = False,
                   env=None, fixture_only: bool = False) -> CheckoutState:
    """Resolve the state directory for one checkout and profile.

    Resolution never migrates or deletes state. Existing legacy state
    wins in place when no independent binding exists; a valid binding
    plus legacy evidence is ambiguous and refuses. Without either, a
    read-only resolution returns an unowned deterministic preview path;
    only ``initialize=True`` publishes a binding in the checkout's git
    common directory. Worktrees share that common directory, while
    clones have their own and therefore receive independent state.

    With ``fixture_only=True`` (the local task CLI) resolution never
    computes or inspects the legacy per-profile location at all: a
    non-git ``repo`` is an error rather than a legacy fallback. The
    fixture reuses an already published live binding — local tasks
    bound before this split must stay recoverable — but publishes its
    own ``.local.json`` binding instead, so a live resolution of the
    same checkout never discovers a binding that pre-existing legacy
    state would make ambiguous.
    """
    environ = dict(os.environ if env is None else env)
    legacy = None if fixture_only else profile_state_dir(profile)
    common = _git_common_dir(repo, environ)
    if common is None:
        if legacy is None:
            raise StateError("local fixture state requires a Git checkout")
        return CheckoutState(legacy, "legacy")
    root = _checkout_root(profile, environ)
    marker = _binding_path(common, profile)
    if fixture_only:
        # Reuse older checkout bindings, but never publish a binding that
        # would make an existing live profile ambiguous.
        marker = marker.with_suffix(".local.json")
        payload = _binding_payload(marker, root)
        if payload is None:
            payload = _binding_payload(_binding_path(common, profile), root)
    else:
        payload = _binding_payload(marker, root)
    legacy_owned = legacy is not None and _has_evidence(legacy)
    if payload is not None:
        if legacy_owned:
            raise StateError(
                f"ambiguous checkout state: both independent binding "
                f"{marker} and legacy state {legacy} exist; pass "
                "--state-dir explicitly after choosing one")
        path = _validated_checkout_path(root, payload)
        if initialize:
            try:
                path.mkdir(mode=0o700, parents=True, exist_ok=True)
            except OSError as exc:
                raise StateError(
                    f"cannot create checkout state directory {path}: {exc}"
                ) from exc
        return CheckoutState(path, "checkout")
    if legacy is not None and legacy_owned:
        return CheckoutState(legacy, "legacy")

    key = hashlib.sha256(str(common).encode("utf-8")).hexdigest()
    preview = root / f"unbound-{key}"
    if _has_evidence(preview):
        raise StateError(
            f"unbound checkout state preview {preview} contains "
            "durable state; refusing to treat it as writable")
    if not initialize:
        return CheckoutState(preview, "preview")
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StateError(
            f"cannot create checkout state root {root}: {exc}") from exc
    # Re-check immediately before publishing: legacy evidence is the
    # compatibility owner and must never be displaced.
    if legacy is not None and _has_evidence(legacy):
        return CheckoutState(legacy, "legacy")
    try:
        payload = _publish_binding(marker, root)
    except OSError as exc:
        raise StateError(
            f"cannot publish checkout state binding {marker}: {exc}") from exc
    if payload is None:
        raise StateError(
            f"cannot read published checkout state binding {marker}")
    # A legacy writer racing the publication still owns the state. Never
    # silently choose the just-published independent owner over it.
    if legacy is not None and _has_evidence(legacy):
        raise StateError(
            f"ambiguous checkout state: both independent binding "
            f"{marker} and legacy state {legacy} exist; pass "
            "--state-dir explicitly after choosing one")
    path = _validated_checkout_path(root, payload)
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise StateError(
            f"cannot create checkout state directory {path}: {exc}") from exc
    return CheckoutState(path, "checkout")


def checkout_state_dir(repo, profile, *, initialize: bool = False,
                       env=None) -> Path:
    """The state directory path of :func:`checkout_state`."""
    return checkout_state(repo, profile, initialize=initialize,
                          env=env).path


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
