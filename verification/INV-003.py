#!/usr/bin/env python3
"""INV-003 — an _EagerCursor never reads past its rows.

Statement: for every _EagerCursor, ``0 <= _pos <= len(_rows)`` holds
after construction and after any sequence of fetchone(), fetchall() and
iteration steps, so ``self._rows[self._pos]`` is only evaluated with
``_pos < len(_rows)``.

The class relies on it at factory_kit/durable/store.py:1063-1079:
fetchone indexes ``self._rows[self._pos]`` and __iter__ does the same in
its loop; no method checks the lower bound or re-validates _pos.

Model -> code (class _EagerCursor, factory_kit/durable/store.py:1045):
  n            len(self._rows), fixed after __init__
  pos          self._pos, set to 0 in __init__
  fetchone     line 1063: if pos >= n: unchanged, no read; else read
               rows[pos], pos + 1
  fetchall     line 1070: pos = n (reads the slice rows[pos:], which
               cannot fail)
  iter step    line 1075: guard pos < n, read rows[pos], pos + 1

Proof: 0 <= pos <= n is an inductive invariant. Z3 checks the base case
and that every transition preserves it and reads in range.

Scope and assumptions: one thread at a time per cursor (each _q call
returns its own cursor); _rows is never mutated after __init__ (no
method does).

Verifier: python3 verification/INV-003.py          -> exit 0 when proved
Mutation: python3 verification/INV-003.py --mutate -> exit 1: with
fetchone's guard weakened from pos >= n to pos > n, Z3 finds the read at
pos == n.
"""

import sys

import z3


def main(argv):
    mutate = "--mutate" in argv
    n, pos = z3.Ints("n pos")
    inv = lambda p: z3.And(p >= 0, p <= n)          # noqa: E731
    in_range = lambda p: z3.And(p >= 0, p < n)      # noqa: E731
    obligations = {
        # __init__: pos = 0, n = len(rows) >= 0.
        "init": z3.Implies(n >= 0, inv(z3.IntVal(0))),
        # fetchone, returning None: guard true, state unchanged.
        "fetchone-none": z3.Implies(z3.And(inv(pos), pos >= n), inv(pos)),
        # fetchone, reading: the read is in range and pos + 1 keeps inv.
        "fetchone-read": z3.Implies(
            z3.And(inv(pos), z3.Not(pos > n if mutate else pos >= n)),
            z3.And(in_range(pos), inv(pos + 1))),
        # fetchall: pos = n.
        "fetchall": z3.Implies(inv(pos), inv(n)),
        # __iter__ step: guard pos < n.
        "iter-step": z3.Implies(z3.And(inv(pos), pos < n),
                                z3.And(in_range(pos), inv(pos + 1))),
    }
    failed = []
    for name, claim in obligations.items():
        solver = z3.Solver()
        solver.add(z3.Not(claim))
        result = solver.check()
        if result != z3.unsat:
            failed.append((name, result,
                           solver.model() if result == z3.sat else None))
    if not failed:
        print("INV-003 proved: 0 <= _pos <= len(_rows) is inductive "
              f"({len(obligations)} obligations unsat)")
        return 0
    for name, result, model in failed:
        print("INV-003 NOT proved:", name, result, model)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
