"""factory-kit — thin Hermes integration/plugin (issue #6 / Task 2.1).

Package contract finalized from spike evidence (PRD §6.2/§6.3, decision
record ``docs/decisions/package-config-contract.md``):

- **Language:** Python 3, standard library only (the ``gi-*.py`` convention
  proved across the Sprint-1 probes).
- **Package shape:** native general plugin ``factory-kit`` discovered at
  ``~/.hermes/plugins/factory-kit/``; ``register(ctx)`` wiring lands with the
  public interfaces in later Task 2.x issues — this package ships the
  configuration and registration contracts those interfaces consume.
- **Storage:** Hermes owns task/attempt/fence state in ``kanban.db``; the kit
  owns registration, delivery-dedup, control and approval rows (Q6 split),
  persisted as per-profile JSON that can never dispatch by itself.
  ``factory_kit.durable`` carries the SQLite intake store (work identity,
  delivery dedup, intake events); ``factory_kit.intake`` carries the
  authorized webhook/reconciliation pipeline that converges on it (F02);
  ``factory_kit.recovery`` carries restart recovery and periodic GitHub
  reconciliation through Hermes ownership (F06);
  ``factory_kit.events`` carries the typed §7.1 event/usage contracts,
  ``factory_kit.diagnostics`` the local status/summary and redacted
  export views over them, ``factory_kit.notifications`` the durable
  notification outbox with bounded retries, and ``factory_kit.privacy``
  the clock-controlled retention cleanup and guarded history export
  (F07).
"""

import sys

#: The oldest Python factory-kit runs on (pyproject's requires-python).
PYTHON_MIN_VERSION = (3, 14)

# Every entry point imports this file first, and later modules do not
# compile on an older Python, so the check has to be here (issue #268).
# Python compiles this whole file before it runs the check: keep all of it
# to syntax that Python 3.8 parses, and import nothing but sys.
if sys.version_info < PYTHON_MIN_VERSION:
    print("factory-kit requires Python {0}.{1} or later (found {2}.{3}.{4}); "
          "run it with python{0}.{1} or a Python {0}.{1} virtual environment."
          .format(*PYTHON_MIN_VERSION, *sys.version_info[:3]),
          file=sys.stderr)
    sys.exit(2)

VERSION = "0.2.0b2"

#: Manifest schema versions this package can validate. Bump only with a
#: recorded migration; the version is part of the registration record.
#: Schema 2 adds the declared ``flow:`` group (#88); 1 → 2 is
#: ``config.migrations.MIGRATIONS[(1, 2)]``.
SUPPORTED_SCHEMA_VERSIONS = (1, 2)
