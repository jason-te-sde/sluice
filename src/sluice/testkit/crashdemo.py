"""A worker process for crash-recovery demos, killable anywhere.

The task makes three writes, two field sets and a creation, and approves its own plan.

Run as ``python -m sluice.testkit.crashdemo --dsn DSN --task T --seed S [--fault-rate R]``.
It exits once the task is DONE. Run it again after a kill and it resumes the same task.

The benchmarks use three more options. ``--reads N`` puts N read-tool steps before the
writes, to build long logs. ``--pace-ms`` sets the sleep before each append. ``--timing``
prints the lease and first-append times of this process as one line.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
from collections.abc import Sequence
from functools import partial

from sluice.approvals.decide import ApprovalMismatch, decide
from sluice.core.config import KernelConfig
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.events import Event, ModelReplied, Submitted
from sluice.core.model import Decision, TaskStatus, ToolCall
from sluice.core.state import TaskState
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.store.base import Lease, TaskExists
from sluice.store.postgres import PostgresApprovals, PostgresStore, migrate
from sluice.testkit.pgexternal import PgExternal
from sluice.tools import ToolRegistry
from sluice.worker.ports import SystemClock
from sluice.worker.pump import Worker

LEASE_TTL_MS = 1_500
EXECUTE_TIMEOUT_MS = 200
EFFECT_LATENCY_MS = 20
POLL_S = 0.05
_KEY = b"crashdemo-binding-key"


def demo_config(reads: int = 0) -> KernelConfig:
    """Return the kernel configuration the demo runs with.

    Args:
        reads: Number of read steps scripted before the writes; each uses one model call.
    """
    return KernelConfig(
        binding_key=_KEY, max_steps=32 + reads, execute_timeout_ms=EXECUTE_TIMEOUT_MS
    )


def _replies(task_id: str, reads: int = 0) -> list[ModelReply]:
    read_steps = [
        ModelReply("", (ToolCall(f"r{i}", "get_object", {"ref": f"{task_id}/a"}),), 10, 5)
        for i in range(reads)
    ]
    calls = (
        ToolCall("c1", "set_field", {"ref": f"{task_id}/a", "field": "status", "value": "1"}),
        ToolCall("c2", "set_field", {"ref": f"{task_id}/b", "field": "status", "value": "1"}),
        # A creation has no compare-and-set, so a wrong second execute shows as a second commit.
        ToolCall("c3", "create_object", {"parent": f"{task_id}/root", "title": "created"}),
    )
    return [
        *read_steps,
        ModelReply("", calls, 10, 5),
        ModelReply("all three writes done", (), 10, 5),
    ]


def _pace(pace_ms: int, point: str, worker: Worker) -> None:
    """Make every effect take a little while so a kill lands between any two steps."""
    if point == "before_append" and pace_ms:
        time.sleep(pace_ms / 1000)


class _TimedStore(PostgresStore):
    """A store that prints when its lease was granted and when its first append returned."""

    def __init__(self, dsn: str) -> None:
        super().__init__(dsn)
        self._acquired_ns: int | None = None
        self._reported = False

    def acquire_lease(
        self, task_id: str, worker_id: str, *, now_ms: int, ttl_ms: int
    ) -> Lease | None:
        """Grant the lease and remember when that returned."""
        lease = super().acquire_lease(task_id, worker_id, now_ms=now_ms, ttl_ms=ttl_ms)
        if lease is not None and self._acquired_ns is None:
            self._acquired_ns = time.time_ns()
        return lease

    def append(
        self, task_id: str, events: Sequence[Event], *, expected_version: int, epoch: int
    ) -> int:
        """Append, and on the first success print the timing line."""
        version = super().append(task_id, events, expected_version=expected_version, epoch=epoch)
        if not self._reported and self._acquired_ns is not None:
            self._reported = True
            line = {"acquired_ns": self._acquired_ns, "first_append_ns": time.time_ns()}
            print("timing " + json.dumps(line), flush=True)  # noqa: T201
        return version


class _NoApprovalSink:
    def request(self, task_id: str, effect: RequestApproval) -> None:
        """Do nothing: the demo approves its own plans."""


class _NoNotifySink:
    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        """Do nothing."""


def build_registry(
    dsn: str,
    *,
    seed: int = 0,
    timeout_before_rate: float = 0.0,
    timeout_after_rate: float = 0.0,
    setup: bool = True,
) -> ToolRegistry:
    """Return a registry holding the target's tools, creating its tables first if ``setup``."""
    target = PgExternal(
        dsn,
        seed=seed,
        timeout_before_rate=timeout_before_rate,
        timeout_after_rate=timeout_after_rate,
        latency_ms=EFFECT_LATENCY_MS,
    )
    if setup:
        target.setup()
    registry = ToolRegistry()
    for obj in target.tools():
        registry.register(obj)
    return registry


def submit_task(store: PostgresStore, registry: ToolRegistry, task_id: str) -> None:
    """Create the demo task, unless it already exists."""
    with contextlib.suppress(TaskExists):
        store.create_task(
            Submitted(
                f"{task_id}:submitted",
                SystemClock().now_ms(),
                task_id,
                "apply three writes",
                "demo",
                registry.specs(),
            )
        )


def make_worker(
    store: PostgresStore,
    registry: ToolRegistry,
    task_id: str,
    *,
    reads: int = 0,
    pace_ms: int = EFFECT_LATENCY_MS,
) -> Worker:
    """Build a worker that resumes the demo task from the replies not yet consumed."""
    consumed = sum(isinstance(se.event, ModelReplied) for se in store.read(task_id))
    return Worker(
        worker_id=f"demo-{os.getpid()}",
        store=store,
        cfg=demo_config(reads),
        model=ScriptedModel(_replies(task_id, reads)[consumed:]),
        tools=registry,
        approvals=PostgresApprovals(store.dsn),
        authorize=lambda approver, action: True,
        approval_sink=_NoApprovalSink(),
        notify_sink=_NoNotifySink(),
        clock=SystemClock(),
        lease_ttl_ms=LEASE_TTL_MS,
        hook=partial(_pace, pace_ms),
    )


def run_demo(
    dsn: str,
    task_id: str,
    *,
    seed: int,
    fault_rate: float = 0.0,
    timeout_before_rate: float | None = None,
    timeout_after_rate: float | None = None,
    reads: int = 0,
    pace_ms: int = EFFECT_LATENCY_MS,
    timing: bool = False,
    deadline_s: float = 120.0,
) -> TaskState:
    """Drive the task to a terminal state, auto-approving each plan.

    Args:
        dsn: Postgres connection string.
        task_id: The task to create or resume.
        seed: Seed of the target's fault generator.
        fault_rate: Chance of a timeout fault per write, split before and after the commit.
        timeout_before_rate: Chance of a timeout before the commit; overrides the split.
        timeout_after_rate: Chance of a timeout after the commit; overrides the split.
        reads: Read steps scripted before the writes.
        pace_ms: Sleep before every append.
        timing: Print this process's lease and first-append times.
        deadline_s: Give up after this long.

    Returns:
        The final task state.
    """
    migrate(dsn)
    registry = build_registry(
        dsn,
        seed=seed,
        timeout_before_rate=fault_rate / 2 if timeout_before_rate is None else timeout_before_rate,
        timeout_after_rate=fault_rate / 2 if timeout_after_rate is None else timeout_after_rate,
    )
    store = _TimedStore(dsn) if timing else PostgresStore(dsn)
    approvals = PostgresApprovals(dsn)
    cfg = demo_config(reads)
    clock = SystemClock()
    submit_task(store, registry, task_id)
    print("ready", flush=True)  # noqa: T201
    deadline = time.monotonic() + deadline_s
    state = TaskState.initial(task_id)
    while time.monotonic() < deadline:
        worker = make_worker(store, registry, task_id, reads=reads, pace_ms=pace_ms)
        state = worker.run(task_id)
        if state.status is TaskStatus.DONE:
            return state
        if state.status is TaskStatus.AWAITING_APPROVAL and state.plan_hash is not None:
            with contextlib.suppress(ApprovalMismatch):
                decide(
                    store=store,
                    registry=approvals,
                    cfg=cfg,
                    task_id=task_id,
                    plan_hash=state.plan_hash,
                    approver="crashdemo",
                    decision=Decision.APPROVE,
                    now_ms=clock.now_ms(),
                )
        else:
            time.sleep(POLL_S)
    return state


def main(argv: Sequence[str] | None = None) -> int:
    """Run the demo from the command line."""
    parser = argparse.ArgumentParser(prog="sluice.testkit.crashdemo")
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--task", required=True)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--fault-rate", type=float, default=0.0)
    parser.add_argument("--timeout-before", type=float, default=None)
    parser.add_argument("--timeout-after", type=float, default=None)
    parser.add_argument("--reads", type=int, default=0)
    parser.add_argument("--pace-ms", type=int, default=EFFECT_LATENCY_MS)
    parser.add_argument("--timing", action="store_true")
    args = parser.parse_args(argv)
    state = run_demo(
        args.dsn,
        args.task,
        seed=args.seed,
        fault_rate=args.fault_rate,
        timeout_before_rate=args.timeout_before,
        timeout_after_rate=args.timeout_after,
        reads=args.reads,
        pace_ms=args.pace_ms,
        timing=args.timing,
    )
    print("done" if state.status is TaskStatus.DONE else f"stopped: {state.status}", flush=True)  # noqa: T201
    return 0 if state.status is TaskStatus.DONE else 1


if __name__ == "__main__":
    sys.exit(main())
