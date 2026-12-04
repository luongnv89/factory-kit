"""Closed-question triage (#81, epic #87).

Triage answers a fixed set of closed questions about an issue and maps
the answers to one recommendation with deterministic code. It only
recommends: the opt-in label stays the only authority (#68).

This package holds the parts that make no model call and no GitHub
write (#102):

- :mod:`.questions` — the question ids, their closed options, the
  default question text, the verdicts, their default label names and
  the engine names a manifest may select.
- :mod:`.routing` — the typed answer model that rejects anything but a
  closed value, the pure :func:`~.routing.route` from answers to
  verdict, and the title/body digest a stored verdict is bound to.

The durable verdict record lives in
:meth:`factory_kit.durable.store.IntakeStore.record_triage_verdict`;
the configuration lives under ``flow.stages.triage``
(:mod:`factory_kit.config.flow`).

The advisory pre-opt-in pass (#103) adds the parts that do call a
model and write to GitHub, each narrow by construction:

- :mod:`.engine` — the engine port, ``answer(questions, subject)``,
  which hands back closed answers only; the free default runs IDD's
  ``issue-triage`` skill through Hermes, and an engine failure records
  ``unknown`` answers (fail-closed).
- :mod:`.render` — the triage comment, built only from question ids,
  configured question text, closed options, numbers and the verdict.
- :mod:`.service` — the pass on the reconcile poll of open issues: it
  stores the verdict and keeps one comment and one configured label per
  issue current through the remote port. It never adds the opt-in label.
"""
