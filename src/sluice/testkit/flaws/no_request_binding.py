"""A kernel that accepts an approval decision whichever request it answers."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from sluice.core.config import KernelConfig
from sluice.core.effects import Effect, RequestApproval
from sluice.core.events import ApprovalDecided, Event
from sluice.core.state import TaskState
from sluice.core.step import step as real_step
from sluice.testkit.flaws.unchecked import RequestBlindWorker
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
    """Return the request-blind kernel with a worker that also skips the record's request.

    The real worker refuses a record that answered another request, which stops this
    kernel on its own (see ``defended``); this flaw removes both checks.
    """
    worker_cls: type[Any] = RequestBlindWorker
    return Components(fold_fn=fold_with(step), step_fn=step, worker_cls=worker_cls)


def defended() -> Components:
    """Return the request-blind kernel with the real worker."""
    return Components(fold_fn=fold_with(step), step_fn=step)
