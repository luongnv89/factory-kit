"""Global options of the ``factorykit`` CLI (issue #175).

Every subcommand shares these options. :func:`global_parent` defines
them on a parent parser with ``default=argparse.SUPPRESS``, so each one
may appear before or after the subcommand: an option the user left out
is absent from the namespace, and a subcommand's own parser can never
overwrite a value given at the root with a default. When an option is
given on both sides, the value after the subcommand wins (argparse
copies the subcommand's namespace over the root's), and ``-v``/``-q``
counts restart after the subcommand.

:func:`resolve` fills in what the flags left out, highest tier first:

- ``profile`` and ``format``: flag > ``FACTORYKIT_PROFILE`` /
  ``FACTORYKIT_FORMAT`` > the ``cli:`` group of
  ``<repo>/.factory-kit.yml`` > default (``default``, ``text``).
- ``repo``: flag > ``FACTORYKIT_REPO`` > the working directory. It has
  no manifest tier, because the manifest is read from inside the repo.
- ``state_dir``: flag > ``FACTORYKIT_STATE_DIR`` > ``cli.state_dir``,
  else the checkout-aware state directory of the resolved profile for
  state-consuming commands: existing legacy profile state stays in
  place, while a git checkout without legacy state gets an independent
  XDG location. A manifest ``state_dir`` is ignored when the profile
  came from a flag or a variable: the operator picked another profile,
  and the repo's directory belongs to the one it names.

An empty ``FACTORYKIT_*`` variable counts as unset. Relative paths are
made absolute: a flag or variable against the working directory, a
manifest ``state_dir`` against the repo. ``--no-color`` and ``-v``/``-q``
are only recorded here; :func:`factory_kit.cli.style.decide` reads
``NO_COLOR`` itself.
"""

import argparse
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from factory_kit.config import paths, yamlmini

from .exitcodes import InputError

__all__ = [
    "ENV_VARS",
    "FORMATS",
    "OptionError",
    "Options",
    "global_parent",
    "require_repo_dir",
    "resolve",
]

#: Output formats. ``config.schema`` checks ``cli.format`` against the
#: same pair; this copy keeps the CLI free of the schema change.
FORMATS = ("text", "json")

DEFAULT_PROFILE = "default"
DEFAULT_FORMAT = "text"
MANIFEST = ".factory-kit.yml"

#: The environment variable behind each option that has one.
ENV_VARS = {
    "profile": "FACTORYKIT_PROFILE",
    "state_dir": "FACTORYKIT_STATE_DIR",
    "repo": "FACTORYKIT_REPO",
    "format": "FACTORYKIT_FORMAT",
}


class OptionError(InputError, ValueError):
    """A bad option value from the environment or the manifest — an
    input error (exit 3), unlike a bad flag, which argparse rejects as a
    usage error (exit 2)."""


@dataclass(frozen=True)
class Options:
    """The resolved global options. ``sources`` names the tier each of
    ``profile``, ``state_dir``, ``repo`` and ``format`` came from:
    ``flag``, ``env``, ``manifest`` or ``default`` (``cwd`` for the
    repo, ``profile`` for a state dir derived from the profile)."""

    profile: str
    state_dir: str
    repo: str
    format: str
    no_color: bool
    verbosity: int
    sources: Mapping[str, str]


def _non_empty(text: str) -> str:
    if not text.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return text


def global_parent() -> argparse.ArgumentParser:
    """The parent parser holding the global options. Pass it as
    ``parents=[global_parent()]`` to the root and to each subcommand."""
    parser = argparse.ArgumentParser(add_help=False)
    group = parser.add_argument_group("global options")
    unset = argparse.SUPPRESS
    group.add_argument(
        "--profile", type=_non_empty, default=unset,
        help="operator profile for state paths (env FACTORYKIT_PROFILE; "
             "default: default)")
    group.add_argument(
        "--state-dir", type=_non_empty, default=unset,
        help="state directory; wins over the profile's "
             "(env FACTORYKIT_STATE_DIR)")
    group.add_argument(
        "--repo", type=_non_empty, default=unset,
        help="repository root (env FACTORYKIT_REPO; default: the "
             "current directory)")
    group.add_argument(
        "--format", choices=FORMATS, default=unset,
        help="output format (env FACTORYKIT_FORMAT; default: text)")
    group.add_argument(
        "--json", dest="format", action="store_const", const="json",
        default=unset, help="same as --format json")
    group.add_argument(
        "--no-color", action="store_true", default=unset,
        help="no color codes in text output")
    group.add_argument(
        "-v", "--verbose", action="count", default=unset,
        help="more detail; repeat for more")
    group.add_argument(
        "-q", "--quiet", action="count", default=unset,
        help="less detail; repeat for less")
    return parser


def _manifest_cli(repo: Path) -> dict[str, str]:
    """The ``cli:`` values of ``<repo>/.factory-kit.yml``, checked.

    A missing, unreadable or unparsable manifest, or one without a
    ``cli`` mapping, gives nothing: the command's own manifest load
    reports manifest problems. A ``cli`` value of the wrong type is
    the user's input and raises :class:`OptionError`."""
    try:
        raw = yamlmini.load_file(repo / MANIFEST)
    except (yamlmini.ParseError, UnicodeDecodeError):
        return {}
    node = raw.get("cli") if isinstance(raw, dict) else None
    if not isinstance(node, dict):
        return {}
    found = {}
    for key in ("profile", "state_dir"):
        if key in node:
            value = node[key]
            if not isinstance(value, str) or not value.strip():
                raise OptionError(
                    f"{repo / MANIFEST}: cli.{key} must be a non-empty "
                    f"string, got {value!r}",
                    hint=f"fix or remove cli.{key} in {MANIFEST}")
            found[key] = value
    if "format" in node:
        value = node["format"]
        if value not in FORMATS:
            raise OptionError(
                f"{repo / MANIFEST}: cli.format must be text or json, "
                f"got {value!r}",
                hint=f"set cli.format to text or json in {MANIFEST}")
        found["format"] = value
    return found


def resolve(ns: argparse.Namespace, *, env: Mapping[str, str] | None = None,
            cwd: str | os.PathLike[str] | None = None) -> Options:
    """Resolve the global options in ``ns`` against ``env`` (default
    ``os.environ``), the repo manifest and the defaults. ``cwd``
    (default: the working directory) anchors relative paths. Raises
    :class:`OptionError` for a bad variable or manifest value."""
    env = os.environ if env is None else env
    base = Path.cwd() if cwd is None else Path(cwd)
    given = vars(ns)
    sources: dict[str, str] = {}

    def pick(key: str, manifest: Mapping[str, str]) -> str | None:
        if key in given:
            sources[key] = "flag"
            return given[key]
        value = env.get(ENV_VARS[key], "")
        if value:
            sources[key] = "env"
            return value
        if key in manifest:
            sources[key] = "manifest"
            return manifest[key]
        return None

    repo_value = pick("repo", {})
    repo = base / repo_value if repo_value else base
    sources.setdefault("repo", "cwd")
    manifest = _manifest_cli(repo)

    profile = pick("profile", manifest)
    if profile is None:
        profile, sources["profile"] = DEFAULT_PROFILE, "default"

    fmt = pick("format", manifest)
    if fmt is None:
        fmt, sources["format"] = DEFAULT_FORMAT, "default"
    elif fmt not in FORMATS:
        raise OptionError(
            f"{ENV_VARS['format']} must be text or json, got {fmt!r}",
            hint=f"set {ENV_VARS['format']} to text or json, or unset it")

    state_dir = pick("state_dir", manifest)
    if sources.get("state_dir") == "manifest" and \
            sources["profile"] in ("flag", "env"):
        state_dir = None
    if state_dir is None and given.get("command") == "setup" and \
            given.get("state") and given.get("registrations"):
        # The two per-file flags are a complete explicit owner for the
        # setup ledger. Mirror the setup cores: their state directory is
        # the registrations file's parent. In particular they must win
        # even when the checkout's implicit ownership is broken.
        registrations = base / given["registrations"]
        state_dir, sources["state_dir"] = str(registrations.parent), "flag"
    if state_dir is None:
        # Only state-consuming commands resolve checkout ownership.
        # guard/completion have no state store, so a broken or ambiguous
        # checkout must not block them (and --version never resolves).
        if given.get("command") in {"init", "status", "serve", "run",
                                    "setup", "doctor"}:
            state_repo: Path | None = repo
            if given.get("command") == "setup" and \
                    given.get("setup_command") == "status" and \
                    sources.get("repo") == "cwd":
                # Setup's ledger status without a repository is not about
                # whatever checkout the operator happens to stand in.
                state_repo = None
            try:
                state = paths.checkout_state(
                    state_repo, profile, initialize=False, env=env)
            except paths.StateError as exc:
                raise OptionError(
                    str(exc),
                    hint="pass --state-dir explicitly after choosing "
                         "the state owner") from exc
            state_dir = str(state.path)
            sources["state_dir"] = "profile" if state.kind == "legacy" \
                else "checkout"
        else:
            state_dir, sources["state_dir"] = \
                str(paths.profile_state_dir(profile)), "profile"
    elif sources["state_dir"] == "manifest":
        state_dir = str(repo / state_dir)
    else:
        state_dir = str(base / state_dir)

    verbosity = given.get("verbose", 0) - given.get("quiet", 0)
    return Options(
        profile=profile, state_dir=state_dir, repo=str(repo), format=fmt,
        no_color=given.get("no_color", False), verbosity=verbosity,
        sources=MappingProxyType(sources))


#: How an error names the repository, by the tier it came from.
_REPO_LABELS = {"flag": "--repo", "env": ENV_VARS["repo"],
                "cwd": "the working directory"}


def require_repo_dir(opts: Options) -> None:
    """Raise :class:`InputError` (exit 3) unless ``opts.repo`` is a
    directory. The message names where the repository came from:
    ``--repo``, ``FACTORYKIT_REPO`` or the working directory."""
    if os.path.isdir(opts.repo):
        return
    label = _REPO_LABELS.get(opts.sources.get("repo", "flag"), "--repo")
    raise InputError(f"{label} {opts.repo} is not a directory",
                     hint="pass --repo <the repository root>")
