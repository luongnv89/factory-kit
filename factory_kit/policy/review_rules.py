#!/usr/bin/env python3
"""The repo's review policy as a section of the review brief (#85).

``review.path_rules`` and ``review.security_notes`` in ``.factory-kit.yml``
are repo-reviewed policy for the independent review. :func:`compose_review_policy`
turns them into the brief text: the path rules whose globs match at least
one changed file, every security note, and how to report a violated rule.
A pure function: no I/O, no clock, stdlib only, and no import from
``factory_kit.config`` (the effective map is passed in).

Matching uses :mod:`factory_kit.policy.globs`, the matcher ``flow.gates``
uses. When the changed files are unknown (``None``) or one of them is not a
path the matcher can read, every rule is listed with a note saying so: a
rule is never dropped because matching could not run. A known empty list
matches no rule.

The findings schema (#84) has no ``rule`` category, so a violated rule is
reported under an existing category and its evidence starts with
``rule <id>: ``, which keeps it traceable to the rule.
"""

from __future__ import annotations

from factory_kit.policy import globs as _globs

__all__ = ["RULE_CATEGORIES", "compose_review_policy"]

#: The finding categories a violated rule is reported under; each is in
#: :data:`factory_kit.execution.findings.CATEGORIES`.
RULE_CATEGORIES = ("security", "correctness", "scope")


def _matching(rules, changed_files):
    """The ids of ``rules`` to list, and whether matching was
    unavailable (then every id is listed)."""
    if changed_files is None:
        return list(rules), True
    try:
        return [rule_id for rule_id, spec in rules.items()
                if any(_globs.match_any(spec["paths"], path)
                       for path in changed_files)], False
    except ValueError:
        return list(rules), True


def compose_review_policy(review, changed_files):
    """The brief section for the effective ``review`` group, or ``""`` when
    no rule applies and it declares no note.

    ``changed_files`` is the repo-relative paths the change touches, or
    ``None`` when the list could not be read."""
    rules = (review or {}).get("path_rules") or {}
    notes = (review or {}).get("security_notes") or []
    listed, unavailable = _matching(rules, changed_files) if rules \
        else ([], False)
    if not listed and not notes:
        return ""
    out = ["\n## Review policy (.factory-kit.yml review — repo-reviewed; "
           "check the change against it)\n"]
    if unavailable:
        out.append("- The changed files could not be matched against the "
                   "path rules, so every rule is listed: apply each one "
                   "to the changed files its globs match.\n")
    if listed:
        out.append("Path rules for the changed files:\n")
        for rule_id in listed:
            spec = rules[rule_id]
            out.append(f"- {rule_id} (paths: {', '.join(spec['paths'])}): "
                       f"{spec['rule']}\n")
    if notes:
        out.append("Security notes:\n")
        out.extend(f"- {note}\n" for note in notes)
    if listed:
        security, *others = RULE_CATEGORIES
        out.append(f"- Report every violated path rule as a finding: "
                   f"category {security} when the rule is about security, "
                   f"otherwise {' or '.join(others)}, with evidence "
                   f'starting "rule <id>: ".\n')
    return "".join(out)
