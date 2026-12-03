#!/usr/bin/env python3
"""The declared factory flow — the ``flow:`` group of manifest schema v2.

Issue #88 (epic #87). The factory's flow used to be fixed in Python: the
lane ran implementation then review, and the driver ran head → review
record → publish → verify → preview → approval → merge. Schema v2 makes
that sequence repo-reviewed policy: stages, their order, transitions
between them and (later, #89) gates. An absent ``flow:`` is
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

The triage stage takes three more keys (#102): ``questions`` (closed
question id → question text; ``injection`` cannot be removed),
``labels`` (verdict → label name, never the opt-in label) and
``engine`` (a name from a closed set). Their defaults come from
:mod:`factory_kit.triage.questions` and are part of
:data:`DEFAULT_FLOW`; :func:`digest_form` drops default values from the
digest surface so declaring none of them never rekeys a manifest.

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
    "digest_form",
    "effective_flow",
    "flow_of",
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
_KIT_STAGE_KEYS = {"enabled"}
_TRANSITION_KEYS = {"from", "to", "when"}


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

#: stage -> owner reference. Empty until #81/#82 land; enabling an
#: optional stage with no registered implementation fails validation.
_IMPLEMENTATIONS = {}


def stage_implementation(stage):
    """The registered implementation reference for an optional stage,
    or ``None`` while it is absent."""
    return _IMPLEMENTATIONS.get(stage)


@contextlib.contextmanager
def registered_stage(stage, owner):
    """Register ``owner`` as ``stage``'s implementation for the block.

    The registry is how #81/#82 make their stage enableable; tests use
    the context manager so a stub never outlives the test."""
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


def validate_flow(problems, node, *, roles, skills):
    """Validate a raw ``flow:`` group; append problems, never raise.

    ``roles`` are the declared ``runtime.roles`` names and ``skills``
    the ``skills.approved`` ids. Role and skill bindings are checked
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
    _v_transitions(problems, node.get("transitions"),
                   order if order is not None else list(DEFAULT_ORDER))
    _v_gates(problems, node.get("gates"))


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
    return {"enabled": enabled, "role": role, "skill": skill}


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


def _v_gates(problems, node):
    if node is None or node == {}:
        return
    if not isinstance(node, dict):
        _err(problems, "flow.gates", "must be a mapping")
        return
    for name in node:
        _err(problems, f"flow.gates.{name}",
             "declared gates are not supported yet (#89) — leave "
             "flow.gates empty")


# --------------------------------------------------------------------------
# Effective flow
# --------------------------------------------------------------------------

def effective_flow(node):
    """The effective flow for a validated raw ``flow:`` group — every
    stage present with defaults applied. ``None`` is the default."""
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
        stages[name] = spec
    return {
        "order": list(node.get("order") or DEFAULT_ORDER),
        "stages": stages,
        "transitions": {
            rule_id: {"from": spec["from"], "to": spec["to"],
                      "when": spec["when"]}
            for rule_id, spec in (node.get("transitions") or {}).items()
        },
        "gates": {},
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
    return out


def flow_of(effective):
    """The flow an effective config runs. A config built before schema
    v2 (a stored registration, a hand-built test config) has no
    ``flow`` key and runs the default flow."""
    return (effective or {}).get("flow") or DEFAULT_FLOW


def sequence(effective):
    """The enabled stages of ``effective``'s flow, in order."""
    flow = flow_of(effective)
    return tuple(name for name in flow["order"]
                 if flow["stages"].get(name, {}).get("enabled"))
