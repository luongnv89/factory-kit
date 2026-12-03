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
"""
