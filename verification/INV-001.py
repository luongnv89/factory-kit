#!/usr/bin/env python3
"""INV-001 — a self-imposed backoff delay is positive and never above the cap.

Statement: for a BackoffPolicy built with base_s > 0, factor >= 1 and
cap_s > 0 (the constructor's guard, factory_kit/recovery/backoff.py:61),
``delay(failures)`` without upstream guidance satisfies
``0 < delay <= cap_s`` for every failures >= 1.

RecoveryService relies on it at factory_kit/recovery/service.py:812-817:
``next_due = now + delay`` must move forward (delay > 0) and stay inside
the nominal cap.

Model -> code (factory_kit/recovery/backoff.py):
  base, factor, cap    constructor arguments, guard at line 61
  growth               factor ** (failures - 1), line 70; the model only
                       assumes growth >= 1, which holds for factor >= 1
                       and an exponent >= 0 (failures = max(1, ...), line 68)
  delay                min(cap, term), line 76 (term = base * growth, line 70)

Scope and assumptions: real arithmetic, not IEEE floats. Float overflow
of factor ** (failures - 1) is outside this model: it is INV-002, whose
counterexample was resolved by #151 (an overflowing term now yields the
cap, lines 71-75). Upstream retry_after guidance is excluded (it may
exceed the cap by design).

Verifier: python3 verification/INV-001.py          -> exit 0 when proved
Mutation: python3 verification/INV-001.py --mutate -> exit 1: with the
constructor guard cap_s > 0 removed, Z3 finds a non-positive delay.
"""

import sys

import z3


def main(argv):
    mutate = "--mutate" in argv
    base, factor, cap, growth = z3.Reals("base factor cap growth")
    solver = z3.Solver()
    # Constructor guard (backoff.py:61).
    solver.add(base > 0, factor >= 1)
    if not mutate:
        solver.add(cap > 0)
    # factor ** (failures - 1) with factor >= 1 and failures >= 1.
    solver.add(growth >= 1)
    delay = z3.If(cap <= base * growth, cap, base * growth)
    # Search for a violation of 0 < delay <= cap.
    solver.add(z3.Not(z3.And(delay > 0, delay <= cap)))
    result = solver.check()
    if result == z3.unsat:
        print("INV-001 proved: 0 < delay <= cap_s (unsat)")
        return 0
    print("INV-001 NOT proved:", result,
          solver.model() if result == z3.sat else "")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
