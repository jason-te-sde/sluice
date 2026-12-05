"""A store that does not fence: appends ignore the epoch and every renewal succeeds."""

from __future__ import annotations

from collections.abc import Sequence

from sluice.core.events import Event
from sluice.store.base import Lease, LeaseLost
from sluice.store.memory import MemoryStore
from sluice.testkit.sim import Components


class UnfencedStore(MemoryStore):
    """MemoryStore without epoch fencing."""

    def append(
        self, task_id: str, events: Sequence[Event], *, expected_version: int, epoch: int
    ) -> int:
        """Append without checking that the writer still holds the lease."""
        stored = self._write(task_id, events, expected_version, epoch, fenced=False)
        if stored:
            self._notify(task_id, stored)
        return expected_version + len(stored)

    def renew_lease(self, lease: Lease, *, now_ms: int, ttl_ms: int) -> Lease:
        """Renew when possible, and pretend to when the lease is gone."""
        try:
            return super().renew_lease(lease, now_ms=now_ms, ttl_ms=ttl_ms)
        except LeaseLost:
            return Lease(lease.task_id, lease.worker_id, lease.epoch, now_ms + ttl_ms)


def components() -> Components:
    """Return the real components with the unfenced store."""
    return Components(store_factory=UnfencedStore)
