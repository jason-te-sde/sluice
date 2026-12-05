"""Event builders with automatic ids and timestamps."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import count

from sluice.core.config import KernelConfig
from sluice.core.effects import PrepareActions, RequestApproval
from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionOutcomeUnknown,
    ActionRejected,
    ActionsPrepared,
    ActionStale,
    ApprovalDecided,
    Cancelled,
    EffectDone,
    Event,
    ModelFailed,
    ModelReplied,
    PrepareFailed,
    ReconcileResolved,
    Submitted,
    TimerFired,
    ToolReturned,
)
from sluice.core.model import JSON, Action, Decision, Level, Outcome, ToolCall, ToolSpec
from sluice.core.state import TaskState
from sluice.core.step import step

_ids = count(1)


def _next() -> int:
    return next(_ids)


def submitted(
    task_id: str,
    request: str,
    *,
    tools: Sequence[ToolSpec] = (),
    model: str = "m",
    system: str = "",
) -> Submitted:
    """Build a Submitted event."""
    n = _next()
    return Submitted(f"ev{n}", n * 1000, task_id, request, model, tuple(tools), system)


def replied(
    effect_id: str,
    text: str = "",
    *,
    calls: Sequence[ToolCall] = (),
    input_tokens: int = 1,
    output_tokens: int = 1,
    raw: JSON = None,
) -> ModelReplied:
    """Build a ModelReplied event."""
    n = _next()
    return ModelReplied(
        f"ev{n}", n * 1000, effect_id, text, tuple(calls), input_tokens, output_tokens, raw
    )


def returned(effect_id: str, content: str, *, ok: bool = True) -> ToolReturned:
    """Build a ToolReturned event."""
    n = _next()
    return ToolReturned(f"ev{n}", n * 1000, effect_id, ok, content)


def model_failed(effect_id: str, reason: str) -> ModelFailed:
    """Build a ModelFailed event."""
    n = _next()
    return ModelFailed(f"ev{n}", n * 1000, effect_id, reason)


def effect_done(effect_id: str) -> EffectDone:
    """Build an EffectDone event."""
    n = _next()
    return EffectDone(f"ev{n}", n * 1000, effect_id)


def call(
    call_id: str,
    tool: str,
    args: dict[str, JSON] | None = None,
    *,
    args_error: str | None = None,
) -> ToolCall:
    """Build a ToolCall."""
    return ToolCall(call_id, tool, args or {}, args_error)


def run(cfg: KernelConfig, *events: Event, task_id: str = "t1") -> TaskState:
    """Fold events in order with step, discarding effects."""
    state = TaskState.initial(task_id)
    for event in events:
        state, _ = step(state, event, cfg)
    return state


SPECS = (
    ToolSpec("search", Level.READ, "Search.", {}),
    ToolSpec("set_field", Level.WRITE, "Set.", {}),
)


def w(call_id: str, tool: str = "set_field", args: dict[str, JSON] | None = None) -> ToolCall:
    """Build a write ToolCall."""
    return call(call_id, tool, args)


def action_for(c: ToolCall, version: str = "v1") -> Action:
    """Build the Action a prepare step would produce for a call."""
    ref = c.args.get("ref")
    return Action(c.call_id, c.tool, c.args, ref if isinstance(ref, str) else None, version)


def prepared(effect_id: str, actions: Sequence[Action], *, at: int = 0) -> ActionsPrepared:
    """Build an ActionsPrepared event."""
    return ActionsPrepared(f"ev{_next()}", at, effect_id, tuple(actions))


def prepare_failed(effect_id: str, reason: str, *, at: int = 0) -> PrepareFailed:
    """Build a PrepareFailed event."""
    return PrepareFailed(f"ev{_next()}", at, effect_id, reason)


def ask(s: TaskState) -> str:
    """Return the effect id of the approval request a task is waiting on."""
    (request,) = [k for k, e in s.outstanding.items() if isinstance(e, RequestApproval)]
    return request


def decided(
    plan_hash: str | None,
    decision: Decision,
    approval_id: str = "apr-1",
    *,
    expires_at: int = 10_000,
    at: int = 0,
    approver: str = "alice",
    request_id: str = "no-request",
    reason: str = "",
    modified: Sequence[Action] | None = None,
) -> ApprovalDecided:
    """Build an ApprovalDecided event answering ``request_id``."""
    return ApprovalDecided(
        f"ev{_next()}",
        at,
        plan_hash or "",
        request_id,
        decision,
        approval_id,
        approver,
        expires_at,
        reason,
        None if modified is None else tuple(modified),
    )


def dispatched(key: str, *, at: int = 0) -> ActionDispatched:
    """Build an ActionDispatched event."""
    return ActionDispatched(f"ev{_next()}", at, key)


def committed(key: str, result: str = "ok", *, at: int = 0) -> ActionCommitted:
    """Build an ActionCommitted event."""
    return ActionCommitted(f"ev{_next()}", at, key, result)


def rejected(key: str, reason: str, *, at: int = 0) -> ActionRejected:
    """Build an ActionRejected event."""
    return ActionRejected(f"ev{_next()}", at, key, reason)


def stale(key: str, current_version: str | None, *, at: int = 0) -> ActionStale:
    """Build an ActionStale event."""
    return ActionStale(f"ev{_next()}", at, key, current_version)


def unknown(key: str, reason: str = "timeout", *, at: int = 0) -> ActionOutcomeUnknown:
    """Build an ActionOutcomeUnknown event."""
    return ActionOutcomeUnknown(f"ev{_next()}", at, key, reason)


def resolved(key: str, outcome: Outcome, result: str = "", *, at: int = 0) -> ReconcileResolved:
    """Build a ReconcileResolved event."""
    return ReconcileResolved(f"ev{_next()}", at, key, outcome, result)


def timer_fired(timer_id: str, *, at: int = 0) -> TimerFired:
    """Build a TimerFired event."""
    return TimerFired(f"ev{_next()}", at, timer_id)


def cancelled(reason: str = "stop", *, at: int = 0) -> Cancelled:
    """Build a Cancelled event."""
    return Cancelled(f"ev{_next()}", at, reason)


def awaiting(plan_calls: Sequence[ToolCall], cfg: KernelConfig | None = None) -> TaskState:
    """Drive a fresh task "t1" to AWAITING_APPROVAL with the given write calls."""
    cfg = cfg or KernelConfig(binding_key=b"k" * 16)
    state = TaskState.initial("t1")
    state, _ = step(state, submitted("t1", "go", tools=SPECS), cfg)
    state, _ = step(state, replied("t1:1:0", calls=plan_calls), cfg)
    (prep_id,) = [k for k, e in state.outstanding.items() if isinstance(e, PrepareActions)]
    state, _ = step(state, prepared(prep_id, [action_for(c) for c in plan_calls]), cfg)
    return state
