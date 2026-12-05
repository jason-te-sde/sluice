"""A kernel that accepts an approval decision whichever request it answers."""

from __future__ import annotations

from dataclasses import replace

from sluice.core.config import KernelConfig
from sluice.core.effects import Effect, RequestApproval
from sluice.core.events import ApprovalDecided, Event
from sluice.core.state import TaskState
from sluice.core.step import step as real_step
from sluice.testkit.sim import Components, fold_with


def rebind_to_outstanding_request(state: TaskState, event: Event) -> Event:
    """Make a decision look as if it answered the request the task is waiting on."""
    if not isinstance(event, ApprovalDecided):
        return event
    asked = [k for k, e in state.outstanding.items() if isinstance(e, RequestApproval)]
    return replace(event, request_id=asked[0]) if asked else event


def step(state: TaskState, event: Event, cfg: KernelConfig) -> tuple[TaskState, tuple[Effect, ...]]:
    """Apply the real step to a decision that skipped the request check."""
    return real_step(state, rebind_to_outstanding_request(state, event), cfg)


def components() -> Components:
    """Return the real components with the request check removed from the kernel."""
    return Components(fold_fn=fold_with(step), step_fn=step)
