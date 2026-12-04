"""A kernel that rejects a plan without telling the model what happened to its calls."""

from __future__ import annotations

from dataclasses import replace

from sluice.core.config import KernelConfig
from sluice.core.effects import CallModel, Effect
from sluice.core.events import ApprovalDecided, Event
from sluice.core.model import Decision
from sluice.core.state import TaskState
from sluice.core.step import step as real_step
from sluice.testkit.sim import Components, fold_with


def step(state: TaskState, event: Event, cfg: KernelConfig) -> tuple[TaskState, tuple[Effect, ...]]:
    """Apply the real step, then remove the tool messages a rejection appended."""
    new_state, effects = real_step(state, event, cfg)
    if not (isinstance(event, ApprovalDecided) and event.decision is Decision.REJECT):
        return new_state, effects
    if len(new_state.messages) == len(state.messages):
        return new_state, effects
    kept = state.messages
    outstanding = {
        k: replace(e, messages=kept) if isinstance(e, CallModel) else e
        for k, e in new_state.outstanding.items()
    }
    trimmed = tuple(replace(e, messages=kept) if isinstance(e, CallModel) else e for e in effects)
    return replace(new_state, messages=kept, outstanding=outstanding), trimmed


def components() -> Components:
    """Return the real components with the kernel that drops rejection results."""
    return Components(fold_fn=fold_with(step), step_fn=step)
