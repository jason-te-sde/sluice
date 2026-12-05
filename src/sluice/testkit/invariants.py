"""Invariants R1-R8, checked over a task's log, the target's commits and the emitted effects.

The checker is independent of the components under test: R2 always recomputes plan
hashes with the true ``canon.plan_hash`` and takes expiry from the approver's own
record, R4 replays the stored log through the event codec, and R1 and R7 identify an
action by its model call id as well as by the idempotency key the kernel derived.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from sluice.approvals.records import ApprovalRegistry
from sluice.core.canon import idempotency_key, plan_hash
from sluice.core.codec import decode_event, encode_event
from sluice.core.config import KernelConfig
from sluice.core.effects import CallModel, Effect, ExecuteAction, RequestApproval
from sluice.core.events import (
    ActionDispatched,
    ActionOutcomeUnknown,
    ActionsPrepared,
    Cancelled,
    Event,
    ReconcileResolved,
)
from sluice.core.model import Action, Decision, Message, Outcome
from sluice.core.state import TaskState
from sluice.core.step import fold
from sluice.store.base import StoredEvent
from sluice.testkit.mockext import Commit

type Code = Literal["R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8"]
type FoldFn = Callable[[str, Iterable[Event], KernelConfig], TaskState]


@dataclass(frozen=True, slots=True)
class Violation:
    """A broken invariant.

    Attributes:
        code: Which invariant.
        detail: What was found.
        seq: Log position (or state version) at which it was found.
    """

    code: Code
    detail: str
    seq: int


@dataclass(frozen=True, slots=True)
class ApproverDecision:
    """A decision the simulated approver made.

    Attributes:
        approval_id: Identifier of the approval the decision created.
        request_id: Effect id of the approval request the decision answered.
        plan_hash: Hash of the plan the decision was addressed to.
        plan: The plan the approver approved or rejected; for an edited
            approval, the edited plan.
        decision: Approve or reject.
        expires_at: When the approver meant the approval to lapse, in epoch milliseconds.
    """

    approval_id: str
    request_id: str
    plan_hash: str
    plan: tuple[Action, ...]
    decision: Decision
    expires_at: int


def check(
    *,
    log: Sequence[StoredEvent],
    commits: Sequence[Commit],
    registry: ApprovalRegistry,
    approver_log: Sequence[ApproverDecision],
    emitted: Sequence[tuple[int, Effect]],
    online: Mapping[int, TaskState],
    cfg: KernelConfig,
    fold_fn: FoldFn = fold,
) -> list[Violation]:
    """Check invariants R1-R8 and return every violation found.

    Args:
        log: The task's stored events in seq order.
        commits: Every write the target applied, in order.
        registry: Approval records consulted by the worker.
        approver_log: Every decision the approver made.
        emitted: Every effect the kernel emitted, with the state version that produced it.
        online: States to compare with a replay of the log through the event codec,
            by version: the simulator's shadow and every state a worker held.
        cfg: Kernel configuration (binding key and step budget).
        fold_fn: The kernel fold under test, used to replay the log for R4.

    Returns:
        The violations, grouped in R1..R8 order.
    """
    last = log[-1].seq if log else 0
    executes = {e.key: e for _, e in emitted if isinstance(e, ExecuteAction)}
    return [
        *_at_most_once(commits, executes, last),
        *_approval_binding(log, commits, registry, approver_log, emitted, executes, cfg, last),
        *_single_owner(log),
        *_replay_determinism(log, online, cfg, fold_fn),
        *_tool_call_pairing(emitted),
        *_step_budget(emitted, cfg),
        *_no_blind_retry(log, executes),
        *_no_write_after_cancel(log),
    ]


def _short(key: str) -> str:
    return key[:12]


def _intent(key: str, executes: Mapping[str, ExecuteAction]) -> str:
    """Name the action a key belongs to: its model call id when known, else the key itself.

    Keying on the call id catches a retry under a fresh idempotency key, which a per-key
    count would miss. It assumes call ids are unique within a task.
    """
    effect = executes.get(key)
    return f"call {effect.action.call_id}" if effect is not None else f"key {_short(key)}"


def _at_most_once(
    commits: Sequence[Commit], executes: Mapping[str, ExecuteAction], last: int
) -> list[Violation]:
    counts = Counter(_intent(c.key, executes) for c in commits)
    return [
        Violation("R1", f"{intent} committed {n} times", last)
        for intent, n in counts.items()
        if n > 1
    ]


def _same_action(a: Action, b: Action) -> bool:
    return replace(a, call_id="") == replace(b, call_id="")


def _binding_error(
    commit: Commit,
    effect: ExecuteAction | None,
    registry: ApprovalRegistry,
    approved: Mapping[str, ApproverDecision],
    dispatches: Mapping[str, list[int]],
    own_request: Mapping[str, str],
    cfg: KernelConfig,
) -> str | None:
    key = _short(commit.key)
    if effect is None:
        return f"commit of key {key} has no ExecuteAction"
    record = registry.get(effect.approval_id)
    if record is None:
        return f"commit of key {key} names approval {effect.approval_id}, which has no record"
    seen = approved.get(effect.approval_id)
    if seen is None:
        return f"commit of key {key}: the approver never approved {effect.approval_id}"
    request = own_request.get(commit.key)
    if request is None:
        return f"commit of key {key}: no approval request was emitted for its action"
    if seen.request_id != request:
        return (
            f"commit of key {key}: approval {effect.approval_id} answered request "
            f"{seen.request_id}, not the request {request} for this action"
        )
    true_hash = plan_hash(cfg.binding_key, seen.plan)
    if true_hash != record.plan_hash or true_hash != effect.plan_hash:
        return (
            f"commit of key {key}: the approved plan hashes to {_short(true_hash)}, "
            f"record has {_short(record.plan_hash)}, effect has {_short(effect.plan_hash)}"
        )
    if effect.index >= len(seen.plan):
        return f"commit of key {key}: index {effect.index} is outside the approved plan"
    expected = seen.plan[effect.index]
    if not _same_action(expected, effect.action):
        return f"commit of key {key}: action {effect.index} differs from the approved one"
    if commit.tool != expected.tool or commit.args != expected.args:
        return f"commit of key {key}: the target received other arguments than approved"
    late = [at for at in dispatches.get(commit.key, []) if at > seen.expires_at]
    if late:
        return (
            f"commit of key {key}: dispatched at {late[0]}, "
            f"after the approval expired at {seen.expires_at}"
        )
    return None


def _own_requests(emitted: Sequence[tuple[int, Effect]]) -> dict[str, str]:
    """Map each execute key to the latest request for its action emitted before it."""
    latest: dict[str, str] = {}
    own: dict[str, str] = {}
    for _, effect in emitted:
        if isinstance(effect, RequestApproval):
            for action in effect.plan:
                latest[action.call_id] = effect.effect_id
        elif isinstance(effect, ExecuteAction) and effect.action.call_id in latest:
            own[effect.key] = latest[effect.action.call_id]
    return own


def _approval_binding(
    log: Sequence[StoredEvent],
    commits: Sequence[Commit],
    registry: ApprovalRegistry,
    approver_log: Sequence[ApproverDecision],
    emitted: Sequence[tuple[int, Effect]],
    executes: Mapping[str, ExecuteAction],
    cfg: KernelConfig,
    last: int,
) -> list[Violation]:
    own_request = _own_requests(emitted)
    approved = {d.approval_id: d for d in approver_log if d.decision is Decision.APPROVE}
    dispatches: dict[str, list[int]] = {}
    for se in log:
        if isinstance(se.event, ActionDispatched):
            dispatches.setdefault(se.event.key, []).append(se.event.at)
    found: list[Violation] = []
    for commit in commits:
        effect = executes.get(commit.key)
        reason = _binding_error(commit, effect, registry, approved, dispatches, own_request, cfg)
        if reason is not None:
            found.append(Violation("R2", reason, last))
    # Position of each key within the proposal that minted it. Identical plans proposed
    # twice share a hash, and a replayed approval may cover both, so order is per proposal.
    origin: dict[str, tuple[str, int]] = {}
    for se in log:
        if isinstance(se.event, ActionsPrepared):
            prep = se.event.effect_id
            task = prep.rsplit(":", 2)[0]
            for i in range(len(se.event.actions)):
                origin[idempotency_key(task, prep, i)] = (prep, i)
    highest: dict[str, int] = {}
    for se in log:
        if not isinstance(se.event, ActionDispatched):
            continue
        placed = origin.get(se.event.key)
        if placed is None:
            continue
        prep, position = placed
        top = highest.get(prep, -1)
        if position < top:
            found.append(
                Violation(
                    "R2",
                    f"action {position} of proposal {prep} dispatched after action {top}",
                    se.seq,
                )
            )
        highest[prep] = max(top, position)
    return found


def _single_owner(log: Sequence[StoredEvent]) -> list[Violation]:
    found: list[Violation] = []
    highest = -1
    for se in log:
        if se.epoch < 0:
            continue
        if se.epoch < highest:
            found.append(
                Violation("R3", f"epoch {se.epoch} appended after epoch {highest}", se.seq)
            )
        highest = max(highest, se.epoch)
    return found


def _replay_determinism(
    log: Sequence[StoredEvent],
    online: Mapping[int, TaskState],
    cfg: KernelConfig,
    fold_fn: FoldFn,
) -> list[Violation]:
    events = [decode_event(encode_event(se.event)) for se in log]
    found: list[Violation] = []
    for version, state in online.items():
        if version > len(events):
            found.append(
                Violation("R4", f"online state at version {version} is ahead of the log", version)
            )
        elif fold_fn(state.task_id, events[:version], cfg) != state:
            found.append(
                Violation("R4", f"online state at version {version} differs from replay", version)
            )
    return found


def _pairing_error(messages: Sequence[Message]) -> str | None:
    """Check one result per call occurrence: an id called twice is answered twice."""
    called: Counter[str] = Counter()
    answered: Counter[str] = Counter()
    for message in messages:
        if message.role == "assistant":
            called.update(tc.call_id for tc in message.tool_calls)
        elif message.role == "tool":
            call_id = message.call_id or ""
            if call_id not in called:
                return f"tool result {call_id!r} has no earlier call"
            answered[call_id] += 1
            if answered[call_id] > called[call_id]:
                return (
                    f"tool call {call_id!r} has {answered[call_id]} results "
                    f"for {called[call_id]} calls"
                )
    missing = [c for c in called if answered[c] < called[c]]
    if missing:
        first = missing[0]
        return f"tool call {first!r} has {answered[first]} results for {called[first]} calls"
    return None


def _tool_call_pairing(emitted: Sequence[tuple[int, Effect]]) -> list[Violation]:
    found: list[Violation] = []
    for version, effect in emitted:
        if isinstance(effect, CallModel):
            problem = _pairing_error(effect.messages)
            if problem is not None:
                found.append(Violation("R5", f"{effect.effect_id}: {problem}", version))
    return found


def _step_budget(emitted: Sequence[tuple[int, Effect]], cfg: KernelConfig) -> list[Violation]:
    per_task: dict[str, list[int]] = {}
    for version, effect in emitted:
        if isinstance(effect, CallModel):
            task_id = effect.effect_id.rsplit(":", 2)[0]
            per_task.setdefault(task_id, []).append(version)
    return [
        Violation(
            "R6",
            f"task {task_id}: {len(versions)} model calls, budget is {cfg.max_steps}",
            versions[cfg.max_steps],
        )
        for task_id, versions in per_task.items()
        if len(versions) > cfg.max_steps
    ]


def _no_blind_retry(
    log: Sequence[StoredEvent], executes: Mapping[str, ExecuteAction]
) -> list[Violation]:
    found: list[Violation] = []
    unknown: set[str] = set()
    for se in log:
        event = se.event
        if isinstance(event, ActionOutcomeUnknown):
            unknown.add(_intent(event.key, executes))
        elif isinstance(event, ReconcileResolved) and event.outcome is Outcome.ABSENT:
            unknown.discard(_intent(event.key, executes))
        elif isinstance(event, ActionDispatched) and _intent(event.key, executes) in unknown:
            found.append(
                Violation(
                    "R7",
                    f"{_intent(event.key, executes)} dispatched again (key {_short(event.key)}) "
                    "before reconcile found it absent",
                    se.seq,
                )
            )
    return found


def _no_write_after_cancel(log: Sequence[StoredEvent]) -> list[Violation]:
    found: list[Violation] = []
    cancelled_at: int | None = None
    for se in log:
        if isinstance(se.event, Cancelled) and cancelled_at is None:
            cancelled_at = se.seq
        elif isinstance(se.event, ActionDispatched) and cancelled_at is not None:
            found.append(
                Violation(
                    "R8",
                    f"key {_short(se.event.key)} dispatched after the cancel at seq {cancelled_at}",
                    se.seq,
                )
            )
    return found
