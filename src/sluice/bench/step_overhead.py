"""Benchmark: the cost of one kernel step and one durable append, with no model or tool time."""

from __future__ import annotations

import time

from sluice.bench.stats import environment, summarize
from sluice.bench.workload import (
    ReadLoopModel,
    bench_config,
    noop_registry,
    run_id,
    submission,
    utc_now,
)
from sluice.core.effects import CallModel, CallTool
from sluice.core.events import Event, ModelReplied, ToolReturned
from sluice.core.model import JSON
from sluice.core.state import TaskState
from sluice.core.step import step
from sluice.store.base import EventStore
from sluice.store.memory import MemoryStore
from sluice.store.postgres import PostgresStore, migrate
from sluice.tools import ToolRegistry

EVENTS = 10_000
MAX_STEPS = 6_000
LEASE_TTL_MS = 3_600_000


def _measure(store: EventStore, label: str, registry: ToolRegistry) -> dict[str, JSON]:
    cfg = bench_config(MAX_STEPS)
    model = ReadLoopModel()
    task_id = f"overhead-{label}-{run_id()}"
    submitted = submission(task_id, registry)
    store.create_task(submitted)
    state, _ = step(TaskState.initial(task_id), submitted, cfg)
    lease = store.acquire_lease(
        task_id, "bench", now_ms=time.time_ns() // 1_000_000, ttl_ms=LEASE_TTL_MS
    )
    assert lease is not None
    step_us: list[float] = []
    append_us: list[float] = []
    total_us: list[float] = []
    for n in range(EVENTS):
        assert len(state.outstanding) == 1, "the workload keeps exactly one effect outstanding"
        effect = next(iter(state.outstanding.values()))
        at = time.time_ns() // 1_000_000
        event: Event
        if isinstance(effect, CallModel):
            reply = model.complete(effect.model, effect.system, effect.messages, effect.tools)
            event = ModelReplied(
                f"{task_id}:e{n}",
                at,
                effect.effect_id,
                reply.text,
                reply.tool_calls,
                reply.input_tokens,
                reply.output_tokens,
            )
        elif isinstance(effect, CallTool):
            content = registry.call_read(effect.call)
            event = ToolReturned(f"{task_id}:e{n}", at, effect.effect_id, True, content)
        else:
            raise RuntimeError(f"unexpected effect {type(effect).__name__} at event {n}")
        version = state.version
        t0 = time.perf_counter_ns()
        state, _ = step(state, event, cfg)
        t1 = time.perf_counter_ns()
        store.append(task_id, [event], expected_version=version, epoch=lease.epoch)
        t2 = time.perf_counter_ns()
        step_us.append((t1 - t0) / 1000)
        append_us.append((t2 - t1) / 1000)
        total_us.append((t2 - t0) / 1000)
    return {
        "events": EVENTS,
        "step_us": summarize(step_us),
        "append_us": summarize(append_us),
        "total_us": summarize(total_us),
    }


def run(dsn: str, *, seed: int = 0) -> dict[str, JSON]:
    """Measure step and append cost on Postgres and in memory.

    Args:
        dsn: Postgres connection string.
        seed: Unused: the workload is deterministic. Recorded for uniformity.

    Returns:
        Parameters, percentiles and the environment, ready to dump as JSON.
    """
    migrate(dsn)
    registry = noop_registry()
    started = utc_now()
    postgres = _measure(PostgresStore(dsn), "pg", registry)
    memory = _measure(MemoryStore(), "mem", registry)
    return {
        "benchmark": "step_overhead",
        "started_at_utc": started,
        "seed": seed,
        "parameters": {
            "events": EVENTS,
            "max_steps": MAX_STEPS,
            "max_tokens": 1_000_000_000,
            "timer": "time.perf_counter_ns",
            "unit": "microseconds",
        },
        "results": {"postgres": postgres, "memory": memory},
        "environment": environment(dsn),
    }
