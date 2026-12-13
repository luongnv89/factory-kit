#!/usr/bin/env python3
"""End-to-end benchmark harness for factory-kit (stdlib only).

Five scenarios over the main execution paths, each with frozen inputs
and a deterministic result, so the same run doubles as a golden-output
check:

- intake      durable accept of 300 distinct reconciliation deliveries
              (the request path every task enters through)
- dup_burst   one webhook delivery then 200 duplicates with a controller
              restart mid-burst (the dedupe path)
- status      1000 status_view assemblies over a store holding 100
              pending tasks and 10,000 retained events (the operator's
              most-used read path)
- config      load and validate the frozen manifests 150 times each
              (every CLI command starts here)
- cli_plan    five 'python3 -m factory_kit.setup plan' processes on a
              frozen manifest (a whole CLI command, interpreter start
              included)

The fixture stack is the project's own (tests/faults/harness.py World,
the one tools/probes/local_targets.py measures with): scripted GitHub,
preview and worker ports, a real SQLite store. The clock and every
delivery id are fixed; the two wall-clock fields the code under test
stamps itself (a status view's updated_at, a plan's generated_at) are
masked in the results.

Usage:
    python3 bench/run.py golden            # deterministic results, JSON
    python3 bench/run.py time [--runs N] [--warmup K] [--only NAME]

'time' builds each scenario's fixture, then times only the scenario's
own operations with time.perf_counter; fixture building is not timed.
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from factory_kit.config import schema  # noqa: E402
from factory_kit.diagnostics import views  # noqa: E402
from tests.faults.harness import World  # noqa: E402

INPUTS = Path(__file__).resolve().parent / "inputs"
MANIFESTS = ("reference.factory-kit.yml", "self.factory-kit.yml")
NOW0 = 1791072000.0  # 2026-10-05T00:00:00Z, the fixtures' date

INTAKE_DELIVERIES = 300
BURST_DUPLICATES = 200
STATUS_PENDING = 100
STATUS_EVENTS = 10_000
STATUS_QUERIES = 1000
CONFIG_ROUNDS = 150
CLI_RUNS = 5


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _row_counts(store):
    """Rows per table: the durable footprint a scenario left behind."""
    names = [row[0] for row in store._q(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()]
    counts = {name: store._q(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
              for name in names}
    return {name: n for name, n in counts.items() if n}


# -- intake -------------------------------------------------------------

def setup_intake(tmp):
    return World(Path(tmp), now0=NOW0)


def op_intake(world):
    acks = []
    for i in range(INTAKE_DELIVERIES):
        issue = 1000 + i
        acks.append(world.deliver(world.env(
            issue, channel="reconciliation", delivery=f"d-rec-{issue}")))
    return acks


def result_intake(world, acks):
    outcomes = {}
    for ack in acks:
        outcomes[ack["outcome"]] = outcomes.get(ack["outcome"], 0) + 1
    return {"outcomes": outcomes, "acks": _digest(acks),
            "work_rows": len(world.store.work_rows()),
            "work": _digest(sorted(w["work_key"]
                                   for w in world.store.work_rows())),
            "tables": _row_counts(world.store)}


# -- dup_burst ----------------------------------------------------------

def setup_dup_burst(tmp):
    return World(Path(tmp), now0=NOW0)


def op_dup_burst(world):
    issue = 2001
    acks = [world.deliver(world.env(
        issue, channel="webhook", delivery="dlv-burst-origin"))]
    for i in range(BURST_DUPLICATES):
        if i == BURST_DUPLICATES // 2:
            world.reopen()
        if i % 2:
            env = world.env(issue, channel="webhook",
                            delivery="dlv-burst-origin")
        else:
            env = world.env(issue, channel="reconciliation",
                            delivery=f"dlv-burst-{i:03d}")
        acks.append(world.deliver(env))
    return acks


def result_dup_burst(world, acks):
    outcomes = {}
    for ack in acks:
        outcomes[ack["outcome"]] = outcomes.get(ack["outcome"], 0) + 1
    return {"outcomes": outcomes, "acks": _digest(acks),
            "work_rows": len(world.store.work_rows()),
            "tables": _row_counts(world.store)}


# -- status -------------------------------------------------------------

def setup_status(tmp):
    world = World(Path(tmp), now0=NOW0)
    keys = [world.accept(issue, bind=False, delivery=f"d-seed-{issue}")
            for issue in range(1, STATUS_PENDING + 1)]
    with world.store.transact() as tx:
        for key in keys:
            tx.enqueue_work(key, tx.next_seq(), state="queued",
                            reason="seeded-backlog")
    have = world.store._q("SELECT COUNT(*) FROM events").fetchone()[0]
    with world.store.transact() as tx:
        for i in range(max(0, STATUS_EVENTS - have)):
            tx.record_event("benchmark_seed",
                            work_key=keys[i % len(keys)],
                            detail=f"retained-events fixture row {i}")
    world.bench_keys = keys
    return world


def op_status(world):
    keys = world.bench_keys
    return [views.status_view(world.store, keys[i % len(keys)],
                              now=world.clock[0])
            for i in range(STATUS_QUERIES)]


def result_status(world, out):
    # updated_at is the store's wall-clock write time, not a result.
    masked = [dict(view, updated_at="<wall-clock>") for view in out]
    return {"views": len(out), "digest": _digest(masked)}


# -- config -------------------------------------------------------------

def setup_config(tmp):
    return None


def op_config(_world):
    out = []
    for _ in range(CONFIG_ROUNDS):
        for name in MANIFESTS:
            out.append(schema.load_manifest_file(INPUTS / name))
    return out


def result_config(_world, out):
    return {"loads": len(out),
            "digest": _digest(out[:len(MANIFESTS)]),
            "stable": all(out[i] == out[i % len(MANIFESTS)]
                          for i in range(len(out)))}


# -- cli_plan -----------------------------------------------------------

def setup_cli_plan(tmp):
    repo = Path(tmp) / "repo"
    repo.mkdir()
    (repo / ".factory-kit.yml").write_bytes(
        (INPUTS / MANIFESTS[0]).read_bytes())
    return {"repo": repo, "state": Path(tmp) / "state"}


def op_cli_plan(ctx):
    env = dict(os.environ, PYTHONPATH=str(ROOT), HOME=str(ctx["state"]))
    out = []
    for _ in range(CLI_RUNS):
        proc = subprocess.run(
            [sys.executable, "-m", "factory_kit.setup", "plan",
             "--repo", str(ctx["repo"]), "--state-dir", str(ctx["state"])],
            capture_output=True, text=True, env=env, cwd=str(ctx["repo"]))
        out.append((proc.returncode, proc.stdout, proc.stderr))
    return out


def result_cli_plan(ctx, out):
    root = str(ctx["repo"].parent)
    # The temp root and the plan's wall-clock generated_at are masked.
    clean = [(code, _GENERATED_AT.sub('"generated_at": "<wall-clock>"',
                                      so.replace(root, "<TMP>")),
              se.replace(root, "<TMP>"))
             for code, so, se in out]
    return {"runs": len(out), "exit_codes": [c for c, _, _ in clean],
            "stdout": _digest([so for _, so, _ in clean]),
            "stderr": _digest([se for _, _, se in clean]),
            "stdout_bytes": len(clean[0][1])}


_GENERATED_AT = re.compile(r'"generated_at": "[^"]*"')

SCENARIOS = ("intake", "dup_burst", "status", "config", "cli_plan")


def run_once(name):
    """Build the fixture, run the scenario once; (seconds, result)."""
    module = sys.modules[__name__]
    with tempfile.TemporaryDirectory(prefix="fk-bench-") as tmp:
        ctx = getattr(module, "setup_" + name)(tmp)
        t0 = time.perf_counter()
        out = getattr(module, "op_" + name)(ctx)
        seconds = time.perf_counter() - t0
        result = getattr(module, "result_" + name)(ctx, out)
        store = getattr(ctx, "store", None)
        if store is not None:
            store.close()
    return seconds, result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("golden", "time"))
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--only", choices=SCENARIOS)
    args = parser.parse_args(argv)
    names = (args.only,) if args.only else SCENARIOS
    report = {}
    for name in names:
        if args.mode == "golden":
            with contextlib.redirect_stderr(io.StringIO()):
                _, report[name] = run_once(name)
        else:
            for _ in range(args.warmup):
                run_once(name)
            report[name] = [round(run_once(name)[0], 6)
                            for _ in range(args.runs)]
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
