#!/usr/bin/env python3
"""``factory-run`` CLI — the live driver surface (``python3 -m
factory_kit.run``).

    python3 -m factory_kit.run tick --repo /path [--board slug]
                                  [--json]
    python3 -m factory_kit.run watch --repo /path [--board slug]
                                  [--interval 30] [--max-passes N]
                                  [--until-idle] [--json]
    python3 -m factory_kit.run status --repo /path [--json]
    python3 -m factory_kit.run approve --repo /path --request ID
                                       [--actor LOGIN]
        (ID is a merge request id or a gate request id, ``gate-…``;
        each goes to its own approval track)
    python3 -m factory_kit.run reject --repo /path --request ID
                                      [--actor LOGIN] [--reason TEXT]
    python3 -m factory_kit.run retry --repo /path --issue N
                                     [--actor LOGIN]
    python3 -m factory_kit.run triage-confirm --repo /path --issue N
                                              [--actor LOGIN]
        (re-confirms an opted-in issue whose stored triage verdict is
        ``needs-human``, so the lane dispatches it — #104)
    python3 -m factory_kit.run override --repo /path --issue N
                                        --skip triage[,plan]
                                        --reason prototype|operator-authored|re-run
                                        [--actor LOGIN]
        (an operator-only, per-task flow override that skips optional
        stages for one issue's current work — #92; see
        :mod:`factory_kit.run.override`)

Exit codes (the setup vocabulary):

    0  ok — tick ran / approved / rejected / re-confirmed / override
       recorded
    1  refused or denied — build refusal, driver already running, a
       denied decision, a refused override (a stage that cannot be
       skipped is refused by name, with a ``flow_override_denied``
       event)
    2  usage error
    3  invalid input — unparsable manifest/state
    4  unable — the command could not run to an answer

``--profile``/``--state-dir`` resolve the shared checkout-aware state
directory through :func:`factory_kit.config.paths.checkout_state` — the same
``registrations.json``/``intake.db`` ``factory-setup`` writes
(``--state-dir`` always wins). ``tick``/``watch`` claim an unbound checkout
at this first write, then take an exclusive
``flock`` on ``<state-dir>/run.lock``: a second driver exits
``driver-already-running`` rather than double-driving the lane.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from factory_kit.config import flow_extends
from factory_kit.config import paths as state_paths
from factory_kit.config import schema
from factory_kit.config.flow import flow_of
from factory_kit.config.registration import RegistrationStore
from factory_kit.config.schema import (
    PREVIEW_PROVIDER_NONE,
    ConfigError,
    FlowBaseError,
    load_manifest_file,
    publication_identity,
)
from factory_kit.diagnostics import views
from factory_kit.durable.store import IntakeStore, IntakeStoreError
from factory_kit.execution.harness import (
    Capability,
    HarnessRegistration,
    HarnessRegistry,
)
from factory_kit.execution.local import is_local_work_key
from factory_kit.execution.worker import WorkerError
from factory_kit.notifications.telegram import telegram_transport_for
from factory_kit.preview.pages import GitHubPagesPreview
from factory_kit.preview.port import NullPreview, PreviewError, VercelCliPreview
from factory_kit.publication.credentials import env_ref_name
from factory_kit.publication.remote import GhCliRemote, RemoteError
from factory_kit.recovery.poller import GhIssuePoller
from factory_kit.setup import readiness as readiness_mod
from factory_kit.triage.engine import engine_for
from factory_kit.triage.questions import OPT_IN_LABEL

from .arguments import SUBCOMMANDS
from .driver import Driver, compose
from .observation import git_read, work_status


class Refusal(Exception):
    """A build-stage refusal — the named reason exits 1."""

    def __init__(self, reason, detail=None):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


def _log(msg):
    print(f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {msg}")


def _state_info(args, *, initialize=False, fixture_only=False):
    """The explicit or checkout-aware state location for these args."""
    explicit = getattr(args, "state_dir", None)
    if explicit and getattr(args, "state_dir_source", None) != "checkout":
        return state_paths.CheckoutState(Path(explicit), "explicit")
    return state_paths.checkout_state(
        getattr(args, "repo", None),
        getattr(args, "profile", "default"),
        initialize=initialize,
        fixture_only=fixture_only,
    )


def _state_dir(args, *, initialize=False):
    return str(_state_info(args, initialize=initialize).path)


def _manifest(repo, state_dir):
    try:
        return load_manifest_file(
            os.path.join(repo, ".factory-kit.yml"),
            flow_base=flow_extends.cache_reader(state_dir),
        )
    except FileNotFoundError:
        raise Refusal("manifest-missing", f"{repo}/.factory-kit.yml does not exist")
    except FlowBaseError as exc:
        # The driver never fetches a flow.extends base (#91): setup
        # caches it, and a missing or changed entry refuses here,
        # before any remote call.
        raise Refusal(exc.code, str(exc))
    except ConfigError as exc:
        raise Refusal("manifest-invalid", str(exc))
    except Exception as exc:
        raise Refusal("manifest-unreadable", str(exc))


#: Publication secrets moved out of the process environment (#144), kept
#: for the publication remote alone. Module-level, so a second build() in
#: the same process still resolves the token after the first moved it.
_CAPTURED_ENV: dict[str, str] = {}


def _capture_publication_env(publication):
    """Move the publication token's ``env:`` variable out of
    ``os.environ`` and return the private mapping the publication
    remote reads it from. Runs before build() starts any subprocess, so
    nothing the controller spawns — the Hermes worker CLI, the issue
    poller, the notification transport, the operator's own gh calls —
    inherits the publication token."""
    name = env_ref_name((publication or {}).get("token"))
    if name is not None and name in os.environ:
        _CAPTURED_ENV[name] = os.environ.pop(name)
    return _CAPTURED_ENV


def _verified_login(driver):
    """The operator's verified login, read from the token-less operator
    remote (#144) — never from the publication identity — or ``None``
    when it cannot be read."""
    remote = getattr(driver, "operator_remote", None) or driver.remote
    try:
        return (remote.actor_identity() or {}).get("login")
    except RemoteError:
        return None


def _preflight_readings(effective, *, hermes_bin="hermes", vibe_bin="vibe"):
    """Live readings for the lane's ``dispatch_gate``: tools via
    ``shutil.which``, models keyed by the providers the configured
    role pins name (``available=None`` — the gate only requires an
    authenticated provider), skills via the readiness collector.

    The runtime binary probed follows ``runtime.name``: ``hermes`` for
    ``hermes-kanban``, ``vibe`` for ``vibe``."""
    runtime_name = (effective.get("runtime") or {}).get("name") or ""
    if runtime_name == "vibe":
        from factory_kit.execution import vibe as _adapter

        executable, models = _adapter.preflight_readings(
            effective, vibe_bin=vibe_bin
        )
        runtime_tool = "vibe"
    else:
        from factory_kit.execution import hermes as _adapter

        executable, models = _adapter.preflight_readings(
            effective, hermes_bin=hermes_bin
        )
        runtime_tool = "hermes"
    tools = {
        "git": shutil.which("git"),
        "gh": shutil.which("gh"),
        runtime_tool: executable,
        "vercel": shutil.which("vercel"),
        "curl": shutil.which("curl"),
    }
    for tool in ((effective.get("runtime") or {}).get("tools") or {}).get(
        "allow"
    ) or []:
        tools.setdefault(tool, shutil.which(tool))
    skills = readiness_mod._collect_idd(None).get("skills", {})
    return {"tools": tools, "models": models, "skills": skills}


def _validate_harness_contract(effective, registry):
    """Fail build unless the default and every configured role resolve
    to registrations with the seams the composed driver will use.

    The selected adapters must stay one shared lifecycle worker; their
    result, cleanup and triage providers may be distinct registrations'
    explicitly declared seams. Capability resolution never falls back
    to a capable default for a selected role."""
    roles = (effective.get("runtime") or {}).get("roles") or {}
    try:
        default = registry.default()
        stage = (flow_of(effective).get("stages") or {}).get("triage") or {}
        triage_role = stage.get("role") or "triage"
        required = {
            "implementation": [Capability.CLEANUP],
            "review": [Capability.RESULTS],
        }
        if triage_role in roles or stage.get("enabled"):
            required.setdefault(triage_role, []).append(Capability.TRIAGE)
        resolved = {}
        for role in dict.fromkeys((*roles, *required)):
            resolved[role] = registry.resolve(role, required=required.get(role, ()))
            if resolved[role].adapter is not default.adapter:
                raise WorkerError(
                    f"role {role}: shared driver cannot dispatch a different harness"
                )
    except WorkerError as exc:
        raise Refusal("unsupported-harness", str(exc)) from exc
    return HarnessRegistration(
        default.adapter,
        results=resolved["review"].results,
        cleanup=resolved["implementation"].cleanup,
        triage=resolved.get(triage_role, default).triage,
    )


def _open_store(state_dir, *, readonly=False):
    if not readonly:
        os.makedirs(state_dir, exist_ok=True)
    return IntakeStore(os.path.join(state_dir, "intake.db"), readonly=readonly)


def refuse_local_lane_occupant(store):
    """Fail live-driver construction while a local task owns the main lane.

    Local supervision is the only component allowed to reconcile that
    occupancy; building the live driver here would run its recovery sweep
    and could release or reinterpret a quarantine it does not own.
    """
    occupied = (store.lane("main") or {}).get("occupied_work")
    if is_local_work_key(occupied):
        raise Refusal(
            "local-lane-occupied",
            "the main lane is occupied by a supervised local task; "
            "run factory_kit.run.local tick to reconcile it",
        )


def build(args, *, log=None, recover=True, readonly=False):
    """Wire the live driver for ``--repo``; every refusal names its
    reason (:class:`Refusal`) and exits 1."""
    repo = os.path.abspath(args.repo)
    state_dir = _state_dir(args)
    effective = _manifest(repo, state_dir)
    publication = publication_identity(effective)
    publication_env = _capture_publication_env(publication)
    repo_id = effective["identity"]["repo_id"]
    full_name = f"{effective['identity']['owner']}/{effective['identity']['name']}"

    registrations = RegistrationStore(os.path.join(state_dir, "registrations.json"))
    record = registrations.get(repo_id)
    readiness = (record or {}).get("readiness") or {}
    if (
        record is None
        or record.get("tombstone")
        or readiness.get("verdict") != "ready"
        or readiness.get("dispatch") != "allowed"
    ):
        raise Refusal(
            "registration-not-enabled",
            f"repo {repo_id} is not registered+ready "
            f"(readiness={readiness.get('verdict')!r})",
        )

    # The operator's remote stays on the operator's own gh login: it
    # checks the repository identity and verifies who runs an operator
    # command. A declared publication identity (#144) gets a second,
    # tokened remote that every kit write goes through; without one, the
    # operator's remote does both, as before.
    operator_remote = GhCliRemote(repo_id, full_name, cwd=repo)
    if publication is None:
        remote = operator_remote
    else:
        remote = GhCliRemote(
            repo_id,
            full_name,
            cwd=repo,
            publication_login=publication["github_login"],
            token_ref=publication["token"],
            environ=publication_env,
        )
    try:
        identity = operator_remote.repository_identity()
    except RemoteError as exc:
        raise Refusal("identity-unreadable", str(exc))
    if str(identity.get("repo_id")) != str(repo_id):
        raise Refusal(
            "identity-mismatch",
            f"remote serves {identity.get('repo_id')!r}, manifest binds {repo_id!r}",
        )

    # Reject unsupported selections before probing any adapter's profiles or tools.
    runtime = effective.get("runtime") or {}
    runtime_name = runtime.get("name")
    if runtime_name not in schema.SUPPORTED_RUNTIMES or any(
        (spec or {}).get("harness", runtime_name) not in schema.SUPPORTED_RUNTIMES
        for spec in (runtime.get("roles") or {}).values()
    ):
        raise Refusal("unsupported-harness", "selected harness is not registered")

    # Construct only the selected runtime's adapter — probing an
    # unselected adapter's profiles or tools would fail the build for a
    # runtime the manifest never names.
    if runtime_name == "vibe":
        from factory_kit.execution import vibe as _runtime_adapter

        try:
            _runtime_adapter.worker_profiles(effective)
        except _runtime_adapter.MissingProfile as exc:
            raise Refusal("missing-worker-profile", str(exc)) from exc
    else:
        from factory_kit.execution import hermes as _runtime_adapter

        try:
            profiles = _runtime_adapter.worker_profiles(effective)
        except _runtime_adapter.MissingProfile as exc:
            raise Refusal("missing-worker-profile", str(exc)) from exc

    preview_cfg = (effective.get("endpoint") or {}).get("preview") or {}
    provider = preview_cfg.get("provider")
    if provider == PREVIEW_PROVIDER_NONE:
        # Declared no-preview contract: nothing to deploy; approval and
        # merge rest on required checks + independent review.
        preview_port = NullPreview()
    elif provider == "github-pages":
        build_cfg = preview_cfg.get("build") or {}
        preview_port = GitHubPagesPreview(
            repo_root=repo,
            full_name=full_name,
            worktree_dir=os.path.join(
                state_dir, "pages", effective["identity"]["name"]
            ),
            build_commands=build_cfg.get("commands") or (),
            output_dir=build_cfg.get("output_dir"),
            base_env=build_cfg.get("base_env"),
            # #156: a declared publication identity pushes gh-pages under
            # its own token; reads, ``_site`` included, stay operator's.
            publisher=None if publication is None else remote,
        )
        try:
            preview_port._site()
        except PreviewError as exc:
            raise Refusal("pages-not-configured", str(exc))
    else:
        link = Path(repo) / ".vercel" / "project.json"
        project_id = org_id = None
        if link.is_file():
            try:
                link_json = json.loads(link.read_text(encoding="utf-8"))
                project_id = link_json.get("projectId")
                org_id = link_json.get("orgId")
            except OSError, json.JSONDecodeError:
                pass
        if not project_id or not org_id:
            raise Refusal(
                "vercel-project-unlinked",
                f"{link} lacks projectId/orgId — run `vercel link`",
            )
        preview_port = VercelCliPreview(repo, project_id=project_id, org_id=org_id)

    store = _open_store(state_dir, readonly=readonly)
    refuse_local_lane_occupant(store)
    workspace_root = os.path.join(
        state_dir, "workspaces", effective["identity"]["name"]
    )
    readings = _preflight_readings(effective)

    if runtime_name == "vibe":
        registration = _runtime_adapter.registration(
            repo,
            full_name,
            effective,
            on_poll=lambda h: services.lane.record_heartbeat(h.attempt_id),
            results_dir=os.path.join(state_dir, "vibe-exports"),
        )
    else:
        registration = _runtime_adapter.registration(
            repo,
            full_name,
            profiles,
            args.board,
            effective,
            on_poll=lambda h: services.lane.record_heartbeat(h.attempt_id),
        )
    harnesses = HarnessRegistry(
        effective.get("runtime") or {}, {runtime_name: registration}
    )
    ports = _validate_harness_contract(effective, harnesses)
    issue_source = GhIssuePoller(repo_id, full_name, opt_in_label=OPT_IN_LABEL)
    services = compose(
        opt_in_label=OPT_IN_LABEL,
        store=store,
        registrations=registrations,
        effective=effective,
        worker=ports.adapter,
        remote=remote,
        preview_port=preview_port,
        issue_source=issue_source,
        workspace_root=workspace_root,
        readings=readings,
        now=time.time,
        triage_engine=engine_for(effective, worker=ports.triage, clock=time.time),
        # The live Telegram leg (#86) when the manifest allowlists a
        # chat; otherwise compose keeps its no-op transport.
        transport=telegram_transport_for(effective),
    )
    driver = Driver(
        repo,
        store=store,
        registrations=registrations,
        effective=effective,
        services=services,
        worker=ports.adapter,
        results=ports.results,
        cleanup=ports.cleanup,
        remote=remote,
        log=log or _log,
    )
    driver.operator_remote = operator_remote
    if recover:
        driver.services.recovery.recover()
    return driver


def _locked(args, log, *, fixture_only=False):
    """Hold the exclusive run lock for tick/watch — a second driver
    refuses rather than double-driving the lane. This is the driver's
    first real write, so an unbound git checkout claims its independent
    state here and the same directory is pinned for build()."""
    try:
        state = _state_info(args, initialize=True, fixture_only=fixture_only)
    except state_paths.StateError as exc:
        raise Refusal("checkout-state-error", str(exc)) from exc
    if state.kind in ("legacy", "checkout"):
        args.state_dir = str(state.path)
        args.state_dir_source = state.kind + "-claimed"
    state_dir = str(state.path)
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, "run.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Refusal("driver-already-running", f"another driver holds {lock_path}")
    return fd  # held until process exit


def cmd_tick(args):
    _locked(args, None)
    driver = build(args, log=_log)
    report = driver.tick()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    return 0


def is_idle(report):
    """Whether a tick report ends ``watch --until-idle``: the lane found
    nothing to dispatch and no work was driven."""
    return (report.get("lane") or {}).get("outcome") == "idle" and not report["stages"]


def cmd_watch(args):
    _locked(args, None)
    driver = build(args, log=_log)
    passes = 0
    while True:
        report = driver.tick()
        passes += 1
        if args.json:
            print(
                json.dumps(
                    {"pass": passes, **report}, indent=2, sort_keys=True, default=str
                )
            )
        if args.max_passes and passes >= args.max_passes:
            return 0
        if args.until_idle and is_idle(report):
            return 0
        time.sleep(args.interval)


def _redacted_work(blocks):
    """``Driver.status()`` blocks with their free-text reason fields
    (``state_reason``, ``queue_reason``, ``verification.reason``)
    passed through ``views.redact``. Identifiers, SHAs, keys and URLs
    are left alone, so a block with no secret is unchanged."""
    out = []
    for block in blocks:
        block = dict(block)
        for key in ("state_reason", "queue_reason"):
            if isinstance(block.get(key), str):
                block[key] = views.redact(block[key])
        verification = block.get("verification")
        if isinstance(verification, dict) and isinstance(
            verification.get("reason"), str
        ):
            block["verification"] = dict(
                verification, reason=views.redact(verification["reason"])
            )
        out.append(block)
    return out


def status_payload(driver):
    """The ``run status --json`` payload: ``driver.stage_view()``
    updated with ``driver.status()`` (``repo`` and the per-work
    blocks under ``work``, their reasons passed through
    :func:`_redacted_work`). ``factorykit status`` renders the same
    dict, so both commands keep one shape."""
    out = dict(driver.stage_view())
    status = driver.status()  # "repo" and "work" blocks
    out.update(status, work=_redacted_work(status["work"]))
    return out


def observe_status(args, *, projection=None):
    """The local status payload, or ``projection`` over the same local
    resolution when one is passed.

    Resolution is read-only: the state directory is never initialized,
    no remote or execution service is constructed, and the store is
    opened read-only. With no manifest a real git checkout observes the
    default flow; any other directory keeps the manifest-missing refusal.
    """
    repo = os.path.abspath(args.repo)
    try:
        state_dir = _state_dir(args, initialize=False)
        if os.path.lexists(os.path.join(repo, ".factory-kit.yml")):
            effective = _manifest(repo, state_dir)
        elif state_paths.is_git_checkout(repo):
            effective = {}
        else:
            raise Refusal("manifest-missing", f"{repo}/.factory-kit.yml does not exist")
        with closing(_open_store(state_dir, readonly=True)) as store:
            now = time.time()
            if projection is not None:
                return projection(store, effective, state_dir, now=now)
            out = views.stage_view(store, effective, now=now)
            status = work_status(repo, store, effective, git=git_read, now=now)
            out.update(status, work=_redacted_work(status["work"]))
            return out
    except state_paths.StateError as exc:
        raise Refusal("checkout-state-error", str(exc)) from exc
    except (IntakeStoreError, sqlite3.Error) as exc:
        raise Refusal("status-state-unreadable", str(exc)) from exc


def cmd_status(args):
    """Where each work is in the flow, how long it has been there, what
    happened last and what is stuck — plain text by default; ``--json``
    emits the stage view plus the per-work blocks under ``work``.

    Status is an entirely local read-only observation — it constructs no
    execution driver or remote client, runs no recovery pass and writes
    no store row."""
    payload = observe_status(args)
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(views.render_stage_text(payload))
    return 0


def _decide(args, verdict):
    # Approve/reject run in a second process alongside ``watch`` —
    # recovery is the driver's once-per-process duty under the run
    # lock, never the decision CLI's.
    driver = build(args, recover=False)
    verified = _verified_login(driver)
    actor = args.actor or verified
    # A gate request id (#99) resolves only in gate_requests and goes to
    # the gate track; every other id goes to the merge approval exactly
    # as before, so an unknown id is still denied there.
    if driver.store.get_gate_request(args.request) is not None:
        service = driver.services.gates
    else:
        service = driver.services.approval
    out = service.decide_operator(
        request_id=args.request,
        github_login=actor,
        verified_login=verified,
        verdict=verdict,
        detail=getattr(args, "reason", None),
    )
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0 if out.get("outcome") in ("approved", "rejected") else 1


def cmd_approve(args):
    return _decide(args, "approve")


def cmd_reject(args):
    return _decide(args, "reject")


def cmd_retry(args):
    """Operator-authorized generation retry — the rule approve/reject
    apply (``operator_permit``), then the lane's attributable retry
    (#119). An unreadable credential login, an ``--actor`` that differs
    from it, or a login that is not an authorized operator is denied,
    and each denial is a typed ``retry_denied`` event. Recovery stays
    the running driver's duty (see _decide)."""
    driver = build(args, recover=False)
    verified = _verified_login(driver)
    repo_id = (driver.effective.get("identity") or {}).get("repo_id")
    try:
        out = driver.services.lane.operator_retry(
            repo_id, args.issue, login=args.actor or verified, verified_login=verified
        )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "outcome": "denied",
                    "reason": type(exc).__name__,
                    "detail": str(exc)[:200],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 1
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0 if out.get("outcome") in ("retry-authorized", "already-queued") else 1


def cmd_triage_confirm(args):
    """Operator re-confirmation of a ``needs-human`` triage verdict
    (#104). The login is the credential's verified one; an ``--actor``
    that differs from it is denied ``forged-actor``, and the login must
    be an authorized actor. Every denial is a typed event. Recovery
    stays the running driver's duty (see _decide)."""
    driver = build(args, recover=False)
    verified = _verified_login(driver)
    repo_id = (driver.effective.get("identity") or {}).get("repo_id")
    out = driver.services.triage.reconfirm(
        repo_id, args.issue, login=args.actor or verified, verified_login=verified
    )
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0 if out.get("outcome") in ("reconfirmed", "already-reconfirmed") else 1


def cmd_override(args):
    """Operator-only, per-task flow override (#92). The login is the
    credential's verified one; an ``--actor`` that differs from it is
    ``forged-actor``, and it must pass the operator rule
    (``operator_permit``). Only ``triage`` and ``plan`` can be
    skipped; every other stage or gate id is refused by name. Every
    grant and denial is a typed event. Recovery stays the running
    driver's duty (see _decide).

    Exit codes: 0 recorded, 1 denied, 2 usage (argparse: a missing
    flag, an empty ``--skip``, a ``--reason`` outside the enumerated
    set), 4 unable (the store refused the write)."""
    from . import override as _override

    driver = build(args, recover=False)
    verified = _verified_login(driver)
    repo_id = (driver.effective.get("identity") or {}).get("repo_id")
    try:
        out = _override.request_override(
            driver.store,
            driver.registrations,
            driver.effective,
            repo_id,
            args.issue,
            skip=args.skip,
            reason=args.reason,
            login=args.actor or verified,
            verified_login=verified,
        )
    except IntakeStoreError as exc:
        print(
            json.dumps(
                {
                    "outcome": "unable",
                    "reason": type(exc).__name__,
                    "detail": str(exc)[:200],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 4
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0 if out.get("outcome") == "recorded" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="factory-run",
        description="The live factory-kit driver — one bounded pass "
        "over intake→lane→publish→verify→preview→approval→"
        "merge→recovery",
    )
    parser.add_argument(
        "--profile", default="default", help="operator profile for state paths"
    )
    parser.add_argument(
        "--state-dir", help="state directory override (wins over --profile)"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    handlers = {
        "tick": cmd_tick,
        "watch": cmd_watch,
        "status": cmd_status,
        "approve": cmd_approve,
        "reject": cmd_reject,
        "retry": cmd_retry,
        "triage-confirm": cmd_triage_confirm,
        "override": cmd_override,
    }
    for name, help_text, add_arguments in SUBCOMMANDS:
        p = sub.add_parser(name, help=help_text)
        add_arguments(p)
        p.set_defaults(func=handlers[name])

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except state_paths.StateError as exc:
        print(f"✗ checkout-state-error: {exc}", file=sys.stderr)
        return 3
    except Refusal as exc:
        print(f"✗ {exc.reason}: {exc.detail or ''}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
