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

``--profile``/``--state-dir`` resolve the shared state directory through
:func:`factory_kit.config.paths.profile_state_dir` — the same
``registrations.json``/``intake.db`` ``factory-setup`` writes
(``--state-dir`` always wins). ``tick``/``watch`` take an exclusive
``flock`` on ``<state-dir>/run.lock``: a second driver exits
``driver-already-running`` rather than double-driving the lane.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

from factory_kit.config import flow_extends
from factory_kit.config.paths import profile_state_dir
from factory_kit.config.registration import RegistrationStore
from factory_kit.config.schema import (PREVIEW_PROVIDER_NONE, ConfigError,
                                       FlowBaseError, load_manifest_file,
                                       publication_identity)
from factory_kit.diagnostics import views
from factory_kit.durable.store import IntakeStore, IntakeStoreError
from factory_kit.events.schema import FLOW_OVERRIDE_REASONS
from factory_kit.execution.worker import HermesKanbanWorker
from factory_kit.notifications.telegram import telegram_transport_for
from factory_kit.preview.pages import GitHubPagesPreview
from factory_kit.preview.port import (NullPreview, PreviewError,
                                     VercelCliPreview)
from factory_kit.publication.credentials import env_ref_name
from factory_kit.publication.remote import GhCliRemote, RemoteError
from factory_kit.recovery.poller import GhIssuePoller
from factory_kit.setup import readiness as readiness_mod
from factory_kit.triage.questions import OPT_IN_LABEL

from .driver import Driver, compose


class Refusal(Exception):
    """A build-stage refusal — the named reason exits 1."""

    def __init__(self, reason, detail=None):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


def _log(msg):
    print(f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {msg}")


def _state_dir(args):
    return args.state_dir or str(profile_state_dir(args.profile))


def _manifest(repo, state_dir):
    try:
        return load_manifest_file(
            os.path.join(repo, ".factory-kit.yml"),
            flow_base=flow_extends.cache_reader(state_dir))
    except FileNotFoundError:
        raise Refusal("manifest-missing",
                      f"{repo}/.factory-kit.yml does not exist")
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


def _auth_providers(hermes_bin):
    """``hermes auth list`` → the authenticated provider set (the
    readiness parser's shape, kept in one place)."""
    try:
        import subprocess
        proc = subprocess.run([hermes_bin, "auth", "list"],
                              capture_output=True, text=True,
                              timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if proc.returncode != 0:
        return set()
    return set(re.findall(r"^([a-z][\w-]*) \(\d+ credentials?\)",
                          proc.stdout or "", re.M))


def _preflight_readings(effective, *, hermes_bin="hermes"):
    """Live readings for the lane's ``dispatch_gate``: tools via
    ``shutil.which``, models keyed by the providers the configured
    role pins name (``available=None`` — the gate only requires an
    authenticated provider), skills via the readiness collector."""
    tools = {"git": shutil.which("git"), "gh": shutil.which("gh"),
             "hermes": shutil.which(hermes_bin),
             "vercel": shutil.which("vercel"),
             "curl": shutil.which("curl")}
    for tool in ((effective.get("runtime") or {}).get("tools") or {}) \
            .get("allow") or []:
        tools.setdefault(tool, shutil.which(tool))
    providers = set()
    for spec in ((effective.get("runtime") or {}).get("roles") or {}) \
            .values():
        model = str((spec or {}).get("model") or "")
        if "/" in model:
            providers.add(model.split("/", 1)[0])
    authed = _auth_providers(hermes_bin)
    models = {p: {"authenticated": p in authed, "available": None}
              for p in providers}
    skills = readiness_mod._collect_idd(None).get("skills", {})
    return {"tools": tools, "models": models, "skills": skills}


def _open_store(state_dir):
    os.makedirs(state_dir, exist_ok=True)
    return IntakeStore(os.path.join(state_dir, "intake.db"))


def build(args, *, log=None, recover=True):
    """Wire the live driver for ``--repo``; every refusal names its
    reason (:class:`Refusal`) and exits 1."""
    repo = os.path.abspath(args.repo)
    state_dir = _state_dir(args)
    effective = _manifest(repo, state_dir)
    publication = publication_identity(effective)
    publication_env = _capture_publication_env(publication)
    repo_id = effective["identity"]["repo_id"]
    full_name = (f"{effective['identity']['owner']}/"
                 f"{effective['identity']['name']}")

    registrations = RegistrationStore(
        os.path.join(state_dir, "registrations.json"))
    record = registrations.get(repo_id)
    readiness = (record or {}).get("readiness") or {}
    if record is None or record.get("tombstone") or \
            readiness.get("verdict") != "ready" or \
            readiness.get("dispatch") != "allowed":
        raise Refusal(
            "registration-not-enabled",
            f"repo {repo_id} is not registered+ready "
            f"(readiness={readiness.get('verdict')!r})")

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
            repo_id, full_name, cwd=repo,
            publication_login=publication["github_login"],
            token_ref=publication["token"], environ=publication_env)
    try:
        identity = operator_remote.repository_identity()
    except RemoteError as exc:
        raise Refusal("identity-unreadable", str(exc))
    if str(identity.get("repo_id")) != str(repo_id):
        raise Refusal(
            "identity-mismatch",
            f"remote serves {identity.get('repo_id')!r}, manifest "
            f"binds {repo_id!r}")

    profiles = {}
    hermes_home = Path.home() / ".hermes"
    for role, spec in ((effective.get("runtime") or {})
                       .get("roles") or {}).items():
        profile = (spec or {}).get("profile")
        if profile:
            # Hermes's default profile home is ~/.hermes itself —
            # only named profiles live under profiles/.
            home = hermes_home if profile == "default" else \
                hermes_home / "profiles" / str(profile)
            if not home.is_dir():
                raise Refusal(
                    "missing-worker-profile",
                    f"role {role}: {home} does not exist")
            profiles[role] = profile

    preview_cfg = ((effective.get("endpoint") or {})
                   .get("preview") or {})
    provider = preview_cfg.get("provider")
    if provider == PREVIEW_PROVIDER_NONE:
        # Declared no-preview contract: nothing to deploy; approval and
        # merge rest on required checks + independent review.
        preview_port = NullPreview()
    elif provider == "github-pages":
        build_cfg = preview_cfg.get("build") or {}
        preview_port = GitHubPagesPreview(
            repo_root=repo, full_name=full_name,
            worktree_dir=os.path.join(
                state_dir, "pages", effective["identity"]["name"]),
            build_commands=build_cfg.get("commands") or (),
            output_dir=build_cfg.get("output_dir"),
            base_env=build_cfg.get("base_env"),
            # #156: a declared publication identity pushes gh-pages under
            # its own token; reads, ``_site`` included, stay operator's.
            publisher=None if publication is None else remote)
        try:
            preview_port._site()
        except PreviewError as exc:
            raise Refusal("pages-not-configured", str(exc))
    else:
        link = Path(repo) / ".vercel" / "project.json"
        project_id = org_id = None
        if link.is_file():
            try:
                link_json = json.loads(
                    link.read_text(encoding="utf-8"))
                project_id = link_json.get("projectId")
                org_id = link_json.get("orgId")
            except (OSError, json.JSONDecodeError):
                pass
        if not project_id or not org_id:
            raise Refusal(
                "vercel-project-unlinked",
                f"{link} lacks projectId/orgId — run `vercel link`")
        preview_port = VercelCliPreview(repo, project_id=project_id,
                                        org_id=org_id)

    store = _open_store(state_dir)
    workspace_root = os.path.join(state_dir, "workspaces",
                                  effective["identity"]["name"])
    readings = _preflight_readings(effective)

    worker = HermesKanbanWorker(
        repo, full_name, profiles, board=args.board,
        acceptance_commands=((effective.get("verification") or {})
                             .get("acceptance_commands") or ()),
        review_policy=effective.get("review"))
    issue_source = GhIssuePoller(repo_id, full_name,
                                 opt_in_label=OPT_IN_LABEL)
    services = compose(
        opt_in_label=OPT_IN_LABEL,
        store=store, registrations=registrations, effective=effective,
        worker=worker, remote=remote, preview_port=preview_port,
        issue_source=issue_source, workspace_root=workspace_root,
        readings=readings, now=time.time,
        # The live Telegram leg (#86) when the manifest allowlists a
        # chat; otherwise compose keeps its no-op transport.
        transport=telegram_transport_for(effective))
    # The lane's heartbeat records poll liveness — the worker owns its
    # beats; the controller only observes them.
    worker._on_poll = lambda h: services.lane.record_heartbeat(
        h.attempt_id)
    driver = Driver(repo, store=store, registrations=registrations,
                    effective=effective, services=services,
                    worker=worker, remote=remote, log=log or _log)
    driver.operator_remote = operator_remote
    if recover:
        driver.services.recovery.recover()
    return driver


def _locked(args, log):
    """Hold the exclusive run lock for tick/watch — a second driver
    refuses rather than double-driving the lane."""
    state_dir = _state_dir(args)
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, "run.lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Refusal("driver-already-running",
                      f"another driver holds {lock_path}")
    return fd            # held until process exit


def cmd_tick(args):
    _locked(args, None)
    driver = build(args, log=_log)
    report = driver.tick()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True,
                         default=str))
    return 0


def cmd_watch(args):
    _locked(args, None)
    driver = build(args, log=_log)
    passes = 0
    while True:
        report = driver.tick()
        passes += 1
        if args.json:
            print(json.dumps({"pass": passes, **report}, indent=2,
                             sort_keys=True, default=str))
        if args.max_passes and passes >= args.max_passes:
            return 0
        if args.until_idle and \
                (report.get("lane") or {}).get("outcome") == "idle" \
                and not report["stages"]:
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
        if isinstance(verification, dict) and \
                isinstance(verification.get("reason"), str):
            block["verification"] = dict(
                verification, reason=views.redact(verification["reason"]))
        out.append(block)
    return out


def status_payload(driver):
    """The ``run status --json`` payload: ``driver.stage_view()``
    updated with ``driver.status()`` (``repo`` and the per-work
    blocks under ``work``, their reasons passed through
    :func:`_redacted_work`). ``factorykit status`` renders the same
    dict, so both commands keep one shape."""
    out = dict(driver.stage_view())
    status = driver.status()             # "repo" and "work" blocks
    out.update(status, work=_redacted_work(status["work"]))
    return out


def cmd_status(args):
    """Where each work is in the flow, how long it has been there, what
    happened last and what is stuck — plain text by default; ``--json``
    emits the stage view plus the per-work blocks under ``work``.

    Status is a read-only second process — it must never run the
    recovery pass a live ``watch`` already owns under the run lock,
    and it writes no store row."""
    driver = build(args, recover=False)
    if getattr(args, "json", False):
        print(json.dumps(status_payload(driver), indent=2, sort_keys=True,
                         default=str))
    else:
        print(views.render_stage_text(driver.stage_view()))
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
        request_id=args.request, github_login=actor,
        verified_login=verified, verdict=verdict,
        detail=getattr(args, "reason", None))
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
            repo_id, args.issue, login=args.actor or verified,
            verified_login=verified)
    except Exception as exc:
        print(json.dumps({"outcome": "denied",
                          "reason": type(exc).__name__,
                          "detail": str(exc)[:200]},
                         indent=2, sort_keys=True))
        return 1
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0 if out.get("outcome") in ("retry-authorized",
                                      "already-queued") else 1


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
        repo_id, args.issue, login=args.actor or verified,
        verified_login=verified)
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0 if out.get("outcome") in ("reconfirmed",
                                      "already-reconfirmed") else 1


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
            driver.store, driver.registrations, driver.effective, repo_id,
            args.issue, skip=args.skip, reason=args.reason,
            login=args.actor or verified, verified_login=verified)
    except IntakeStoreError as exc:
        print(json.dumps({"outcome": "unable",
                          "reason": type(exc).__name__,
                          "detail": str(exc)[:200]},
                         indent=2, sort_keys=True))
        return 4
    print(json.dumps(out, indent=2, sort_keys=True, default=str))
    return 0 if out.get("outcome") == "recorded" else 1


def _skip_list(text):
    """``--skip triage,plan`` → a list of stage names (argparse type)."""
    from . import override as _override
    try:
        return _override.parse_skip(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def _issue_number(text):
    """An issue number: a positive integer (argparse type)."""
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not an issue number — give a positive integer")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="factory-run",
        description="The live factory-kit driver — one bounded pass "
                    "over intake→lane→publish→verify→preview→approval→"
                    "merge→recovery")
    parser.add_argument("--profile", default="default",
                        help="operator profile for state paths")
    parser.add_argument("--state-dir",
                        help="state directory override (wins over "
                             "--profile)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("tick", help="one bounded pass")
    p.add_argument("--repo", required=True)
    p.add_argument("--board", help="kanban board slug")
    p.add_argument("--json", action="store_true",
                   help="also print the per-tick report")
    p.set_defaults(func=cmd_tick)

    p = sub.add_parser("watch", help="tick on an interval")
    p.add_argument("--repo", required=True)
    p.add_argument("--board", help="kanban board slug")
    p.add_argument("--interval", type=float, default=30.0)
    p.add_argument("--max-passes", type=int, default=0)
    p.add_argument("--until-idle", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("status", help="work per stage, age, attempts, "
                                      "last event and stuck items")
    p.add_argument("--repo", required=True)
    p.add_argument("--board", help="kanban board slug")
    p.add_argument("--json", action="store_true",
                   help="the stage view plus the per-work blocks as "
                        "JSON")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("approve", help="operator decision on a request")
    p.add_argument("--repo", required=True)
    p.add_argument("--board", help="kanban board slug")
    p.add_argument("--request", required=True,
                   help="merge or gate request id")
    p.add_argument("--actor", help="GitHub login (default: the "
                                   "credential's verified login)")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("reject", help="operator rejection")
    p.add_argument("--repo", required=True)
    p.add_argument("--board", help="kanban board slug")
    p.add_argument("--request", required=True)
    p.add_argument("--actor")
    p.add_argument("--reason", help="rejection detail")
    p.set_defaults(func=cmd_reject)

    p = sub.add_parser("retry", help="operator-authorized generation "
                                     "retry for an issue")
    p.add_argument("--repo", required=True)
    p.add_argument("--board", help="kanban board slug")
    p.add_argument("--issue", required=True, type=int)
    p.add_argument("--actor", help="GitHub login (default: the "
                                   "credential's verified login)")
    p.set_defaults(func=cmd_retry)

    p = sub.add_parser("triage-confirm",
                       help="re-confirm an opted-in issue whose triage "
                            "verdict is needs-human, so it dispatches")
    p.add_argument("--repo", required=True)
    p.add_argument("--board", help="kanban board slug")
    p.add_argument("--issue", required=True, type=_issue_number,
                   help="the issue number")
    p.add_argument("--actor", help="GitHub login (default: the "
                                   "credential's verified login)")
    p.set_defaults(func=cmd_triage_confirm)

    p = sub.add_parser("override",
                       help="operator-only, per-task flow override: skip "
                            "optional stages (triage, plan) for one "
                            "issue's current work")
    p.add_argument("--repo", required=True)
    p.add_argument("--board", help="kanban board slug")
    p.add_argument("--issue", required=True, type=_issue_number,
                   help="the issue number")
    p.add_argument("--skip", required=True, type=_skip_list,
                   help="comma-separated stages to skip: triage, plan")
    p.add_argument("--reason", required=True,
                   choices=FLOW_OVERRIDE_REASONS,
                   help="why the task leaves the flow (enumerated)")
    p.add_argument("--actor", help="GitHub login (default: the "
                                   "credential's verified login)")
    p.set_defaults(func=cmd_override)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Refusal as exc:
        print(f"✗ {exc.reason}: {exc.detail or ''}",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
