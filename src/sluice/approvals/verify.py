"""Execution-time check of an approval, independent of the kernel's own state."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from sluice.approvals.records import ApprovalRegistry
from sluice.core.config import KernelConfig
from sluice.core.effects import ExecuteAction
from sluice.core.model import Action

OTHER_REQUEST = "answers request"
"""Words in the refusal of an approval whose record answered another request."""


def _same_action(a: Action, b: Action) -> bool:
    return replace(a, call_id="") == replace(b, call_id="")


def verify_execution(
    *,
    registry: ApprovalRegistry,
    cfg: KernelConfig,
    effect: ExecuteAction,
    now_ms: int,
    authorize: Callable[[str, Action], bool],
) -> str | None:
    """Check that an ExecuteAction is covered by a live, untampered approval.

    The record must answer the request that the decision the kernel accepted answered
    (``effect.request_id``). A decision appended from outside with a rewritten request id
    is accepted by the kernel when the plan is identical, so this is where it stops.

    Args:
        registry: Where approval records live.
        cfg: Kernel configuration, for plan hashing.
        effect: The write about to be performed.
        now_ms: Current wall-clock time in epoch milliseconds.
        authorize: Whether an approver may run the action's tool.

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
    return None
