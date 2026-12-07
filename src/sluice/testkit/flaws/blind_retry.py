"""A kernel that retries an unknown outcome at once instead of reconciling it."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from sluice.core.config import KernelConfig
from sluice.core.effects import Effect, ExecuteAction, Reconcile
from sluice.core.events import ActionOutcomeUnknown, Event
from sluice.core.model import ActionState
from sluice.core.state import TaskState
from sluice.core.step import step as real_step
from sluice.testkit.flaws.unchecked import ReuseBlindWorker
from sluice.testkit.sim import Components, fold_with


def step(state: TaskState, event: Event, cfg: KernelConfig) -> tuple[TaskState, tuple[Effect, ...]]:
    """Apply the real step, then turn the reconcile it asked for into a plain re-execute."""
    new_state, effects = real_step(state, event, cfg)
    if not isinstance(event, ActionOutcomeUnknown):
        return new_state, effects
    swapped: list[Effect] = []
    outstanding = dict(new_state.outstanding)
    states = list(new_state.action_states)
    for effect in effects:
        if (
            isinstance(effect, Reconcile)
            and new_state.plan_hash
            and new_state.approval_id
            and new_state.approval_request_id
        ):
            retry = ExecuteAction(
                effect.effect_id,
                effect.key,
                effect.index,
                effect.action,
                new_state.plan_hash,
                new_state.approval_id,
                new_state.approval_request_id,
            )
            outstanding[effect.effect_id] = retry
            states[effect.index] = ActionState.PENDING
            swapped.append(retry)
        else:
            swapped.append(effect)
    return replace(new_state, outstanding=outstanding, action_states=tuple(states)), tuple(swapped)


def components() -> Components:
    """Return the blind-retry kernel with a worker that skips its reuse check.

    The real worker refuses to dispatch a key again before a reconcile found it absent,
    which stops this kernel on its own (see ``defended``).
    """
    worker_cls: type[Any] = ReuseBlindWorker
    return Components(fold_fn=fold_with(step), step_fn=step, worker_cls=worker_cls)


def defended() -> Components:
    """Return the blind-retry kernel with the real worker."""
    return Components(fold_fn=fold_with(step), step_fn=step)
