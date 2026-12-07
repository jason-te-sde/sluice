"""In-memory event store with the same fencing rules as the durable one."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from sluice.core.events import Event, Submitted
from sluice.store.base import (
    EXTERNAL_EPOCH,
    DuplicateEvent,
    Lease,
    LeaseLost,
    StaleEpoch,
    StoredEvent,
    TaskExists,
    TaskNotFound,
    VersionConflict,
    check_external,
)


@dataclass(slots=True)
class _Task:
    events: list[StoredEvent] = field(default_factory=list)
    ids: set[str] = field(default_factory=set)
    epoch: int = 0
    lease: Lease | None = None


class MemoryStore:
    """Thread-safe in-memory EventStore guarded by a single lock.

    Attributes:
        on_append: Optional hook called outside the lock with the newly stored events
            after every successful create_task, append or append_external.
    """

    def __init__(self) -> None:
        """Create an empty store."""
        self._lock = threading.Lock()
        self._tasks: dict[str, _Task] = {}
        self.on_append: Callable[[str, list[StoredEvent]], None] | None = None

    def _notify(self, task_id: str, stored: list[StoredEvent]) -> None:
        hook = self.on_append
        if hook is not None:
            hook(task_id, stored)

    def _task(self, task_id: str) -> _Task:
        task = self._tasks.get(task_id)
        if task is None:
            raise TaskNotFound(f"task {task_id!r} not found")
        return task

    def create_task(self, submitted: Submitted) -> None:
        """Store the submission as seq 1, epoch 0."""
        with self._lock:
            if submitted.task_id in self._tasks:
                raise TaskExists(f"task {submitted.task_id!r} already exists")
            stored = StoredEvent(1, 0, submitted)
            self._tasks[submitted.task_id] = _Task([stored], {submitted.event_id})
        self._notify(submitted.task_id, [stored])

    def read(self, task_id: str) -> list[StoredEvent]:
        """Return a copy of the task's log."""
        with self._lock:
            return list(self._task(task_id).events)

    def _write(
        self,
        task_id: str,
        events: Sequence[Event],
        expected_version: int,
        epoch: int,
        *,
        fenced: bool,
    ) -> list[StoredEvent]:
        with self._lock:
            task = self._task(task_id)
            if fenced and (task.lease is None or task.lease.epoch != epoch):
                raise StaleEpoch(task_id, epoch, task.epoch)
            version = len(task.events)
            if expected_version != version:
                raise VersionConflict(expected_version, version)
            seen = set(task.ids)
            for event in events:
                if event.event_id in seen:
                    raise DuplicateEvent(event.event_id)
                seen.add(event.event_id)
            stored = [StoredEvent(version + i + 1, epoch, event) for i, event in enumerate(events)]
            task.events.extend(stored)
            task.ids = seen
            return stored

    def append(
        self, task_id: str, events: Sequence[Event], *, expected_version: int, epoch: int
    ) -> int:
        """Append events atomically, fenced by the lease epoch."""
        stored = self._write(task_id, events, expected_version, epoch, fenced=True)
        if stored:
            self._notify(task_id, stored)
        return expected_version + len(stored)

    def append_external(self, task_id: str, event: Event, *, expected_version: int) -> int:
        """Append one event with epoch -1; no lease is needed. See ``check_external``."""
        check_external(event)
        stored = self._write(task_id, [event], expected_version, EXTERNAL_EPOCH, fenced=False)
        self._notify(task_id, stored)
        return expected_version + 1

    def acquire_lease(
        self, task_id: str, worker_id: str, *, now_ms: int, ttl_ms: int
    ) -> Lease | None:
        """Grant a lease when none is held or the held one has expired."""
        with self._lock:
            task = self._task(task_id)
            if task.lease is not None and task.lease.expires_at > now_ms:
                return None
            task.epoch += 1
            task.lease = Lease(task_id, worker_id, task.epoch, now_ms + ttl_ms)
            return task.lease

    def renew_lease(self, lease: Lease, *, now_ms: int, ttl_ms: int) -> Lease:
        """Extend a live lease, or raise LeaseLost."""
        with self._lock:
            task = self._task(lease.task_id)
            held = task.lease
            if held is None or held.epoch != lease.epoch or held.expires_at <= now_ms:
                raise LeaseLost(f"task {lease.task_id}: lease epoch {lease.epoch} is gone")
            task.lease = Lease(lease.task_id, held.worker_id, held.epoch, now_ms + ttl_ms)
            return task.lease

    def release_lease(self, lease: Lease) -> None:
        """Drop the lease if it is still the current one."""
        with self._lock:
            task = self._task(lease.task_id)
            if task.lease is not None and task.lease.epoch == lease.epoch:
                task.lease = None

    def lease(self, task_id: str) -> Lease | None:
        """Return the current lease record."""
        with self._lock:
            return self._task(task_id).lease

    def task_ids(self) -> list[str]:
        """Return task ids in creation order."""
        with self._lock:
            return list(self._tasks)
