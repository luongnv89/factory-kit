#!/usr/bin/env python3
"""``.factory-kit.yml`` manifest schema — validation, defaults and digests.

Finalizes the spike-proven configuration contract (PRD §6.3 CFG01–CFG09,
CFG-C01/C02; issue #6 / Task 2.1) for the recipe selected in Sprint 1
(``docs/decisions/tested-recipe-selection.md``):

- runtime: the Hermes Kanban profile worker — the only paved worker path
- preview provider: Vercel preview deployments (never production), GitHub
  Pages sub-path previews, or a declared ``none`` for a project with
  nothing to deploy (a library) — see :func:`preview_required`
- merge: ``gh pr merge --squash`` by the human-approved merge owner
- package: Python 3 stdlib-only native plugin ``factory-kit``

Every check below is configuration validation, not a measured result: the
numerical defaults (1 active task, 2 implementation attempts, 60 active
worker minutes, 24 wall hours, 60-minute approval expiry, 10-minute maximum
merge smoke age, 7-day worker logs, 30-day detailed audit) remain proposed
under Q9 and are bounded here, not claimed as measurements.

Validation is deny-by-default and fail-explicit: unknown fields, missing
roles, unpinned skills, incompatible versions, literal secrets and
worker-controllable escape hatches all fail with actionable errors naming
the offending path.
"""

from __future__ import annotations

import hashlib
import json
import re

from factory_kit import SUPPORTED_SCHEMA_VERSIONS
from factory_kit.policy import globs as _globs
from . import flow as _flow
from . import flow_extends as _extends
from . import yamlmini
from ..triage import questions as _tq

__all__ = [
    "ConfigError",
    "FlowBaseError",
    "FLOW_BASE_CODES",
    "SCHEMA_VERSION",
    "SUPPORTED_RUNTIMES",
    "SUPPORTED_PREVIEW_PROVIDERS",
    "PREVIEW_PROVIDER_NONE",
    "NO_PREVIEW_BINDING",
    "preview_required",
    "SUPPORTED_MERGE_METHODS",
    "APPROVAL_CHANNELS",
    "approval_channels",
    "DEFAULT_CLAIM",
    "CLAIM_LABEL_RE",
    "claim_settings",
    "REQUIRED_ROLES",
    "OPTIONAL_ROLES",
    "REQUIRED_DISABLED",
    "SECRET_REF_SCHEMES",
    "RESERVED_TOKEN_ENV",
    "DEFAULT_LIMITS",
    "LIMIT_BOUNDS",
    "PREVIEW_VISIBILITIES",
    "DEFAULT_PREVIEW",
    "DEFAULT_FLOW",
    "FLOW_SCHEMA_VERSION",
    "authority_key",
    "effective_digest",
    "policy_digest",
    "is_execution_authorized",
    "is_publication_authorized",
    "publication_identity",
    "is_app_login",
    "factory_actors",
    "load_manifest",
    "load_manifest_file",
    "validate",
]

SCHEMA_VERSION = 1

#: The first manifest schema that may declare a ``flow:`` group (#88).
#: Setup still writes schema 1 manifests; ``factory-setup upgrade``
#: moves one to 2 through ``migrations.MIGRATIONS[(1, 2)]``.
FLOW_SCHEMA_VERSION = 2

#: The flow a manifest without ``flow:`` runs — today's lane
#: (implement → review → publish → verify → preview → approve → merge).
#: See :mod:`factory_kit.config.flow`.
DEFAULT_FLOW = _flow.DEFAULT_FLOW

#: The supported worker runtimes. ``hermes-kanban`` is the original
#: paved path (spike boundary map); ``vibe`` is the Mistral Vibe CLI
#: headless adapter (#248) — a locally spawned, per-attempt bounded
#: subprocess over the same owned-worktree contract.
SUPPORTED_RUNTIMES = ("hermes-kanban", "vibe")

#: Preview providers — production deploys stay out of scope: Vercel
#: preview deployments (Q10) and GitHub Pages sub-path previews under
#: ``previews/<id>/`` on the repo's gh-pages branch.
SUPPORTED_PREVIEW_PROVIDERS = ("vercel", "github-pages")

#: A declared "no preview" contract — a project with nothing to deploy
#: (a library) says so in reviewed policy, ``endpoint.preview:
#: {provider: none}`` and nothing else. It is never inferred from a
#: missing preview row: every gate re-derives it from the bound config
#: via :func:`preview_required`, and approval/merge then rest on the
#: required checks plus independent review alone.
PREVIEW_PROVIDER_NONE = "none"

#: The preview binding an approval request carries under a declared
#: ``none`` contract — constant, so the request binds "no preview"
#: itself and a preview row appearing later never matches it.
NO_PREVIEW_BINDING = hashlib.sha256(b'{"preview":"not-applicable"}').hexdigest()

#: The one merge method selected by Q10.
SUPPORTED_MERGE_METHODS = ("squash",)

#: Roles that must each declare an available model (§6.3 Runtime and roles).
REQUIRED_ROLES = ("implementation", "review")

#: Roles a manifest may declare but need not (#102): ``triage`` is needed
#: only when ``flow.stages.triage`` is enabled and binds it, and
#: ``planning`` only when ``flow.stages.plan`` binds it (#107; the plan
#: stage may bind ``implementation`` instead) — the flow validation
#: checks that binding. Each validates like a required role.
OPTIONAL_ROLES = ("triage", "planning")

#: Capabilities permanently off for the MVP; the schema carries no key that
#: can enable them, so worker input can never turn them on (A4).
REQUIRED_DISABLED = (
    "production_deploy",
    "package_publish",
    "autonomous_merge",
)

#: Approved secret-storage reference schemes (CFG08; Q5 mechanism +
#: documented hardening: hermes secrets → Bitwarden/1Password, vault).
SECRET_REF_SCHEMES = ("env", "hermes-secrets", "bw", "op", "vault")
_SECRET_REF_RE = re.compile(
    r"^(env|hermes-secrets|bw|op|vault):[A-Za-z0-9_][A-Za-z0-9_./\-]*$"
)

#: Literal-secret canaries rejected under ``secrets:`` (CFG08). These mirror
#: the pre-commit security gate's known-prefix approach plus generic blob
#: shapes; fixtures/tests build canary strings programmatically so no
#: real-looking token is ever committed.
SECRET_CANARY_RES = tuple(
    re.compile(p)
    for p in (
        r"sk-(proj-)?[A-Za-z0-9_\-]{16,}",
        r"sk_live_[A-Za-z0-9]{16,}",
        r"AKIA[0-9A-Z]{16}",
        r"ASIA[0-9A-Z]{16}",
        r"gh[pousr]_[A-Za-z0-9]{20,}",
        r"github_pat_[A-Za-z0-9_]{30,}",
        r"xox[abprs]-[A-Za-z0-9\-]{10,}",
        r"glpat-[A-Za-z0-9_\-]{16,}",
        r"AIza[0-9A-Za-z_\-]{30,}",
        r"-{3,}\s*BEGIN\s+[A-Z ]*PRIVATE\s+KEY",
        r"[A-Fa-f0-9]{40,}",  # raw hex key/token blobs
        r"[A-Za-z0-9+/]{48,}={0,2}",  # long base64 blobs
    )
)

#: Q9-proposed defaults, validated as configuration (Task 2.1 notes).
DEFAULT_LIMITS = {
    "active_tasks": 1,
    "implementation_attempts": 2,
    "active_worker_minutes": 60,
    "wall_hours": 24,
}

#: Bounded configurability — a limit outside its bound fails validation.
LIMIT_BOUNDS = {
    "active_tasks": (1, 8),
    "implementation_attempts": (1, 5),
    "active_worker_minutes": (5, 480),
    "wall_hours": (1, 168),
}

DEFAULT_EVIDENCE = {
    "observation_freshness_minutes": 15,
    "event_retention_days": 30,
    "worker_log_retention_days": 7,
    "audit_retention_days": 30,
}
_EVIDENCE_BOUNDS = {
    "observation_freshness_minutes": (1, 1440),
    "event_retention_days": (1, 365),
    # Floors are the contract itself: worker logs keep ≥7 days, detailed
    # audit ≥30 — retention may lengthen, never shrink below them (A5).
    "worker_log_retention_days": (7, 30),
    "audit_retention_days": (30, 3650),
}
#: §7.1: these fields never belong in aggregate export; the manifest can
#: only widen the set, never drop a required redaction.
REQUIRED_REDACTIONS = (
    "issue_body",
    "code",
    "usernames",
    "tokens",
    "chat_text",
)

DEFAULT_ENDPOINT = {
    "approval_expiry_minutes": 60,
    "max_smoke_age_minutes": 10,
}
_ENDPOINT_BOUNDS = {
    "approval_expiry_minutes": (15, 120),
    "max_smoke_age_minutes": (1, 30),
}

#: Preview deployment contract (F11): the recipe's recorded values —
#: link-unlisted visibility, ≤24 h maximum lifetime and removal within
#: 60 minutes of confirmed task termination. Each stays *configurable*
#: inside its bound: a longer TTL or a slower cleanup target fails
#: validation rather than silently widening the resource window.
PREVIEW_VISIBILITIES = ("unlisted", "protected", "public")
DEFAULT_PREVIEW = {
    "visibility": "unlisted",
    "ttl_hours": 24,
    "cleanup_minutes": 60,
}
_PREVIEW_BOUNDS = {
    "ttl_hours": (1, 72),
    "cleanup_minutes": (5, 240),
}

#: Every key the schema knows, per group. Anything outside these sets is an
#: unknown field and fails (A2) — including would-be escape hatches such as
#: ``endpoint.production_deploy`` or ``skills.auto_discover: true`` (handled
#: as a known key that must stay false, so the error names the policy).
_TOP_LEVEL_KEYS = {
    "factory_kit",
    "identity",
    "registration",
    "authorization",
    "runtime",
    "skills",
    "verification",
    "limits",
    "evidence",
    "secrets",
    "endpoint",
    "flow",
    "review",
    "publication",
    "cli",
}
_GROUP_KEYS = {
    "identity": {"repo_id", "owner", "name"},
    "registration": {"owner"},
    "authorization": {
        "execution_opt_in",
        "github_actors",
        "github_roles",
        "telegram_users",
        "telegram_chats",
    },
    "runtime": {"name", "roles", "tools", "capabilities"},
    "skills": {"approved", "auto_discover"},
    "verification": {"acceptance_commands", "required_checks", "test_guard"},
    "limits": set(DEFAULT_LIMITS),
    "evidence": set(DEFAULT_EVIDENCE) | {"export", "tombstones"},
    "endpoint": {"preview", "merge", "disabled", "claim"},
    "review": {"path_rules", "security_notes"},
    "publication": {"github_login", "token"},
    "cli": {"profile", "state_dir", "format"},
}
_SUB_KEYS = {
    "runtime.roles": {"model", "profile", "harness"},
    "runtime.tools": {"allow", "deny"},
    "runtime.capabilities": {"allow", "deny"},
    "verification.required_checks": {"provider", "contexts", "conclusions"},
    "verification.test_guard": {
        "test_globs",
        "support_globs",
        "skip_patterns",
        "assertion_patterns",
        "definition_patterns",
    },
    "evidence.export": {"aggregate_only", "redact"},
    "evidence.tombstones": {"retain_until_registration_removal"},
    "endpoint.preview": {
        "provider",
        "environment",
        "visibility",
        "ttl_hours",
        "cleanup_minutes",
        "smoke",
        "build",
    },
    "endpoint.preview.build": {"commands", "output_dir", "base_env"},
    "endpoint.preview.smoke": {"command", "expect", "marker"},
    "endpoint.merge": {
        "method",
        "approval_expiry_minutes",
        "max_smoke_age_minutes",
        "approval_channels",
    },
    "endpoint.claim": {"label", "status_comment"},
    "review.path_rules.<id>": {"paths", "rule"},
}

#: The approval decision channels a manifest may enable (Task 3.2 +
#: operator-CLI addition). ``telegram`` is the original decision
#: transport; ``operator-cli`` authorizes a verified GitHub actor
#: deciding from the local driver CLI; ``github-review`` (#147) takes an
#: approving PR review by an allowlisted operator, and needs a declared
#: ``publication`` identity so the reviewer is never the PR's author.
#: The effective set is inside the policy digest, so enabling a channel
#: rekeys every contract. The first entry is the default set.
APPROVAL_CHANNELS = ("telegram", "operator-cli", "github-review")

#: The issue claim (#83): the label the lane puts on an issue while it
#: works on it, and whether it keeps one status comment there. The label
#: lands in ``gh`` argv and a URL path, so its shape is a GitHub label
#: name (at most 50 characters) of plain characters only.
DEFAULT_CLAIM = {"label": "agent:working", "status_comment": True}
CLAIM_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9:._/ -]{0,48}[A-Za-z0-9:._/-])?")

_REVISION_RE = re.compile(
    r"^(v?[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.\-]+)?|[0-9a-f]{40})$"
)

#: ``publication.github_login`` (#144) — a GitHub machine-account login:
#: letters, digits and single hyphens, at most 39 characters.
_GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")

#: ``publication.github_login`` backed by a GitHub App installation token
#: (#156): the App's slug (at most 34 characters, so the login fits
#: GitHub's 39) followed by the literal ``[bot]`` GitHub gives every App
#: account.
_GITHUB_APP_LOGIN_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,33}\[bot\]", re.IGNORECASE)

#: gh's own ambient token variables. A publication token stored under one
#: of them would be picked up by every ``gh`` call the controller makes,
#: the operator's identity reads included, so the two identities would
#: collapse into one (#144).
RESERVED_TOKEN_ENV = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)

#: ``endpoint.preview.build.base_env`` — a shell-style env name the
#: controller exports to the declared build commands (e.g. SITE_BASE).
_BASE_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


class ConfigError(Exception):
    """Manifest validation failed. ``problems`` is a list of dicts with
    ``path`` and ``message`` — one actionable entry per defect."""

    def __init__(self, problems):
        self.problems = list(problems)
        summary = "; ".join(f"{p['path']}: {p['message']}" for p in self.problems[:5])
        if len(self.problems) > 5:
            summary += f"; … and {len(self.problems) - 5} more"
        super().__init__(f"invalid .factory-kit.yml — {summary or 'no detail'}")


#: Why a ``flow.extends`` base could not be used (#91): no verified
#: copy in the state directory's cache, cached bytes that do not hash to
#: the pinned digest, or a base that is not a valid one-level flow for
#: this manifest's roles, skills and actors.
FLOW_BASE_CODES = (
    "flow-base-missing",
    "flow-base-digest-mismatch",
    "flow-base-invalid",
)


class FlowBaseError(ConfigError):
    """The manifest is valid except that its ``flow.extends`` base
    cannot be used (#91). ``code`` is one of :data:`FLOW_BASE_CODES`;
    ``repo_id`` is the manifest's validated ``identity.repo_id``, so
    setup can record a not-ready verdict for the registration without
    an effective config. Raised only when every other group validates."""

    def __init__(self, code, problems, *, repo_id):
        if code not in FLOW_BASE_CODES:
            raise ValueError(f"unknown flow-base code {code!r}")
        super().__init__(problems)
        self.code = code
        self.repo_id = repo_id


def _err(problems, path, message):
    problems.append({"path": path, "message": message})


def _is_int(value) -> bool:
    return type(value) is int  # bool is an int subclass; never numeric here


def _require_map(problems, node, path):
    if not isinstance(node, dict):
        _err(problems, path, f"must be a mapping, got {type(node).__name__}")
        return None
    return node


def _require_list(problems, node, path, *, allow_empty=False):
    if not isinstance(node, list):
        _err(problems, path, f"must be a list, got {type(node).__name__}")
        return None
    if not allow_empty and not node:
        _err(problems, path, "must not be empty")
        return None
    return node


def _require_str(problems, node, path):
    if not isinstance(node, str) or not node.strip():
        _err(problems, path, "must be a non-empty string")
        return None
    return node


def _check_unknown(problems, node, path, known):
    if isinstance(node, dict):
        for key in node:
            if key not in known:
                _err(
                    problems,
                    f"{path}.{key}" if path else key,
                    f"unknown field — remove it (manifest schema {SCHEMA_VERSION})",
                )


def _check_bounded(problems, node, path, defaults, bounds):
    for key, (lo, hi) in bounds.items():
        value = node.get(key, defaults[key])
        if not _is_int(value):
            _err(problems, f"{path}.{key}", "must be an integer")
        elif not lo <= value <= hi:
            _err(
                problems,
                f"{path}.{key}",
                f"must be between {lo} and {hi} (got {value})",
            )


# --------------------------------------------------------------------------
# Group validators — each appends to ``problems`` and never raises directly.
# --------------------------------------------------------------------------


def _v_identity(problems, node):
    node = _require_map(problems, node, "identity")
    if node is None:
        return
    _check_unknown(problems, node, "identity", _GROUP_KEYS["identity"])
    _require_str(problems, node.get("repo_id"), "identity.repo_id")
    _require_str(problems, node.get("owner"), "identity.owner")
    _require_str(problems, node.get("name"), "identity.name")


def _v_registration(problems, node):
    node = _require_map(problems, node, "registration")
    if node is None:
        return
    _check_unknown(problems, node, "registration", _GROUP_KEYS["registration"])
    _require_str(problems, node.get("owner"), "registration.owner")


def _v_authorization(problems, node):
    node = _require_map(problems, node, "authorization")
    if node is None:
        return
    _check_unknown(problems, node, "authorization", _GROUP_KEYS["authorization"])
    opt_in = node.get("execution_opt_in", False)
    if type(opt_in) is not bool:
        _err(
            problems,
            "authorization.execution_opt_in",
            "must be true or false (deny by default when absent)",
        )
    for key in ("github_actors", "github_roles"):
        items = _require_list(
            problems, node.get(key, []), f"authorization.{key}", allow_empty=True
        )
        if items:
            for i, item in enumerate(items):
                if not isinstance(item, str) or not item:
                    _err(
                        problems,
                        f"authorization.{key}[{i}]",
                        "must be a non-empty string",
                    )
    # CFG02: Telegram allowlists are numeric IDs only — a username string
    # can never authorize. Empty/absent lists deny everyone (default).
    for key in ("telegram_users", "telegram_chats"):
        items = _require_list(
            problems, node.get(key, []), f"authorization.{key}", allow_empty=True
        )
        if items:
            for i, item in enumerate(items):
                if not _is_int(item):
                    _err(
                        problems,
                        f"authorization.{key}[{i}]",
                        f"must be a numeric Telegram ID, got {item!r}",
                    )


def _v_runtime(problems, node):
    node = _require_map(problems, node, "runtime")
    if node is None:
        return
    _check_unknown(problems, node, "runtime", _GROUP_KEYS["runtime"])
    name = node.get("name")
    if name not in SUPPORTED_RUNTIMES:
        _err(
            problems,
            "runtime.name",
            f"unsupported runtime {name!r} — supported: "
            f"{', '.join(SUPPORTED_RUNTIMES)}",
        )
    roles = _require_map(problems, node.get("roles"), "runtime.roles")
    if roles is not None:
        for role in REQUIRED_ROLES + OPTIONAL_ROLES:
            spec = roles.get(role)
            if role in REQUIRED_ROLES and spec is None:
                _err(
                    problems,
                    f"runtime.roles.{role}",
                    "missing required role — declare an available "
                    "model per implementation/review role",
                )
                continue
            if role not in roles:
                continue  # an absent optional role; present-but-null fails
            spec = _require_map(problems, spec, f"runtime.roles.{role}")
            if spec is not None:
                _check_unknown(
                    problems, spec, f"runtime.roles.{role}", _SUB_KEYS["runtime.roles"]
                )
                _require_str(problems, spec.get("model"), f"runtime.roles.{role}.model")
                if "harness" in spec and spec.get("harness") not in SUPPORTED_RUNTIMES:
                    _err(
                        problems,
                        f"runtime.roles.{role}.harness",
                        "unsupported harness selection — supported: "
                        f"{', '.join(SUPPORTED_RUNTIMES)}; remove the "
                        "key to use runtime.name",
                    )
        for role in roles:
            if role not in REQUIRED_ROLES + OPTIONAL_ROLES:
                _err(
                    problems,
                    f"runtime.roles.{role}",
                    f"unknown role — supported roles: "
                    f"{', '.join(REQUIRED_ROLES + OPTIONAL_ROLES)}",
                )
    for group in ("tools", "capabilities"):
        policy = node.get(group)
        if policy is None:
            _err(
                problems,
                f"runtime.{group}",
                "missing tool/capability policy — declare allow/deny lists",
            )
            continue
        policy = _require_map(problems, policy, f"runtime.{group}")
        if policy is None:
            continue
        _check_unknown(
            problems, policy, f"runtime.{group}", _SUB_KEYS[f"runtime.{group}"]
        )
        for side in ("allow", "deny"):
            items = _require_list(
                problems,
                policy.get(side, []),
                f"runtime.{group}.{side}",
                allow_empty=True,
            )
            if items:
                for i, item in enumerate(items):
                    if not isinstance(item, str) or not item:
                        _err(
                            problems,
                            f"runtime.{group}.{side}[{i}]",
                            "must be a non-empty string",
                        )


def _v_skills(problems, node):
    node = _require_map(problems, node, "skills")
    if node is None:
        return
    _check_unknown(problems, node, "skills", _GROUP_KEYS["skills"])
    if node.get("auto_discover", False) is not False:
        _err(
            problems,
            "skills.auto_discover",
            "must be false — newly discovered skills never execute "
            "without an approved pin (CFG04)",
        )
    approved = _require_map(problems, node.get("approved"), "skills.approved")
    if approved is None:
        return
    if not approved:
        _err(
            problems,
            "skills.approved",
            "must name at least one approved skill with an immutable revision",
        )
    for skill_id, revision in approved.items():
        if not isinstance(revision, str) or not _REVISION_RE.match(revision.strip()):
            _err(
                problems,
                f"skills.approved.{skill_id}",
                f"unpinned revision {revision!r} — pin an immutable "
                "revision (semver or commit SHA), never latest/*",
            )


def _v_verification(problems, node):
    node = _require_map(problems, node, "verification")
    if node is None:
        return
    _check_unknown(problems, node, "verification", _GROUP_KEYS["verification"])
    commands = _require_list(
        problems, node.get("acceptance_commands"), "verification.acceptance_commands"
    )
    if commands:
        for i, command in enumerate(commands):
            if not isinstance(command, str) or not command.strip():
                _err(
                    problems,
                    f"verification.acceptance_commands[{i}]",
                    "must be a non-empty command string",
                )
    checks = _require_map(
        problems, node.get("required_checks"), "verification.required_checks"
    )
    if checks is None:
        # CFG05: the contract must exist even when the project declares no
        # protected checks — absence of the whole block is the empty
        # contract and fails.
        _err(
            problems,
            "verification.required_checks",
            "required — an empty verification contract is rejected even "
            "with no protected checks",
        )
        return
    _check_unknown(
        problems,
        checks,
        "verification.required_checks",
        _SUB_KEYS["verification.required_checks"],
    )
    _require_str(
        problems, checks.get("provider"), "verification.required_checks.provider"
    )
    for key in ("contexts", "conclusions"):
        items = _require_list(
            problems, checks.get(key), f"verification.required_checks.{key}"
        )
        if items:
            for i, item in enumerate(items):
                if not isinstance(item, str) or not item:
                    _err(
                        problems,
                        f"verification.required_checks.{key}[{i}]",
                        "must be a non-empty string",
                    )
    if "test_guard" in node:
        _v_test_guard(problems, node["test_guard"])


def _v_test_guard(problems, node):
    """``verification.test_guard`` (#79): the test guard's globs and
    regexes. Every key is optional — the guard's built-in Python and
    JS/TS defaults fill any key left out — but a declared key must be a
    non-empty list the guard can use as written."""
    node = _require_map(problems, node, "verification.test_guard")
    if node is None:
        return
    _check_unknown(
        problems, node, "verification.test_guard", _SUB_KEYS["verification.test_guard"]
    )
    for key in sorted(_SUB_KEYS["verification.test_guard"] & set(node)):
        path = f"verification.test_guard.{key}"
        items = _require_list(problems, node[key], path)
        for i, item in enumerate(items or ()):
            if not isinstance(item, str) or not item:
                _err(problems, f"{path}[{i}]", "must be a non-empty string")
            elif key in ("test_globs", "support_globs"):
                problem = _globs.lint_glob(item)
                if problem:
                    _err(problems, f"{path}[{i}]", problem)
            else:
                try:
                    re.compile(item)
                except re.error as exc:
                    _err(
                        problems,
                        f"{path}[{i}]",
                        f"not a valid regular expression ({exc}) — "
                        "single-quote it in YAML so backslashes stay "
                        "literal",
                    )


def _v_limits(problems, node):
    node = _require_map(problems, node, "limits")
    if node is None:
        return
    _check_unknown(problems, node, "limits", _GROUP_KEYS["limits"])
    _check_bounded(problems, node, "limits", DEFAULT_LIMITS, LIMIT_BOUNDS)


def _v_evidence(problems, node):
    node = _require_map(problems, node, "evidence")
    if node is None:
        return
    _check_unknown(problems, node, "evidence", _GROUP_KEYS["evidence"])
    _check_bounded(problems, node, "evidence", DEFAULT_EVIDENCE, _EVIDENCE_BOUNDS)
    export = node.get("export")
    if export is not None:
        export = _require_map(problems, export, "evidence.export")
        if export is not None:
            _check_unknown(
                problems, export, "evidence.export", _SUB_KEYS["evidence.export"]
            )
            agg = export.get("aggregate_only", True)
            if agg is not True:
                _err(
                    problems,
                    "evidence.export.aggregate_only",
                    "must be true — only aggregate pilot results may be "
                    "exported (§7.1)",
                )
            redact = _require_list(
                problems,
                export.get("redact", list(REQUIRED_REDACTIONS)),
                "evidence.export.redact",
                allow_empty=True,
            )
            if redact is not None:
                missing = set(REQUIRED_REDACTIONS) - set(redact)
                if missing:
                    _err(
                        problems,
                        "evidence.export.redact",
                        f"must redact {sorted(missing)} — required "
                        "redactions can widen, never shrink",
                    )
    tomb = node.get("tombstones")
    if tomb is not None:
        tomb = _require_map(problems, tomb, "evidence.tombstones")
        if tomb is not None:
            _check_unknown(
                problems, tomb, "evidence.tombstones", _SUB_KEYS["evidence.tombstones"]
            )
            keep = tomb.get("retain_until_registration_removal", True)
            if keep is not True:
                _err(
                    problems,
                    "evidence.tombstones.retain_until_registration_removal",
                    "must be true — identity tombstones survive until "
                    "explicit registration removal (replay resistance)",
                )


def _v_secret_ref(problems, path, value) -> bool:
    """One approved secret-storage reference (CFG08), shared by
    ``secrets`` and ``publication.token``. Whether it passed."""
    if not isinstance(value, str):
        _err(
            problems,
            path,
            "must be an approved secret-storage reference string "
            f"({'|'.join(SECRET_REF_SCHEMES)}:<ref>)",
        )
        return False
    if _SECRET_REF_RE.match(value):
        return True
    if any(rx.search(value) for rx in SECRET_CANARY_RES):
        _err(
            problems,
            path,
            "literal secret rejected — store it in approved secret "
            "storage and reference it as "
            f"{'|'.join(SECRET_REF_SCHEMES)}:<ref>",
        )
    else:
        _err(
            problems,
            path,
            "must be an approved secret-storage reference "
            f"({'|'.join(SECRET_REF_SCHEMES)}:<ref>), got {value!r}",
        )
    return False


def _v_secrets(problems, node):
    node = _require_map(problems, node, "secrets")
    if node is None:
        return
    for key, value in node.items():
        _v_secret_ref(problems, f"secrets.{key}", value)


def _v_publication(problems, node):
    """The optional ``publication`` group (#144): the factory's own
    GitHub identity, distinct from every operator. ``github_login`` is
    the machine account the kit publishes as, or a GitHub App's
    ``<slug>[bot]`` login backed by an installation token (#156);
    ``token`` is an approved secret reference to its credential, never
    the credential itself."""
    node = _require_map(problems, node, "publication")
    if node is None:
        return
    _check_unknown(problems, node, "publication", _GROUP_KEYS["publication"])
    for key in ("github_login", "token"):
        if key not in node:
            _err(problems, f"publication.{key}", "required")
    if "github_login" in node:
        login = _require_str(problems, node["github_login"], "publication.github_login")
        if login is not None and is_app_login(login):
            if not _GITHUB_APP_LOGIN_RE.fullmatch(login):
                _err(
                    problems,
                    "publication.github_login",
                    "must be a GitHub App login (the App's slug — "
                    "letters, digits and hyphens, at most 34 characters "
                    f"— followed by '[bot]'), got {login!r}",
                )
        elif login is not None and not _GITHUB_LOGIN_RE.match(login):
            _err(
                problems,
                "publication.github_login",
                "must be a GitHub login (letters, digits and single "
                f"hyphens, at most 39 characters), got {login!r}",
            )
    if "token" in node and _v_secret_ref(problems, "publication.token", node["token"]):
        scheme, _, name = node["token"].partition(":")
        if scheme == "env" and name in RESERVED_TOKEN_ENV:
            _err(
                problems,
                "publication.token",
                f"env:{name} is gh's own ambient token, which every gh "
                "call would pick up, the operator's included — store "
                "the publication token in a dedicated variable such as "
                "env:FACTORY_KIT_PUBLICATION_TOKEN",
            )


def _v_publication_distinct(problems, raw):
    """The publication login is never an operator (#144, #146): it must
    not match any ``authorization.github_actors`` entry, compared
    casefolded as GitHub compares logins. An overlap would let the
    factory's own credential pass operator checks, and would make the
    intake loop guard drop every operator opt-in as the factory's own
    event. Runs only when both groups are well-formed — their own
    validators report a malformed one."""
    pub = raw.get("publication")
    authz = raw.get("authorization")
    if not isinstance(pub, dict) or not isinstance(authz, dict):
        return
    login = pub.get("github_login")
    actors = authz.get("github_actors", [])
    if not isinstance(login, str) or not login.strip() or not isinstance(actors, list):
        return
    key = login.casefold()
    for i, actor in enumerate(actors):
        if isinstance(actor, str) and actor.casefold() == key:
            _err(
                problems,
                "publication.github_login",
                f"must not be an operator — it matches "
                f"authorization.github_actors[{i}] ({actor!r}); the "
                "factory publishes under its own identity",
            )


def _v_github_review_channel(problems, raw):
    """The ``github-review`` approval channel needs a declared
    ``publication`` identity (#147): without one the operator's own
    credential opens the PR, and GitHub never lets an author approve
    their own PR. Runs on the raw manifest because the rule spans two
    groups; malformed groups are left to their own validators."""
    if raw.get("publication") is not None:
        return
    endpoint = raw.get("endpoint")
    merge = endpoint.get("merge") if isinstance(endpoint, dict) else None
    channels = merge.get("approval_channels") if isinstance(merge, dict) else None
    if not isinstance(channels, list):
        return
    for i, item in enumerate(channels):
        if item == "github-review":
            _err(
                problems,
                f"endpoint.merge.approval_channels[{i}]",
                "github-review needs a declared publication identity — "
                "add the publication group so the factory opens PRs as "
                "its own login and an operator can approve them",
            )


#: ``cli.format`` values — the factorykit CLI's output formats (#175).
_CLI_FORMATS = ("text", "json")


def _v_cli(problems, node):
    """The optional ``cli`` group (#175): the factorykit CLI's
    display defaults for this repo — ``profile``, ``state_dir`` and
    ``format``, each overridden by a flag or a ``FACTORYKIT_*``
    variable. They are not policy, so :func:`validate` checks them and
    never copies them into the effective config: declaring the group
    leaves both digests unchanged, and no approval lapses."""
    node = _require_map(problems, node, "cli")
    if node is None:
        return
    _check_unknown(problems, node, "cli", _GROUP_KEYS["cli"])
    for key in ("profile", "state_dir"):
        if key in node:
            _require_str(problems, node[key], f"cli.{key}")
    if "format" in node and node["format"] not in _CLI_FORMATS:
        _err(
            problems,
            "cli.format",
            f"must be one of {list(_CLI_FORMATS)}, got {node['format']!r}",
        )


def _v_review(problems, node):
    """The optional ``review`` group (#85): repo-reviewed rules for the
    independent review. ``path_rules`` is an id-keyed map because
    yamlmini has no lists of mappings; each rule names the globs it
    applies to (the :mod:`factory_kit.policy.globs` syntax flow gates
    use) and its text. ``security_notes`` is a list of strings. An
    empty map or list is valid and declares nothing."""
    node = _require_map(problems, node, "review")
    if node is None:
        return
    _check_unknown(problems, node, "review", _GROUP_KEYS["review"])
    if "path_rules" in node:
        rules = node["path_rules"]
        if not isinstance(rules, dict):
            _err(
                problems,
                "review.path_rules",
                "must be a mapping of rule id to {paths, rule}",
            )
            rules = {}
        for rule_id, spec in rules.items():
            path = f"review.path_rules.{rule_id}"
            if not _flow._RULE_ID_RE.match(str(rule_id)):
                _err(
                    problems,
                    path,
                    "rule id must be lowercase letters, digits, '-' or '_'",
                )
            if _require_map(problems, spec, path) is None:
                continue
            _check_unknown(problems, spec, path, _SUB_KEYS["review.path_rules.<id>"])
            for key in ("paths", "rule"):
                if key not in spec:
                    _err(problems, f"{path}.{key}", "required")
            globs = None
            if "paths" in spec:
                globs = _require_list(problems, spec["paths"], f"{path}.paths")
            for i, pattern in enumerate(globs or ()):
                problem = _globs.lint_glob(pattern)
                if problem is not None:
                    _err(
                        problems,
                        f"{path}.paths[{i}]",
                        f"invalid glob {pattern!r}: {problem}",
                    )
            if "rule" in spec:
                _require_str(problems, spec["rule"], f"{path}.rule")
    if "security_notes" in node:
        for i, note in enumerate(
            _require_list(
                problems,
                node["security_notes"],
                "review.security_notes",
                allow_empty=True,
            )
            or ()
        ):
            _require_str(problems, note, f"review.security_notes[{i}]")


def _v_endpoint(problems, node):
    node = _require_map(problems, node, "endpoint")
    if node is None:
        return
    _check_unknown(problems, node, "endpoint", _GROUP_KEYS["endpoint"])
    preview = _require_map(problems, node.get("preview"), "endpoint.preview")
    if preview is not None and preview.get("provider") == PREVIEW_PROVIDER_NONE:
        # A declared no-preview contract carries nothing else — a stray
        # build/smoke/TTL key would suggest a preview that never runs.
        _check_unknown(
            problems, preview, "endpoint.preview", _SUB_KEYS["endpoint.preview"]
        )
        extra = sorted(k for k in preview if k != "provider")
        if extra:
            _err(
                problems,
                "endpoint.preview",
                f"provider 'none' declares no preview — remove {', '.join(extra)}",
            )
        preview = None
    if preview is not None:
        _check_unknown(
            problems, preview, "endpoint.preview", _SUB_KEYS["endpoint.preview"]
        )
        provider = preview.get("provider")
        if provider not in SUPPORTED_PREVIEW_PROVIDERS:
            _err(
                problems,
                "endpoint.preview.provider",
                f"unsupported provider {provider!r} — supported: "
                f"{', '.join(SUPPORTED_PREVIEW_PROVIDERS)}",
            )
        env = preview.get("environment", "preview")
        if env != "preview":
            _err(
                problems,
                "endpoint.preview.environment",
                "must be 'preview' — production deployment is disabled "
                "for the MVP endpoint",
            )
        visibility = preview.get("visibility", DEFAULT_PREVIEW["visibility"])
        if visibility not in PREVIEW_VISIBILITIES:
            _err(
                problems,
                "endpoint.preview.visibility",
                f"unsupported visibility {visibility!r} — supported: "
                f"{', '.join(PREVIEW_VISIBILITIES)}",
            )
        _check_bounded(
            problems, preview, "endpoint.preview", DEFAULT_PREVIEW, _PREVIEW_BOUNDS
        )
        build = preview.get("build")
        if build is not None:
            build = _require_map(problems, build, "endpoint.preview.build")
            if build is not None:
                _check_unknown(
                    problems,
                    build,
                    "endpoint.preview.build",
                    _SUB_KEYS["endpoint.preview.build"],
                )
                commands = _require_list(
                    problems, build.get("commands"), "endpoint.preview.build.commands"
                )
                if commands:
                    for i, command in enumerate(commands):
                        if not isinstance(command, str) or not command.strip():
                            _err(
                                problems,
                                f"endpoint.preview.build.commands[{i}]",
                                "must be a non-empty command string",
                            )
                output_dir = build.get("output_dir")
                if not isinstance(output_dir, str) or not output_dir.strip():
                    _err(
                        problems,
                        "endpoint.preview.build.output_dir",
                        "must be a non-empty relative path",
                    )
                elif output_dir.startswith("/") or ".." in output_dir.split("/"):
                    _err(
                        problems,
                        "endpoint.preview.build.output_dir",
                        "must stay inside the build export — no "
                        "leading '/' or '..' segments",
                    )
                base_env = build.get("base_env")
                if not isinstance(base_env, str) or not _BASE_ENV_RE.match(base_env):
                    _err(
                        problems,
                        "endpoint.preview.build.base_env",
                        "must be an env name matching [A-Z][A-Z0-9_]* (e.g. SITE_BASE)",
                    )
        if provider == "github-pages" and preview.get("build") is None:
            _err(
                problems,
                "endpoint.preview.build",
                "required when provider is github-pages — the "
                "controller builds each preview on the operator host "
                "and needs the declared commands/output_dir/base_env "
                "contract",
            )
        # F11/A2: the smoke contract is *required* — a deployment that
        # no configured probe verifies can never produce the meaningful
        # evidence an approval request needs.
        smoke = _require_map(problems, preview.get("smoke"), "endpoint.preview.smoke")
        if smoke is not None:
            _check_unknown(
                problems,
                smoke,
                "endpoint.preview.smoke",
                _SUB_KEYS["endpoint.preview.smoke"],
            )
            command = _require_str(
                problems, smoke.get("command"), "endpoint.preview.smoke.command"
            )
            if command is not None and "{url}" not in command:
                _err(
                    problems,
                    "endpoint.preview.smoke.command",
                    "must contain '{url}' — the smoke probe must run "
                    "against the recorded deployment URL",
                )
            expect = smoke.get("expect")
            if not isinstance(expect, str) or not expect.strip():
                _err(
                    problems,
                    "endpoint.preview.smoke.expect",
                    "must be a non-empty string — the expected smoke "
                    "result the probe output is compared against",
                )
            marker = smoke.get("marker")
            if marker is not None and (
                not isinstance(marker, str) or not marker.strip()
            ):
                _err(
                    problems,
                    "endpoint.preview.smoke.marker",
                    "must be a non-empty string when declared",
                )
    merge = _require_map(problems, node.get("merge"), "endpoint.merge")
    if merge is not None:
        _check_unknown(problems, merge, "endpoint.merge", _SUB_KEYS["endpoint.merge"])
        method = merge.get("method")
        if method not in SUPPORTED_MERGE_METHODS:
            _err(
                problems,
                "endpoint.merge.method",
                f"unsupported method {method!r} — supported: "
                f"{', '.join(SUPPORTED_MERGE_METHODS)}",
            )
        _check_bounded(
            problems, merge, "endpoint.merge", DEFAULT_ENDPOINT, _ENDPOINT_BOUNDS
        )
        channels = merge.get("approval_channels", list(APPROVAL_CHANNELS[:1]))
        channels = _require_list(problems, channels, "endpoint.merge.approval_channels")
        if channels is not None:
            for i, item in enumerate(channels):
                if item not in APPROVAL_CHANNELS:
                    _err(
                        problems,
                        f"endpoint.merge.approval_channels[{i}]",
                        f"unsupported channel {item!r} — supported: "
                        f"{', '.join(APPROVAL_CHANNELS)}",
                    )
    claim = node.get("claim")
    if claim is not None:
        claim = _require_map(problems, claim, "endpoint.claim")
    if claim is not None:
        _check_unknown(problems, claim, "endpoint.claim", _SUB_KEYS["endpoint.claim"])
        label = claim.get("label", DEFAULT_CLAIM["label"])
        if not isinstance(label, str) or CLAIM_LABEL_RE.fullmatch(label) is None:
            _err(
                problems,
                "endpoint.claim.label",
                "must be a label name of at most 50 characters: "
                "letters, digits, ':', '.', '_', '/', '-' and inner "
                "spaces, starting with a letter or digit",
            )
        if type(claim.get("status_comment", True)) is not bool:
            _err(problems, "endpoint.claim.status_comment", "must be true or false")
    disabled = node.get("disabled", list(REQUIRED_DISABLED))
    disabled = _require_list(problems, disabled, "endpoint.disabled", allow_empty=True)
    if disabled is not None:
        unknown = [d for d in disabled if d not in REQUIRED_DISABLED]
        missing = [d for d in REQUIRED_DISABLED if d not in disabled]
        if unknown:
            _err(
                problems,
                "endpoint.disabled",
                f"unknown capabilities {unknown} — the disable list may "
                f"only name {list(REQUIRED_DISABLED)}",
            )
        if missing:
            _err(
                problems,
                "endpoint.disabled",
                f"must keep {missing} disabled — production deployment, "
                "package publication and autonomous merge cannot be "
                "enabled by manifest or worker input",
            )


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------


def validate(raw, *, flow_base=None):
    """Validate a parsed manifest; return the effective configuration.

    The result carries every declared value plus applied defaults, so the
    effective digest is over the *complete* contract an attempt runs under
    — never the partial document on disk. The one exception is the
    ``cli`` group (#175): CLI display defaults are validated but left
    out, because they are not part of the contract. Raises :class:`ConfigError` with
    every problem found, not just the first.

    ``flow_base`` reads a ``flow.extends`` base (#91): called with
    ``(source, revision)``, it returns the cached bytes or ``None``
    (:func:`flow_extends.cache_reader
    <factory_kit.config.flow_extends.cache_reader>`). The bytes are
    re-hashed against the pinned digest here on every load. A manifest
    without ``flow.extends`` never calls it; one with it and no
    ``flow_base`` fails closed with :class:`FlowBaseError`.
    """
    problems = []
    if not isinstance(raw, dict):
        raise ConfigError([{"path": "<root>", "message": "manifest must be a mapping"}])
    for key in raw:
        if key not in _TOP_LEVEL_KEYS:
            _err(
                problems,
                key,
                "unknown field — remove it (manifest schema "
                f"{SCHEMA_VERSION}); factory-owned keys are: "
                f"{sorted(_TOP_LEVEL_KEYS - {'factory_kit'})}",
            )
    version = raw.get("factory_kit")
    if version is None:
        _err(
            problems,
            "factory_kit",
            f"missing schema version — set 'factory_kit: {SCHEMA_VERSION}'",
        )
    elif not _is_int(version) or version not in SUPPORTED_SCHEMA_VERSIONS:
        _err(
            problems,
            "factory_kit",
            f"incompatible schema version {version!r} — supported: "
            f"{list(SUPPORTED_SCHEMA_VERSIONS)}",
        )
    for group, validator in (
        ("identity", _v_identity),
        ("registration", _v_registration),
        ("authorization", _v_authorization),
        ("runtime", _v_runtime),
        ("skills", _v_skills),
        ("verification", _v_verification),
        ("limits", _v_limits),
        ("evidence", _v_evidence),
        ("secrets", _v_secrets),
        ("endpoint", _v_endpoint),
    ):
        node = raw.get(group)
        if node is None:
            if group == "limits":
                node = {}  # fully defaulted group
            elif group == "secrets":
                node = {}  # empty secrets section is valid
            else:
                _err(problems, group, "required configuration group")
                continue
        validator(problems, node)
    if raw.get("review") is not None:
        _v_review(problems, raw["review"])
    if raw.get("publication") is not None:
        _v_publication(problems, raw["publication"])
        _v_publication_distinct(problems, raw)
    if raw.get("cli") is not None:
        _v_cli(problems, raw["cli"])
    _v_github_review_channel(problems, raw)
    flow_node, provenance = _v_flow(problems, raw, version, flow_base)
    if problems:
        raise ConfigError(problems)
    effective = {
        "factory_kit": version,
        "identity": dict(raw["identity"]),
        "registration": dict(raw["registration"]),
        "authorization": _eff_authorization(raw["authorization"]),
        "runtime": _eff_runtime(raw["runtime"]),
        "skills": {
            "auto_discover": raw["skills"].get("auto_discover", False),
            "approved": dict(raw["skills"]["approved"]),
        },
        "verification": _eff_verification(raw["verification"]),
        "limits": {
            k: (raw.get("limits") or {}).get(k, d) for k, d in DEFAULT_LIMITS.items()
        },
        "evidence": _eff_evidence(raw["evidence"]),
        "secrets": dict(raw.get("secrets") or {}),
        "endpoint": _eff_endpoint(raw["endpoint"]),
        "flow": _flow.effective_flow(
            flow_node, github_actors=raw["authorization"].get("github_actors", [])
        ),
    }
    if provenance is not None:
        effective["flow"]["extends"] = dict(provenance)
    review = _eff_review(raw.get("review"))
    if review:
        effective["review"] = review
    # Set only when declared (the approval_channels rule): a manifest
    # without it keeps its effective and policy digests.
    if raw.get("publication") is not None:
        effective["publication"] = {
            "github_login": raw["publication"]["github_login"],
            "token": raw["publication"]["token"],
        }
    _v_claim_label(effective)
    return effective


def _eff_verification(node):
    """The effective verification block. ``test_guard`` (#79) is
    copied only when the manifest declares it, so a manifest without it
    keeps its effective and policy digests."""
    out = {
        "acceptance_commands": list(node["acceptance_commands"]),
        "required_checks": dict(node["required_checks"]),
    }
    if "test_guard" in node:
        out["test_guard"] = {
            key: list(value) for key, value in node["test_guard"].items()
        }
    return out


def _v_claim_label(effective):
    """The claim label must be no label another rule reads (#83): not
    the opt-in label (removing the claim would revoke the issue) and not
    a triage label (triage would rewrite it). Compared casefolded, as
    GitHub compares label names."""
    label = claim_settings(effective)["label"]
    key = label.strip().casefold()
    problems = []
    if key == _tq.OPT_IN_LABEL.casefold():
        _err(
            problems,
            "endpoint.claim.label",
            f"must not be the opt-in label {_tq.OPT_IN_LABEL!r}",
        )
    triage = ((effective.get("flow") or {}).get("stages") or {}).get("triage") or {}
    labels = {**_tq.DEFAULT_LABELS, **(triage.get("labels") or {})}
    for verdict, name in sorted(labels.items()):
        if str(name).strip().casefold() == key:
            _err(
                problems,
                "endpoint.claim.label",
                f"must not be the triage label for {verdict!r} ({name!r})",
            )
    if problems:
        raise ConfigError(problems)


def claim_settings(effective):
    """The effective ``endpoint.claim`` settings (#83) with the
    defaults filled in — the group is in the effective config only when
    the manifest declares it."""
    declared = ((effective or {}).get("endpoint") or {}).get("claim") or {}
    return {**DEFAULT_CLAIM, **declared}


def _v_flow(problems, raw, version, flow_base):
    """The schema-v2 ``flow:`` group. A v1 manifest may not declare
    one (it runs the default flow); bindings are checked against the
    manifest's own declared roles and approved skills, and gate
    approvers against its ``authorization.github_actors``.

    Returns ``(flow, provenance)``: the raw flow the effective config
    is built from — the resolved one under ``flow.extends`` — and the
    validated ``{source, revision, digest}``, or ``None``."""
    if "flow" not in raw:
        return None, None
    if not (_is_int(version) and version >= FLOW_SCHEMA_VERSION):
        _err(
            problems,
            "flow",
            f"the flow group needs 'factory_kit: {FLOW_SCHEMA_VERSION}' "
            f"(got {version!r}) — run factory-setup upgrade, or remove "
            "flow to keep the default flow",
        )
        return None, None
    runtime = raw.get("runtime") if isinstance(raw.get("runtime"), dict) else {}
    roles = runtime.get("roles") if isinstance(runtime.get("roles"), dict) else {}
    skills_group = raw.get("skills") if isinstance(raw.get("skills"), dict) else {}
    approved = (
        skills_group.get("approved")
        if isinstance(skills_group.get("approved"), dict)
        else {}
    )
    authz = (
        raw.get("authorization") if isinstance(raw.get("authorization"), dict) else {}
    )
    actors = (
        authz.get("github_actors")
        if isinstance(authz.get("github_actors"), list)
        else []
    )
    bindings = {
        "roles": set(roles),
        "skills": set(approved),
        "github_actors": {a for a in actors if isinstance(a, str) and a},
    }
    node = raw["flow"]
    if isinstance(node, dict) and ("extends" in node or "drop" in node):
        return _resolve_flow(problems, raw, node, flow_base, bindings)
    _flow.validate_flow(problems, node, **bindings)
    return node, None


def _resolve_flow(problems, raw, node, flow_base, bindings):
    """``flow.extends`` (#91): check the pins, read the cached base,
    re-hash it, validate it on its own, merge, then validate the merged
    flow like any declared one.

    Pin-format problems — and any problem elsewhere in the manifest —
    are reported before the base is read. A base that cannot be used
    raises :class:`FlowBaseError`; a local mistake against a usable base
    is an ordinary problem."""
    local = {k: v for k, v in node.items() if k not in ("extends", "drop")}
    drop = _extends.validate_drop(problems, node.get("drop"))
    if "extends" not in node:
        _err(
            problems,
            "flow.drop",
            "only a flow that extends a base can drop from it — add "
            "flow.extends or remove flow.drop",
        )
        return None, None
    provenance = _extends.validate_provenance(problems, node["extends"])
    if problems:
        return None, None
    repo_id = raw["identity"]["repo_id"]
    data = None
    if flow_base is not None:
        data = flow_base(provenance["source"], provenance["revision"])
    if data is None:
        raise FlowBaseError(
            "flow-base-missing",
            [
                {
                    "path": "flow.extends",
                    "message": "the pinned base flow is not in this state "
                    "directory's cache — run factory-setup readiness "
                    "(or upgrade) to fetch it",
                }
            ],
            repo_id=repo_id,
        )
    if _extends.digest_of(data) != provenance["digest"]:
        raise FlowBaseError(
            "flow-base-digest-mismatch",
            [
                {
                    "path": "flow.extends.digest",
                    "message": "the cached base flow does not hash to the pinned "
                    "digest — re-run factory-setup readiness to fetch "
                    "it again, or review the pin",
                }
            ],
            repo_id=repo_id,
        )
    base_problems = []
    base = _extends.parse_base(base_problems, data)
    if base is not None:
        _flow.validate_flow(base_problems, base, **bindings)
    if base_problems:
        raise FlowBaseError(
            "flow-base-invalid",
            [
                {
                    "path": "flow.extends",
                    "message": f"the base flow fails validation at "
                    f"{p['path']}: {p['message']}",
                }
                for p in base_problems
            ],
            repo_id=repo_id,
        )
    merged = _extends.merge_flow(problems, base, local, drop)
    _flow.validate_flow(problems, merged, **bindings)
    return merged, provenance


def _eff_authorization(node):
    return {
        "execution_opt_in": node.get("execution_opt_in", False),
        "github_actors": list(node.get("github_actors", [])),
        "github_roles": list(node.get("github_roles", [])),
        "telegram_users": list(node.get("telegram_users", [])),
        "telegram_chats": list(node.get("telegram_chats", [])),
    }


def _eff_runtime(node):
    return {
        "name": node["name"],
        "roles": {role: dict(spec) for role, spec in node["roles"].items()},
        "tools": {
            side: list(node["tools"].get(side, [])) for side in ("allow", "deny")
        },
        "capabilities": {
            side: list(node["capabilities"].get(side, [])) for side in ("allow", "deny")
        },
    }


def _eff_evidence(node):
    eff = {k: node.get(k, d) for k, d in DEFAULT_EVIDENCE.items()}
    export = node.get("export") or {}
    eff["export"] = {
        "aggregate_only": export.get("aggregate_only", True),
        "redact": list(export.get("redact", REQUIRED_REDACTIONS)),
    }
    tomb = node.get("tombstones") or {}
    eff["tombstones"] = {
        "retain_until_registration_removal": tomb.get(
            "retain_until_registration_removal", True
        ),
    }
    return eff


def _eff_review(node):
    """The declared ``review`` keys only — no defaults, so a manifest
    without them keeps its digests, and one with them puts its review
    policy inside both (it is repo-reviewed policy)."""
    out = {}
    for key, value in (node or {}).items():
        if key == "path_rules":
            out[key] = {
                rule_id: {"paths": list(spec["paths"]), "rule": spec["rule"]}
                for rule_id, spec in value.items()
            }
        else:
            out[key] = list(value)
    return out


def _eff_preview(preview):
    if preview["provider"] == PREVIEW_PROVIDER_NONE:
        return {"provider": PREVIEW_PROVIDER_NONE}
    smoke = preview["smoke"]
    return {
        "provider": preview["provider"],
        "environment": preview.get("environment", "preview"),
        "visibility": preview.get("visibility", DEFAULT_PREVIEW["visibility"]),
        "ttl_hours": preview.get("ttl_hours", DEFAULT_PREVIEW["ttl_hours"]),
        "cleanup_minutes": preview.get(
            "cleanup_minutes", DEFAULT_PREVIEW["cleanup_minutes"]
        ),
        "smoke": {
            "command": smoke["command"],
            "expect": smoke["expect"],
            "marker": smoke.get("marker"),
        },
        # Set only when the manifest names it (same digest-stability
        # rule as merge.approval_channels — an unconditional key
        # would rekey every pre-build manifest's digests).
        **(
            {
                "build": {
                    "commands": list(preview["build"]["commands"]),
                    "output_dir": preview["build"]["output_dir"],
                    "base_env": preview["build"]["base_env"],
                }
            }
            if preview.get("build") is not None
            else {}
        ),
    }


def _eff_endpoint(node):
    merge = node["merge"]
    return {
        "preview": _eff_preview(node["preview"]),
        "merge": {
            "method": merge["method"],
            "approval_expiry_minutes": merge.get(
                "approval_expiry_minutes", DEFAULT_ENDPOINT["approval_expiry_minutes"]
            ),
            "max_smoke_age_minutes": merge.get(
                "max_smoke_age_minutes", DEFAULT_ENDPOINT["max_smoke_age_minutes"]
            ),
            # Set only when the manifest names it — every reader
            # defaults to ["telegram"], and an unconditional key would
            # shift the effective/policy digests of every manifest
            # written before the channel existed.
            **(
                {"approval_channels": list(merge["approval_channels"])}
                if merge.get("approval_channels") is not None
                else {}
            ),
        },
        "disabled": sorted(
            set(node.get("disabled", REQUIRED_DISABLED)) | set(REQUIRED_DISABLED)
        ),
        # Set only when the manifest names it (the approval_channels
        # rule): an unconditional key would rekey every manifest
        # written before the claim existed.
        **(
            {"claim": {**DEFAULT_CLAIM, **node["claim"]}}
            if node.get("claim") is not None
            else {}
        ),
    }


def load_manifest(text, *, flow_base=None):
    """Parse restricted-YAML ``text`` and validate it."""
    return validate(yamlmini.load(text), flow_base=flow_base)


def load_manifest_file(path, *, flow_base=None):
    """Load and validate a ``.factory-kit.yml`` file."""
    return validate(yamlmini.load_file(path), flow_base=flow_base)


def authority_key(identity) -> str:
    """Repository authority key — the immutable GitHub repository ID only.

    Display ``owner``/``name`` are presentation: renaming either can never
    change repository authority (A1/CFG01), so they are excluded here.
    """
    return f"gh:{identity['repo_id']}"


def _canonical(node) -> str:
    return json.dumps(node, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def preview_required(effective) -> bool:
    """Whether the bound config requires a verified preview before
    approval and merge — ``False`` only when the reviewed manifest
    declares ``endpoint.preview.provider: none``. Fails closed: a
    missing config or contract requires a preview."""
    preview = ((effective or {}).get("endpoint") or {}).get("preview") or {}
    return preview.get("provider") != PREVIEW_PROVIDER_NONE


def _digest_surface(effective):
    """The effective map the digests cover.

    ``flow`` is policy and sits inside both digests — except when it
    equals :data:`DEFAULT_FLOW`, which is the flow every config ran
    before schema v2 made it explicit. Dropping the default keeps the
    digests of every existing manifest, registration and approval
    unchanged (the same digest-stability rule as
    ``merge.approval_channels``), while any declared change to the flow
    rekeys them like any other policy change.

    Both sides are compared in :func:`flow.digest_form`, which leaves
    out the triage stage's ``questions``/``labels``/``engine`` at their
    defaults (#102): a manifest that declares none of them — and a
    config stored before they existed — digests as before.

    A flow that extends a base (#91) carries its ``extends`` provenance,
    so it never equals the default and stays in the surface even when
    the resolved stages are the default ones: bumping the base revision
    rekeys both digests.

    The ``cli`` group (#175) is never in the surface: :func:`validate`
    does not copy it into the effective config, so a manifest digests
    the same with or without it.
    """
    if "flow" not in effective:
        return effective
    form = _flow.digest_form(effective["flow"])
    if form == _flow.digest_form(DEFAULT_FLOW):
        return {k: v for k, v in effective.items() if k != "flow"}
    return {**effective, "flow": form}


def effective_digest(effective) -> str:
    """Immutable digest of the validated effective configuration.

    Attached to every attempt (CFG-C02): two identical manifests digest
    identically, and any contract change — however small — rekeys it.
    """
    return hashlib.sha256(_canonical(_digest_surface(effective)).encode()).hexdigest()


def policy_digest(effective) -> str:
    """Digest over the policy surface only.

    Display fields (``identity.owner``/``identity.name``) are excluded so a
    repository rename never reparks work; every policy-relevant byte —
    authorization, runtime, skills, verification, limits, evidence,
    secrets, endpoint, a non-default flow, a declared review policy and
    a declared publication identity — is inside. The ``cli`` display
    defaults (#175) are not policy and stay outside.
    """
    surface = {k: v for k, v in _digest_surface(effective).items() if k != "identity"}
    surface["identity"] = {"repo_id": effective["identity"]["repo_id"]}
    return hashlib.sha256(_canonical(surface).encode()).hexdigest()


def is_execution_authorized(
    effective,
    *,
    github_actor=None,
    github_role=None,
    telegram_user=None,
    telegram_chat=None,
) -> bool:
    """Deny-by-default authorization check (CFG02).

    Returns True only when execution was explicitly opted into AND every
    supplied principal is on *its own* allowlist — actors against
    ``github_actors``, roles against ``github_roles``. Categories never
    cross: an actor name matching a role string authorizes nothing. Any
    principal not listed — or no principal named at all — denies.
    """
    authz = effective.get("authorization", {})
    if authz.get("execution_opt_in") is not True:
        return False
    checks = []
    if github_actor is not None:
        checks.append(github_actor in authz.get("github_actors", []))
    if github_role is not None:
        checks.append(github_role in authz.get("github_roles", []))
    if telegram_user is not None:
        checks.append(telegram_user in authz.get("telegram_users", []))
    if telegram_chat is not None:
        checks.append(telegram_chat in authz.get("telegram_chats", []))
    if not checks:
        # Opted in but nobody asked anything — the opt-in alone authorizes
        # no one; callers must always name a principal.
        return False
    return all(checks)


def approval_channels(effective):
    """The effective ``endpoint.merge.approval_channels``, or the
    default set (``APPROVAL_CHANNELS[:1]``) when the manifest names
    none — the key is carried only when declared."""
    merge = ((effective or {}).get("endpoint") or {}).get("merge") or {}
    return list(merge.get("approval_channels", APPROVAL_CHANNELS[:1]))


def publication_identity(effective):
    """The declared ``publication`` identity (#144) as
    ``{"github_login", "token"}``, or ``None`` when the manifest
    declares none — the operator's own credential then publishes, as
    before."""
    pub = (effective or {}).get("publication")
    if not isinstance(pub, dict) or not pub.get("github_login"):
        return None
    return {"github_login": pub["github_login"], "token": pub.get("token")}


def is_app_login(login) -> bool:
    """Whether ``login`` names a GitHub App account (``<slug>[bot]``,
    compared casefolded) rather than a user account (#156). The
    publication seam picks the App path from the declared login's
    shape alone, never from how a credential happens to answer."""
    return isinstance(login, str) and login.casefold().endswith("[bot]")


def is_publication_authorized(effective, *, github_actor=None) -> bool:
    """Deny-by-default publication check (#144), separate from
    :func:`is_execution_authorized`, which it never widens.

    True only when execution is opted into, the manifest declares a
    publication identity, and ``github_actor`` is that login (compared
    casefolded, as GitHub compares logins). ``github_actors`` is never
    consulted: an operator login is not a publication identity.
    """
    authz = (effective or {}).get("authorization") or {}
    if authz.get("execution_opt_in") is not True:
        return False
    pub = publication_identity(effective)
    if pub is None or not isinstance(github_actor, str) or not github_actor:
        return False
    return github_actor.casefold() == pub["github_login"].casefold()


def factory_actors(effective) -> tuple:
    """The logins the intake loop guard treats as the factory's own
    (#146): the declared publication login, or ``()`` when none is
    declared. An operator login is never one — validation refuses the
    overlap, and it is subtracted here as well, so an operator opt-in is
    never dropped as a factory event."""
    pub = publication_identity(effective)
    if pub is None:
        return ()
    operators = {
        actor.casefold()
        for actor in ((effective.get("authorization") or {}).get("github_actors") or ())
        if isinstance(actor, str)
    }
    login = pub["github_login"]
    return () if login.casefold() in operators else (login,)
