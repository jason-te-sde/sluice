"""A worker that re-sends a dispatched write instead of recording an unknown outcome."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from opentelemetry.trace import Span

from sluice.core.effects import ExecuteAction
from sluice.core.model import ActionState
from sluice.core.state import TaskState
from sluice.testkit.flaws.unchecked import ReuseBlindWorker
from sluice.testkit.sim import Components
from sluice.worker.pump import Worker


class ResendingWorker(Worker):
    """Worker that treats a dispatched action as not yet sent."""

    def _execute(self, effect: ExecuteAction, state: TaskState, span: Span | None) -> bool:
        states = list(state.action_states)
        if effect.index < len(states) and states[effect.index] is ActionState.DISPATCHED:
            states[effect.index] = ActionState.PENDING
            state = replace(state, action_states=tuple(states))
        return super()._execute(effect, state, span)


class UncheckedResendingWorker(ResendingWorker, ReuseBlindWorker):
    """Resending worker that also skips the reuse check."""


def components() -> Components:
    """Return the resending worker without its reuse check.

    With the check, the resend is refused as a grant already used (see ``defended``).
    """
    worker_cls: type[Any] = UncheckedResendingWorker
    return Components(worker_cls=worker_cls)


def defended() -> Components:
    """Return the resending worker with its reuse check."""
    worker_cls: type[Any] = ResendingWorker
    return Components(worker_cls=worker_cls)
