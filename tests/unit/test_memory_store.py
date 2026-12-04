"""Run the shared store contract against MemoryStore, plus memory-only behaviour."""

from __future__ import annotations

from sluice.core.events import Submitted, TimerFired
from sluice.store.base import EventStore, StoredEvent
from sluice.store.memory import MemoryStore
from tests.store_contract import StoreContract


class TestMemoryStore(StoreContract):
    def make_store(self) -> EventStore:
        return MemoryStore()


def test_on_append_hook_sees_new_events() -> None:
    store = MemoryStore()
    seen: list[tuple[str, list[StoredEvent]]] = []
    store.on_append = lambda task_id, events: seen.append((task_id, events))
    store.create_task(Submitted("s", 1, "t1", "go", "m", ()))
    lease = store.acquire_lease("t1", "w", now_ms=0, ttl_ms=10)
    assert lease is not None
    store.append("t1", [TimerFired("a", 2, "x")], expected_version=1, epoch=lease.epoch)
    assert [(t, [e.seq for e in evs]) for t, evs in seen] == [("t1", [1]), ("t1", [2])]
