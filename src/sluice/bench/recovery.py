"""Benchmark: how long a fresh worker takes to resume a task after its worker was killed."""

from __future__ import annotations

import random
import time
from concurrent.futures import ProcessPoolExecutor

import psycopg

from sluice.bench.procs import POLL_S, Child, count_events, parse_timing, wait_lease_expired
from sluice.bench.stats import environment, summarize
from sluice.bench.workload import run_id, utc_now
from sluice.core.model import JSON, TERMINAL
from sluice.core.step import fold
from sluice.store.postgres import PostgresStore, migrate
from sluice.testkit.crashdemo import (
    EXECUTE_TIMEOUT_MS,
    LEASE_TTL_MS,
    build_registry,
    demo_config,
    make_worker,
    submit_task,
)

LOG_LENGTHS = (10, 100, 1000)
TRIALS = 50
EXTRA_READS = 20
WAIT_S = 60.0
PREBUILD_PROCESSES = 2


def _prebuild(dsn: str, task_id: str, length: int) -> None:
    """Build a non-terminal task with exactly ``length`` events through the worker path."""
    store = PostgresStore(dsn)
    registry = build_registry(dsn, setup=False)
    submit_task(store, registry, task_id)
    worker = make_worker(store, registry, task_id, reads=length + EXTRA_READS, pace_ms=0)
    worker.run(task_id, max_effects=length - 1)
    built = len(store.read(task_id))
    if built != length:
        raise RuntimeError(f"task {task_id} holds {built} events; expected {length}")


def _trial(
    dsn: str, store: PostgresStore, task_id: str, length: int, rng: random.Random, seed: int
) -> dict[str, JSON]:
    reads = length + EXTRA_READS
    extra = ["--seed", str(seed), "--reads", str(reads), "--pace-ms", "0"]
    kill_after = length + rng.randint(1, 5)
    first = Child(dsn, task_id, extra)
    try:
        if first.read_until("ready", WAIT_S) is None:
            return {"task": task_id, "failed": f"worker A never became ready: {first.tail}"}
        with psycopg.connect(dsn, autocommit=True) as conn:
            deadline = time.monotonic() + WAIT_S
            while count_events(conn, task_id) < kill_after:
                if time.monotonic() > deadline:
                    return {"task": task_id, "failed": "worker A never reached the kill point"}
                time.sleep(POLL_S)
    finally:
        first.kill()
    events = [se.event for se in store.read(task_id)]
    killed_at = len(events)
    if fold(task_id, events, demo_config(reads)).status in TERMINAL:
        return {"task": task_id, "failed": "task was terminal when worker A was killed"}
    wait_lease_expired(store, task_id)
    second = Child(dsn, task_id, [*extra, "--timing"])
    try:
        line = second.read_until("timing", WAIT_S)
        if line is None:
            return {"task": task_id, "failed": f"worker B never appended: {second.tail}"}
        timing = parse_timing(line)
    finally:
        second.kill()
    return {
        "task": task_id,
        "events_at_kill": killed_at,
        "spawn_to_first_append_ms": (timing["first_append_ns"] - second.spawned_ns) / 1e6,
        "lease_to_first_append_ms": (timing["first_append_ns"] - timing["acquired_ns"]) / 1e6,
    }


def _run_length(dsn: str, length: int, seed: int) -> dict[str, JSON]:
    store = PostgresStore(dsn)
    prefix = f"rec{length}-{run_id()}"
    task_ids = [f"{prefix}-{i}" for i in range(TRIALS)]
    # Building is outside the measured window. More processes exhaust local TCP ports,
    # because the store opens one connection per operation.
    with ProcessPoolExecutor(max_workers=PREBUILD_PROCESSES) as pool:
        for future in [pool.submit(_prebuild, dsn, t, length) for t in task_ids]:
            future.result()
    trials: list[dict[str, JSON]] = []
    for i, task_id in enumerate(task_ids):
        rng = random.Random(f"{seed}:recovery:{length}:{i}")
        trials.append(_trial(dsn, store, task_id, length, rng, seed * 1000 + i))
    done = [t for t in trials if "failed" not in t]
    out: dict[str, JSON] = {
        "log_events": length,
        "scripted_reads": length + EXTRA_READS,
        "trials_requested": TRIALS,
        "trials_completed": len(done),
        "trials_failed": len(trials) - len(done),
    }
    if done:
        out["spawn_to_first_append_ms"] = summarize(
            [float(str(t["spawn_to_first_append_ms"])) for t in done]
        )
        out["lease_to_first_append_ms"] = summarize(
            [float(str(t["lease_to_first_append_ms"])) for t in done]
        )
    out["trials"] = list(trials)
    return out


def run(dsn: str, *, seed: int = 0) -> dict[str, JSON]:
    """Measure recovery time for each log length.

    Args:
        dsn: Postgres connection string.
        seed: Seed of the kill points.

    Returns:
        Parameters, per-length percentiles and the environment, ready to dump as JSON.
    """
    migrate(dsn)
    build_registry(dsn)
    started = utc_now()
    results: list[JSON] = [_run_length(dsn, n, seed) for n in LOG_LENGTHS]
    return {
        "benchmark": "recovery",
        "started_at_utc": started,
        "seed": seed,
        "parameters": {
            "log_lengths": list(LOG_LENGTHS),
            "trials_per_length": TRIALS,
            "lease_ttl_ms": LEASE_TTL_MS,
            "execute_timeout_ms": EXECUTE_TIMEOUT_MS,
            "max_steps": "32 + scripted reads",
            "kill_after_extra_events": "1..5",
            "unit": "milliseconds",
        },
        "results": results,
        "environment": environment(dsn),
    }
