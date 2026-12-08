"""The event store interface, its value types, and its errors."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from sluice.core.canon import storable_text
from sluice.core.codec import decode_event, encode_event
from sluice.core.events import ApprovalDecided, Cancelled, Event, Submitted
from sluice.core.model import Action, Decision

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


def check_external(event: Event) -> None:
    """Refuse an event that a host may not append, before it reaches the log.

    A host may append only the kinds in ``EXTERNAL_KINDS``. Their fields must have the
    declared types (a bool is not an int, and ``decision`` must be a ``Decision``), and the
    event must come back unchanged from the event codec. An event appended from outside is
    untrusted: one of a worker's kinds could pose as a dispatch, an outcome or a reconcile
    result, and a field of the wrong type would break every later fold of the log.

    Args:
        event: The event a host wants to append.

    Raises:
        ExternalEventRefused: The kind is not external, a field has the wrong type, or the
            event does not survive the codec.
    """
    kind = type(event).__name__
    match event:
        case ApprovalDecided():
            problem = _decision_problem(event)
        case Cancelled():
            problem = _scalar_problem(event, strs=("event_id", "reason"), ints=("at",))
        case _:
            raise ExternalEventRefused(
                kind,
                "only a worker writes this kind; a host may append ApprovalDecided or Cancelled",
            )
    if problem is None:
        problem = _codec_problem(event)
    if problem is not None:
        raise ExternalEventRefused(kind, problem)


def _wrong(name: str, value: object, expected: str) -> str:
    return f"{name} must be {expected}, got {type(value).__name__}"


def _scalar_problem(
    owner: object, *, strs: tuple[str, ...] = (), ints: tuple[str, ...] = (), prefix: str = ""
) -> str | None:
    for name in strs:
        value = getattr(owner, name)
        if not isinstance(value, str):
            return _wrong(prefix + name, value, "str")
    for name in ints:
        value = getattr(owner, name)
        if not isinstance(value, int) or isinstance(value, bool):
            return _wrong(prefix + name, value, "int")
    return None


def _action_problem(action: object, prefix: str) -> str | None:
    if not isinstance(action, Action):
        return _wrong(prefix.rstrip("."), action, "Action")
    problem = _scalar_problem(action, strs=("call_id", "tool"), prefix=prefix)
    if problem is not None:
        return problem
    if not isinstance(action.args, dict):
        return _wrong(prefix + "args", action.args, "dict")
    for name in ("target_ref", "target_version"):
        value = getattr(action, name)
        if value is not None and not isinstance(value, str):
            return _wrong(prefix + name, value, "str or None")
    return None


def _decision_problem(event: ApprovalDecided) -> str | None:
    problem = _scalar_problem(
        event,
        strs=("event_id", "plan_hash", "request_id", "approval_id", "approver", "reason"),
        ints=("at", "expires_at"),
    )
    if problem is not None:
        return problem
    if not isinstance(event.decision, Decision):
        return _wrong("decision", event.decision, "Decision")
    if event.modified is None:
        return None
    if not isinstance(event.modified, tuple):
        return _wrong("modified", event.modified, "a tuple of Action or None")
    for i, action in enumerate(event.modified):
        problem = _action_problem(action, f"modified[{i}].")
        if problem is not None:
            return problem
    return None


def _codec_problem(event: Event) -> str | None:
    try:
        same = decode_event(encode_event(event)) == event
    # RecursionError: nesting too deep for the encoder (or for the comparison).
    except (ValueError, TypeError, RecursionError) as exc:
        return f"it does not survive the event codec: {storable_text(str(exc))}"
    return None if same else "it changes when encoded and decoded"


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
        """Append one event from outside the worker, with epoch -1 and no lease.

        Only ``EXTERNAL_KINDS`` are admitted, with checked field types (see
        ``check_external``); anything else raises ExternalEventRefused before any other check.
        """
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
