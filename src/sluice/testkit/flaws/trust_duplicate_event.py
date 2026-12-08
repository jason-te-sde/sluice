"""A worker that takes any event already holding one of its ids for its own."""

from __future__ import annotations

from typing import Any

from sluice.core.events import Event
from sluice.testkit.sim import Components
from sluice.worker.pump import Worker


class TrustingWorker(Worker):
    """Worker that treats a duplicate event id as proof that its own append landed."""

    def _confirm_own(self, task_id: str, event: Event, epoch: int) -> Event:
        """Accept whatever holds the id, as if it were the event just built."""
        return event


def components() -> Components:
    """Return the real components with the trusting worker; it needs ``p_squat_event_id``."""
    worker_cls: type[Any] = TrustingWorker
    return Components(worker_cls=worker_cls)
