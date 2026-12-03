#!/usr/bin/env python3
"""The triage comment — built from closed values and configuration only.

Issue #103 (part 2 of #81). The comment shows the issue's author why
triage recommended what it did. It is built only from:

- each asked question's id and its text from ``flow.stages.triage.questions``
  (repo-reviewed configuration; the default text when a stored answer
  names a question the manifest no longer asks);
- the chosen closed option (``yes``/``no``/``S``/``M``/``L``/``unknown``);
- the duplicate candidate's issue number;
- the verdict and its configured label name.

It takes :class:`~factory_kit.triage.routing.TriageAnswers` only, so issue
text and model free text have no way in: the answer model accepts closed
values and nothing else. The first line is the hidden :data:`MARKER` the
remote port finds the kit's own comment by (``upsert_issue_comment``).
"""

from __future__ import annotations

import re

from .questions import DEFAULT_QUESTIONS, OPTIONS, UNKNOWN, VERDICTS
from .routing import TriageAnswers

__all__ = ["MARKER", "render_comment"]

#: The hidden first line of the kit's triage comment.
MARKER = "<!-- factory-kit:triage v1 -->"

_SPACE_RE = re.compile(r"\s+")


def _config_text(text):
    """Configuration text on one line, with no backtick or HTML comment
    delimiter that could break the rendering or forge the marker."""
    text = str(text or "").replace("`", "'").replace("<!--", " ") \
        .replace("-->", " ")
    return _SPACE_RE.sub(" ", text).strip()


def render_comment(answers, *, verdict, questions, labels):
    """The triage comment body for ``answers`` and their ``verdict``.

    ``questions`` and ``labels`` are the effective
    ``flow.stages.triage`` maps (question id → text, verdict → label
    name). Raises :class:`TypeError` for anything but
    :class:`TriageAnswers` and :class:`ValueError` for an unknown
    verdict."""
    if not isinstance(answers, TriageAnswers):
        raise TypeError("render_comment() takes TriageAnswers")
    if verdict not in VERDICTS:
        raise ValueError(f"unknown verdict {verdict!r}")
    lines = [MARKER, "### factory-kit triage", ""]
    for qid in answers.asked:
        option = answers.get(qid)
        if option not in OPTIONS[qid] and option != UNKNOWN:
            raise ValueError(f"answer to {qid!r} is not a closed option")
        text = _config_text((questions or {}).get(qid)
                            or DEFAULT_QUESTIONS[qid])
        line = f"- `{qid}` {text} → **{option}**"
        if qid == "duplicate" and answers.duplicate_candidate is not None:
            line += f" (#{int(answers.duplicate_candidate)})"
        lines.append(line)
    label = _config_text((labels or {}).get(verdict) or "")
    lines += [
        "",
        f"**Recommendation:** `{verdict}`"
        + (f" (label `{label}`)" if label else ""),
        "",
        "Triage only recommends. Opting the issue in stays a "
        "maintainer's decision. Editing the title or body triages it "
        "again and updates this comment.",
    ]
    return "\n".join(lines) + "\n"
