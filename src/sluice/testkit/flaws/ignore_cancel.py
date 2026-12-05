"""A kernel whose advance step forgets that the task was cancelled."""

from __future__ import annotations

from dataclasses import replace

from sluice.core.config import KernelConfig
from sluice.core.effects import Effect
from sluice.core.events import ActionCommitted, ApprovalDecided, Event, ReconcileResolved
from sluice.core.state import TaskState
from sluice.core.step import step as real_step
from sluice.testkit.sim import Components, fold_with


def step(state: TaskState, event: Event, cfg: KernelConfig) -> tuple[TaskState, tuple[Effect, ...]]:
    """Run the events that advance a plan as if the task had not been cancelled."""
    if not (
        state.cancelled and isinstance(event, ActionCommitted | ReconcileResolved | ApprovalDecided)
    ):
        return real_step(state, event, cfg)
    reason = state.cancel_reason
    new_state, effects = real_step(replace(state, cancelled=False, cancel_reason=""), event, cfg)
    return replace(new_state, cancelled=True, cancel_reason=reason), effects


def components() -> Components:
    """Return the real components with the cancel-blind kernel."""
    return Components(fold_fn=fold_with(step), step_fn=step)
