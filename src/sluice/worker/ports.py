"""What the worker needs from the outside world."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

from sluice.core.effects import Finish, Notify, RequestApproval

if TYPE_CHECKING:
    from sluice.worker.pump import Worker


class Clock(Protocol):
    """A source of epoch milliseconds."""

    def now_ms(self) -> int:
        """Return the current time in epoch milliseconds."""
        ...


class SystemClock:
    """The wall clock."""

    def now_ms(self) -> int:
        """Return the current time in epoch milliseconds."""
        return time.time_ns() // 1_000_000


class ApprovalSink(Protocol):
    """Delivers approval requests to humans."""

    def request(self, task_id: str, effect: RequestApproval) -> None:
        """Ask for approval. Must be idempotent by ``effect.effect_id``."""
        ...


class NotifySink(Protocol):
    """Delivers notifications and final results to humans."""

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        """Deliver a notification or the task's final status.

        Delivery is at least once: a crash between this call and the ``EffectDone`` that
        acknowledges it delivers the effect again. Make it idempotent by
        ``effect.effect_id``.
        """
        ...


Hook = Callable[[str, "Worker"], None]
"""Called at ``before_dispatch``, ``after_dispatch``, ``after_execute``,
``before_append`` and ``after_append``. Tests use it to crash or to pause a worker."""
