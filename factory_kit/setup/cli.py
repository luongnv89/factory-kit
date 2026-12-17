#!/usr/bin/env python3
"""``factory-setup`` CLI — the operator surface for reviewed setup.

PRD §4.1 install flow; issue #7 / Task 2.2. Wired by the
``skills/factory-setup`` skill; usable directly:

    python3 -m factory_kit.setup plan --repo /path/to/project
    python3 -m factory_kit.setup apply --repo . --plan plan.json \\
        --accepted-by <operator>
    python3 -m factory_kit.setup readiness --repo . [--readings rec.json]
    python3 -m factory_kit.setup status [--state setup-state.json]
    python3 -m factory_kit.setup uninstall --repo . [--out plan.json]
    python3 -m factory_kit.setup remove --repo . --plan plan.json \\
        --history retain|export|delete --accepted-by <operator>
    python3 -m factory_kit.setup upgrade --repo . --manifest new.yml \\
        [--out upgrade.json]         # read-only upgrade plan (F10)
    python3 -m factory_kit.setup migrate --repo . --plan upgrade.json \\
        --accepted-by <operator>     # fenced staged migration
    python3 -m factory_kit.setup repair --repo . --repaired-by <op>
    python3 -m factory_kit.setup rollback --repo . --rolled-back-by <op>

Exit codes (shared gi-* vocabulary):

    0  ok — plan produced / applied / readiness ``ready``
    1  verdict — not appliable, apply refused, readiness ``not-ready``
    2  usage error
    3  invalid input — unparsable plan/manifest/state
    4  cannot complete — the command could not run to an answer

State paths are checkout-aware (:func:`factory_kit.config.paths.checkout_state`):
an existing legacy profile store stays in place (``default`` resolves to
``~/.hermes/factory-kit/``, named profiles to
``~/.hermes/profiles/<profile>/factory-kit/``), while a fresh git checkout
claims independent XDG state only at a real writer boundary. ``--state`` and
``--registrations`` override them for tests and alternate locations.
``remove`` additionally accepts ``--intake-db`` for the durable intake
store — required when ``--history export|delete`` must touch task
history (F08 A4). ``upgrade``/``migrate`` accept the same flag so the
generation fence can commit over live work (F10 A2).

A manifest whose flow extends a base (#91) needs that base in the state
directory's cache. ``plan``, ``readiness`` and ``upgrade`` fetch it there
through the remote port — the only place a base is ever fetched — and
every load re-verifies it. ``--state-dir`` names the directory; it
defaults to the folder holding ``--registrations``, else the checkout-aware
state directory, which is also ``factory-run``'s default.

Two front ends share this module (epic #174, issue #179). Each command
is a ``run_<command>(args, note)`` core that returns an :class:`Outcome`
(its exit code and the JSON payload, if any) and reports stderr lines
through ``note(level, text)`` at the point they happen. The
``cmd_<command>(args)`` wrappers here print exactly what this CLI has
always printed; ``factorykit setup`` (:mod:`factory_kit.cli.commands.setup`)
calls the same cores and renders the payload itself. Both build their
arguments with :func:`register_subcommands`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from factory_kit import VERSION
from factory_kit.config import flow_extends, yamlmini
from factory_kit.config import paths as state_paths
from factory_kit.config.registration import RegistrationStore
from factory_kit.config.schema import (ConfigError, FlowBaseError,
                                       load_manifest_file,
                                       publication_identity)
from factory_kit.durable.store import IntakeStore
from factory_kit.publication.credentials import env_ref_name
from factory_kit.publication.remote import GhCliRemote, RemoteError

from . import apply as apply_mod
from . import ownership
from . import plan as plan_mod
from . import readiness as readiness_mod
from . import remove as remove_mod
from . import repair as repair_mod
from . import upgrade as upgrade_mod


def _emit(payload):
    print(json.dumps(payload, indent=2, sort_keys=True))


@dataclass(frozen=True)
class Outcome:
    """What one setup command produced: its exit ``code`` and the JSON
    ``payload`` the command prints on stdout — ``None`` when it prints
    nothing there (an error, or a plan written to ``--out``)."""

    code: int
    payload: dict | None = None


def _stderr_note(level, text):
    """This CLI's stderr line for a core's note: ``✗`` before an
    ``error``, ``○`` before an ``info`` note."""
    mark = "✗" if level == "error" else "○"
    print(f"{mark} {text}", file=sys.stderr)


def _print_outcome(outcome):
    """Print ``outcome``'s payload as this CLI always has; return its
    exit code."""
    if outcome.payload is not None:
        _emit(outcome.payload)
    return outcome.code


def _state_info(args, *, initialize=False):
    """The explicit or checkout-aware state location for these args."""
    explicit = getattr(args, "state_dir", None)
    if explicit and getattr(args, "state_dir_source", None) != "checkout":
        return state_paths.CheckoutState(Path(explicit), "explicit")
    if getattr(args, "state", None) and getattr(args, "registrations", None):
        return state_paths.CheckoutState(
            Path(args.registrations).parent, "explicit")
    return state_paths.checkout_state(
        getattr(args, "repo", None), getattr(args, "profile", "default"),
        initialize=initialize)


def _claim_checkout_state(args):
    """Claim independent checkout state at the first real write.

    Explicit per-file setup ledgers keep winning: when both are named,
    no checkout binding is needed at all. Otherwise a git checkout
    without legacy ownership publishes (or joins) its binding now —
    after the plan has validated — and the args are pinned to the
    resulting directory so every file of this apply uses the same one.
    """
    if (getattr(args, "state_dir", None) and
            getattr(args, "state_dir_source", None) != "checkout") or \
            (getattr(args, "state", None) and
             getattr(args, "registrations", None)):
        return
    state = _state_info(args, initialize=True)
    if state.kind in ("legacy", "checkout"):
        args.state_dir = str(state.path)
        args.state_dir_source = state.kind + "-claimed"
    return state


def _state_path(args):
    if getattr(args, "state", None):
        return args.state
    return str(Path(_state_info(args).path) / "setup-state.json")


def _registrations_path(args):
    if getattr(args, "registrations", None):
        return args.registrations
    return str(Path(_state_info(args).path) / "registrations.json")


#: ``--state-dir`` help, shared by every command that loads a manifest.
_STATE_DIR_HELP = ("state directory holding the flow.extends base cache "
                   "(default: the --registrations folder, else the "
                   "checkout-aware state directory, as for factory-run)")


def _state_dir(args, *, initialize=False):
    """The state directory the base-flow cache lives in — the one
    ``factory-run --state-dir`` reads. In the legacy entry point an
    explicit registrations file keeps its historical meaning for the
    cache: the cache is beside that file unless --state-dir says otherwise.
    """
    if getattr(args, "state_dir", None) and \
            getattr(args, "state_dir_source", None) != "checkout":
        return str(_state_info(args, initialize=initialize).path)
    if getattr(args, "registrations", None):
        return str(Path(args.registrations).parent)
    return str(_state_info(args, initialize=initialize).path)


def _flow_memory(args):
    """An in-memory base-flow cache for an unbound preview, else None.

    A read-only resolution must never create the independent checkout's
    durable home just to inspect a plan. Disk cache behavior is unchanged
    for explicit, legacy and binding-owned state directories.
    """
    if getattr(args, "registrations", None):
        return None
    info = _state_info(args)
    if info.kind == "preview" and Path(_state_dir(args)) == info.path:
        return {}
    return None


def _flow_reader(state_dir, memory):
    disk = flow_extends.cache_reader(state_dir)
    if memory is None:
        return disk

    def read(source, revision):
        return disk(source, revision) or memory.get((source, revision))
    return read


def _unbound_preview_refusal(args, note, action):
    """Refuse a mutation against an unbound checkout preview.

    Removal, migration, repair and rollback act on state that already
    exists; they are not ownership-claiming writer boundaries. Without
    that state there is nothing safe to mutate, and the deterministic
    preview must never become a live store.
    """
    if _state_info(args).kind == "preview":
        note("error", f"cannot {action}: this checkout has no bound "
             "factory state; pass --state-dir explicitly or choose the "
             "owning state first")
        return Outcome(3)
    return None


def _persist_flow_memory(memory, state_dir):
    """Move base bytes fetched read-through into a newly claimed cache."""
    if not memory:
        return
    for (source, revision), data in memory.items():
        flow_extends.store_base(
            state_dir,
            {"source": source, "revision": revision,
             "digest": flow_extends.digest_of(data)}, data)


def _fetch_flow_base(repo, manifest_path, state_dir, memory=None):
    """Cache the ``flow.extends`` base of the manifest at
    ``manifest_path`` (#91). Returns ``None`` when there is nothing to
    do or the base is now cached, else ``(code, message)`` naming why it
    could not be. A manifest that does not parse, or whose pins are
    malformed, is left to validation, which names its problems: no
    fetch or cache path is ever built from an unchecked pin."""
    try:
        raw = yamlmini.load_file(manifest_path)
    except (OSError, UnicodeDecodeError, yamlmini.ParseError):
        return None
    node = raw.get("flow") if isinstance(raw, dict) else None
    if not isinstance(node, dict) or "extends" not in node:
        return None
    pins = flow_extends.validate_provenance([], node["extends"])
    if pins is None:
        return None
    identity = raw.get("identity") if isinstance(raw.get("identity"),
                                                 dict) else {}
    return _fetch_flow_pins(repo, identity, pins, state_dir, memory=memory)


def _fetch_flow_pins(repo, identity, pins, state_dir, memory=None):
    """Fetch and cache one validated ``flow.extends`` pin, if needed."""
    cached = flow_extends.cache_reader(state_dir)(pins["source"],
                                                  pins["revision"])
    if cached is not None and \
            flow_extends.digest_of(cached) == pins["digest"]:
        return None
    remote = GhCliRemote(identity.get("repo_id"),
                         f"{identity.get('owner')}/{identity.get('name')}",
                         cwd=repo)
    source_repo, path = flow_extends.split_source(pins["source"])
    try:
        data = remote.read_file_at(source_repo, path, pins["revision"])
    except RemoteError as exc:
        return ("flow-base-missing",
                f"could not fetch the base flow {pins['source']}: {exc}")
    if memory is not None:
        if flow_extends.digest_of(data) != pins["digest"]:
            return ("flow-base-digest-mismatch",
                    f"the base flow {pins['source']} at the pinned revision "
                    "does not hash to flow.extends.digest — nothing cached")
        memory[(pins["source"], pins["revision"])] = data
        return None
    if not flow_extends.store_base(state_dir, pins, data):
        return ("flow-base-digest-mismatch",
                f"the base flow {pins['source']} at the pinned revision "
                "does not hash to flow.extends.digest — nothing cached")
    return None


def _report_fetch(failure, note):
    if failure is not None:
        note("error", f"flow.extends: {failure[1]}")


def _load_plan(path, note):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        note("error", f"cannot read plan {path}: {exc}")
        return None


def _manifest_path(args):
    return args.manifest or str(Path(args.repo) / plan_mod.MANIFEST_PATH)


def _load_effective(args, flow_base, note):
    """The validated manifest behind a plan or readiness run. An
    unusable ``flow.extends`` base propagates as :class:`FlowBaseError`
    — readiness reports it as a named blocker."""
    manifest_path = _manifest_path(args)
    try:
        return load_manifest_file(manifest_path, flow_base=flow_base)
    except FlowBaseError:
        raise
    except FileNotFoundError:
        note("error", f"no manifest at {manifest_path} — supply --manifest")
    except ConfigError as exc:
        note("error", f"{exc}")
    except Exception as exc:  # ParseError, UnicodeDecodeError
        note("error", f"cannot parse {manifest_path}: {exc}")
    return None


def run_plan(args, note):
    state_dir = _state_dir(args)
    memory = _flow_memory(args)
    _report_fetch(_fetch_flow_base(args.repo, _manifest_path(args),
                                   state_dir, memory=memory), note)
    try:
        plan = plan_mod.inspect(
            args.repo,
            manifest_source=args.manifest,
            flow_base=_flow_reader(state_dir, memory))
    except (plan_mod.PlanError, OSError) as exc:
        note("error", f"inspection failed: {exc}")
        return Outcome(4)
    plan["review_hint"] = (
        "review entries[] — every proposed byte is inline; accept with "
        "`python3 -m factory_kit.setup apply --plan <file> "
        "--accepted-by <you>`")
    code = 0 if plan["appliable"] else 1
    if args.out:
        Path(args.out).write_text(
            json.dumps(plan, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        note("info", f"plan written to {args.out} "
                     f"(digest {plan['plan_digest'][:12]}…)")
        return Outcome(code)
    return Outcome(code, plan)


def run_apply(args, note):
    plan = _load_plan(args.plan, note)
    if plan is None:
        return Outcome(3)
    try:
        accepted = plan_mod.accept(plan, args.accepted_by)
        # apply_plan re-checks these review gates before writing; check
        # them before claiming storage too, so a modified or conflicted
        # plan cannot even mint the checkout binding it would have used.
        if plan_mod.plan_digest(accepted) != accepted.get("plan_digest") or \
                accepted.get("conflicts") or \
                not (accepted.get("manifest") or {}).get("effective"):
            raise plan_mod.PlanError(
                "plan digest does not match its contents — the plan was "
                "modified after generation; re-inspect")
    except plan_mod.PlanError as exc:
        note("error", f"plan refused: {exc}")
        return Outcome(1)
    try:
        claimed = _claim_checkout_state(args)
    except state_paths.StateError as exc:
        note("error", f"checkout state error: {exc}")
        return Outcome(3)
    effective = (accepted.get("manifest") or {}).get("effective") or {}
    pins = (effective.get("flow") or {}).get("extends")
    if pins and claimed is not None and claimed.kind == "checkout":
        failure = _fetch_flow_pins(
            args.repo, effective.get("identity") or {}, pins,
            _state_dir(args))
        if failure is not None:
            note("error", f"flow.extends: {failure[1]}")
            return Outcome(4)
    store = ownership.SetupStore(_state_path(args))
    if plan["manifest"].get("effective"):
        try:
            store.set_project_id(
                plan["manifest"]["effective"]["identity"]["repo_id"])
        except ownership.OwnershipError as exc:
            note("error", f"{exc}")
            return Outcome(3)
    registration_store = RegistrationStore(_registrations_path(args))
    schema_version = (plan["manifest"].get("effective") or {}) \
        .get("factory_kit", 1)
    try:
        result = apply_mod.apply_plan(
            accepted, args.repo, store,
            registration_store=registration_store,
            supported_versions=[f"factory-kit/{VERSION}",
                                f"manifest/{schema_version}"])
    except apply_mod.SetupError as exc:
        note("error", f"apply refused: {exc}")
        return Outcome(1)
    except ownership.OwnershipError as exc:
        note("error", f"setup state error: {exc}")
        return Outcome(3)
    return Outcome(0 if not result["effective_diff"] else 1, result)


def _capture_publication_env(publication):
    """Move the publication token's ``env:`` variable out of
    ``os.environ`` into a private mapping before readiness collects, so
    no probe it spawns (Hermes, Vercel, the operator's gh) inherits the
    token; only the publication probe reads it from the mapping. The
    run CLI does the same before it starts any subprocess."""
    captured = {}
    name = env_ref_name((publication or {}).get("token"))
    if name is not None and name in os.environ:
        captured[name] = os.environ.pop(name)
    return captured


def run_readiness(args, note):
    state_dir = _state_dir(args)
    memory = _flow_memory(args)
    failure = _fetch_flow_base(args.repo, _manifest_path(args), state_dir,
                               memory=memory)
    try:
        effective = _load_effective(
            args, _flow_reader(state_dir, memory), note)
    except FlowBaseError as exc:
        if failure is not None:
            exc = FlowBaseError(failure[0], [{"path": "flow.extends",
                                              "message": failure[1]}],
                                repo_id=exc.repo_id)
        try:
            _claim_checkout_state(args)
        except state_paths.StateError as state_exc:
            note("error", f"checkout state error: {state_exc}")
            return Outcome(3)
        _persist_flow_memory(memory, _state_dir(args))
        report = readiness_mod.record_flow_base_blocked(
            error=exc, store=ownership.SetupStore(_state_path(args)),
            registration_store=RegistrationStore(
                _registrations_path(args)))
        return Outcome(1, report)
    if effective is None:
        return Outcome(3)
    readings = None
    if args.readings:
        try:
            readings = json.loads(
                Path(args.readings).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            note("error", f"cannot read readings {args.readings}: {exc}")
            return Outcome(4)
    try:
        _claim_checkout_state(args)
    except state_paths.StateError as exc:
        note("error", f"checkout state error: {exc}")
        return Outcome(3)
    _persist_flow_memory(memory, _state_dir(args))
    store = ownership.SetupStore(_state_path(args))
    registration_store = RegistrationStore(_registrations_path(args))
    collector = None
    if readings is None:
        publication_environ = _capture_publication_env(
            publication_identity(effective))

        def collector():
            return readiness_mod.collect_readings(
                repo=args.repo_name,
                hermes_bin=args.hermes_bin,
                hermes_home=args.hermes_home,
                effective=effective, repo_root=args.repo,
                publication_environ=publication_environ)
    report = readiness_mod.run_setup_checked(
        project_id=effective["identity"]["repo_id"],
        effective=effective,
        store=store,
        registration_store=registration_store,
        supported_versions=[f"factory-kit/{VERSION}",
                            f"manifest/{effective['factory_kit']}"],
        readings=readings, collector=collector)
    return Outcome(0 if report["verdict"] == "ready" else 1, report)


def _intake_store(args):
    """Open the durable intake store when a path resolves, else None.

    Without ``intake_db`` the profile's ``intake.db`` is used when it
    exists, unless ``args.intake_fallback`` is false: ``factorykit setup``
    keeps every setup file under its own state directory."""
    path = getattr(args, "intake_db", None) or None
    if path is None and getattr(args, "intake_fallback", True):
        candidate = _state_info(args).path / "intake.db"
        path = str(candidate) if candidate.is_file() else None
    if path is None:
        return None
    return IntakeStore(path)


def run_uninstall(args, note):
    """Read-only: emit the reviewable removal plan (F08 A1)."""
    try:
        store = ownership.SetupStore(_state_path(args))
    except ownership.OwnershipError as exc:
        note("error", f"{exc}")
        return Outcome(3)
    try:
        plan = remove_mod.inspect_removal(
            args.repo, store,
            registration_store=RegistrationStore(
                _registrations_path(args)),
            intake_store=_intake_store(args))
    except (remove_mod.RemovalError, OSError) as exc:
        note("error", f"removal inspection failed: {exc}")
        return Outcome(4)
    # Operator-supplied reviewed resolutions — stamped INTO the plan so
    # the digest re-keys over them and acceptance binds them (A2).
    for spec in args.resolution or []:
        if "=" not in spec:
            note("error", f"--resolution expects entry-id=value, got "
                          f"{spec!r}")
            return Outcome(2)
        entry_id, resolution = spec.split("=", 1)
        matched = False
        for entry in plan["files"]:
            if entry["id"] == entry_id:
                entry["resolution"] = resolution
                matched = True
        if not matched:
            note("error", f"--resolution names unknown entry {entry_id!r}")
            return Outcome(2)
    if args.resolution:
        plan["removal_digest"] = remove_mod.removal_digest(plan)
    plan["review_hint"] = (
        "review files[]/remote_effects[]/previews[]/authority — apply "
        "with `python3 -m factory_kit.setup remove --plan <file> "
        "--history retain|export|delete --accepted-by <you>`")
    code = 0 if plan["appliable"] else 1
    if args.out:
        Path(args.out).write_text(
            json.dumps(plan, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        note("info", f"removal plan written to {args.out} "
                     f"(digest {plan['removal_digest'][:12]}…)")
        return Outcome(code)
    return Outcome(code, plan)


def run_remove(args, note):
    plan = _load_plan(args.plan, note)
    if plan is None:
        return Outcome(3)
    try:
        accepted = remove_mod.accept_removal(
            plan, args.accepted_by, history=args.history)
    except remove_mod.RemovalError as exc:
        note("error", f"removal plan refused: {exc}")
        return Outcome(1)
    refused = _unbound_preview_refusal(args, note, "remove setup")
    if refused is not None:
        return refused
    try:
        store = ownership.SetupStore(_state_path(args))
    except ownership.OwnershipError as exc:
        note("error", f"{exc}")
        return Outcome(3)
    try:
        result = remove_mod.apply_removal(
            accepted, args.repo, store,
            registration_store=RegistrationStore(
                _registrations_path(args)),
            intake_store=_intake_store(args),
            export_path=args.export_path)
    except remove_mod.RemovalError as exc:
        note("error", f"removal refused: {exc}")
        return Outcome(1)
    except ownership.OwnershipError as exc:
        note("error", f"setup state error: {exc}")
        return Outcome(3)
    return Outcome(0 if result["outcome"] in ("removed",
                                              "nothing-to-remove") else 1,
                   result)


def run_upgrade(args, note):
    """Read-only: emit the reviewable upgrade plan (F10 A1)."""
    try:
        store = ownership.SetupStore(_state_path(args))
    except ownership.OwnershipError as exc:
        note("error", f"{exc}")
        return Outcome(3)
    # Operator-supplied reviewed resolutions — parsed BEFORE inspection
    # so they generate inside the plan and the digest binds them (A4).
    resolutions = {}
    for spec in args.resolution or []:
        if "=" not in spec:
            note("error", f"--resolution expects entry-id=value, got "
                          f"{spec!r}")
            return Outcome(2)
        entry_id, resolution = spec.split("=", 1)
        resolutions[entry_id] = resolution
    state_dir = _state_dir(args)
    memory = _flow_memory(args)
    installed = str(Path(args.repo) / plan_mod.MANIFEST_PATH)
    for manifest_path in dict.fromkeys((installed, _manifest_path(args))):
        _report_fetch(_fetch_flow_base(args.repo, manifest_path,
                                       state_dir, memory=memory), note)
    try:
        plan = upgrade_mod.inspect_upgrade(
            args.repo, store,
            manifest_source=args.manifest,
            registration_store=RegistrationStore(
                _registrations_path(args)),
            intake_store=_intake_store(args),
            resolutions=resolutions or None,
            flow_base=_flow_reader(state_dir, memory))
    except (upgrade_mod.UpgradeError, OSError) as exc:
        note("error", f"upgrade inspection failed: {exc}")
        return Outcome(4)
    known = {entry["id"] for entry in plan["files"]}
    for entry_id in resolutions:
        if entry_id not in known:
            note("error", f"--resolution names unknown entry {entry_id!r}")
            return Outcome(2)
    plan["review_hint"] = (
        "review files[]/entries[]/compatibility[]/migration_steps[]/"
        "rollback — apply with `python3 -m factory_kit.setup migrate "
        "--plan <file> --accepted-by <you>`")
    code = 0 if plan["appliable"] else 1
    if args.out:
        Path(args.out).write_text(
            json.dumps(plan, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        note("info", f"upgrade plan written to {args.out} "
                     f"(digest {plan['upgrade_digest'][:12]}…)")
        return Outcome(code)
    return Outcome(code, plan)


def run_migrate(args, note):
    """Apply an accepted upgrade plan across durable boundaries (A2)."""
    plan = _load_plan(args.plan, note)
    if plan is None:
        return Outcome(3)
    try:
        accepted = upgrade_mod.accept_upgrade(plan, args.accepted_by)
    except upgrade_mod.UpgradeError as exc:
        note("error", f"upgrade plan refused: {exc}")
        return Outcome(1)
    refused = _unbound_preview_refusal(args, note, "migrate setup")
    if refused is not None:
        return refused
    try:
        store = ownership.SetupStore(_state_path(args))
    except ownership.OwnershipError as exc:
        note("error", f"{exc}")
        return Outcome(3)
    try:
        result = upgrade_mod.apply_upgrade(
            accepted, args.repo, store,
            registration_store=RegistrationStore(
                _registrations_path(args)),
            intake_store=_intake_store(args),
            flow_base=flow_extends.cache_reader(_state_dir(args)))
    except upgrade_mod.UpgradeError as exc:
        note("error", f"upgrade refused: {exc}")
        return Outcome(1)
    except ownership.OwnershipError as exc:
        note("error", f"setup state error: {exc}")
        return Outcome(3)
    return Outcome(0 if result["outcome"] in ("upgraded",
                                              "already-upgraded") else 1,
                   result)


def run_repair(args, note):
    """Restore interrupted migrations to their validated checkpoint —
    or park them with a specific conflict (F10 A3)."""
    refused = _unbound_preview_refusal(args, note, "repair setup")
    if refused is not None:
        return refused
    try:
        store = ownership.SetupStore(_state_path(args))
    except ownership.OwnershipError as exc:
        note("error", f"{exc}")
        return Outcome(3)
    try:
        result = repair_mod.repair_migration(
            args.repo, store,
            registration_store=RegistrationStore(
                _registrations_path(args)),
            migration_id=args.migration_id,
            repaired_by=args.repaired_by)
    except repair_mod.RepairError as exc:
        note("error", f"repair: {exc}")
        return Outcome(1)
    except ownership.OwnershipError as exc:
        note("error", f"setup state error: {exc}")
        return Outcome(3)
    outcomes = {r["outcome"] for r in result.get("repairs", [result])}
    return Outcome(0 if outcomes <= {"repaired", "already-sealed"} else 1,
                   result)


def run_rollback(args, note):
    """Restore the previous validated registration/configuration —
    the documented F10 rollback (A5)."""
    refused = _unbound_preview_refusal(args, note, "roll back setup")
    if refused is not None:
        return refused
    try:
        store = ownership.SetupStore(_state_path(args))
    except ownership.OwnershipError as exc:
        note("error", f"{exc}")
        return Outcome(3)
    try:
        result = upgrade_mod.rollback_upgrade(
            args.repo, store,
            RegistrationStore(_registrations_path(args)),
            migration_id=args.migration_id,
            rolled_back_by=args.rolled_back_by)
    except (upgrade_mod.UpgradeError, ownership.OwnershipError) as exc:
        note("error", f"rollback: {exc}")
        return Outcome(1)
    return Outcome(0 if result["outcome"] in ("restored",
                                              "already-rolled-back") else 1,
                   result)


def run_status(args, note):
    try:
        store = ownership.SetupStore(_state_path(args))
    except ownership.OwnershipError as exc:
        note("error", f"{exc}")
        return Outcome(3)
    report = {
        "project_id": store.project_id,
        "ownership": store.owned_files(),
        "remote_effects": store.effects(),
        "applied_plans": store.applied_plans(),
        "migrations": store.migrations(),
        "open_migrations": sorted(store.open_migrations()),
        "events": store.events(),
    }
    if args.repo:
        # Re-verify each owned checksum on disk: user-modified is a
        # finding (preserved work), never an error.
        report["ownership_state"] = {
            path: store.verify_file(args.repo, path)
            for path in store.owned_files()}
    return Outcome(0, report)


# -- the old CLI's commands: the cores, printed as they always were -------

def cmd_plan(args):
    return _print_outcome(run_plan(args, _stderr_note))


def cmd_apply(args):
    return _print_outcome(run_apply(args, _stderr_note))


def cmd_readiness(args):
    return _print_outcome(run_readiness(args, _stderr_note))


def cmd_status(args):
    return _print_outcome(run_status(args, _stderr_note))


def cmd_uninstall(args):
    return _print_outcome(run_uninstall(args, _stderr_note))


def cmd_remove(args):
    return _print_outcome(run_remove(args, _stderr_note))


def cmd_upgrade(args):
    return _print_outcome(run_upgrade(args, _stderr_note))


def cmd_migrate(args):
    return _print_outcome(run_migrate(args, _stderr_note))


def cmd_repair(args):
    return _print_outcome(run_repair(args, _stderr_note))


def cmd_rollback(args):
    return _print_outcome(run_rollback(args, _stderr_note))


#: Each command's core, by subcommand name, in the order
#: :func:`register_subcommands` adds them.
CORES = {
    "plan": run_plan,
    "apply": run_apply,
    "readiness": run_readiness,
    "status": run_status,
    "uninstall": run_uninstall,
    "remove": run_remove,
    "upgrade": run_upgrade,
    "migrate": run_migrate,
    "repair": run_repair,
    "rollback": run_rollback,
}

#: The old CLI's handler for each subcommand.
_COMMANDS = {
    "plan": cmd_plan,
    "apply": cmd_apply,
    "readiness": cmd_readiness,
    "status": cmd_status,
    "uninstall": cmd_uninstall,
    "remove": cmd_remove,
    "upgrade": cmd_upgrade,
    "migrate": cmd_migrate,
    "repair": cmd_repair,
    "rollback": cmd_rollback,
}


def register_subcommands(sub, *, parent=None, funcs=None):
    """Add the ten setup subcommands to the subparsers ``sub``.

    With ``parent`` None this is the ``factory-setup`` tree of
    :func:`main`, each command handled by its ``cmd_<command>``. With
    ``parent`` (the global options of ``factorykit``,
    :func:`factory_kit.cli.options.global_parent`) each subparser takes
    it as a parent and leaves out ``--repo`` and ``--state-dir``,
    which the parent defines, and its ``func`` is ``funcs[<command>]``.
    """
    parents = [] if parent is None else [parent]

    def add(name, **kwargs):
        return sub.add_parser(name, parents=parents, **kwargs)

    def _bind(p, name):
        p.set_defaults(func=_COMMANDS[name] if funcs is None
                       else funcs[name])

    def _state_dir_arg(p):
        if parent is None:
            p.add_argument("--state-dir", help=_STATE_DIR_HELP)

    p = add("plan", help="inspect a repository and emit the "
                         "reviewable additive plan (read-only)")
    if parent is None:
        p.add_argument("--repo", required=True, help="repository root")
    p.add_argument("--manifest", help="candidate .factory-kit.yml "
                                      "(default: <repo>/.factory-kit.yml)")
    p.add_argument("--out", help="write the plan JSON here instead of "
                                 "stdout")
    _state_dir_arg(p)
    _bind(p, "plan")

    p = add("apply", help="apply an accepted plan "
                          "(additive + idempotent)")
    if parent is None:
        p.add_argument("--repo", required=True)
    p.add_argument("--plan", required=True, help="plan JSON from `plan`")
    p.add_argument("--accepted-by", required=True,
                   help="operator identity accepting the reviewed plan")
    p.add_argument("--state", help="setup-state.json override")
    p.add_argument("--registrations", help="registrations.json override")
    _state_dir_arg(p)
    _bind(p, "apply")

    p = add("readiness", help="run substantive readiness and "
                              "record setup_checked")
    if parent is None:
        p.add_argument("--repo", required=True)
    p.add_argument("--repo-name", help="owner/name for repo probes "
                                       "(default: origin remote)")
    p.add_argument("--manifest", help="manifest path")
    p.add_argument("--readings", help="recorded readings JSON "
                                      "(default: live collection)")
    p.add_argument("--hermes-bin", default="hermes")
    p.add_argument("--hermes-home")
    p.add_argument("--state")
    p.add_argument("--registrations")
    _state_dir_arg(p)
    _bind(p, "readiness")

    p = add("status", help="dump the setup ledger")
    if parent is None:
        p.add_argument("--repo", help="re-verify owned files against this "
                                      "repository root")
    p.add_argument("--state")
    _state_dir_arg(p)
    _bind(p, "status")

    p = add("uninstall", help="emit the reviewable removal "
                              "plan (read-only, F08)")
    if parent is None:
        p.add_argument("--repo", required=True)
    p.add_argument("--state")
    p.add_argument("--registrations")
    p.add_argument("--intake-db", help="durable intake store path "
                                       "(default: profile intake.db "
                                       "when present)")
    p.add_argument("--out", help="write the plan JSON here instead of "
                                 "stdout")
    p.add_argument("--resolution", action="append", metavar="ID=VALUE",
                   help="stamp a reviewed resolution onto a file "
                        "entry (e.g. file:.factory-kit.yml=discard) — "
                        "the digest re-keys over it so acceptance "
                        "binds the resolution")
    _state_dir_arg(p)
    _bind(p, "uninstall")

    p = add("remove", help="apply an accepted removal plan "
                           "(fenced + ownership-aware)")
    if parent is None:
        p.add_argument("--repo", required=True)
    p.add_argument("--plan", required=True,
                   help="removal plan JSON from `uninstall`")
    p.add_argument("--history", required=True,
                   choices=list(remove_mod.HISTORY_CHOICES),
                   help="explicit task-history choice (F08 A4)")
    p.add_argument("--accepted-by", required=True,
                   help="operator identity accepting the reviewed plan")
    p.add_argument("--export-path", help="where --history export writes "
                                         "the repo-scoped history JSON")
    p.add_argument("--state")
    p.add_argument("--registrations")
    p.add_argument("--intake-db")
    _state_dir_arg(p)
    _bind(p, "remove")

    p = add("upgrade", help="emit the reviewable versioned "
                            "upgrade plan (read-only, F10)")
    if parent is None:
        p.add_argument("--repo", required=True)
    p.add_argument("--manifest", help="candidate .factory-kit.yml "
                                      "(default: the installed bytes — "
                                      "a re-affirming no-change plan)")
    p.add_argument("--state")
    p.add_argument("--registrations")
    p.add_argument("--intake-db")
    p.add_argument("--out", help="write the plan JSON here instead of "
                                 "stdout")
    p.add_argument("--resolution", action="append", metavar="ID=VALUE",
                   help="stamp a reviewed resolution onto a file "
                        "entry (e.g. file:.factory-kit.yml=discard) — "
                        "the digest re-keys over it so acceptance "
                        "binds the resolution")
    _state_dir_arg(p)
    _bind(p, "upgrade")

    p = add("migrate", help="apply an accepted upgrade plan "
                            "(fenced staged migration, F10)")
    if parent is None:
        p.add_argument("--repo", required=True)
    p.add_argument("--plan", required=True,
                   help="upgrade plan JSON from `upgrade`")
    p.add_argument("--accepted-by", required=True,
                   help="operator identity accepting the reviewed plan")
    p.add_argument("--state")
    p.add_argument("--registrations")
    p.add_argument("--intake-db")
    _state_dir_arg(p)
    _bind(p, "migrate")

    p = add("repair", help="restore interrupted migrations "
                           "to the validated checkpoint or "
                           "park with a conflict (F10)")
    if parent is None:
        p.add_argument("--repo", required=True)
    p.add_argument("--migration-id", help="repair only this migration "
                                          "(default: every open "
                                          "migration)")
    p.add_argument("--repaired-by", required=True,
                   help="operator identity performing the repair")
    p.add_argument("--state")
    p.add_argument("--registrations")
    _state_dir_arg(p)
    _bind(p, "repair")

    p = add("rollback", help="restore the previous validated "
                             "registration/configuration "
                             "(documented F10 rollback)")
    if parent is None:
        p.add_argument("--repo", required=True)
    p.add_argument("--migration-id", help="roll back this migration "
                                          "(default: the most recent "
                                          "checkpointed one)")
    p.add_argument("--rolled-back-by", required=True,
                   help="operator identity performing the rollback")
    p.add_argument("--state")
    p.add_argument("--registrations")
    _state_dir_arg(p)
    _bind(p, "rollback")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="factory-setup",
        description="Reviewed additive setup and substantive readiness "
                    "(issue #7 / F01)")
    parser.add_argument("--profile", default="default",
                        help="operator profile for state paths")
    sub = parser.add_subparsers(dest="command", required=True)
    register_subcommands(sub)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except state_paths.StateError as exc:
        print(f"✗ checkout state error: {exc}", file=sys.stderr)
        return 3
