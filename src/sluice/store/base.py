"""The event store interface, its value types, and its errors."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from sluice.core.events import ApprovalDecided, Cancelled, Event, Submitted

EXTERNAL_EPOCH = -1
EXTERNAL_KINDS: tuple[type[Event], ...] = (ApprovalDecided, Cancelled)
"""The only event kinds ``append_external`` admits. A worker writes every other kind under
its lease, and ``create_task`` writes the submission."""


@dataclass(frozen=True, slots=True)
class StoredEvent:
    """An event with its position in the task log.

    Attributes:
        seq: 1-based position in the task's log.
        epoch: Lease epoch of the writer; 0 for the submission, -1 for external appends.
        event: The event itself.
    """

    seq: int
    epoch: int
    event: Event


@dataclass(frozen=True, slots=True)
class Lease:
    """A time-limited, fenced claim on a task.

    Attributes:
        task_id: The task the lease covers.
        worker_id: Holder of the lease.
        epoch: Fencing token; grows by one on every grant.
        expires_at: Expiry in epoch milliseconds; the lease is dead once now >= expires_at.
    """

    task_id: str
    worker_id: str
    epoch: int
    expires_at: int


class StoreError(Exception):
    """Base class of event store errors."""


class TaskExists(StoreError):  # noqa: N818
    """A task with this id was already created."""


class TaskNotFound(StoreError):  # noqa: N818
    """No task with this id exists."""


class VersionConflict(StoreError):  # noqa: N818
    """The log moved since the caller read it."""

    def __init__(self, expected: int, actual: int) -> None:
        """Record the version the caller expected and the one found."""
        super().__init__(f"expected version {expected}, task is at version {actual}")
        self.expected = expected
        self.actual = actual


class StaleEpoch(StoreError):  # noqa: N818
    """The writer's lease epoch is no longer the current one."""

    def __init__(self, task_id: str, epoch: int, current: int) -> None:
        """Record the writer's epoch and the current one."""
        super().__init__(f"task {task_id}: epoch {epoch} is stale, current epoch is {current}")
        self.task_id = task_id
        self.epoch = epoch
        self.current = current


class DuplicateEvent(StoreError):  # noqa: N818
    """An event id is already present in the task's log."""

    def __init__(self, event_id: str) -> None:
        """Record the duplicated id."""
        super().__init__(f"event id {event_id!r} already exists")
        self.event_id = event_id


class LeaseLost(StoreError):  # noqa: N818
    """The lease expired or another worker took over."""


class ExternalEventRefused(StoreError):  # noqa: N818
    """``append_external`` was given an event a host may not append; nothing was stored."""

    def __init__(self, kind: str, reason: str) -> None:
        """Record the refused event's kind and why it was refused."""
        super().__init__(f"append_external refused a {kind}: {reason}")
        self.kind = kind
        self.reason = reason


class EventStore(Protocol):
    """Durable, per-task, append-only event logs with fenced leases."""

    def create_task(self, submitted: Submitted) -> None:
        """Store the submission as seq 1, epoch 0. Raises TaskExists on a repeat."""
        ...

    def read(self, task_id: str) -> list[StoredEvent]:
        """Return the whole log in seq order. Raises TaskNotFound."""
        ...

    def append(
        self, task_id: str, events: Sequence[Event], *, expected_version: int, epoch: int
    ) -> int:
        """Append events all-or-nothing and return the new version.

        Checks, in order: the lease epoch (StaleEpoch), the version (VersionConflict),
        event-id uniqueness (DuplicateEvent).
        """
        ...

    def append_external(self, task_id: str, event: Event, *, expected_version: int) -> int:
        """Append one event from outside the worker, with epoch -1 and no lease."""
        ...

    def acquire_lease(
        self, task_id: str, worker_id: str, *, now_ms: int, ttl_ms: int
    ) -> Lease | None:
        """Grant a lease if none is held or the held one expired; otherwise return None."""
        ...

    def renew_lease(self, lease: Lease, *, now_ms: int, ttl_ms: int) -> Lease:
        """Extend a live lease. Raises LeaseLost if the epoch moved or it expired."""
        ...

    def release_lease(self, lease: Lease) -> None:
        """Give the lease up. A lease that was already replaced is left alone."""
        ...

    def lease(self, task_id: str) -> Lease | None:
        """Return the current lease record, if any."""
        ...

    def task_ids(self) -> list[str]:
        """Return all task ids in creation order."""
        ...
