"""Approval records and the registry that holds them."""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from typing import Protocol

from sluice.core.model import Action


@dataclass(frozen=True, slots=True)
class ApprovalRecord:
    """What a human approved, kept outside the event log for execution-time checks.

    Attributes:
        approval_id: Identifier derived from the task, request, bound hash, approver and time.
        task_id: The task the approval belongs to.
        request_id: Effect id of the approval request the decision answered.
        plan_hash: Hash of the approved plan: the proposal's plan, or the approver's
            edited plan when the decision modified it. ``ApprovalDecided.plan_hash`` is
            instead the hash of the proposal the decision answers.
        approver: Who approved.
        decided_at: Decision time in epoch milliseconds.
        expires_at: Expiry in epoch milliseconds.
        plan: The approved actions, in order.
        revoked: Whether the approval was withdrawn.
    """

    approval_id: str
    task_id: str
    request_id: str
    plan_hash: str
    approver: str
    decided_at: int
    expires_at: int
    plan: tuple[Action, ...]
    revoked: bool = False


class ApprovalRegistry(Protocol):
    """Storage for approval records."""

    def put(self, record: ApprovalRecord) -> None:
        """Store or replace a record."""
        ...

    def get(self, approval_id: str) -> ApprovalRecord | None:
        """Return a record, or None if unknown."""
        ...

    def revoke(self, approval_id: str) -> None:
        """Mark a record revoked. Unknown ids are ignored."""
        ...


class MemoryApprovals:
    """Thread-safe in-memory ApprovalRegistry."""

    def __init__(self) -> None:
        """Create an empty registry."""
        self._lock = threading.Lock()
        self._records: dict[str, ApprovalRecord] = {}

    def put(self, record: ApprovalRecord) -> None:
        """Store or replace a record."""
        with self._lock:
            self._records[record.approval_id] = record

    def get(self, approval_id: str) -> ApprovalRecord | None:
        """Return a record, or None if unknown."""
        with self._lock:
            return self._records.get(approval_id)

    def revoke(self, approval_id: str) -> None:
        """Mark a record revoked. Unknown ids are ignored."""
        with self._lock:
            record = self._records.get(approval_id)
            if record is not None:
                self._records[approval_id] = replace(record, revoked=True)
