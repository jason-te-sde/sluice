"""A worker process for crash-recovery demos, killable anywhere.

The task makes three writes, two field sets and a creation, and approves its own plan.

Run as ``python -m sluice.testkit.crashdemo --dsn DSN --task T --seed S [--fault-rate R]``.
It exits once the task is DONE. Run it again after a kill and it resumes the same task.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import time
from collections.abc import Sequence

from sluice.approvals.decide import ApprovalMismatch, decide
from sluice.core.config import KernelConfig
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.events import ModelReplied, Submitted
from sluice.core.model import Decision, TaskStatus, ToolCall
from sluice.core.state import TaskState
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.store.base import TaskExists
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


def demo_config() -> KernelConfig:
    """Return the kernel configuration the demo runs with."""
    return KernelConfig(binding_key=_KEY, execute_timeout_ms=EXECUTE_TIMEOUT_MS)


def _replies(task_id: str) -> list[ModelReply]:
    calls = (
        ToolCall("c1", "set_field", {"ref": f"{task_id}/a", "field": "status", "value": "1"}),
        ToolCall("c2", "set_field", {"ref": f"{task_id}/b", "field": "status", "value": "1"}),
        # A creation has no compare-and-set, so a wrong second execute shows as a second commit.
        ToolCall("c3", "create_object", {"parent": f"{task_id}/root", "title": "created"}),
    )
    return [ModelReply("", calls, 10, 5), ModelReply("all three writes done", (), 10, 5)]


def _pace(point: str, worker: Worker) -> None:
    """Make every effect take a little while so a kill lands between any two steps."""
    if point == "before_append":
        time.sleep(EFFECT_LATENCY_MS / 1000)


class _NoApprovalSink:
    def request(self, task_id: str, effect: RequestApproval) -> None:
        """Do nothing: the demo approves its own plans."""


class _NoNotifySink:
    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        """Do nothing."""


def run_demo(
    dsn: str,
    task_id: str,
    *,
    seed: int,
    fault_rate: float = 0.0,
    deadline_s: float = 120.0,
) -> TaskState:
    """Drive the task to a terminal state, auto-approving each plan.

    Args:
        dsn: Postgres connection string.
        task_id: The task to create or resume.
        seed: Seed of the target's fault generator.
        fault_rate: Chance of a timeout fault per write, split before and after the commit.
        deadline_s: Give up after this long.

    Returns:
        The final task state.
    """
    migrate(dsn)
    target = PgExternal(
        dsn,
        seed=seed,
        timeout_before_rate=fault_rate / 2,
        timeout_after_rate=fault_rate / 2,
        latency_ms=EFFECT_LATENCY_MS,
    )
    target.setup()
    registry = ToolRegistry()
    for obj in target.tools():
        registry.register(obj)
    store = PostgresStore(dsn)
    approvals = PostgresApprovals(dsn)
    cfg = demo_config()
    clock = SystemClock()
    with contextlib.suppress(TaskExists):
        store.create_task(
            Submitted(
                f"{task_id}:submitted",
                clock.now_ms(),
                task_id,
                "apply three writes",
                "demo",
                registry.specs(),
            )
        )
    print("ready", flush=True)  # noqa: T201
    deadline = time.monotonic() + deadline_s
    state = TaskState.initial(task_id)
    while time.monotonic() < deadline:
        consumed = sum(isinstance(se.event, ModelReplied) for se in store.read(task_id))
        worker = Worker(
            worker_id=f"demo-{os.getpid()}",
            store=store,
            cfg=cfg,
            model=ScriptedModel(_replies(task_id)[consumed:]),
            tools=registry,
            approvals=approvals,
            authorize=lambda approver, action: True,
            approval_sink=_NoApprovalSink(),
            notify_sink=_NoNotifySink(),
            clock=clock,
            lease_ttl_ms=LEASE_TTL_MS,
            hook=_pace,
        )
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
    args = parser.parse_args(argv)
    state = run_demo(args.dsn, args.task, seed=args.seed, fault_rate=args.fault_rate)
    print("done" if state.status is TaskStatus.DONE else f"stopped: {state.status}", flush=True)  # noqa: T201
    return 0 if state.status is TaskStatus.DONE else 1


if __name__ == "__main__":
    sys.exit(main())
