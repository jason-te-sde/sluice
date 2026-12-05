"""Benchmark: steps per second of one worker advancing N tasks round-robin."""

from __future__ import annotations

import time

import psycopg

from sluice.approvals.records import ApprovalRegistry
from sluice.bench.stats import environment, summarize
from sluice.bench.workload import (
    ReadLoopModel,
    bench_config,
    noop_registry,
    run_id,
    submission,
    utc_now,
)
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.model import JSON
from sluice.store.postgres import PostgresApprovals, PostgresStore, migrate
from sluice.worker.ports import SystemClock
from sluice.worker.pump import Worker

TASK_COUNTS = (1, 10, 100)
MAX_STEPS_PER_RUN = 20_000
MAX_SECONDS = 60.0
KERNEL_MAX_STEPS = 20_000


class _Sink:
    def request(self, task_id: str, effect: RequestApproval) -> None:
        """Never called: the workload has no writes."""

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        """Never called: the workload never finishes."""


def _run_one(dsn: str, tasks: int) -> dict[str, JSON]:
    registry = noop_registry()
    store = PostgresStore(dsn)
    prefix = f"thr{tasks}-{run_id()}"
    ids = [f"{prefix}-{i}" for i in range(tasks)]
    for task_id in ids:
        store.create_task(submission(task_id, registry))
    sink = _Sink()
    approvals: ApprovalRegistry = PostgresApprovals(dsn)
    worker = Worker(
        worker_id="bench",
        store=store,
        cfg=bench_config(KERNEL_MAX_STEPS),
        model=ReadLoopModel(),
        tools=registry,
        approvals=approvals,
        authorize=lambda approver, action: True,
        approval_sink=sink,
        notify_sink=sink,
        clock=SystemClock(),
    )
    turn_ms: list[float] = []
    steps = 0
    started = time.perf_counter()
    stopped_by = "steps"
    while steps < MAX_STEPS_PER_RUN:
        if time.perf_counter() - started >= MAX_SECONDS:
            stopped_by = "time"
            break
        t0 = time.perf_counter_ns()
        worker.run(ids[steps % tasks], max_effects=1)
        turn_ms.append((time.perf_counter_ns() - t0) / 1_000_000)
        steps += 1
    elapsed = time.perf_counter() - started
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT count(*) FROM sluice_events WHERE task_id LIKE %s", (prefix + "-%",)
        ).fetchone()
    assert row is not None
    return {
        "tasks": tasks,
        "steps": steps,
        "elapsed_s": elapsed,
        "steps_per_s": steps / elapsed,
        "stopped_by": stopped_by,
        "turn_ms": summarize(turn_ms),
        "events_in_log": row[0],
        "events_expected": steps + tasks,
    }


def run(dsn: str, *, seed: int = 0) -> dict[str, JSON]:
    """Measure throughput for each task count.

    Args:
        dsn: Postgres connection string.
        seed: Unused: the workload is deterministic. Recorded for uniformity.

    Returns:
        Parameters, per-count results and the environment, ready to dump as JSON.
    """
    migrate(dsn)
    started = utc_now()
    results: list[JSON] = [_run_one(dsn, n) for n in TASK_COUNTS]
    return {
        "benchmark": "throughput",
        "started_at_utc": started,
        "seed": seed,
        "parameters": {
            "task_counts": list(TASK_COUNTS),
            "max_steps_per_run": MAX_STEPS_PER_RUN,
            "max_seconds": MAX_SECONDS,
            "kernel_max_steps": KERNEL_MAX_STEPS,
            "turn": "Worker.run(task, max_effects=1), tasks in round-robin order",
        },
        "results": results,
        "environment": environment(dsn),
    }
