"""Execution-time check of an approval, independent of the kernel's own state."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace

from sluice.approvals.records import ApprovalRegistry
from sluice.core.config import KernelConfig
from sluice.core.effects import ExecuteAction
from sluice.core.events import ActionCommitted, ActionDispatched, ReconcileResolved
from sluice.core.model import Action, Outcome
from sluice.store.base import StoredEvent

OTHER_REQUEST = "answers request"
"""Words in the refusal of an approval whose record answered another request."""
REUSED = "already used"
"""Words that start the refusal of an approval grant that was already used."""


def _same_action(a: Action, b: Action) -> bool:
    return replace(a, call_id="") == replace(b, call_id="")


def verify_execution(
    *,
    registry: ApprovalRegistry,
    cfg: KernelConfig,
    effect: ExecuteAction,
    now_ms: int,
    authorize: Callable[[str, Action], bool],
    history: Sequence[StoredEvent],
) -> str | None:
    """Check that an ExecuteAction is covered by a live, untampered, unused approval.

    The record must answer the request that the decision the kernel accepted answered
    (``effect.request_id``). A decision appended from outside with a rewritten request id
    is accepted by the kernel when the plan is identical, so this is where it stops.

    Each grant, an approval and an index into its plan, is used once. From ``history``:
    the key must never have committed; no marker may show the grant used under another
    key; and if the key was dispatched before, a reconcile written by a worker (at a lease
    epoch, not from outside) must have found it absent after its last marker. Markers count
    whoever wrote them, since a marker can only make the check stricter.

    Args:
        registry: Where approval records live.
        cfg: Kernel configuration, for plan hashing.
        effect: The write about to be performed.
        now_ms: Current wall-clock time in epoch milliseconds.
        authorize: Whether an approver may run the action's tool.
        history: The task's log as read before the dispatch marker for this call.

    Returns:
        None if execution is allowed, otherwise the reason it is refused.
    """
    record = registry.get(effect.approval_id)
    if record is None:
        return f"no approval record {effect.approval_id}"
    if record.revoked:
        return "revoked"
    if now_ms > record.expires_at:
        return f"expired at {record.expires_at}, now {now_ms}"
    if record.request_id != effect.request_id:
        return (
            f"approval {record.approval_id} {OTHER_REQUEST} {record.request_id}, "
            f"not {effect.request_id}"
        )
    if (
        record.plan_hash != effect.plan_hash
        or cfg.plan_hasher(cfg.binding_key, record.plan) != record.plan_hash
        or effect.index >= len(record.plan)
        or not _same_action(record.plan[effect.index], effect.action)
    ):
        return "hash mismatch"
    if not authorize(record.approver, effect.action):
        return f"approver {record.approver} may not run {effect.action.tool}"
    return _reuse_error(history, effect)


def _reuse_error(history: Sequence[StoredEvent], effect: ExecuteAction) -> str | None:
    key = effect.key
    dispatched = absent_since = False
    for se in history:
        event = se.event
        if isinstance(event, ActionCommitted) and event.key == key:
            return f"{REUSED}: key {key[:12]} committed"
        if isinstance(event, ReconcileResolved) and event.key == key:
            if event.outcome is Outcome.COMMITTED:
                return f"{REUSED}: key {key[:12]} committed"
            # Epoch 0 is the submission and -1 an external append; workers write at 1 and up.
            if event.outcome is Outcome.ABSENT and se.epoch > 0:
                absent_since = True
        elif isinstance(event, ActionDispatched):
            if event.key == key:
                dispatched, absent_since = True, False
            elif (event.approval_id, event.index) == (effect.approval_id, effect.index):
                return (
                    f"{REUSED}: approval {effect.approval_id} ran action {effect.index} "
                    f"under key {event.key[:12]}"
                )
    if dispatched and not absent_since:
        return f"{REUSED}: key {key[:12]} was dispatched and not found absent since"
    return None
