"""Record a human decision on a plan and append it to the task log."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

from sluice.approvals.records import ApprovalRecord, ApprovalRegistry
from sluice.core.canon import canonical_json
from sluice.core.config import KernelConfig
from sluice.core.effects import RequestApproval
from sluice.core.events import ApprovalDecided
from sluice.core.model import Action, Decision, TaskStatus
from sluice.core.step import fold
from sluice.store.base import EventStore, VersionConflict, check_external

MAX_ATTEMPTS = 5


class ApprovalMismatch(Exception):  # noqa: N818
    """The decision does not refer to the plan the task is waiting on."""


def decide(
    *,
    store: EventStore,
    registry: ApprovalRegistry,
    cfg: KernelConfig,
    task_id: str,
    plan_hash: str,
    approver: str,
    decision: Decision,
    now_ms: int,
    ttl_ms: int = 900_000,
    reason: str = "",
    modified: Sequence[Action] | None = None,
    event_id: str | None = None,
) -> ApprovalDecided:
    """Approve or reject the plan a task is waiting on.

    Args:
        store: Event store holding the task.
        registry: Where the approval record is kept for execution-time checks.
        cfg: Kernel configuration, for folding and plan hashing.
        task_id: The task to decide on.
        plan_hash: Hash of the plan the human saw.
        approver: Who decided.
        decision: Approve or reject.
        now_ms: Current time in epoch milliseconds.
        ttl_ms: How long an approval stays valid.
        reason: Free-text reason.
        modified: An edited plan that replaces the proposed one when approving.
        event_id: Idempotency id of the event; derived from the approval by default.

    Returns:
        The appended ApprovalDecided event.

    Raises:
        ApprovalMismatch: If the task is not awaiting approval, has no outstanding request, or the
            hash is not current.
        ExternalEventRefused: If the decision has a field of the wrong type or does not
            survive the codec (see ``check_external``); no approval record is stored then.
    """
    for attempt in range(MAX_ATTEMPTS):
        stored = store.read(task_id)
        state = fold(task_id, [se.event for se in stored], cfg)
        if state.status is not TaskStatus.AWAITING_APPROVAL or plan_hash != state.plan_hash:
            raise ApprovalMismatch(
                f"task {task_id} is {state.status} with plan hash {state.plan_hash}; "
                f"decision was for plan hash {plan_hash}"
            )
        asked = [k for k, e in state.outstanding.items() if isinstance(e, RequestApproval)]
        if not asked:
            raise ApprovalMismatch(f"task {task_id} has no outstanding approval request")
        request_id = asked[0]
        bound = cfg.plan_hasher(cfg.binding_key, modified) if modified is not None else plan_hash
        approval_id = (
            "apr_"
            + hashlib.sha256(
                canonical_json([task_id, request_id, bound, approver, now_ms])
            ).hexdigest()[:24]
        )
        event = ApprovalDecided(
            event_id=event_id or f"{approval_id}:{decision}",
            at=now_ms,
            plan_hash=plan_hash,
            request_id=request_id,
            decision=decision,
            approval_id=approval_id,
            approver=approver,
            expires_at=now_ms + ttl_ms,
            reason=reason,
            modified=None if modified is None else tuple(modified),
        )
        # Refuse before the record exists: a record left behind by a refused decision would
        # stay live for the open request.
        check_external(event)
        if decision is Decision.APPROVE:
            registry.put(
                ApprovalRecord(
                    approval_id=approval_id,
                    task_id=task_id,
                    request_id=request_id,
                    plan_hash=bound,
                    approver=approver,
                    decided_at=now_ms,
                    expires_at=now_ms + ttl_ms,
                    plan=tuple(modified) if modified is not None else state.plan,
                )
            )
        try:
            store.append_external(task_id, event, expected_version=state.version)
        except VersionConflict:
            if attempt == MAX_ATTEMPTS - 1:
                raise
            continue
        return event
    raise AssertionError("unreachable")  # pragma: no cover
