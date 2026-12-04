"""Benchmark: SIGKILL workers at random times and count writes applied more than once."""

from __future__ import annotations

import random
import time
from collections import Counter

import psycopg

from sluice.bench.procs import Child, wait_lease_expired
from sluice.bench.stats import environment, summarize
from sluice.bench.workload import run_id, utc_now
from sluice.core.events import ActionDispatched, ReconcileResolved
from sluice.core.model import JSON, TaskStatus
from sluice.core.step import fold
from sluice.store.postgres import PostgresStore, migrate
from sluice.testkit.crashdemo import (
    EXECUTE_TIMEOUT_MS,
    LEASE_TTL_MS,
    build_registry,
    demo_config,
)

TRIALS = 200
KILL_DELAY_MS = (50, 400)
TIMEOUT_BEFORE_RATE = 0.05
TIMEOUT_AFTER_RATE = 0.1
WAIT_S = 150.0


def _trial(dsn: str, store: PostgresStore, task_id: str, i: int, seed: int) -> dict[str, JSON]:
    delay_ms = random.Random(f"{seed}:drill:{i}").uniform(*KILL_DELAY_MS)
    extra = [
        "--seed",
        str(seed * 1000 + i),
        "--timeout-before",
        str(TIMEOUT_BEFORE_RATE),
        "--timeout-after",
        str(TIMEOUT_AFTER_RATE),
    ]
    first = Child(dsn, task_id, extra)
    finished_before_kill = False
    try:
        if first.read_until("ready", WAIT_S) is None:
            return {"task": task_id, "failed": f"worker A never became ready: {first.tail}"}
        time.sleep(delay_ms / 1000)
        finished_before_kill = not first.alive()
    finally:
        first.kill()
    wait_lease_expired(store, task_id)
    second = Child(dsn, task_id, extra)
    try:
        exit_code = second.wait(WAIT_S)
        if exit_code is None:
            return {"task": task_id, "failed": f"worker B did not finish: {second.tail}"}
    finally:
        second.kill()
    return {
        "task": task_id,
        "seed": seed * 1000 + i,
        "kill_delay_ms": delay_ms,
        "finished_before_kill": finished_before_kill,
        "worker_b_exit": exit_code,
    }


def run(dsn: str, *, seed: int = 0) -> dict[str, JSON]:
    """Run the crash drill.

    Args:
        dsn: Postgres connection string.
        seed: Seed of the kill delays and the target's fault rolls.

    Returns:
        Parameters, counts and the environment, ready to dump as JSON.
    """
    migrate(dsn)
    build_registry(dsn)
    with psycopg.connect(dsn) as conn:
        conn.execute("TRUNCATE sluice_mock_commits, sluice_mock_objects")
    store = PostgresStore(dsn)
    started = utc_now()
    prefix = f"drill-{run_id()}"
    trials = [_trial(dsn, store, f"{prefix}-{i}", i, seed) for i in range(TRIALS)]

    dispatched: dict[str, str] = {}
    statuses: Counter[str] = Counter()
    reconciles = 0
    for i in range(TRIALS):
        task_id = f"{prefix}-{i}"
        events = [se.event for se in store.read(task_id)]
        statuses[str(fold(task_id, events, demo_config()).status.value)] += 1
        reconciles += sum(isinstance(e, ReconcileResolved) for e in events)
        for e in events:
            if isinstance(e, ActionDispatched):
                dispatched[e.key] = task_id
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT key, count(*) FROM sluice_mock_commits GROUP BY key").fetchall()
    commits = {str(k): int(n) for k, n in rows}
    duplicates = {k: n for k, n in commits.items() if n > 1}
    delays = [float(str(t["kill_delay_ms"])) for t in trials if "kill_delay_ms" in t]
    results: dict[str, JSON] = {
        "trials_requested": TRIALS,
        "trials_failed": sum("failed" in t for t in trials),
        "kills_after_task_finished": sum(bool(t.get("finished_before_kill")) for t in trials),
        "tasks_done": statuses[TaskStatus.DONE.value],
        "tasks_not_done": {k: n for k, n in sorted(statuses.items()) if k != TaskStatus.DONE.value},
        "commits_total": sum(commits.values()),
        "duplicate_commits": sum(n - 1 for n in duplicates.values()),
        "duplicate_keys": [
            {"key": k, "count": n, "task": dispatched.get(k, "unknown")}
            for k, n in sorted(duplicates.items())
        ],
        "commits_without_dispatch": sum(1 for k in commits if k not in dispatched),
        "reconcile_resolutions": reconciles,
        "kill_delay_ms": summarize(delays) if delays else {},
        "trials": list(trials),
    }
    return {
        "benchmark": "drill",
        "started_at_utc": started,
        "seed": seed,
        "parameters": {
            "trials": TRIALS,
            "kill_delay_ms_range": list(KILL_DELAY_MS),
            "timeout_before_commit_rate": TIMEOUT_BEFORE_RATE,
            "timeout_after_commit_rate": TIMEOUT_AFTER_RATE,
            "lease_ttl_ms": LEASE_TTL_MS,
            "execute_timeout_ms": EXECUTE_TIMEOUT_MS,
            "plan": ["set_field", "set_field", "create_object"],
        },
        "results": results,
        "environment": environment(dsn),
    }
