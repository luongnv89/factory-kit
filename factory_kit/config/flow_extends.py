#!/usr/bin/env python3
"""A flow that extends a reviewed base flow — ``flow.extends`` (#91).

Issue #91 (epic #87). A managed repo can name one reviewed base flow
instead of copying the same stages, transitions and gates::

    flow:
      extends:
        source: "owner/repo:flows/default.flow.yml"
        revision: "<40-hex commit sha>"
        digest: "sha256:<64-hex sha256 of the base file>"
      drop:
        gates: [large-change]

The base is pinned like an approved skill: ``revision`` is a full
commit SHA (a branch or tag can move) and ``digest`` the SHA-256 of
the file's bytes. ``factory-setup`` fetches it once into the state
directory (:func:`store_base`); every later load reads only that cache
and re-hashes it (:mod:`factory_kit.config.schema`), so a run never
fetches and a changed file never loads.

Everything here is pure except the two cache helpers: the provenance
and ``drop`` checks, the base parser and :func:`merge_flow`. Merge
rules: stages merge by name key by key, transitions and gates by id (a
local entry replaces the base entry), a local ``order`` replaces the
base order, and adding is free. The merge never deletes: a base gate
goes only through ``flow.drop.gates`` and a base-enabled stage is
disabled only through ``flow.drop.stages``, so weakening a shared flow
always shows in the repo's own review. A base is one level: it may
declare only ``flow:``, without ``extends`` or ``drop``.
"""

from __future__ import annotations

import copy
import hashlib
import os
import re

from . import paths as _paths
from . import yamlmini
from .flow import DEFAULT_FLOW

__all__ = [
    "PROVENANCE_KEYS",
    "DROP_KEYS",
    "SOURCE_MAX_CHARS",
    "cache_reader",
    "digest_of",
    "mask_pins",
    "merge_flow",
    "parse_base",
    "pins_in",
    "split_source",
    "store_base",
    "validate_drop",
    "validate_provenance",
]

#: The keys of ``flow.extends``, all required.
PROVENANCE_KEYS = ("source", "revision", "digest")

#: The keys of ``flow.drop``: base gate ids and base stage names.
DROP_KEYS = ("gates", "stages")

#: Longest ``flow.extends.source`` accepted.
SOURCE_MAX_CHARS = 300

_SEGMENT = r"[A-Za-z0-9_.\-]+"
_SOURCE_RE = re.compile(
    rf"^(?P<repo>[A-Za-z0-9][A-Za-z0-9_.\-]*/{_SEGMENT})"
    rf":(?P<path>{_SEGMENT}(?:/{_SEGMENT})*)$")
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _err(problems, path, message):
    problems.append({"path": path, "message": message})


def split_source(source):
    """``(owner/repo, path)`` for a valid ``flow.extends.source``, or
    ``None``. A ``.`` or ``..`` segment is never valid, so the path
    stays inside the source repository."""
    if not isinstance(source, str) or len(source) > SOURCE_MAX_CHARS:
        return None
    match = _SOURCE_RE.match(source)
    if match is None:
        return None
    segments = match.group("repo").split("/") + \
        match.group("path").split("/")
    if any(segment in (".", "..") for segment in segments):
        return None
    return match.group("repo"), match.group("path")


def validate_provenance(problems, node):
    """Check a raw ``flow.extends``; append problems, never raise.

    Returns ``{"source", "revision", "digest"}`` when every value is
    well formed, else ``None``. Setup runs it on the unvalidated
    manifest before fetching, so no fetch or cache path is ever built
    from a value that fails it."""
    if not isinstance(node, dict):
        _err(problems, "flow.extends",
             "must be a mapping with source, revision and digest")
        return None
    before = len(problems)
    for key in node:
        if key not in PROVENANCE_KEYS:
            _err(problems, f"flow.extends.{key}",
                 "unknown field — flow.extends takes source, revision "
                 "and digest")
    source = node.get("source")
    if source is None:
        _err(problems, "flow.extends.source",
             "required — the base flow file as owner/repo:path")
    elif split_source(source) is None:
        _err(problems, "flow.extends.source",
             "must be owner/repo:path — a path inside the repository, "
             "with no '.' or '..' segment, at most "
             f"{SOURCE_MAX_CHARS} characters")
    revision = node.get("revision")
    if revision is None:
        _err(problems, "flow.extends.revision",
             "required — the full 40-hex commit SHA of the base flow")
    elif not isinstance(revision, str) or \
            not _REVISION_RE.match(revision):
        _err(problems, "flow.extends.revision",
             "must be a full 40-hex lowercase commit SHA — a branch, "
             "tag or short SHA can move, so it cannot pin a base flow")
    digest = node.get("digest")
    if digest is None:
        _err(problems, "flow.extends.digest",
             "required — sha256:<64 hex> of the base flow file")
    elif not isinstance(digest, str) or not _DIGEST_RE.match(digest):
        _err(problems, "flow.extends.digest",
             "must be sha256:<64 lowercase hex> — the SHA-256 of the "
             "base flow file's bytes")
    if len(problems) != before:
        return None
    return {key: node[key] for key in PROVENANCE_KEYS}


def validate_drop(problems, node):
    """Check a raw ``flow.drop``; append problems, never raise.

    Returns ``{"gates": [...], "stages": [...]}`` (empty lists for an
    absent key). yamlmini has no non-empty inline maps, so ``drop`` is
    written as a block map."""
    out = {key: [] for key in DROP_KEYS}
    if node is None:
        return out
    if not isinstance(node, dict):
        _err(problems, "flow.drop",
             "must be a mapping with gates and/or stages lists")
        return out
    for key, value in node.items():
        path = f"flow.drop.{key}"
        if key not in DROP_KEYS:
            _err(problems, path,
                 "unknown field — flow.drop takes gates and stages")
            continue
        if not isinstance(value, list) or not value:
            _err(problems, path,
                 "must be a non-empty list of base "
                 f"{'gate ids' if key == 'gates' else 'stage names'}")
            continue
        for i, item in enumerate(value):
            if not isinstance(item, str) or not item:
                _err(problems, f"{path}[{i}]",
                     "must be a non-empty string")
            elif item in out[key]:
                _err(problems, f"{path}[{i}]",
                     f"{item!r} is listed twice")
            else:
                out[key].append(item)
    return out


def parse_base(problems, data):
    """The ``flow:`` group of a base flow file's bytes; append problems
    (paths inside the base file) and return ``None`` when it is not one.

    A base is a yamlmini document whose only top-level key is ``flow``,
    and that flow neither extends nor drops — one level, so no chain or
    cycle can form."""
    try:
        doc = yamlmini.load(data.decode("utf-8"))
    except UnicodeDecodeError:
        _err(problems, "<root>", "the base flow file is not UTF-8 text")
        return None
    except yamlmini.ParseError as exc:
        _err(problems, "<root>",
             f"the base flow file does not parse: {exc}")
        return None
    if not isinstance(doc, dict) or "flow" not in doc:
        _err(problems, "flow",
             "a base flow file declares one top-level flow: group")
        return None
    for key in doc:
        if key != "flow":
            _err(problems, key,
                 "a base flow file declares only flow: — authorization, "
                 "skills and roles stay in the repo's own manifest")
    flow = doc["flow"]
    if not isinstance(flow, dict):
        _err(problems, "flow", "must be a mapping")
        return None
    for key in ("extends", "drop"):
        if key in flow:
            _err(problems, f"flow.{key}",
                 "a base flow cannot extend or drop from another base — "
                 "extends is one level only")
    return None if problems else flow


def _base_enables(base_stages, name):
    spec = base_stages.get(name)
    if not isinstance(spec, dict):
        spec = {}
    default = (DEFAULT_FLOW["stages"].get(name) or {}).get("enabled")
    return spec.get("enabled", default) is True


def _merge_by_id(base, local, declared):
    """Base entries, then the local ones replacing a base entry with the
    same id. A local section that is not a mapping is kept as written so
    flow validation names it (an empty one arrives here as ``{}``)."""
    if not declared:
        return copy.deepcopy(base)
    if not isinstance(local, dict):
        return copy.deepcopy(local)
    return {**copy.deepcopy(base), **copy.deepcopy(local)}


def _merge_stages(problems, base_stages, local, drop):
    if "stages" in local and not isinstance(local["stages"], dict):
        return copy.deepcopy(local["stages"])
    stages = copy.deepcopy(base_stages)
    for name, spec in (local.get("stages") or {}).items():
        spec = {} if spec is None else copy.deepcopy(spec)
        if isinstance(spec, dict) and spec.get("enabled") is False and \
                _base_enables(base_stages, name) and \
                name not in drop["stages"]:
            _err(problems, f"flow.stages.{name}.enabled",
                 f"the base flow enables {name!r} — list it under "
                 "flow.drop.stages to disable it, so the removal shows "
                 "in review")
        given = stages.get(name)
        if isinstance(spec, dict) and isinstance(given, dict):
            stages[name] = {**given, **spec}
        else:
            stages[name] = spec
    for name in drop["stages"]:
        if isinstance(stages.get(name), dict):
            stages[name] = {**stages[name], "enabled": False}
        elif name not in stages and _base_enables(base_stages, name):
            stages[name] = {"enabled": False}
    return stages


def merge_flow(problems, base, local, drop):
    """The resolved raw flow: ``base`` (from :func:`parse_base`) with the
    repo's ``local`` flow (without ``extends``/``drop``) applied, and
    ``drop`` (from :func:`validate_drop`) removing base entries.

    Pure: no input is mutated. Local mistakes against the base —
    disabling a base-enabled stage without listing it in
    ``flow.drop.stages``, or dropping a gate or stage the base does not
    declare — are appended to ``problems`` with their named paths. The
    caller validates the result with
    :func:`factory_kit.config.flow.validate_flow` like any declared
    flow."""
    base_stages = base.get("stages") \
        if isinstance(base.get("stages"), dict) else {}
    base_gates = base.get("gates") \
        if isinstance(base.get("gates"), dict) else {}
    for i, name in enumerate(drop["stages"]):
        # A stage the base leaves out keeps its default, so a default-on
        # stage is still one the base enables and can be dropped.
        if name not in base_stages and \
                not _base_enables(base_stages, name):
            _err(problems, f"flow.drop.stages[{i}]",
                 f"the base flow declares no stage {name!r} and does not "
                 "enable it by default")
    for i, gate_id in enumerate(drop["gates"]):
        if gate_id not in base_gates:
            _err(problems, f"flow.drop.gates[{i}]",
                 f"the base flow declares no gate {gate_id!r}")
    # An empty section (``gates:`` with nothing under it parses as
    # None) adds nothing: it must not replace the base entries, since a
    # removal goes only through flow.drop.
    local = {**local, **{key: {} for key in ("stages", "transitions",
                                              "gates")
                         if key in local and local[key] is None}}
    merged = {}
    if "order" in local or "order" in base:
        merged["order"] = copy.deepcopy(
            local["order"] if "order" in local else base["order"])
    if "stages" in local or "stages" in base or drop["stages"]:
        merged["stages"] = _merge_stages(problems, base_stages, local,
                                         drop)
    if "transitions" in local or "transitions" in base:
        merged["transitions"] = _merge_by_id(
            base.get("transitions") or {}, local.get("transitions"),
            "transitions" in local)
    if "gates" in local or "gates" in base:
        kept = {gate_id: spec for gate_id, spec in base_gates.items()
                if gate_id not in drop["gates"]}
        merged["gates"] = _merge_by_id(kept, local.get("gates"),
                                       "gates" in local)
    return merged


def digest_of(data):
    """The ``flow.extends.digest`` form of ``data``'s SHA-256."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def cache_reader(state_dir):
    """A cache-only base reader, the ``flow_base`` that
    :func:`factory_kit.config.schema.validate` takes: the cached bytes for
    ``(source, revision)`` under ``state_dir``, or ``None``. It never
    fetches, and the schema re-hashes whatever it returns."""
    def read(source, revision):
        try:
            with open(_paths.flow_cache_path(state_dir, source, revision),
                      "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None
    return read


def store_base(state_dir, provenance, data):
    """Cache fetched base bytes for ``provenance``; ``False``, with
    nothing written, unless they hash to its digest. Entries are never
    pruned: a rollback re-validates the previous revision from here."""
    if digest_of(data) != provenance["digest"]:
        return False
    target = _paths.flow_cache_path(state_dir, provenance["source"],
                                    provenance["revision"])
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    partial.write_bytes(data)
    os.replace(partial, target)
    return True


def pins_in(text):
    """The validated ``flow.extends`` pins of raw manifest ``text``, or
    ``None`` when it does not parse or has no well-formed pins. Used to
    mask the pins when the manifest itself fails to load."""
    try:
        raw = yamlmini.load(text)
    except yamlmini.ParseError:
        return None
    node = raw.get("flow") if isinstance(raw, dict) else None
    if not isinstance(node, dict) or "extends" not in node:
        return None
    return validate_provenance([], node["extends"])


def mask_pins(text, provenance):
    """``text`` with the validated ``flow.extends`` revision and digest
    hex replaced by placeholders, for the secret-canary scans: a pinned
    40-hex SHA and a 64-hex digest are provenance, not key material.
    Only those exact values are masked, so any other hex blob still
    trips the canary."""
    if not provenance:
        return text
    for value, label in (
            (provenance["revision"], "<flow.extends.revision>"),
            (provenance["digest"].split(":", 1)[1],
             "<flow.extends.digest>")):
        text = re.sub(rf"(?<![0-9A-Fa-f]){value}(?![0-9A-Fa-f])",
                      label, text)
    return text
