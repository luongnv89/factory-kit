#!/usr/bin/env python3
"""Substantive readiness — the gate registration can never bypass.

PRD §3.2 F01 (A3, A4, A5, A6), §7.1 ``setup_checked``; issue #7 /
Task 2.2.

Readiness is *substantive*: it evaluates real probes of the selected
support recipe — executable capability, the manifest's actual configured
models and their authentication, supported host/Hermes/runtime/skill
versions, cancellation capability, competing automation owners and the
merge-precondition protection — never executable presence alone. This is
the production evaluator the spike probe (``tools/probes/readiness.py``)
was evidence for; it keeps the probe's blocker vocabulary where the
conditions coincide and adds the manifest-aware checks (per-role models,
pinned skill revisions, verification-contract coverage) the spike could
not yet name because the configuration contract did not exist.

The report feeds two consumers (A5/A6):

- :class:`~factory_kit.config.registration.RegistrationStore` — its
  ``readiness`` field is this report; ``setup_enabled`` inside it is true
  only when every prerequisite passed against an accepted plan's pending
  registration.
- The :class:`~factory_kit.setup.ownership.SetupStore` event trail — each
  run appends ``setup_checked`` with project ID, version set, duration and
  per-prerequisite outcomes, so failed setup stays diagnosable.

The evaluator is pure: ``readings`` arrive from the live collectors below
or from a recorded fixture — the same shape the spike probe produced —
which is how adverse prerequisites (missing executable, unreachable model,
failed auth, competing owner, unsupported versions) are tested
deterministically.

Readiness also checks what the live driver refuses on at start (#71):
every declared ``runtime.roles.<role>.profile`` exists as a Hermes
profile home (``missing-worker-profile``), each such profile can load
every approved skill (``worker-skill-unloadable`` — a dangling skill
symlink is not a loadable skill), and the declared preview provider is
configured (``pages-not-configured`` / ``vercel-project-unlinked``).
A missing reading for any of these is a blocker: readiness certifies only
what it checked. The Telegram adapter is required only when
:func:`telegram_required` says the manifest uses Telegram; gateway
supervision is always required.

A declared ``publication`` identity (#145) is checked under its own
token alone: it must authenticate as the declared login
(``publication-identity-unauthenticated``) and its role must grant push,
pull-request creation and merge into the base branch
(``publication-identity-insufficient-permission``). A classic token must
also carry the ``repo`` scope (``public_repo`` on a public repository),
and a base branch that restricts pushes must list the login. Without the
group, readiness collects, evaluates and reports exactly what it did
before.

A ``<slug>[bot]`` login (#156) is a GitHub App installation token. Its
identity is read from GraphQL ``viewer``, its permissions from the
installation's repository list, and it carries no scopes to check.
Pull-request creation and issue writes are probed separately, the base
branch's protection must be readable (Administration: read), and a
base branch that restricts pushes must list the App's slug.
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from factory_kit import SUPPORTED_SCHEMA_VERSIONS, VERSION
from factory_kit.config import schema
from factory_kit.publication.remote import GhCliRemote, RemoteError
from .plan import AUTOMATION_FILES, canary_scan

__all__ = [
    "ReadinessError",
    "HERMES_MIN_VERSION",
    "KANBAN_OPS",
    "SUPPORTED_HOST_OS",
    "BLOCKER_REMEDIATION",
    "collect_readings",
    "evaluate",
    "telegram_required",
    "record_flow_base_blocked",
    "run_setup_checked",
]

#: The tested recipe pins the Hermes version the spike exercised
#: (``docs/decisions/tested-recipe-selection.md``).
HERMES_MIN_VERSION = (0, 21, 5)

#: The Vibe CLI adapter pins the minimum headless-mode version
#: (``--output-dir`` ``export.json`` with ``usage``/``outcome``).
VIBE_MIN_VERSION = (3, 2, 0)

#: The runtime binary and minimum version per supported runtime name.
RUNTIME_PINS = {
    "hermes-kanban": ("hermes", HERMES_MIN_VERSION),
    "vibe": ("vibe", VIBE_MIN_VERSION),
}

#: Kanban verbs the lifecycle requires, by §6.5 operation — same mapping
#: the spike probe used. ``cancel`` is reported separately so an
#: inadequate cancellation capability is its own named blocker (A3).
KANBAN_OPS = {
    "start": ("create", "claim", "dispatch"),
    "liveness": ("heartbeat", "runs", "tail"),
    "result": ("complete", "request-review", "block", "attach"),
    "cancel": ("block", "reclaim"),
}

SUPPORTED_HOST_OS = ("Darwin", "Linux")

BLOCKER_REMEDIATION = {
    "missing-executable": "install the missing executable or fix PATH",
    "unsupported-version":
        f"upgrade Hermes to >= {'.'.join(map(str, HERMES_MIN_VERSION))} "
        "or re-pin the recipe",
    "unsupported-runtime": "set runtime.name to a supported runtime",
    "unsupported-host": "run setup on a supported host OS "
                        f"({'/'.join(SUPPORTED_HOST_OS)})",
    "unsupported-interface": "required Kanban/webhook verbs are absent — "
                             "check the Hermes install; do not build a "
                             "second scheduler",
    "cancellation-inadequate": "Hermes lacks the cancellation verbs "
                               "(block/reclaim) — upgrade or the recipe "
                               "cannot fence work",
    "model-auth-failed": "authenticate the configured provider "
                         "(`hermes auth <provider>`)",
    "model-unavailable": "restore the model endpoint or choose an "
                         "available configured model per role",
    "skill-version-mismatch": "install the approved skill pins the "
                              "manifest declares (skills.approved)",
    "conflicting-task-owner": "disable repo-side automation or assign "
                              "factory-kit exclusive merge ownership",
    "base-unprotected": "enable required status checks on an up-to-date "
                        "base with enforce_admins before the merge "
                        "endpoint",
    "verification-contract-unmet": "repository protection must enforce "
                                   "the manifest's required check "
                                   "contexts",
    "missing-transport": "supervise the Hermes gateway and, when Telegram "
                         "is an approval channel or notification "
                         "destination, configure the Telegram adapter "
                         "(plugins/platforms/telegram)",
    "missing-worker-profile": "create the Hermes profile each "
                              "runtime.roles.<role>.profile names "
                              "(`hermes profile create <name>`) or fix "
                              "the manifest",
    "worker-skill-unloadable": "re-link or install the approved skill "
                               "into the profile's skills directory — "
                               "replace dangling symlinks left by "
                               "`hermes profile create --clone-from` "
                               "with absolute links or copies",
    "pages-not-configured": "configure GitHub Pages to serve the "
                            "gh-pages branch at / (repository Settings "
                            "→ Pages) so the preview has a site URL",
    "vercel-project-unlinked": "link the repository to its Vercel "
                               "project (`vercel link`) so "
                               ".vercel/project.json carries projectId "
                               "and orgId",
    "flow-base-missing": "re-run factory-setup readiness with access to "
                         "the flow.extends source repository so the "
                         "pinned base flow is fetched into the state "
                         "directory",
    "flow-base-digest-mismatch": "the base flow at the pinned revision "
                                 "does not hash to flow.extends.digest "
                                 "— review the pin and correct the "
                                 "digest or the revision",
    "flow-base-invalid": "the base flow is not a valid one-level flow "
                         "for this manifest — fix the base, or pin a "
                         "revision whose roles, skills and approvers "
                         "this repo declares",
    "publication-identity-unauthenticated":
        "set the variable publication.token names so the token "
        "authenticates as publication.github_login (readiness reads "
        "`gh api user` under that token alone, or GraphQL viewer for a "
        "GitHub App's <slug>[bot] login; an App installation token "
        "expires after an hour, so mint a fresh one)",
    "publication-identity-insufficient-permission":
        "give publication.github_login write access to the repository, "
        "use a token with the repo scope (public_repo on a public "
        "repository), and list the login in the base branch's push "
        "restrictions when it has any; for a GitHub App, install it on "
        "the repository with Contents: write, Pull requests: write, "
        "Issues: write, Administration: read and Pages: read, and list "
        "the App in those push restrictions",
}


class ReadinessError(Exception):
    """Readiness could not produce a verdict at all — distinct from a
    ``not-ready`` verdict, which is a successful evaluation."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _b(code, detail):
    return {"code": code, "detail": detail,
            "remediation": BLOCKER_REMEDIATION.get(code, "")}


def _outcome(name, status, detail):
    return {"name": name, "status": status, "detail": detail}


def _semver(value):
    if isinstance(value, (list, tuple)):
        try:
            return tuple(int(x) for x in value[:3])
        except (TypeError, ValueError):
            return None
    match = re.search(r"v?(\d+)\.(\d+)\.(\d+)", str(value or ""))
    return tuple(int(x) for x in match.groups()) if match else None


def _role_models(effective):
    """provider/model pairs the manifest requires per role."""
    out = {}
    for role, spec in (effective.get("runtime", {})
                     .get("roles", {})).items():
        model = spec.get("model", "")
        provider, _, name = model.partition("/")
        out[role] = {"model": model, "provider": provider or None,
                     "name": name or model}
    return out


def telegram_required(effective):
    """Does this manifest use Telegram — as a merge approval channel
    (``endpoint.merge.approval_channels``, absent ⇒ the schema default
    ``["telegram"]``, as the approval service reads it) or as the
    notification destination (a non-empty ``authorization.telegram_chats``)?
    Only then is the Telegram adapter a readiness prerequisite."""
    merge = ((effective.get("endpoint") or {}).get("merge") or {})
    channels = merge.get("approval_channels")
    if channels is None:
        channels = list(schema.APPROVAL_CHANNELS[:1])
    if "telegram" in channels:
        return True
    chats = ((effective.get("authorization") or {})
             .get("telegram_chats") or [])
    return bool(chats)


def _declared_profiles(effective):
    """profile -> [roles] for every role that declares a worker profile
    — the same set the live driver resolves at start."""
    out = {}
    for role, spec in ((effective.get("runtime") or {})
                       .get("roles") or {}).items():
        profile = (spec or {}).get("profile")
        if profile:
            out.setdefault(str(profile), []).append(role)
    return out


def _profile_home(hermes_home, profile):
    # Hermes's default profile home is ~/.hermes itself — only named
    # profiles live under profiles/ (the driver's rule).
    home = Path(hermes_home)
    return home if profile == "default" else home / "profiles" / profile


def _preview_provider(effective):
    return (((effective.get("endpoint") or {}).get("preview") or {})
            .get("provider"))


def _skill_ok(pin, installed):
    """Does an installed version satisfy an approved pin (semver or SHA)?"""
    if installed is None:
        return False
    pin = str(pin).strip()
    installed = str(installed).strip()
    if re.fullmatch(r"[0-9a-f]{40}", pin):
        return pin in installed or installed in pin
    return pin.lstrip("v") == installed.lstrip("v")


def _evaluate_publication(reading, declared, rules, repository, nwo):
    """The declared publication identity's verdict (#145): one blocker at
    most, its outcome, and the report's ``permissions.publication``
    entry (login and booleans; the token never enters it).

    An identity that is not verified to authenticate as the declared
    login is ``publication-identity-unauthenticated`` and nothing more:
    the role of some other credential says nothing about this one."""
    login = declared["github_login"]
    summary = {"login": login, "authenticated": False, "push": None,
               "pull_request": None, "merge": None}
    if not isinstance(reading, dict):
        problem = "not verified (no publication reading)"
    elif reading.get("authenticated") is not True:
        problem = (f"the token does not authenticate: "
                   f"{reading.get('error') or 'no reason recorded'}")
    elif not isinstance(reading.get("login"), str) or \
            reading["login"].casefold() != login.casefold():
        problem = (f"the token authenticates as {reading.get('login')!r}, "
                   "not the declared login")
    else:
        problem = None
    if problem:
        blocker = _b("publication-identity-unauthenticated",
                     f"publication identity {login}: {problem}")
        return [blocker], _outcome("publication-identity", "blocked",
                                   blocker["detail"]), summary
    summary["authenticated"] = True
    if schema.is_app_login(login):
        return _evaluate_app_publication(reading, login, rules, nwo,
                                         summary)

    perms = reading.get("permissions")
    if not isinstance(perms, dict):
        blocker = _b(
            "publication-identity-insufficient-permission",
            f"publication identity {login}: its role on {nwo} could not "
            f"be read ({reading.get('permissions_error') or 'no reading'})"
            " — push, pull-request and merge permission unverified")
        return [blocker], _outcome("publication-identity", "blocked",
                                   blocker["detail"]), summary

    scopes = reading.get("token_scopes")
    if not (perms.get("push") or perms.get("maintain") or
            perms.get("admin")):
        write_gap = "its role grants no write access"
    elif reading.get("token_scopes_error"):
        write_gap = (f"token scopes unreadable "
                     f"({reading['token_scopes_error']})")
    elif isinstance(scopes, list) and "repo" not in scopes and not (
            "public_repo" in scopes and repository.get("private") is False):
        write_gap = (f"the token lacks the repo scope "
                     f"(scopes: {', '.join(scopes) or 'none'})")
    else:
        write_gap = None

    merge_gap = write_gap
    restrictions = (rules or {}).get("push_restrictions")
    if merge_gap is None:
        if not rules or rules.get("skipped"):
            merge_gap = "base branch protection unverified"
        elif isinstance(restrictions, dict):
            users = [str(u) for u in restrictions.get("users") or []]
            if login.casefold() not in {u.casefold() for u in users}:
                merge_gap = (
                    f"{rules.get('default_branch') or 'the base'} "
                    f"restricts pushes to users {users}, "
                    f"{len(restrictions.get('teams') or [])} team(s) and "
                    f"{len(restrictions.get('apps') or [])} app(s); "
                    f"{login} is not a listed user")

    # A same-repository pull request head is a pushed branch, so creating
    # one needs exactly what pushing needs.
    gaps = [(what, why) for what, why in (("push", write_gap),
                                          ("pull-request create", write_gap),
                                          ("merge", merge_gap)) if why]
    summary.update(push=write_gap is None, pull_request=write_gap is None,
                   merge=merge_gap is None)
    if gaps:
        detail = (f"publication identity {login} on {nwo}: " +
                  "; ".join(f"{what} — {why}" for what, why in gaps))
        blocker = _b("publication-identity-insufficient-permission",
                     detail)
        return [blocker], _outcome("publication-identity", "blocked",
                                   detail), summary
    return [], _outcome(
        "publication-identity", "pass",
        f"{login} authenticated; its role grants push, pull-request create "
        f"and merge on {nwo}"), summary


def _probe_gap(reading, key, what):
    """Why an App write probe (#156) does not show ``what`` granted, or
    ``None`` when it does. An unread probe is a gap, never a pass."""
    if reading.get(key) == "granted":
        return None
    if reading.get(key) == "denied":
        return f"the installation is refused {what}"
    return (f"{what} unverified "
            f"({reading.get(key + '_error') or 'no reading'})")


def _evaluate_app_publication(reading, login, rules, nwo, summary):
    """The verdict for an authenticated GitHub App login (#156). The
    installation's own permissions replace the role and scope reads;
    pull-request creation and issue writes are probed rather than
    inferred from push; merge also needs the protection the guard reads
    to be readable, and the App's slug in any push restriction."""
    perms = reading.get("permissions")
    if not isinstance(perms, dict):
        blocker = _b(
            "publication-identity-insufficient-permission",
            f"publication identity {login}: the App's permissions on "
            f"{nwo} could not be read "
            f"({reading.get('permissions_error') or 'no reading'})"
            " — push, pull-request and merge permission unverified")
        return [blocker], _outcome("publication-identity", "blocked",
                                   blocker["detail"]), summary
    if perms.get("push") or perms.get("maintain") or perms.get("admin"):
        write_gap = None
    else:
        write_gap = "the installation grants no write access"
    pr_gap = write_gap or _probe_gap(reading, "pull_request_probe",
                                     "pull-request create")
    issue_gap = _probe_gap(reading, "issues_probe", "issue writes")

    merge_gap = write_gap
    readable = reading.get("branch_protection_readable")
    restrictions = (rules or {}).get("push_restrictions")
    if merge_gap is None and readable is not True:
        merge_gap = (
            "base branch protection is unreadable (Administration: read)"
            if readable is False else
            f"base branch protection read unverified "
            f"({reading.get('branch_protection_error') or 'no reading'})")
    if merge_gap is None:
        if not rules or rules.get("skipped"):
            merge_gap = "base branch protection unverified"
        elif isinstance(restrictions, dict):
            slug = login[:-len("[bot]")]
            apps = [str(a) for a in restrictions.get("apps") or []]
            if slug.casefold() not in {a.casefold() for a in apps}:
                merge_gap = (
                    f"{rules.get('default_branch') or 'the base'} "
                    f"restricts pushes to apps {apps}, "
                    f"{len(restrictions.get('users') or [])} user(s) and "
                    f"{len(restrictions.get('teams') or [])} team(s); "
                    f"{slug} is not a listed app")

    gaps = [(what, why) for what, why in (("push", write_gap),
                                          ("pull-request create", pr_gap),
                                          ("merge", merge_gap),
                                          ("issue writes", issue_gap))
            if why]
    summary.update(push=write_gap is None, pull_request=pr_gap is None,
                   merge=merge_gap is None, issues=issue_gap is None)
    if gaps:
        detail = (f"publication identity {login} on {nwo}: " +
                  "; ".join(f"{what} — {why}" for what, why in gaps))
        blocker = _b("publication-identity-insufficient-permission",
                     detail)
        return [blocker], _outcome("publication-identity", "blocked",
                                   detail), summary
    return [], _outcome(
        "publication-identity", "pass",
        f"{login} authenticated; its installation grants push, "
        f"pull-request create, merge and issue writes on {nwo}"), summary


# ---------------------------------------------------------------------------
# Evaluation — the substantive verdict (A3, A4, A5).
# ---------------------------------------------------------------------------

def _capability_blockers(blockers):
    """Diagnostic blocker codes partitioned by the capability they
    describe. The partition explains what cannot be executed or
    published; it never grants authority, and ``dispatch`` remains the
    single overall gate."""
    publication_codes = {
        "conflicting-task-owner", "base-unprotected",
        "verification-contract-unmet",
        "publication-identity-unauthenticated",
        "publication-identity-insufficient-permission",
        "pages-not-configured", "vercel-project-unlinked",
    }
    execution, publication = [], []
    for blocker in blockers:
        code = blocker["code"]
        target = publication if code in publication_codes else execution
        target.append(code)
    return {"execution": execution, "publication": publication}


def evaluate(readings, effective, *, project_id=None, checked_at=None,
             duration_ms=None):
    """Evaluate recorded ``readings`` against the manifest ``effective``.

    Returns the readiness report. ``dispatch`` is ``denied`` whenever a
    blocker exists and ``dispatched`` is always ``False`` — this package
    has no dispatch path, so "a blocker dispatches nothing" is structural.

    Runtime-specific checks branch on ``runtime.name``: the Hermes
    Kanban path checks the gateway, kanban verbs, profiles and
    Hermes-managed skills; the Vibe CLI path checks the ``vibe``
    binary and its version, and skips the gateway/kanban/profile
    checks that have no Vibe equivalent (the adapter owns the process
    lifecycle directly).
    """
    blockers, outcomes = [], []
    hermes = readings.get("hermes") or {}
    model = readings.get("model") or {}
    rules = readings.get("repo_rules") or {}
    idd = readings.get("idd") or {}
    host = readings.get("host") or {}
    transport = readings.get("transport") or {}
    credentials = readings.get("credentials") or {}

    runtime_name = (effective.get("runtime") or {}).get("name") or ""
    is_vibe = runtime_name == "vibe"
    runtime_binary, runtime_min = RUNTIME_PINS.get(
        runtime_name, ("hermes", HERMES_MIN_VERSION)
    )

    # -- executable capability ------------------------------------------------
    hermes_version = _semver(hermes.get("version"))
    if hermes.get("error") or hermes_version is None:
        blockers.append(_b(
            "missing-executable",
            f"{runtime_binary} binary unusable: "
            f"{hermes.get('error') or 'no version'}"))
        outcomes.append(_outcome("executable", "blocked",
                                 f"{runtime_binary} binary missing or unusable"))
    else:
        outcomes.append(_outcome("executable", "pass",
                                 f"{runtime_binary} {'.'.join(map(str, hermes_version))}"))

    # -- supported runtime / host / schema versions ---------------------
    version_outcome_name = f"{runtime_binary}-version"
    if hermes_version is None:
        outcomes.append(_outcome(version_outcome_name, "blocked",
                                 "no version read"))
    elif hermes_version < runtime_min:
        blockers.append(_b(
            "unsupported-version",
            f"{runtime_binary} {'.'.join(map(str, hermes_version))} < pinned "
            f"{'.'.join(map(str, runtime_min))}"))
        outcomes.append(_outcome(version_outcome_name, "blocked",
                                 "below recipe pin"))
    else:
        outcomes.append(_outcome(
            version_outcome_name, "pass",
            f">= {'.'.join(map(str, runtime_min))}"))

    if runtime_name not in schema.SUPPORTED_RUNTIMES:
        blockers.append(_b("unsupported-runtime",
                           f"runtime {runtime_name!r} not supported"))
        outcomes.append(_outcome("runtime", "blocked", str(runtime_name)))
    else:
        outcomes.append(_outcome("runtime", "pass", runtime_name))

    host_os = host.get("os")
    if not host_os or host_os not in SUPPORTED_HOST_OS:
        blockers.append(_b(
            "unsupported-host",
            f"host OS {host_os!r}" if host_os else
            "host OS could not be determined — support is unverified"))
        outcomes.append(_outcome("host", "blocked", host_os or "unknown"))
    else:
        outcomes.append(_outcome(
            "host", "pass",
            f"{host_os}/{host.get('machine', '?')} "
            f"python {host.get('python', '?')}"))

    schema_version = effective.get("factory_kit")
    outcomes.append(_outcome(
        "schema-version",
        "pass" if schema_version in SUPPORTED_SCHEMA_VERSIONS
        else "blocked",
        f"factory_kit schema {schema_version}; kit {VERSION}"))
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        blockers.append(_b("unsupported-version",
                           f"manifest schema {schema_version} not in "
                           f"{list(SUPPORTED_SCHEMA_VERSIONS)}"))

    # -- kanban interface + cancellation (Hermes only) -------------------------
    # The Vibe adapter owns the process lifecycle directly (spawn, poll,
    # SIGTERM) — there is no gateway, kanban board or webhook to probe.
    ops = {}
    if not is_vibe:
        verbs = set(hermes.get("kanban_verbs") or [])
        for op, required in KANBAN_OPS.items():
            missing = [v for v in required if v not in verbs]
            ops[op] = {"required_verbs": list(required), "missing": missing,
                       "supported": not missing}
        non_cancel_missing = {
            op: o["missing"] for op, o in ops.items()
            if op != "cancel" and o["missing"]}
        if non_cancel_missing or not hermes.get("webhook_subscribe"):
            detail = "; ".join(f"{op}→{m}" for op, m in
                               non_cancel_missing.items())
            if not hermes.get("webhook_subscribe"):
                detail += "; webhook subscribe unavailable"
            blockers.append(_b("unsupported-interface",
                               f"kanban interface gaps: {detail.lstrip('; ')}"))
            outcomes.append(_outcome("kanban-interface", "blocked",
                                     detail.lstrip("; ")))
        else:
            outcomes.append(_outcome("kanban-interface", "pass",
                                     "start/liveness/result verbs + webhook"))

        if ops["cancel"]["missing"]:
            blockers.append(_b(
                "cancellation-inadequate",
                f"cancellation verbs missing: {ops['cancel']['missing']} — "
                "work could not be fenced"))
            outcomes.append(_outcome("cancellation", "blocked",
                                     "cannot fence/stop work"))
        else:
            outcomes.append(_outcome("cancellation", "pass",
                                     "block/reclaim available"))
    else:
        outcomes.append(_outcome("kanban-interface", "pass",
                                 "vibe adapter owns process lifecycle "
                                 "(no gateway/kanban)"))
        outcomes.append(_outcome("cancellation", "pass",
                                 "SIGTERM fencing via adapter.terminate"))

    # -- configured model + authentication per role --------------------------------
    auth_providers = set(model.get("auth_providers") or [])
    configured_provider = model.get("provider")
    auth_status = str(model.get("auth_status", "")).lower()
    if configured_provider and "logged in" in auth_status:
        auth_providers.add(configured_provider)
    endpoint = model.get("endpoint") or {}
    role_models = _role_models(effective)
    model_blocked = False
    model_detail = []
    for role, spec in role_models.items():
        provider, name = spec["provider"], spec["name"]
        if is_vibe:
            # Vibe resolves providers and credentials from its own
            # configuration (~/.vibe/config.toml + keyring); the
            # readiness reading records the binary, not per-provider
            # auth. The dispatch gate still requires a configured model.
            if not name:
                blockers.append(_b(
                    "model-unavailable",
                    f"role {role}: no model configured"))
                model_blocked = True
                model_detail.append(f"{role}: no model")
                continue
            model_detail.append(f"{role}: {spec['model']} ok (vibe-resolved)")
            continue
        if provider and provider not in auth_providers:
            blockers.append(_b(
                "model-auth-failed",
                f"role {role}: provider {provider} not authenticated"))
            model_blocked = True
            model_detail.append(f"{role}: {provider} auth failed")
            continue
        if provider == configured_provider and \
                endpoint.get("reachable") is False:
            blockers.append(_b(
                "model-unavailable",
                f"role {role}: endpoint {model.get('base_url')} "
                f"unreachable ({endpoint.get('error')})"))
            model_blocked = True
            model_detail.append(f"{role}: endpoint unreachable")
            continue
        if endpoint.get("reachable") and endpoint.get("models") is not None \
                and provider == configured_provider \
                and name not in endpoint["models"]:
            blockers.append(_b(
                "model-unavailable",
                f"role {role}: model {name!r} not listed by endpoint"))
            model_blocked = True
            model_detail.append(f"{role}: {name} not listed")
            continue
        model_detail.append(f"{role}: {spec['model']} ok")
    if model.get("error") and not model_blocked and not is_vibe:
        blockers.append(_b("model-unavailable", model["error"]))
        model_blocked = True
        model_detail.append(str(model["error"]))
    outcomes.append(_outcome(
        "model", "blocked" if model_blocked else "pass",
        "; ".join(model_detail) or "no roles configured"))

    # -- pinned skill revisions (Hermes-managed IDD skills) -----------------------
    # Vibe references skills in the prompt rules; it does not load
    # Hermes-managed IDD skill pins, so the pin-satisfaction check is
    # a Hermes-path concern.
    installed_skills = idd.get("skills") or {}
    approved = effective.get("skills", {}).get("approved", {})
    if is_vibe:
        outcomes.append(_outcome(
            "skill-versions", "pass",
            "vibe prompt-referenced skills; no Hermes pin check"))
    else:
        skill_gaps = []
        for skill, pin in approved.items():
            installed = installed_skills.get(skill)
            if installed is None:
                skill_gaps.append(f"{skill}: not installed")
            elif not _skill_ok(pin, installed):
                skill_gaps.append(
                    f"{skill}: pin {pin} != installed {installed}")
        if skill_gaps:
            blockers.append(_b("skill-version-mismatch",
                               "; ".join(skill_gaps)))
            outcomes.append(_outcome("skill-versions", "blocked",
                                     "; ".join(skill_gaps)))
        else:
            outcomes.append(_outcome(
                "skill-versions", "pass",
                f"{len(approved)} approved pin(s) satisfied"))

    # -- competing automation owner (A4) ------------------------------------------------
    conflicts = []
    if rules.get("allow_auto_merge"):
        conflicts.append("repo allow_auto_merge=true")
    for path in rules.get("automation_files") or []:
        conflicts.append(f"automation config {path}")
    nwo = (readings.get("repository") or {}).get("name")
    if not is_vibe:
        for task in hermes.get("kanban_tasks") or []:
            if nwo and nwo.split("/")[-1] in json.dumps(task):
                conflicts.append(
                    f"existing kanban task {task.get('id', '?')} "
                    f"references {nwo}")
    if conflicts:
        blockers.append(_b("conflicting-task-owner",
                           "; ".join(conflicts)))
        outcomes.append(_outcome("automation-owner", "blocked",
                                 "; ".join(conflicts)))
    else:
        outcomes.append(_outcome("automation-owner", "pass",
                                 "factory is the sole automation owner"))

    # -- base protection + verification contract ------------------------------------------
    # An unverified protection surface is a blocker, not a pass: the
    # merge precondition is a named prerequisite (A3) and readiness
    # certifies only what it could check.
    if not rules or rules.get("skipped"):
        blockers.append(_b(
            "base-unprotected",
            f"branch protection could not be verified — "
            f"{(rules or {}).get('skipped', 'no repo_rules reading')}"))
        outcomes.append(_outcome("base-protection", "blocked",
                                 "protection unverified"))
    else:
        if not rules.get("protected"):
            blockers.append(_b(
                "base-unprotected",
                f"{nwo or '<repo>'}:{rules.get('default_branch')} has no "
                "branch protection"))
            outcomes.append(_outcome("base-protection", "blocked",
                                     "unprotected base"))
        elif not rules.get("required_checks"):
            blockers.append(_b(
                "base-unprotected",
                "branch protection names no required status checks"))
            outcomes.append(_outcome("base-protection", "blocked",
                                     "no required checks"))
        elif rules.get("strict_up_to_date") is not True:
            blockers.append(_b(
                "base-unprotected",
                "base does not require an up-to-date head (strict=false)"))
            outcomes.append(_outcome("base-protection", "blocked",
                                     "strict=false"))
        elif rules.get("enforce_admins") is False:
            blockers.append(_b(
                "base-unprotected",
                "enforce_admins disabled — credentials may bypass "
                "required checks"))
            outcomes.append(_outcome("base-protection", "blocked",
                                     "enforce_admins off"))
        else:
            outcomes.append(_outcome("base-protection", "pass",
                                     "checks enforced on up-to-date base"))

        required = set((effective.get("verification") or {})
                       .get("required_checks", {}).get("contexts") or [])
        observed = set(rules.get("required_checks") or [])
        if required and not required.issubset(observed):
            missing = sorted(required - observed)
            blockers.append(_b(
                "verification-contract-unmet",
                f"manifest requires check contexts absent from "
                f"protection: {missing}"))
            outcomes.append(_outcome("verification-contract", "blocked",
                                     f"missing contexts {missing}"))
        else:
            outcomes.append(_outcome(
                "verification-contract", "pass",
                f"{len(required)} manifest context(s) covered"))

    # -- publication identity (#145) ---------------------------------------------------------
    # Checked only when declared: without the group no outcome, blocker
    # or report field is added, so the report keeps its earlier shape.
    publication = schema.publication_identity(effective)
    publication_summary = None
    if publication is not None:
        pub_blockers, pub_outcome, publication_summary = \
            _evaluate_publication(readings.get("publication"), publication,
                                  rules, readings.get("repository") or {},
                                  nwo or '<repo>')
        blockers.extend(pub_blockers)
        outcomes.append(pub_outcome)

    # -- worker profiles + the approved skills they load (#71) ---------------------------------
    # Hermes-path only: the Vibe adapter has no named profiles (the
    # worker runs as the operating user with Vibe's own config).
    if is_vibe:
        outcomes.append(_outcome("worker-profiles", "pass",
                                 "vibe runs as the operating user; "
                                 "no named profiles"))
        outcomes.append(_outcome("worker-skills", "pass",
                                 "vibe prompt-referenced skills"))
    else:
        declared = _declared_profiles(effective)
        profile_readings = readings.get("profiles")
        present_profiles = []
        profile_gaps = []
        for profile, roles in declared.items():
            who = ", ".join(roles)
            reading = (profile_readings or {}).get(profile)
            if not isinstance(reading, dict):
                profile_gaps.append(
                    f"role {who}: profile {profile} not verified "
                    f"(no profiles reading)")
            elif not reading.get("exists"):
                profile_gaps.append(
                    f"role {who}: {reading.get('home') or profile} "
                    "does not exist")
            else:
                present_profiles.append((profile, reading))
        for gap in profile_gaps:
            blockers.append(_b("missing-worker-profile", gap))
        if not declared:
            outcomes.append(_outcome("worker-profiles", "pass",
                                     "no worker profiles declared"))
        elif profile_gaps:
            outcomes.append(_outcome("worker-profiles", "blocked",
                                     "; ".join(profile_gaps)))
        else:
            outcomes.append(_outcome(
                "worker-profiles", "pass",
                f"{len(declared)} declared profile(s) present"))

        unloadable = []
        for profile, reading in present_profiles:
            skill_readings = reading.get("skills") or {}
            for skill in approved:
                entry = skill_readings.get(skill)
                if not isinstance(entry, dict):
                    unloadable.append(
                        f"profile {profile}: skill {skill} — not checked")
                elif not entry.get("loadable"):
                    unloadable.append(
                        f"profile {profile}: skill {skill} — "
                        f"{entry.get('detail') or 'not loadable'}")
        for gap in unloadable:
            blockers.append(_b("worker-skill-unloadable", gap))
        if unloadable:
            outcomes.append(_outcome("worker-skills", "blocked",
                                     "; ".join(unloadable)))
        else:
            outcomes.append(_outcome(
                "worker-skills", "pass",
                f"{len(approved)} approved skill(s) loadable in "
                f"{len(present_profiles)} profile(s)"))

    # -- preview provider (#71) ---------------------------------------------------------------
    provider = _preview_provider(effective)
    preview = readings.get("preview") or {}
    if provider == schema.PREVIEW_PROVIDER_NONE:
        outcomes.append(_outcome("preview-provider", "pass",
                                 "no preview declared"))
    elif provider == "github-pages":
        pages = preview.get("pages") if preview.get("provider") == \
            provider else None
        if not isinstance(pages, dict):
            problem = "no preview reading"
        elif pages.get("error"):
            problem = f"pages API: {pages['error']}"
        elif pages.get("branch") != "gh-pages" or pages.get("path") != "/":
            problem = (f"pages serves {pages.get('branch')!r}:"
                       f"{pages.get('path')!r} — expected the gh-pages "
                       "branch at /")
        elif not pages.get("html_url"):
            problem = "pages API returned no html_url"
        else:
            problem = None
        if problem:
            blockers.append(_b("pages-not-configured", problem))
            outcomes.append(_outcome("preview-provider", "blocked",
                                     problem))
        else:
            outcomes.append(_outcome(
                "preview-provider", "pass",
                f"github-pages serves gh-pages at / ({pages['html_url']})"))
    else:
        vercel = preview.get("vercel") if preview.get("provider") == \
            provider else None
        if not isinstance(vercel, dict):
            problem = "no preview reading"
        elif not (vercel.get("project_id") and vercel.get("org_id")):
            problem = (f"{vercel.get('link') or '.vercel/project.json'} "
                       "lacks projectId/orgId")
        else:
            problem = None
        if problem:
            blockers.append(_b("vercel-project-unlinked", problem))
            outcomes.append(_outcome("preview-provider", "blocked",
                                     problem))
        else:
            outcomes.append(_outcome("preview-provider", "pass",
                                     f"{provider} project linked"))

    # -- transport -------------------------------------------------------------------------
    # The Hermes gateway owns kanban dispatch and worker liveness, so
    # its supervision is always required on the Hermes path; the
    # Telegram adapter only when the manifest uses Telegram (#71).
    # The Vibe adapter owns the process lifecycle directly — there is
    # no gateway to supervise.
    needs_telegram = telegram_required(effective)
    transport_gaps = []
    if needs_telegram and not transport.get("telegram_adapter"):
        transport_gaps.append("telegram platform adapter not installed")
    if not is_vibe and not (hermes.get("gateway") or {}).get("supervised"):
        transport_gaps.append("gateway is not supervised/running")
    for gap in transport_gaps:
        blockers.append(_b("missing-transport", gap))
    if transport_gaps:
        outcomes.append(_outcome("transport", "blocked",
                                 "; ".join(transport_gaps)))
    elif needs_telegram:
        outcomes.append(_outcome("transport", "pass",
                                 "telegram adapter + supervised gateway"))
    elif is_vibe:
        outcomes.append(_outcome(
            "transport", "pass",
            "vibe adapter owns process lifecycle; telegram not required"))
    else:
        outcomes.append(_outcome(
            "transport", "pass",
            "supervised gateway; telegram not required (not an approval "
            "channel or notification destination)"))

    verdict = "ready" if not blockers else "not-ready"
    report = {
        "event": "setup_checked",
        "project_id": project_id,
        "checked_at": checked_at or _utcnow(),
        "duration_ms": duration_ms,
        "verdict": verdict,
        "dispatch": "allowed" if not blockers else "denied",
        "dispatched": False,   # no dispatch path exists here, by design
        "blockers": blockers,
        "blocker_codes": [b["code"] for b in blockers],
        "capability_blockers": _capability_blockers(blockers),
        "prerequisite_outcomes": outcomes,
        "operations": ops,
        "cancellation": {
            "supported": ops.get("cancel", {}).get("supported", is_vibe),
            "required_verbs": list(KANBAN_OPS["cancel"]) if not is_vibe else [],
            "present": sorted(
                set(KANBAN_OPS["cancel"]) - set(ops.get("cancel", {}).get("missing", []))
            ) if not is_vibe else ["SIGTERM"],
        },
        "version_set": {
            "hermes": list(hermes_version) if hermes_version and not is_vibe else None,
            "vibe": list(hermes_version) if hermes_version and is_vibe else None,
            "runtime": runtime_name,
            "schema": schema_version,
            "kit": VERSION,
            "skills": {skill: {"pin": pin,
                               "installed": installed_skills.get(skill)}
                       for skill, pin in approved.items()},
        },
        "recipe": {
            "runtime": runtime_name,
            "preview": (effective.get("endpoint") or {})
            .get("preview", {}).get("provider"),
            "merge": (effective.get("endpoint") or {})
            .get("merge", {}).get("method"),
        },
        "permissions": {
            "github": {
                "authenticated": (credentials.get("github") or {})
                .get("authenticated"),
                "user": (credentials.get("github") or {}).get("user"),
                "token_scopes": (credentials.get("github") or {})
                .get("token_scopes") or [],
            },
            "vercel": {
                "authenticated": (credentials.get("vercel") or {})
                .get("authenticated"),
                "user": (credentials.get("vercel") or {}).get("user"),
            },
            "telegram": {
                "env_keys": len(transport.get("telegram_env_keys") or []),
            },
        },
        "verification_commands": list(
            (effective.get("verification") or {})
            .get("acceptance_commands") or []),
    }
    if publication_summary is not None:
        report["permissions"]["publication"] = publication_summary
    # A5 — the emitted report itself must never carry a token: scan its
    # serialized form and say so on the record.
    blob = json.dumps(report, ensure_ascii=True)
    report["canary_scan"] = "clean" if not canary_scan(blob) else "FLAGGED"
    return report


# ---------------------------------------------------------------------------
# Live collectors — self-contained port of the spike probe's collection half.
# Every collector degrades to data, never an exit: a missing tool is a named
# reading, which is the point of the verdict.
# ---------------------------------------------------------------------------

def _run(argv, timeout=15):
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
            env={**os.environ, "NO_COLOR": "1", "TERM": "dumb"})
        return {"ok": proc.returncode == 0, "code": proc.returncode,
                "out": (proc.stdout + proc.stderr).strip()}
    except FileNotFoundError:
        return {"ok": False, "code": None, "out": f"{argv[0]} not found"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": None, "out": "timed out"}
    except OSError as exc:
        return {"ok": False, "code": None, "out": str(exc)}


def _gh_json(args):
    result = _run(["gh"] + args, timeout=20)
    if not result["ok"]:
        return None
    try:
        return json.loads(result["out"])
    except (json.JSONDecodeError, ValueError):
        return None


def _collect_hermes(hermes_bin):
    out = {"bin": hermes_bin}
    ver = _run([hermes_bin, "--version"])
    if not ver["ok"]:
        out["version"] = None
        out["error"] = ver["out"] or "hermes --version failed"
        return out
    sem = _semver(ver["out"].splitlines()[0] if ver["out"] else None)
    out["version"] = list(sem) if sem else None
    help_out = _run([hermes_bin, "--help"])["out"]
    out["top_level"] = {name: (name in help_out) for name in
                        ("kanban", "webhook", "gateway", "auth",
                         "secrets", "send", "models")}
    kanban = _run([hermes_bin, "kanban", "--help"])
    verbs = []
    if kanban["ok"]:
        verbs = re.findall(r"^    ([a-z][a-z0-9-]*)", kanban["out"], re.M)
    out["kanban_verbs"] = sorted(set(verbs))
    webhook = _run([hermes_bin, "webhook", "subscribe", "--help"])
    out["webhook_subscribe"] = webhook["ok"] and "HMAC" in webhook["out"]
    gateway = _run([hermes_bin, "gateway", "status"], timeout=10)
    out["gateway"] = {
        "supervised": gateway["ok"] and (
            "supervised" in gateway["out"]
            or "Launchd" in gateway["out"]),
        "raw": gateway["out"].splitlines()[:3],
    }
    auth = _run([hermes_bin, "auth", "list"])
    out["auth_providers"] = sorted(set(re.findall(
        r"^([a-z][\w-]*) \(\d+ credentials?\)", auth["out"], re.M)))
    tasks = _run([hermes_bin, "kanban", "list", "--json"])
    try:
        out["kanban_tasks"] = json.loads(tasks["out"]) \
            if tasks["ok"] else []
    except json.JSONDecodeError:
        out["kanban_tasks"] = []
    return out


def _read_hermes_config(hermes_home):
    cfg = Path(hermes_home) / "config.yaml"
    found = {}
    if not cfg.is_file():
        return found
    section = None
    for line in cfg.read_text(
            encoding="utf-8", errors="replace").splitlines():
        if not line.startswith((" ", "\t")) and ":" in line:
            section = line.split(":", 1)[0].strip()
        elif section and ":" in line:
            key, _, val = line.strip().partition(":")
            val = val.strip().strip("'\"")
            if section == "model" and key.strip() in (
                    "provider", "default", "base_url", "api_mode"):
                found[f"model.{key.strip()}"] = val
    return found


def _collect_model(hermes_home, hermes_bin, model_url=None):
    cfg = _read_hermes_config(hermes_home)
    provider = cfg.get("model.provider")
    out = {"config": cfg, "provider": provider,
           "model": cfg.get("model.default"),
           "base_url": model_url or cfg.get("model.base_url")}
    auth = _run([hermes_bin, "auth", "list"])
    out["auth_providers"] = sorted(set(re.findall(
        r"^([a-z][\w-]*) \(\d+ credentials?\)", auth["out"], re.M)))
    if not provider:
        out["error"] = "no model.provider in hermes config"
        return out
    status = _run([hermes_bin, "auth", "status", provider])
    out["auth_status"] = "logged in" \
        if "logged in" in status["out"].lower() else status["out"]
    url = out["base_url"]
    if url and url.startswith(("http://", "https://")):
        # Imported here: only this probe needs it, and at module level it
        # costs every other command about 20 ms of start-up.
        import urllib.request
        try:
            req = urllib.request.Request(
                url.rstrip("/") + "/models",
                headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                data = json.loads(resp.read(65536))
            ids = [m.get("id") for m in data.get("data", [])]
            out["endpoint"] = {"reachable": True, "models": ids[:20],
                               "configured_model_listed":
                                   out["model"] in ids}
        except Exception as exc:  # noqa: BLE001 — failure IS the signal
            out["endpoint"] = {"reachable": False,
                               "error": type(exc).__name__}
    else:
        out["endpoint"] = {"reachable": None,
                           "note": "no http base_url — auth presence only"}
    return out


def _collect_repo(repo_arg):
    nwo = repo_arg
    if not nwo:
        remote = _run(["git", "remote", "get-url", "origin"])
        match = re.search(r"[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$",
                          remote["out"])
        if not match:
            return {"error": "no repo given and no usable origin remote"}
        nwo = match.group(1)
    info = _gh_json(["repo", "view", nwo, "--json",
                     "nameWithOwner,id,isPrivate,defaultBranchRef"])
    out = {"name": nwo}
    if info:
        out.update({
            "node_id": info.get("id"),
            "private": info.get("isPrivate"),
            "default_branch": (info.get("defaultBranchRef") or {})
            .get("name"),
        })
    else:
        out["error"] = f"gh repo view {nwo} failed"
    return out


def _collect_repo_rules(repo):
    nwo = (repo or {}).get("name")
    base = (repo or {}).get("default_branch")
    if not nwo or not base:
        return {"skipped": "repository unknown"}
    meta = _gh_json(["api", f"repos/{nwo}"]) or {}
    prot = _gh_json(["api", f"repos/{nwo}/branches/{base}/protection"])
    checks, strict, enforce_admins = [], None, None
    push_restrictions = None
    if prot:
        rsc = prot.get("required_status_checks") or {}
        checks = [c if isinstance(c, str) else c.get("context", "")
                  for c in rsc.get("contexts", [])]
        checks += [c.get("context", "")
                   for c in rsc.get("checks", []) if isinstance(c, dict)]
        strict = rsc.get("strict")
        enforce_admins = bool(
            (prot.get("enforce_admins") or {}).get("enabled"))
        restrictions = prot.get("restrictions")
        if isinstance(restrictions, dict):
            push_restrictions = {
                kind: sorted(entry.get(key) for entry in
                             restrictions.get(kind) or []
                             if isinstance(entry, dict) and entry.get(key))
                for kind, key in (("users", "login"), ("teams", "slug"),
                                  ("apps", "slug"))}
    found = []
    for path in AUTOMATION_FILES:
        result = _run(["gh", "api", f"repos/{nwo}/contents/{path}",
                       "--jq", ".path"], timeout=15)
        if result["ok"] and result["out"]:
            found.append(path)
    return {
        "default_branch": base,
        "allow_auto_merge": meta.get("allow_auto_merge"),
        # #246: the squash-merge commit title/message settings — the
        # repository defaults a merge that omits commit_title/
        # commit_message falls back to, so a hand (or kit-driven) squash
        # merge preserves the PR body when they are PR_TITLE/PR_BODY.
        "squash_merge_commit_title": meta.get("squash_merge_commit_title"),
        "squash_merge_commit_message":
            meta.get("squash_merge_commit_message"),
        "protected": bool(prot),
        "required_checks": sorted(c for c in checks if c),
        "strict_up_to_date": strict,
        "enforce_admins": enforce_admins,
        "push_restrictions": push_restrictions,
        "automation_files": found,
    }


def _collect_publication(remote, login, base=None):
    """The declared publication identity read under its own token
    (#145): the login it authenticates as, its role on the repository
    and its OAuth scopes. A failed read is recorded, never raised; the
    token itself is never recorded. A GitHub App login (#156) reads
    :func:`_collect_app_publication` instead; ``base`` is the base
    branch whose protection it must be able to read."""
    out = {"declared_login": login}
    try:
        out["login"] = remote.actor_identity().get("login")
    except RemoteError as exc:
        out.update(authenticated=False, error=str(exc)[:200])
        return out
    out["authenticated"] = True
    if schema.is_app_login(login):
        return _collect_app_publication(remote, base, out)
    try:
        out["permissions"] = remote.repository_permissions()
    except RemoteError as exc:
        out.update(permissions=None, permissions_error=str(exc)[:200])
    try:
        out["token_scopes"] = remote.token_scopes()
    except RemoteError as exc:
        out.update(token_scopes=None, token_scopes_error=str(exc)[:200])
    return out


def _collect_app_publication(remote, base, out):
    """An App installation token's reading (#156): the installation's
    permissions on the repository (``None`` with a reason when the App
    is not installed on it), the pull-request and issue write probes,
    and whether ``base``'s protection is readable."""
    try:
        perms = remote.installation_repository_permissions()
    except RemoteError as exc:
        out.update(permissions=None, permissions_error=str(exc)[:200])
    else:
        out["permissions"] = perms
        if perms is None:
            out["permissions_error"] = ("the App is not installed on the "
                                        "repository")
    for key, kind in (("pull_request_probe", "pulls"),
                      ("issues_probe", "issues")):
        try:
            out[key] = remote.write_permission_probe(kind)
        except RemoteError as exc:
            out.update({key: None, f"{key}_error": str(exc)[:200]})
    if not base:
        out.update(branch_protection_readable=None,
                   branch_protection_error="base branch unknown")
        return out
    try:
        out["branch_protection_readable"] = \
            remote.branch_protection_readable(base)
    except RemoteError as exc:
        out.update(branch_protection_readable=None,
                   branch_protection_error=str(exc)[:200])
    return out


def _collect_credentials():
    out = {}
    gh = _run(["gh", "auth", "status"])
    if gh["ok"]:
        scopes = re.findall(r"Token scopes?:\s*(.+)", gh["out"])
        account = (re.search(r"account (\S+)", gh["out"])
                   or re.search(r"as (\S+)", gh["out"]))
        out["github"] = {
            "authenticated": True,
            "token_scopes": [s.strip().strip("'")
                             for line in scopes
                             for s in line.split(",")],
            "user": account.group(1) if account else None,
        }
    else:
        out["github"] = {"authenticated": False,
                         "error": gh["out"].splitlines()[-1:]}
    vercel = _run(["vercel", "whoami"], timeout=10)
    user = next((ln.strip() for ln in vercel["out"].splitlines()
                 if ln.strip() and " " not in ln.strip()
                 and "vercel" not in ln.lower()
                 and not ln.strip().startswith(("╭", "╰", "│"))), None)
    out["vercel"] = {"authenticated": vercel["ok"] and bool(user),
                     "user": user if vercel["ok"] else None}
    return out


def _collect_idd(skills_root):
    skills = {}
    root = Path(skills_root) if skills_root else \
        Path.home() / ".agents" / "skills"
    if root.is_dir():
        for skill_md in sorted(root.glob("*/SKILL.md")):
            try:
                head = skill_md.read_text(
                    encoding="utf-8", errors="replace")[:4000]
            except OSError:
                continue
            match = re.search(r"^\s*version:\s*([\w.]+)", head, re.M)
            skills[skill_md.parent.name] = \
                match.group(1) if match else "unversioned"
    return {"skills_root": str(root), "skills": skills}


def _collect_transport(hermes_home):
    home = Path(hermes_home)
    adapter = home / "hermes-agent" / "plugins" / "platforms" / "telegram"
    env_file = home / ".env"
    env_keys = set()
    if env_file.is_file():
        for line in env_file.read_text(
                encoding="utf-8", errors="replace").splitlines():
            match = re.match(r"^([A-Z][A-Z0-9_]+)=", line.strip())
            if match:
                env_keys.add(match.group(1))
    return {
        "telegram_adapter": adapter.is_dir(),
        "telegram_env_keys": sorted(
            k for k in env_keys if k.startswith("TELEGRAM")),
        "env_file": str(env_file) if env_file.is_file() else None,
    }


def _skill_reading(skills_dir, skill):
    """Can a profile whose skills live in ``skills_dir`` load ``skill``?

    Looks at ``<skills>/<skill>`` and one category level deeper
    (``<skills>/<category>/<skill>``). A dangling symlink is reported
    as such — ``glob`` never matches through one, so the link itself
    is inspected."""
    candidates = [skills_dir / skill]
    try:
        if skills_dir.is_dir():
            candidates += [entry / skill for entry in
                           sorted(skills_dir.iterdir())
                           if entry.is_dir() and entry.name != skill]
    except OSError:
        pass
    found = None
    for path in candidates:
        if path.is_symlink() and not path.exists():
            try:
                target = os.readlink(path)
            except OSError:
                target = "?"
            found = found or {"loadable": False,
                              "detail": f"dangling symlink -> {target}"}
            continue
        if not path.is_dir():
            continue
        skill_md = path / "SKILL.md"
        if skill_md.is_symlink() and not skill_md.exists():
            try:
                target = os.readlink(skill_md)
            except OSError:
                target = "?"
            found = found or {"loadable": False,
                              "detail": f"dangling symlink -> {target}"}
            continue
        if not skill_md.is_file():
            found = found or {"loadable": False,
                              "detail": "SKILL.md missing"}
            continue
        try:
            with open(skill_md, "rb") as handle:
                handle.read(1)
        except OSError as exc:
            found = found or {"loadable": False,
                              "detail": f"SKILL.md unreadable: "
                                        f"{type(exc).__name__}"}
            continue
        return {"loadable": True, "detail": "ok"}
    return found or {"loadable": False, "detail": "not present"}


def _collect_profiles(effective, hermes_home):
    """One reading per declared worker profile: its home, whether it
    exists, and whether each approved skill is loadable from it."""
    approved = (effective.get("skills") or {}).get("approved") or {}
    out = {}
    for profile in _declared_profiles(effective):
        home = _profile_home(hermes_home, profile)
        exists = home.is_dir()
        skills = {}
        if exists:
            for skill in approved:
                skills[skill] = _skill_reading(home / "skills", skill)
        out[profile] = {"home": str(home), "exists": exists,
                        "skills": skills}
    return out


def _collect_preview(effective, repo_root):
    """The preview provider's configuration as the driver checks it at
    start — Pages source/URL, or the Vercel link's presence (booleans
    only; the ids never enter the report)."""
    provider = _preview_provider(effective)
    if provider == schema.PREVIEW_PROVIDER_NONE:
        return {"provider": schema.PREVIEW_PROVIDER_NONE}
    if provider == "github-pages":
        identity = effective.get("identity") or {}
        full_name = f"{identity.get('owner')}/{identity.get('name')}"
        data = _gh_json(["api", f"repos/{full_name}/pages"])
        if not isinstance(data, dict):
            pages = {"error": f"gh api repos/{full_name}/pages failed "
                              "(Pages not enabled or unreadable)"}
        else:
            source = data.get("source") or {}
            pages = {"branch": source.get("branch"),
                     "path": source.get("path"),
                     "html_url": data.get("html_url")}
        return {"provider": provider, "pages": pages}
    link = Path(repo_root or ".") / ".vercel" / "project.json"
    project_id = org_id = False
    if link.is_file():
        try:
            data = json.loads(link.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                project_id = bool(data.get("projectId"))
                org_id = bool(data.get("orgId"))
        except (OSError, json.JSONDecodeError, ValueError):
            pass
    return {"provider": provider,
            "vercel": {"link": ".vercel/project.json",
                       "project_id": project_id, "org_id": org_id}}


def collect_readings(*, repo=None, hermes_bin="hermes",
                     hermes_home=None, skills_root=None,
                     model_url=None, effective=None, repo_root=None,
                     publication_environ=None):
    """Collect live readiness readings for the selected recipe.

    Stdlib-only subprocess calls; every collector degrades to recorded
    data so the verdict names what is missing instead of crashing.
    With ``effective``, also collects the manifest-dependent readings —
    worker profiles and the preview provider (``repo_root``: the local
    checkout holding ``.vercel/project.json``).

    The runtime binary probed follows ``effective.runtime.name``:
    ``hermes`` for ``hermes-kanban``, ``vibe`` for ``vibe``. The
    readings dict keeps the same keys (``hermes`` carries the runtime
    binary's version/capability probe) so ``evaluate`` reads one shape.

    A declared ``publication`` identity adds a ``publication`` reading,
    taken through a tokened remote whose ``env:`` token is read from
    ``publication_environ`` (default ``os.environ``). Without the group
    no such reading exists and nothing runs under any token.
    """
    hermes_home = hermes_home or str(Path.home() / ".hermes")
    runtime_name = (effective or {}).get("runtime", {}).get("name") or ""
    is_vibe = runtime_name == "vibe"
    runtime_binary = RUNTIME_PINS.get(runtime_name, ("hermes", None))[0]
    if is_vibe:
        hermes_bin = runtime_binary
    repo_info = _collect_repo(repo)
    extra = {}
    if effective is not None:
        extra = {
            "profiles": (
                {} if is_vibe else _collect_profiles(effective, hermes_home)
            ),
            "preview": _collect_preview(effective, repo_root),
        }
        publication = schema.publication_identity(effective)
        if publication is not None:
            identity = effective.get("identity") or {}
            remote = GhCliRemote(
                identity.get("repo_id"),
                f"{identity.get('owner')}/{identity.get('name')}",
                cwd=repo_root,
                publication_login=publication["github_login"],
                token_ref=publication["token"],
                environ=publication_environ)
            extra["publication"] = _collect_publication(
                remote, publication["github_login"],
                base=(repo_info or {}).get("default_branch"))
    return {
        "collector": "factory_kit.setup.readiness",
        "repository": repo_info,
        "host": {
            "os": platform.uname().system,
            "release": platform.uname().release,
            "machine": platform.uname().machine,
            "python": platform.python_version(),
        },
        "hermes": _collect_hermes(hermes_bin),
        "model": _collect_model(hermes_home, hermes_bin,
                                model_url=model_url),
        "idd": _collect_idd(skills_root),
        "credentials": _collect_credentials(),
        "repo_rules": _collect_repo_rules(repo_info),
        "transport": _collect_transport(hermes_home),
        **extra,
    }


# ---------------------------------------------------------------------------
# setup_checked — persist the verdict, gate registration (A6).
# ---------------------------------------------------------------------------

def run_setup_checked(*, project_id, effective, store=None,
                      registration_store=None, supported_versions=None,
                      readings=None, collector=None, duration_ms=None):
    """Run substantive readiness and persist its outcome.

    - ``readings`` may be a recorded fixture dict or ``None`` for live
      collection (``collector`` overrides the collector for tests).
    - The ``setup_checked`` event is appended to ``store`` with project
      ID, version set, duration and per-prerequisite outcomes — whether
      the verdict is ready or not, so failed setup stays diagnosable.
    - Registration is *enabled* only when a pending registration row
      already exists (created by an accepted plan) **and** the verdict is
      ready. A failing verdict refreshes an existing row's recorded
      readiness but never creates one — nothing is registered or
      presented as authorized on a failed setup.
    """
    started = time.monotonic()
    if readings is None:
        readings = collector() if collector else \
            collect_readings(effective=effective)
    if duration_ms is None:
        duration_ms = int((time.monotonic() - started) * 1000)

    report = evaluate(readings, effective, project_id=project_id,
                      duration_ms=duration_ms)

    _bind_ledger(store, project_id)

    repo_id = (effective.get("identity") or {}).get("repo_id")
    if registration_store is not None and repo_id:
        existing = registration_store.get(repo_id)
        if existing is None:
            report["setup_enabled"] = False
            report["registration"] = {
                "status": "absent",
                "detail": "no registration row — apply an accepted plan "
                          "first; readiness alone registers nothing (A6)",
            }
        else:
            report["setup_enabled"] = report["verdict"] == "ready"
            # Re-registering refreshes the observational readiness field
            # and never broadens the bound generation; a drifted policy
            # surface takes the park/new-generation path inside
            # RegistrationStore itself.
            registration_store.register(
                effective, readiness=report,
                supported_versions=supported_versions or [])
            report["registration"] = {
                "status": "enabled" if report["setup_enabled"]
                else "not-ready",
                "repo_id": repo_id,
            }
    else:
        report["setup_enabled"] = False
        report["registration"] = {"status": "no-store"}

    _record_checked(store, project_id, report)
    return report


def record_flow_base_blocked(*, error, store=None,
                             registration_store=None):
    """Record a not-ready verdict for a manifest whose ``flow.extends``
    base cannot be used (#91) — ``error`` is the
    :class:`~factory_kit.config.schema.FlowBaseError`.

    There is no effective config, so no probe runs: the report carries
    one named blocker (``error.code``), ``dispatch: denied``, and the
    same ``setup_checked`` event as any run. An existing registration
    row stops being ready; none is created."""
    project_id = error.repo_id
    detail = "; ".join(p["message"] for p in error.problems)
    report = {
        "event": "setup_checked",
        "project_id": project_id,
        "checked_at": _utcnow(),
        "duration_ms": 0,
        "verdict": "not-ready",
        "dispatch": "denied",
        "dispatched": False,
        "blockers": [_b(error.code, detail)],
        "blocker_codes": [error.code],
        "capability_blockers": {"execution": [error.code],
                                "publication": []},
        "prerequisite_outcomes": [_outcome("flow-base", "blocked",
                                           detail)],
        "version_set": {"kit": VERSION},
        "setup_enabled": False,
    }
    report["canary_scan"] = "clean" if not canary_scan(
        json.dumps(report, ensure_ascii=True)) else "FLAGGED"
    _bind_ledger(store, project_id)
    if registration_store is None:
        report["registration"] = {"status": "no-store"}
    elif registration_store.record_readiness(project_id, report):
        report["registration"] = {"status": "not-ready",
                                  "repo_id": project_id}
    else:
        report["registration"] = {
            "status": "absent",
            "detail": "no registration row whose readiness setup may "
                      "refresh — nothing is registered or enabled"}
    _record_checked(store, project_id, report)
    return report


def _bind_ledger(store, project_id):
    if store is not None and project_id:
        # Bind the ledger to this project before any event lands; a
        # ledger owned by another project refuses (OwnershipError).
        store.set_project_id(project_id)


def _record_checked(store, project_id, report):
    if store is not None:
        store.record_event("setup_checked", {
            "project_id": project_id,
            "version_set": report["version_set"],
            "duration_ms": report["duration_ms"],
            "verdict": report["verdict"],
            "blocker_codes": report["blocker_codes"],
            "prerequisite_outcomes": report["prerequisite_outcomes"],
        })
