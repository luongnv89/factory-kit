#!/usr/bin/env python3
"""The declared factory flow — the ``flow:`` group of manifest schema v2.

Issue #88 (epic #87). The factory's flow used to be fixed in Python: the
lane ran implementation then review, and the driver ran head → review
record → publish → verify → preview → approval → merge. Schema v2 makes
that sequence repo-reviewed policy: stages, their order, transitions
between them and gates (#89). An absent ``flow:`` is
:data:`DEFAULT_FLOW`, which is exactly today's lane, so every v1
manifest keeps its behaviour.

Two kinds of stage:

- **Agent stages** (``triage``, ``plan``, ``implement``, ``review``)
  run a worker. Each binds a role from ``runtime.roles`` and may name an
  entry skill from ``skills.approved``.
- **Kit stages** (``publish``, ``verify``, ``preview``, ``approve``,
  ``merge``) are deterministic kit code. They keep their fixed relative
  order, take no role or skill, and cannot be disabled. ``preview`` is
  already not-applicable under ``endpoint.preview.provider: none``.

Only the optional stages (``triage``, ``plan``) may be disabled or
skipped by a transition. Authorization, verification, approval binding
and merge are never expressible as skippable: a transition that would
jump over any non-optional stage fails validation.

A transition's ``when:`` is a closed yes/no question for a classifier.
It only chooses between paths this schema already allows; the target
stage still checks its own deterministic preconditions
(:mod:`factory_kit.run.flow`). The question text is configuration, never
instructions.

The plan stage takes one more key (#108): ``approval`` (``auto``, the
default, or ``operator``). Under ``operator`` the reserved gate
:data:`PLAN_APPROVAL_GATE` holds the work before ``implement`` until an
``authorization.github_actors`` login approves the recorded plan; it is
built by :func:`gates_of` and never declared under ``flow.gates``.

The triage stage takes three more keys (#102): ``questions`` (closed
question id → question text; ``injection`` cannot be removed),
``labels`` (verdict → label name, never the opt-in label) and
``engine`` (a name from a closed set). Their defaults come from
:mod:`factory_kit.triage.questions` and are part of
:data:`DEFAULT_FLOW`; :func:`digest_form` drops default values from the
digest surface so declaring none of them never rekeys a manifest.

A gate (``flow.gates.<id>``, #98) names the logins that must approve
before a stage when a change matches its ``paths``, ``labels`` or
size thresholds, or when a classifier does not answer its ``when:``
question with an explicit no. Gates can only add approvals: the pure
evaluation lives in :mod:`factory_kit.policy.gates`, and validation
here guarantees the stage a gate names always runs.

The shape is named maps plus an ``order`` list because
:mod:`factory_kit.config.yamlmini` forbids lists of mappings; the one
yamlmini extension this group needed is the empty inline map ``{}``
(``gates: {}``), see ``docs/decisions/declared-flow.md``.
"""

from __future__ import annotations

import contextlib
import copy
import itertools
import re

from factory_kit.policy import gates as _gates
from factory_kit.policy import globs as _globs
from factory_kit.triage import questions as _tq

__all__ = [
    "AGENT_STAGES",
    "KIT_STAGES",
    "STAGES",
    "DEFAULT_ORDER",
    "OPTIONAL_STAGES",
    "MANDATORY_STAGES",
    "STAGE_ROLES",
    "DEFAULT_FLOW",
    "WHEN_MAX_CHARS",
    "TRIAGE_KEYS",
    "PLAN_APPROVALS",
    "PLAN_APPROVAL_GATE",
    "digest_form",
    "effective_flow",
    "flow_of",
    "gates_of",
    "registered_stage",
    "sequence",
    "stage_implementation",
    "validate_flow",
]

#: Stages that run a worker (an agent) under a role and skill.
AGENT_STAGES = ("triage", "plan", "implement", "review")

#: Stages that are deterministic kit code, in their fixed relative order.
KIT_STAGES = ("publish", "verify", "preview", "approve", "merge")

#: Every stage the schema knows.
STAGES = AGENT_STAGES + KIT_STAGES

#: The default order — the prerequisite order every flow must respect.
DEFAULT_ORDER = STAGES

#: The only stages a flow may disable or a transition may skip.
OPTIONAL_STAGES = ("triage", "plan")

#: Stages that can never be disabled, reordered before their
#: prerequisites, or skipped. Kit stages are equally fixed; ``publish``
#: and ``preview`` are not listed here only because the issue names
#: them as plain kit stages — validation treats every kit stage as
#: non-disableable and non-skippable.
MANDATORY_STAGES = ("implement", "review", "verify", "approve", "merge")

#: The role each lane-owned agent stage runs under. The lane, the
#: attempt records and the driver's review lookup all key on these
#: role names, so a flow cannot rebind them (that would also let one
#: model review its own work).
STAGE_ROLES = {"implement": "implementation", "review": "review"}

#: The issue that owns each optional stage's implementation.
_OPTIONAL_OWNERS = {"triage": "#81", "plan": "#82"}

#: Longest ``when:`` question accepted. A transition rule is a short,
#: closed yes/no question, not a prompt.
WHEN_MAX_CHARS = 300

_RULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]*$")

_FLOW_KEYS = {"order", "stages", "transitions", "gates"}
_AGENT_STAGE_KEYS = {"enabled", "role", "skill"}

#: The keys only the triage stage takes, on top of the agent-stage keys.
TRIAGE_KEYS = ("questions", "labels", "engine")
#: The plan stage's ``approval`` values (#108): ``auto`` proceeds from
#: the recorded plan to implementation; ``operator`` holds it for a
#: one-use approval of that plan.
PLAN_APPROVALS = ("auto", "operator")

#: The reserved gate id :func:`gates_of` builds for ``approval:
#: operator``. A declared ``flow.gates`` entry may not take it.
PLAN_APPROVAL_GATE = "plan-approval"

_KIT_STAGE_KEYS = {"enabled"}
_TRANSITION_KEYS = {"from", "to", "when"}
_GATE_KEYS = {"paths", "labels", "max_changed_lines", "max_changed_files",
              "when", "before", "require"}


def _triage_defaults():
    return {"questions": dict(_tq.DEFAULT_QUESTIONS),
            "labels": dict(_tq.DEFAULT_LABELS),
            "engine": _tq.DEFAULT_ENGINE}


def _stage_default(name):
    if name in AGENT_STAGES:
        spec = {"kind": "agent",
                "enabled": name not in OPTIONAL_STAGES,
                "role": STAGE_ROLES.get(name),
                "skill": None}
        if name == "triage":
            spec.update(_triage_defaults())
        if name == "plan":
            spec["approval"] = "auto"
        return spec
    return {"kind": "kit", "enabled": True}


#: The flow every v1 manifest (and every v2 manifest without ``flow:``)
#: runs: today's lane — implement, review, then the kit stages. The
#: optional stages are present but disabled.
DEFAULT_FLOW = {
    "order": list(DEFAULT_ORDER),
    "stages": {name: _stage_default(name) for name in STAGES},
    "transitions": {},
    "gates": {},
}


# --------------------------------------------------------------------------
# Optional-stage implementations (#81 triage, #82 plan)
# --------------------------------------------------------------------------

#: stage -> owner reference. Triage is implemented (#81: the advisory
#: pass, and the lane's ``needs-human`` hold until an operator
#: re-confirms — the stage itself starts no worker attempt); so is plan
#: (#107: the lane runs a planning attempt under the stage's role and
#: skill before the first implementation attempt and posts one plan
#: comment). Enabling an optional stage with no registered
#: implementation fails validation.
_IMPLEMENTATIONS = {"triage": "factory_kit.triage (#81)",
                    "plan": "factory_kit.execution.plan (#82)"}


def stage_implementation(stage):
    """The registered implementation reference for an optional stage,
    or ``None`` while it is absent."""
    return _IMPLEMENTATIONS.get(stage)


@contextlib.contextmanager
def registered_stage(stage, owner):
    """Register ``owner`` as ``stage``'s implementation for the block.

    The registry is how an optional stage becomes enableable (triage
    and plan are registered statically, #81/#82); tests use the context
    manager so a stub never outlives the test, and the static entry is
    restored after it."""
    if stage not in OPTIONAL_STAGES:
        raise ValueError(f"only optional stages register an "
                         f"implementation, not {stage!r}")
    previous = _IMPLEMENTATIONS.get(stage)
    _IMPLEMENTATIONS[stage] = owner
    try:
        yield
    finally:
        if previous is None:
            _IMPLEMENTATIONS.pop(stage, None)
        else:
            _IMPLEMENTATIONS[stage] = previous


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def _err(problems, path, message):
    problems.append({"path": path, "message": message})


def validate_flow(problems, node, *, roles, skills, github_actors):
    """Validate a raw ``flow:`` group; append problems, never raise.

    ``roles`` are the declared ``runtime.roles`` names and ``skills``
    the ``skills.approved`` ids; ``github_actors`` the
    ``authorization.github_actors`` logins a gate's ``require`` may name.
    Role and skill bindings are checked
    for *enabled* stages only: a disabled optional stage may name the
    role its future implementation will use."""
    if node is None:
        return
    if not isinstance(node, dict):
        _err(problems, "flow",
             f"must be a mapping, got {type(node).__name__}")
        return
    for key in node:
        if key not in _FLOW_KEYS:
            _err(problems, f"flow.{key}",
                 "unknown field — flow takes order, stages, "
                 "transitions and gates")
    stages = _v_stages(problems, node.get("stages"), roles=roles,
                       skills=skills)
    order = _v_order(problems, node.get("order"))
    if order is not None and stages is not None:
        for name, spec in stages.items():
            if spec.get("enabled") is True and name not in order:
                _err(problems, f"flow.stages.{name}.enabled",
                     f"stage {name!r} is enabled but missing from "
                     "flow.order")
    order = order if order is not None else list(DEFAULT_ORDER)
    _v_transitions(problems, node.get("transitions"), order)
    enabled = {name: _stage_default(name)["enabled"] for name in STAGES}
    for name, spec in (stages or {}).items():
        enabled[name] = spec.get("enabled", enabled[name])
    skipped = _skippable(node.get("transitions"), order)
    if ((stages or {}).get("plan") or {}).get("approval") == "operator":
        _v_plan_approval(problems, order=order, enabled=enabled,
                         skipped=skipped, actors=github_actors)
    _v_gates(problems, node.get("gates"), order=order, enabled=enabled,
             skipped=skipped, actors=github_actors)


def _v_stages(problems, node, *, roles, skills):
    if node is None:
        return {}
    if not isinstance(node, dict):
        _err(problems, "flow.stages",
             f"must be a mapping of stage name to settings, got "
             f"{type(node).__name__}")
        return None
    out = {}
    for name, spec in node.items():
        path = f"flow.stages.{name}"
        if name not in STAGES:
            _err(problems, path,
                 f"unknown stage — stages are: {', '.join(STAGES)}")
            continue
        if spec is None:
            spec = {}
        if not isinstance(spec, dict):
            _err(problems, path,
                 f"must be a mapping, got {type(spec).__name__}")
            continue
        out[name] = _v_stage(problems, name, spec, path, roles=roles,
                             skills=skills)
    return out


def _v_stage(problems, name, spec, path, *, roles, skills):
    kit = name in KIT_STAGES
    known = _KIT_STAGE_KEYS if kit else _AGENT_STAGE_KEYS
    if name == "triage":
        known = known | set(TRIAGE_KEYS)
    if name == "plan":
        known = known | {"approval"}
    for key in spec:
        if key in known:
            continue
        if kit and key in ("role", "skill"):
            _err(problems, f"{path}.{key}",
                 f"{name!r} is a kit stage — deterministic kit code "
                 "takes no role or skill")
        else:
            _err(problems, f"{path}.{key}",
                 f"unknown field — {'kit' if kit else 'agent'} stages "
                 f"take: {', '.join(sorted(known))}")
    default = _stage_default(name)
    enabled = spec.get("enabled", default["enabled"])
    if type(enabled) is not bool:
        _err(problems, f"{path}.enabled", "must be true or false")
        enabled = default["enabled"]
    if enabled is False and name not in OPTIONAL_STAGES:
        what = "kit stage" if kit else "mandatory stage"
        hint = (" — use endpoint.preview.provider: none for a project "
                "with nothing to deploy" if name == "preview" else "")
        _err(problems, f"{path}.enabled",
             f"{name!r} is a {what} and cannot be disabled{hint}")
    if enabled is True and name in OPTIONAL_STAGES and \
            stage_implementation(name) is None:
        _err(problems, f"{path}.enabled",
             f"the {name!r} stage has no implementation in this kit yet "
             f"({_OPTIONAL_OWNERS[name]}) — leave it disabled")
    if kit:
        return {"enabled": enabled}
    if name == "triage":
        _v_triage(problems, spec, path)
    approval = None
    if name == "plan" and "approval" in spec:
        approval = spec["approval"]
        if approval not in PLAN_APPROVALS:
            _err(problems, f"{path}.approval",
                 f"must be one of: {', '.join(PLAN_APPROVALS)}")
            approval = None
    role = spec.get("role", default["role"])
    skill = spec.get("skill")
    if role is not None and (not isinstance(role, str) or not role):
        _err(problems, f"{path}.role", "must be a non-empty string")
        role = None
    if skill is not None and (not isinstance(skill, str) or not skill):
        _err(problems, f"{path}.skill", "must be a non-empty string")
        skill = None
    if enabled is True:
        if role is None:
            _err(problems, f"{path}.role",
                 f"enabled stage {name!r} must bind a role from "
                 "runtime.roles")
        elif role not in roles:
            _err(problems, f"{path}.role",
                 f"role {role!r} is not declared in runtime.roles "
                 f"({', '.join(sorted(roles)) or 'none'})")
        elif name in STAGE_ROLES and role != STAGE_ROLES[name]:
            _err(problems, f"{path}.role",
                 f"{name!r} runs under the {STAGE_ROLES[name]!r} role — "
                 "the lane and the independent review key on it")
        if skill is not None and skill not in skills:
            _err(problems, f"{path}.skill",
                 f"skill {skill!r} is not in skills.approved "
                 f"({', '.join(sorted(skills)) or 'none'})")
    out = {"enabled": enabled, "role": role, "skill": skill}
    if approval is not None:
        out["approval"] = approval
    return out


def _v_plan_approval(problems, *, order, enabled, skipped, actors):
    """``approval: operator`` (#108) holds implementation for an approval
    of the recorded plan, so the plan stage must always run before it
    and someone must be able to approve: the stage is enabled, in
    ``flow.order``, skipped by no declared transition, and
    ``authorization.github_actors`` is not empty."""
    path = "flow.stages.plan.approval"
    if not enabled.get("plan") or "plan" not in order:
        _err(problems, path,
             "approval: operator needs the plan stage enabled and in "
             "flow.order — there is no plan to approve otherwise")
    elif "plan" in skipped:
        _err(problems, path,
             "a declared transition can skip the plan stage, which "
             "would route work around the plan approval")
    if not any(isinstance(a, str) and a for a in actors):
        _err(problems, path,
             "approval: operator needs at least one login in "
             "authorization.github_actors to approve the plan")


def _v_triage(problems, spec, path):
    """The triage-only keys: questions, labels and engine (#102)."""
    if "questions" in spec:
        _v_questions(problems, spec["questions"], f"{path}.questions")
    if "labels" in spec:
        _v_labels(problems, spec["labels"], f"{path}.labels")
    if "engine" in spec:
        engine = spec["engine"]
        if not isinstance(engine, str) or engine not in _tq.ENGINES:
            _err(problems, f"{path}.engine",
                 f"unknown engine {engine!r} — engines are: "
                 f"{', '.join(_tq.ENGINES)}")


def _v_questions(problems, node, path):
    if not isinstance(node, dict):
        _err(problems, path,
             "must be a mapping of question id to question text")
        return
    for qid, text in node.items():
        if qid not in _tq.QUESTION_IDS:
            _err(problems, f"{path}.{qid}",
                 f"unknown question id — questions are: "
                 f"{', '.join(_tq.QUESTION_IDS)}")
            continue
        if not isinstance(text, str) or not text.strip():
            _err(problems, f"{path}.{qid}",
                 "must be a non-empty closed question")
        elif len(text) > WHEN_MAX_CHARS:
            _err(problems, f"{path}.{qid}",
                 f"must be at most {WHEN_MAX_CHARS} characters — a "
                 "closed question, not a prompt")
    for qid in _tq.REQUIRED_QUESTIONS:
        if qid not in node:
            _err(problems, f"{path}.{qid}",
                 f"the {qid!r} question cannot be removed — it is the "
                 "main prompt-injection defence; reword it instead")


def _v_labels(problems, node, path):
    if not isinstance(node, dict):
        _err(problems, path, "must be a mapping of verdict to label name")
        return
    declared = {}
    for verdict, label in node.items():
        if verdict not in _tq.VERDICTS:
            _err(problems, f"{path}.{verdict}",
                 f"unknown verdict — verdicts are: "
                 f"{', '.join(_tq.VERDICTS)}")
        elif not isinstance(label, str) or not label.strip():
            _err(problems, f"{path}.{verdict}",
                 "must be a non-empty label name")
        elif len(label) > _tq.LABEL_MAX_CHARS:
            _err(problems, f"{path}.{verdict}",
                 f"must be at most {_tq.LABEL_MAX_CHARS} characters "
                 "(GitHub's label limit)")
        else:
            declared[verdict] = label
    merged = {**_tq.DEFAULT_LABELS, **declared}
    seen = {}
    for verdict in _tq.VERDICTS:
        key = merged[verdict].strip().casefold()
        if key == _tq.OPT_IN_LABEL.casefold():
            _err(problems, f"{path}.{verdict}",
                 f"must not be the opt-in label {_tq.OPT_IN_LABEL!r} — "
                 "triage only recommends; opting in stays a human "
                 "decision")
            continue
        if key in seen:
            first = seen[key]
            at = verdict if verdict in declared else first
            other = first if at == verdict else verdict
            _err(problems, f"{path}.{at}",
                 f"label {merged[verdict]!r} is already used by "
                 f"{other!r} — each verdict needs its own label")
            continue
        seen[key] = verdict


def _v_order(problems, node):
    if node is None:
        return list(DEFAULT_ORDER)
    if not isinstance(node, list) or not node:
        _err(problems, "flow.order",
             "must be a non-empty list of stage names")
        return None
    seen = []
    ok = True
    for i, name in enumerate(node):
        if name not in STAGES:
            _err(problems, f"flow.order[{i}]",
                 f"unknown stage {name!r} — stages are: "
                 f"{', '.join(STAGES)}")
            ok = False
        elif name in seen:
            _err(problems, f"flow.order[{i}]",
                 f"duplicate stage {name!r}")
            ok = False
        else:
            seen.append(name)
    fixed = [s for s in DEFAULT_ORDER if s not in OPTIONAL_STAGES]
    for name in fixed:
        if name not in seen:
            _err(problems, "flow.order",
                 f"must include the {name!r} stage — only "
                 f"{', '.join(OPTIONAL_STAGES)} may be left out")
            ok = False
    if not ok:
        return None
    present = [s for s in seen if s in fixed]
    for before, after in itertools.pairwise(fixed):
        if present.index(after) < present.index(before):
            _err(problems, "flow.order",
                 f"{after!r} must come after its prerequisite "
                 f"{before!r}")
            ok = False
    for name in OPTIONAL_STAGES:
        if name in seen and seen.index(name) > seen.index("implement"):
            _err(problems, "flow.order",
                 f"optional stage {name!r} must come before 'implement'")
            ok = False
    return seen if ok else None


def _v_transitions(problems, node, order):
    if node is None:
        return
    if not isinstance(node, dict):
        _err(problems, "flow.transitions",
             "must be a mapping of rule id to {from, to, when}")
        return
    for rule_id, spec in node.items():
        path = f"flow.transitions.{rule_id}"
        if not _RULE_ID_RE.match(str(rule_id)):
            _err(problems, path,
                 "rule id must be lowercase letters, digits, '-' or '_'")
        if not isinstance(spec, dict):
            _err(problems, path, "must be a mapping with from, to, when")
            continue
        for key in spec:
            if key not in _TRANSITION_KEYS:
                _err(problems, f"{path}.{key}",
                     "unknown field — a transition takes from, to, when")
        src, dst = spec.get("from"), spec.get("to")
        ends_ok = True
        for key, value in (("from", src), ("to", dst)):
            if value not in STAGES:
                _err(problems, f"{path}.{key}",
                     f"unknown stage {value!r}")
                ends_ok = False
            elif value not in order:
                _err(problems, f"{path}.{key}",
                     f"stage {value!r} is not in flow.order")
                ends_ok = False
        if ends_ok:
            i, j = order.index(src), order.index(dst)
            if j <= i + 1:
                _err(problems, f"{path}.to",
                     f"a transition must skip forward over at least one "
                     f"stage ({src!r} → {dst!r} skips nothing)")
            else:
                for skipped in order[i + 1:j]:
                    if skipped not in OPTIONAL_STAGES:
                        _err(problems, f"{path}.to",
                             f"transition skips the {skipped!r} stage — "
                             "only optional stages "
                             f"({', '.join(OPTIONAL_STAGES)}) can be "
                             "skipped")
        when = spec.get("when")
        if not isinstance(when, str) or not when.strip():
            _err(problems, f"{path}.when",
                 "must be a non-empty closed yes/no question")
        elif len(when) > WHEN_MAX_CHARS:
            _err(problems, f"{path}.when",
                 f"must be at most {WHEN_MAX_CHARS} characters — a "
                 "closed yes/no question, not a prompt")


def _skippable(node, order):
    """Stages some declared transition can jump over."""
    skipped = set()
    if not isinstance(node, dict):
        return skipped
    for spec in node.values():
        if not isinstance(spec, dict):
            continue
        src, dst = spec.get("from"), spec.get("to")
        if src in order and dst in order:
            skipped.update(order[order.index(src) + 1:order.index(dst)])
    return skipped


def _actor_spellings(actors, login):
    """The ``github_actors`` entries equal to ``login`` ignoring case."""
    return [a for a in actors if a.lower() == login.lower()]


def _v_gates(problems, node, *, order, enabled, skipped, actors):
    """Validate ``flow.gates``. Beyond the shape, it guarantees that the
    stage a gate names always runs: the stage is in ``flow.order``,
    enabled, and skipped by no declared transition, so a classifier
    answer can never route work around a gate."""
    if node is None or node == {}:
        return
    if not isinstance(node, dict):
        _err(problems, "flow.gates",
             "must be a mapping of gate id to {paths, labels, "
             "max_changed_lines, max_changed_files, when, before, "
             "require}")
        return
    actors = sorted({a for a in actors if isinstance(a, str) and a})
    for gate_id, spec in node.items():
        path = f"flow.gates.{gate_id}"
        if not _RULE_ID_RE.match(str(gate_id)):
            _err(problems, path,
                 "gate id must be lowercase letters, digits, '-' or '_'")
        elif gate_id == PLAN_APPROVAL_GATE:
            _err(problems, path,
                 f"{PLAN_APPROVAL_GATE!r} is reserved for "
                 "flow.stages.plan.approval: operator — choose another "
                 "gate id")
        if not isinstance(spec, dict):
            _err(problems, path,
                 "must be a mapping with before, require and at least "
                 "one matcher or a when: question")
            continue
        for key in spec:
            if key not in _GATE_KEYS:
                _err(problems, f"{path}.{key}",
                     "unknown field — a gate takes: "
                     f"{', '.join(sorted(_GATE_KEYS))}")
        _v_gate_matchers(problems, spec, path)
        _v_gate_stage(problems, spec, path, order=order, enabled=enabled,
                      skipped=skipped)
        _v_gate_require(problems, spec.get("require"), f"{path}.require",
                        actors)


def _v_string_list(problems, value, path, what):
    if not isinstance(value, list) or not value:
        _err(problems, path, f"must be a non-empty list of {what}")
        return []
    good = []
    for i, item in enumerate(value):
        if not isinstance(item, str) or not item:
            _err(problems, f"{path}[{i}]", "must be a non-empty string")
        else:
            good.append((i, item))
    return good


def _v_gate_matchers(problems, spec, path):
    if "paths" in spec:
        for i, pattern in _v_string_list(problems, spec["paths"],
                                         f"{path}.paths", "globs"):
            problem = _globs.lint_glob(pattern)
            if problem is not None:
                _err(problems, f"{path}.paths[{i}]",
                     f"invalid glob {pattern!r}: {problem}")
    if "labels" in spec:
        _v_string_list(problems, spec["labels"], f"{path}.labels",
                       "label names")
    for key in ("max_changed_lines", "max_changed_files"):
        if key in spec:
            value = spec[key]
            if type(value) is not int or value < 1:
                _err(problems, f"{path}.{key}",
                     "must be a positive integer — the gate applies "
                     "above it")
    if "when" in spec:
        when = spec["when"]
        if not isinstance(when, str) or not when.strip():
            _err(problems, f"{path}.when",
                 "must be a non-empty closed yes/no question")
        elif len(when) > WHEN_MAX_CHARS:
            _err(problems, f"{path}.when",
                 f"must be at most {WHEN_MAX_CHARS} characters — a "
                 "closed yes/no question, not a prompt")
    if not any(key in spec for key in _gates.MATCHERS) and \
            "when" not in spec:
        _err(problems, path,
             "a gate needs at least one matcher ("
             f"{', '.join(_gates.MATCHERS)}) or a when: question")


def _v_gate_stage(problems, spec, path, *, order, enabled, skipped):
    before = spec.get("before")
    if before is None:
        _err(problems, f"{path}.before",
             "required — the stage the gate holds work before")
        return
    if before not in STAGES:
        _err(problems, f"{path}.before", f"unknown stage {before!r}")
        return
    if before not in order:
        _err(problems, f"{path}.before",
             f"stage {before!r} is not in flow.order")
        return
    if not enabled.get(before):
        _err(problems, f"{path}.before",
             f"stage {before!r} is disabled, so the gate would never "
             "apply")
        return
    if before in skipped:
        _err(problems, f"{path}.before",
             f"a declared transition can skip the {before!r} stage, "
             "which would route work around the gate — gate a stage "
             "no transition skips")
        return
    diff = [key for key in _gates.DIFF_MATCHERS if key in spec]
    if before in OPTIONAL_STAGES:
        for key in diff:
            _err(problems, f"{path}.{key}",
                 f"no changed files exist before {before!r} — a diff "
                 "matcher needs before: implement (with the plan stage) "
                 "or a later stage")
    elif before == "implement":
        if not enabled.get("plan") or "plan" not in order:
            reason = "the plan stage is disabled"
        elif "plan" in skipped:
            reason = "a declared transition can skip the plan stage"
        else:
            reason = None
        if reason is not None:
            for key in diff:
                _err(problems, f"{path}.{key}",
                     "before 'implement' a diff matcher reads the "
                     f"approved plan's file list (#82), but {reason}")


def _v_gate_require(problems, value, path, actors):
    for i, login in _v_string_list(problems, value, path,
                                   "GitHub logins"):
        spellings = _actor_spellings(actors, login)
        if not spellings:
            _err(problems, f"{path}[{i}]",
                 f"login {login!r} is not in authorization.github_actors "
                 f"({', '.join(actors) or 'none'})")
        elif len(spellings) > 1:
            _err(problems, f"{path}[{i}]",
                 f"login {login!r} is ambiguous — authorization."
                 f"github_actors lists {', '.join(spellings)}, which "
                 "differ only in case")


# --------------------------------------------------------------------------
# Effective flow
# --------------------------------------------------------------------------

def effective_flow(node, *, github_actors=()):
    """The effective flow for a validated raw ``flow:`` group — every
    stage present with defaults applied. ``None`` is the default.

    Each declared gate gets every key, with ``[]``/``None`` for an
    absent matcher or question, and its ``require`` logins in their
    ``github_actors`` spelling (the exact-case value the approval path
    compares), de-duplicated. No declared gates is ``{}``, which keeps
    the flow equal to :data:`DEFAULT_FLOW` and its digests unchanged."""
    if node is None:
        return copy.deepcopy(DEFAULT_FLOW)
    declared = node.get("stages") or {}
    stages = {}
    for name in STAGES:
        spec = _stage_default(name)
        given = declared.get(name) or {}
        spec["enabled"] = given.get("enabled", spec["enabled"])
        if spec["kind"] == "agent":
            spec["role"] = given.get("role", spec["role"])
            spec["skill"] = given.get("skill", spec["skill"])
        if name == "triage":
            if given.get("questions") is not None:
                # The declared map is the asked set: an omitted id is a
                # removed question (validation keeps injection).
                spec["questions"] = {
                    q: given["questions"][q] for q in _tq.QUESTION_IDS
                    if q in given["questions"]}
            spec["labels"].update(given.get("labels") or {})
            spec["engine"] = given.get("engine", spec["engine"])
        if name == "plan":
            spec["approval"] = given.get("approval", spec["approval"])
        stages[name] = spec
    return {
        "order": list(node.get("order") or DEFAULT_ORDER),
        "stages": stages,
        "transitions": {
            rule_id: {"from": spec["from"], "to": spec["to"],
                      "when": spec["when"]}
            for rule_id, spec in (node.get("transitions") or {}).items()
        },
        "gates": {
            gate_id: _effective_gate(spec, github_actors)
            for gate_id, spec in (node.get("gates") or {}).items()
        },
    }


def _effective_gate(spec, actors):
    actors = [a for a in actors if isinstance(a, str) and a]
    require = []
    for login in spec["require"]:
        spelling = (_actor_spellings(actors, login) or [login])[0]
        if spelling not in require:
            require.append(spelling)
    return {
        "paths": list(spec.get("paths") or []),
        "labels": list(spec.get("labels") or []),
        "max_changed_lines": spec.get("max_changed_lines"),
        "max_changed_files": spec.get("max_changed_files"),
        "when": spec.get("when"),
        "before": spec["before"],
        "require": require,
    }


def digest_form(flow):
    """The form of an effective ``flow`` the config digests cover.

    The triage keys (#102) at their default values are left out, so a
    flow that declares none of them digests exactly as it did before
    they existed — whether it was built with the defaults applied or
    stored before they existed. Any declared change to them stays
    inside the digest. Never mutates ``flow``."""
    out = copy.deepcopy(flow)
    triage = (out.get("stages") or {}).get("triage")
    if isinstance(triage, dict):
        for key, value in _triage_defaults().items():
            if key in triage and triage[key] == value:
                del triage[key]
    plan = (out.get("stages") or {}).get("plan")
    if isinstance(plan, dict) and plan.get("approval") == "auto":
        del plan["approval"]
    return out


def flow_of(effective):
    """The flow an effective config runs. A config built before schema
    v2 (a stored registration, a hand-built test config) has no
    ``flow`` key and runs the default flow."""
    return (effective or {}).get("flow") or DEFAULT_FLOW


def gates_of(effective):
    """The gates ``effective``'s flow holds work with, by id: the
    declared ``flow.gates`` plus, under ``flow.stages.plan.approval:
    operator`` (#108), the reserved :data:`PLAN_APPROVAL_GATE` before
    ``implement``. It has no matcher and no ``when:``, so it applies to
    every change, and its ``require`` is every
    ``authorization.github_actors`` login. It is built here rather than
    stored in the effective flow, which stays exactly what the manifest
    declared; a config without the key (stored before it existed)
    reads as ``auto``. Every reader of the flow's gates goes through
    this function."""
    flow = flow_of(effective)
    gates = dict(flow.get("gates") or {})
    plan = (flow.get("stages") or {}).get("plan") or {}
    if plan.get("approval") == "operator":
        actors = ((effective or {}).get("authorization") or {}) \
            .get("github_actors") or []
        require = []
        for login in actors:
            if isinstance(login, str) and login and login not in require:
                require.append(login)
        gates[PLAN_APPROVAL_GATE] = {
            "paths": [], "labels": [], "max_changed_lines": None,
            "max_changed_files": None, "when": None,
            "before": "implement", "require": require}
    return gates


def sequence(effective):
    """The enabled stages of ``effective``'s flow, in order."""
    flow = flow_of(effective)
    return tuple(name for name in flow["order"]
                 if flow["stages"].get(name, {}).get("enabled"))
