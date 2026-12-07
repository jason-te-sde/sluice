"""The pure kernel: ``step(state, event, cfg)`` returns the next state and effects."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from typing import assert_never

from sluice.core.canon import idempotency_key
from sluice.core.config import KernelConfig
from sluice.core.effects import (
    CallModel,
    CallTool,
    Effect,
    ExecuteAction,
    Finish,
    Notify,
    PrepareActions,
    Reconcile,
    RequestApproval,
    SetTimer,
)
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
from sluice.core.model import (
    TERMINAL,
    Action,
    ActionState,
    Decision,
    Level,
    Message,
    Outcome,
    TaskStatus,
    ToolCall,
)
from sluice.core.state import TaskState

type Result = tuple[TaskState, tuple[Effect, ...]]

# Effects leave the handlers with an empty effect_id; step() assigns the real ids.
_UNASSIGNED = ""


def step(state: TaskState, event: Event, cfg: KernelConfig) -> tuple[TaskState, tuple[Effect, ...]]:
    """Fold one event into the state and return the effects it calls for.

    Args:
        state: Current state.
        event: The event to apply.
        cfg: Kernel configuration.

    Returns:
        The next state and the effects to perform, with ids assigned.
    """
    state = replace(state, version=state.version + 1)
    if state.status in TERMINAL and not isinstance(event, EffectDone):
        return state, ()
    new_state, drafts = _dispatch(state, event, cfg)
    effects = tuple(
        replace(draft, effect_id=f"{state.task_id}:{state.version}:{n}")
        for n, draft in enumerate(drafts)
    )
    if effects:
        outstanding = dict(new_state.outstanding)
        outstanding.update((e.effect_id, e) for e in effects)
        new_state = replace(new_state, outstanding=outstanding)
    return new_state, effects


def fold(task_id: str, events: Iterable[Event], cfg: KernelConfig) -> TaskState:
    """Rebuild a task's state by applying its events in order.

    Args:
        task_id: Identifier of the task.
        events: The task's events, oldest first.
        cfg: Kernel configuration.

    Returns:
        The resulting state.
    """
    state = TaskState.initial(task_id)
    for event in events:
        state, _ = step(state, event, cfg)
    return state


def _dispatch(state: TaskState, event: Event, cfg: KernelConfig) -> Result:
    match event:
        case Submitted():
            return _on_submitted(state, event)
        case ModelReplied():
            return _on_model_replied(state, event, cfg)
        case ModelFailed():
            return _on_model_failed(state, event)
        case ToolReturned():
            return _on_tool_returned(state, event, cfg)
        case ActionsPrepared():
            return _on_actions_prepared(state, event, cfg)
        case PrepareFailed():
            return _on_prepare_failed(state, event, cfg)
        case ApprovalDecided():
            return _on_approval_decided(state, event, cfg)
        case ActionDispatched():
            return _on_action_dispatched(state, event)
        case ActionCommitted():
            return _on_action_committed(state, event, cfg)
        case ActionRejected():
            return _on_action_rejected(state, event)
        case ActionStale():
            return _on_action_stale(state, event, cfg)
        case ActionOutcomeUnknown():
            return _on_outcome_unknown(state, event)
        case ReconcileResolved():
            return _on_reconcile_resolved(state, event, cfg)
        case TimerFired():
            return _on_timer_fired(state, event)
        case Cancelled():
            return _on_cancelled(state, event)
        case EffectDone():
            return _on_effect_done(state, event)
        case _:
            assert_never(event)


def _on_submitted(state: TaskState, event: Submitted) -> Result:
    if state.status is not TaskStatus.NEW:
        return state, ()
    state = replace(
        state,
        status=TaskStatus.RUNNING,
        model=event.model,
        system=event.system,
        tools=event.tools,
        messages=(Message("user", event.request),),
        steps=1,
    )
    return state, (_call_model(state),)


def _on_model_replied(state: TaskState, event: ModelReplied, cfg: KernelConfig) -> Result:
    if not isinstance(state.outstanding.get(event.effect_id), CallModel):
        return state, ()
    tokens = state.tokens + event.input_tokens + event.output_tokens
    state = replace(
        state,
        outstanding=_without(state, event.effect_id),
        tokens=tokens,
        messages=(
            *state.messages,
            Message("assistant", event.text, event.tool_calls, raw=event.raw),
        ),
    )
    if tokens > cfg.max_tokens:
        return _finish(
            state, TaskStatus.FAILED, f"token budget exceeded: {tokens} > {cfg.max_tokens}"
        )
    if not event.tool_calls:
        return _finish(state, TaskStatus.DONE, event.text)
    return _route_calls(state, event.tool_calls, cfg)


def _route_calls(state: TaskState, calls: tuple[ToolCall, ...], cfg: KernelConfig) -> Result:
    levels = {spec.name: spec.level for spec in state.tools}
    effects: list[Effect] = []
    writes: list[ToolCall] = []
    pending: list[str] = []
    seen: set[str] = set()
    for tc in calls:
        if tc.call_id in seen:
            state = _with_tool_message(state, tc.call_id, f"duplicate call id: {tc.call_id}", True)
            continue
        seen.add(tc.call_id)
        if tc.tool not in levels:
            state = _with_tool_message(state, tc.call_id, f"unknown tool: {tc.tool}", True)
        elif tc.args_error is not None:
            state = _with_tool_message(
                state, tc.call_id, f"invalid JSON arguments: {tc.args_error}", True
            )
        elif levels[tc.tool] is Level.READ:
            effects.append(CallTool(_UNASSIGNED, tc))
            pending.append(tc.call_id)
        else:
            writes.append(tc)
            pending.append(tc.call_id)
    if writes:
        effects.append(PrepareActions(_UNASSIGNED, tuple(writes)))
    state = replace(state, pending=tuple(pending))
    if not pending:
        return _next_model_call(state, cfg)
    return state, tuple(effects)


def _on_model_failed(state: TaskState, event: ModelFailed) -> Result:
    if not isinstance(state.outstanding.get(event.effect_id), CallModel):
        return state, ()
    state = replace(state, outstanding=_without(state, event.effect_id))
    return _finish(state, TaskStatus.FAILED, f"model failed: {event.reason}")


def _on_tool_returned(state: TaskState, event: ToolReturned, cfg: KernelConfig) -> Result:
    effect = state.outstanding.get(event.effect_id)
    if not isinstance(effect, CallTool):
        return state, ()
    call_id = effect.call.call_id
    state = replace(state, outstanding=_without(state, event.effect_id))
    state = _with_tool_message(state, call_id, event.content, not event.ok)
    state = replace(state, pending=tuple(p for p in state.pending if p != call_id))
    if state.pending:
        return state, ()
    return _next_model_call(state, cfg)


def _on_actions_prepared(state: TaskState, event: ActionsPrepared, cfg: KernelConfig) -> Result:
    effect = state.outstanding.get(event.effect_id)
    if not isinstance(effect, PrepareActions):
        return state, ()
    if not _same_calls(effect.calls, event.actions):
        return _fail_prepare(state, event.effect_id, "prepared actions do not match calls", cfg)
    digest = cfg.plan_hasher(cfg.binding_key, event.actions)
    state = replace(
        state,
        outstanding=_without(state, event.effect_id),
        plan=event.actions,
        plan_hash=digest,
        action_states=(ActionState.PENDING,) * len(event.actions),
        action_keys=tuple(
            idempotency_key(state.task_id, event.effect_id, i) for i in range(len(event.actions))
        ),
        status=TaskStatus.AWAITING_APPROVAL,
    )
    return state, (RequestApproval(_UNASSIGNED, event.actions, digest),)


def _on_prepare_failed(state: TaskState, event: PrepareFailed, cfg: KernelConfig) -> Result:
    if not isinstance(state.outstanding.get(event.effect_id), PrepareActions):
        return state, ()
    return _fail_prepare(state, event.effect_id, event.reason, cfg)


def _fail_prepare(state: TaskState, effect_id: str, reason: str, cfg: KernelConfig) -> Result:
    effect = state.outstanding[effect_id]
    assert isinstance(effect, PrepareActions)
    state = replace(state, outstanding=_without(state, effect_id))
    for tc in effect.calls:
        state = _with_tool_message(state, tc.call_id, f"could not prepare action: {reason}", True)
    gone = {tc.call_id for tc in effect.calls}
    state = replace(state, pending=tuple(p for p in state.pending if p not in gone))
    return _resume(state, cfg)


def _on_approval_decided(state: TaskState, event: ApprovalDecided, cfg: KernelConfig) -> Result:
    if (
        state.status is not TaskStatus.AWAITING_APPROVAL
        or event.plan_hash != state.plan_hash
        or not isinstance(state.outstanding.get(event.request_id), RequestApproval)
        or event.at > event.expires_at
    ):
        return state, ()
    if event.decision is Decision.REJECT:
        state = _drop_effects(state, lambda e: isinstance(e, RequestApproval))
        state = _void_pending(state, f"rejected by {event.approver}: {event.reason}")
        return _resume(state, cfg)
    plan, digest = state.plan, state.plan_hash
    if event.modified is not None:
        if not _same_calls(plan, event.modified):
            return state, ()
        plan, digest = event.modified, cfg.plan_hasher(cfg.binding_key, event.modified)
    state = _drop_effects(state, lambda e: isinstance(e, RequestApproval))
    state = replace(
        state,
        plan=plan,
        plan_hash=digest,
        approval_id=event.approval_id,
        approval_request_id=event.request_id,
        approval_expires_at=event.expires_at,
        status=TaskStatus.EXECUTING,
    )
    return _advance(state, event.at, cfg)


def _on_action_dispatched(state: TaskState, event: ActionDispatched) -> Result:
    effect = _execute_for(state, event.key)
    if effect is None or state.action_states[effect.index] is not ActionState.PENDING:
        return state, ()
    state = _set_action(state, effect.index, ActionState.DISPATCHED)
    return replace(state, dispatched_at={**state.dispatched_at, event.key: event.at}), ()


def _on_action_committed(state: TaskState, event: ActionCommitted, cfg: KernelConfig) -> Result:
    index = _index_of_key(state, event.key)
    if index is None:
        return state, ()
    state = _drop_key(state, event.key)
    state = _set_action(state, index, ActionState.COMMITTED)
    call_id = state.plan[index].call_id
    state = _with_tool_message(state, call_id, event.result, False)
    state = replace(state, pending=tuple(p for p in state.pending if p != call_id))
    return _advance(state, event.at, cfg)


def _on_action_rejected(state: TaskState, event: ActionRejected) -> Result:
    effect = _execute_for(state, event.key)
    if effect is None:
        return state, ()
    i = effect.index
    state = _drop_key(state, event.key)
    state = _set_action(state, i, ActionState.REJECTED)
    state = _resolve_call(state, i, f"rejected by target system: {event.reason}")
    state = _void_pending(state, "not executed: an earlier action in this plan failed")
    if state.cancelled:
        return _finish(state, TaskStatus.CANCELLED, f"cancelled: {state.cancel_reason}")
    state = replace(state, status=TaskStatus.NEEDS_ATTENTION)
    text = f"action {i} ({state.plan[i].tool}) failed: {event.reason}"
    return state, (Notify(_UNASSIGNED, "needs_attention", text),)


def _on_action_stale(state: TaskState, event: ActionStale, cfg: KernelConfig) -> Result:
    effect = _execute_for(state, event.key)
    if effect is None:
        return state, ()
    state = _drop_key(state, event.key)
    state = _set_action(state, effect.index, ActionState.PENDING)
    state = _void_pending(
        state,
        lambda a: (
            f"target {a.target_ref} changed (now {event.current_version}); "
            "read it again and propose again"
        ),
    )
    if state.cancelled:
        return _finish(state, TaskStatus.CANCELLED, f"cancelled: {state.cancel_reason}")
    return _resume(state, cfg)


def _on_cancelled(state: TaskState, event: Cancelled) -> Result:
    if state.cancelled:
        return state, ()
    state = replace(state, cancelled=True, cancel_reason=event.reason)
    # A write left unknown at the reconcile limit is not undone by the cancel; say so.
    unknown = [
        f"outcome of action {i} ({state.plan[i].tool}) still unknown"
        for i, st in enumerate(state.action_states)
        if st is ActionState.UNKNOWN
    ]
    summary = "; ".join([f"cancelled: {event.reason}", *unknown])
    state = _drop_effects(state, lambda e: isinstance(e, CallModel | CallTool | PrepareActions))
    if state.status is TaskStatus.AWAITING_APPROVAL:
        state = _drop_effects(state, lambda e: isinstance(e, RequestApproval))
        state = _void_pending(state, "cancelled before execution")
        return _finish(state, TaskStatus.CANCELLED, summary)
    if state.status is TaskStatus.EXECUTING:
        state = _drop_effects(
            state,
            lambda e: (
                isinstance(e, ExecuteAction) and state.action_states[e.index] is ActionState.PENDING
            ),
        )
        state = _void_pending(state, "cancelled before execution")
        if any(a in (ActionState.DISPATCHED, ActionState.UNKNOWN) for a in state.action_states):
            return state, ()
        return _finish(state, TaskStatus.CANCELLED, summary)
    return _finish(state, TaskStatus.CANCELLED, summary)


def _on_outcome_unknown(state: TaskState, event: ActionOutcomeUnknown) -> Result:
    effect = _execute_for(state, event.key)
    if effect is None:
        return state, ()
    if state.action_states[effect.index] not in (ActionState.DISPATCHED, ActionState.PENDING):
        return state, ()
    state = _drop_key(state, event.key)
    state = _set_action(state, effect.index, ActionState.UNKNOWN)
    state = replace(state, reconcile_attempts={**state.reconcile_attempts, event.key: 1})
    started = state.dispatched_at.get(event.key, event.at)
    return state, (_reconcile(effect.key, effect.index, effect.action, 1, started),)


def _reconcile(key: str, index: int, action: Action, attempt: int, started: int) -> Reconcile:
    return Reconcile(_UNASSIGNED, key, index, action, attempt, started)


def _on_reconcile_resolved(state: TaskState, event: ReconcileResolved, cfg: KernelConfig) -> Result:
    pending = next(
        (e for e in state.outstanding.values() if isinstance(e, Reconcile) and e.key == event.key),
        None,
    )
    if pending is None:
        return state, ()
    i = pending.index
    if event.outcome is Outcome.COMMITTED:
        return _on_action_committed(
            state, ActionCommitted(event.event_id, event.at, event.key, event.result), cfg
        )
    if event.outcome is Outcome.ABSENT:
        state = _drop_key(state, event.key)
        if state.cancelled:
            state = _set_action(state, i, ActionState.VOID)
            state = _resolve_call(state, i, "cancelled; the action never took effect")
        else:
            state = _set_action(state, i, ActionState.PENDING)
        return _advance(state, event.at, cfg)
    attempt = pending.attempt
    state = _drop_key(state, event.key)
    if attempt >= cfg.reconcile_max_attempts:
        state = replace(state, status=TaskStatus.NEEDS_ATTENTION)
        text = (
            f"outcome of action {i} ({state.plan[i].tool}) still unknown "
            f"after {attempt} reconcile attempts"
        )
        return state, (Notify(_UNASSIGNED, "needs_attention", text),)
    state = replace(state, reconcile_attempts={**state.reconcile_attempts, event.key: attempt + 1})
    fire_at = event.at + cfg.reconcile_backoff_ms[attempt - 1]
    return state, (SetTimer(_UNASSIGNED, f"reconcile:{event.key}:{attempt + 1}", fire_at),)


def _on_timer_fired(state: TaskState, event: TimerFired) -> Result:
    timer = next(
        (
            e
            for e in state.outstanding.values()
            if isinstance(e, SetTimer) and e.timer_id == event.timer_id
        ),
        None,
    )
    if timer is None:
        return state, ()
    _, key, attempt = timer.timer_id.rsplit(":", 2)
    index = _index_of_plan_key(state, key)
    if index is None:
        return state, ()
    state = _drop_effects(state, lambda e: e is timer)
    started = state.dispatched_at.get(key, event.at)
    return state, (_reconcile(key, index, state.plan[index], int(attempt), started),)


def _index_of_plan_key(state: TaskState, key: str) -> int | None:
    return state.action_keys.index(key) if key in state.action_keys else None


def _advance(state: TaskState, at: int, cfg: KernelConfig) -> Result:
    """Move a plan forward after an action resolved: execute, re-approve, or return to the model."""
    if state.cancelled:
        state = _void_pending(state, "cancelled before execution")
        return _finish(state, TaskStatus.CANCELLED, f"cancelled: {state.cancel_reason}")
    index = next((i for i, a in enumerate(state.action_states) if a is ActionState.PENDING), None)
    if index is None:
        return _resume(state, cfg)
    if state.approval_expires_at is not None and at > state.approval_expires_at:
        kept = [
            (a, k)
            for a, k, st in zip(state.plan, state.action_keys, state.action_states, strict=True)
            if st is ActionState.PENDING
        ]
        remainder = tuple(a for a, _ in kept)
        digest = cfg.plan_hasher(cfg.binding_key, remainder)
        state = replace(
            state,
            plan=remainder,
            plan_hash=digest,
            action_states=(ActionState.PENDING,) * len(remainder),
            action_keys=tuple(k for _, k in kept),
            approval_id=None,
            approval_request_id=None,
            approval_expires_at=None,
            status=TaskStatus.AWAITING_APPROVAL,
        )
        return state, (RequestApproval(_UNASSIGNED, remainder, digest),)
    assert state.plan_hash is not None
    assert state.approval_id is not None
    assert state.approval_request_id is not None
    execute = ExecuteAction(
        _UNASSIGNED,
        state.action_keys[index],
        index,
        state.plan[index],
        state.plan_hash,
        state.approval_id,
        state.approval_request_id,
    )
    return state, (execute,)


def _resume(state: TaskState, cfg: KernelConfig) -> Result:
    state = replace(state, status=TaskStatus.RUNNING)
    if state.pending:
        return state, ()
    return _next_model_call(state, cfg)


def _same_calls(expected: Sequence[ToolCall | Action], got: Sequence[Action]) -> bool:
    return len(expected) == len(got) and all(
        e.call_id == g.call_id and e.tool == g.tool for e, g in zip(expected, got, strict=True)
    )


def _set_action(state: TaskState, index: int, value: ActionState) -> TaskState:
    states = list(state.action_states)
    states[index] = value
    return replace(state, action_states=tuple(states))


def _resolve_call(state: TaskState, index: int, content: str) -> TaskState:
    call_id = state.plan[index].call_id
    state = _with_tool_message(state, call_id, content, True)
    return replace(state, pending=tuple(p for p in state.pending if p != call_id))


def _void_pending(state: TaskState, message: str | Callable[[Action], str]) -> TaskState:
    for i, st in enumerate(state.action_states):
        if st is ActionState.PENDING:
            text = message if isinstance(message, str) else message(state.plan[i])
            state = _set_action(state, i, ActionState.VOID)
            state = _resolve_call(state, i, text)
    return state


def _execute_for(state: TaskState, key: str) -> ExecuteAction | None:
    for e in state.outstanding.values():
        if isinstance(e, ExecuteAction) and e.key == key:
            return e
    return None


def _index_of_key(state: TaskState, key: str) -> int | None:
    for e in state.outstanding.values():
        if isinstance(e, ExecuteAction | Reconcile) and e.key == key:
            return e.index
    return None


def _drop_key(state: TaskState, key: str) -> TaskState:
    prefix = f"reconcile:{key}:"
    return _drop_effects(
        state,
        lambda e: (
            (isinstance(e, ExecuteAction | Reconcile) and e.key == key)
            or (isinstance(e, SetTimer) and e.timer_id.startswith(prefix))
        ),
    )


def _drop_effects(state: TaskState, matches: Callable[[Effect], bool]) -> TaskState:
    kept = {k: v for k, v in state.outstanding.items() if not matches(v)}
    return replace(state, outstanding=kept)


def _on_effect_done(state: TaskState, event: EffectDone) -> Result:
    if event.effect_id not in state.outstanding:
        return state, ()
    if not isinstance(state.outstanding[event.effect_id], Finish | Notify):
        return state, ()
    return replace(state, outstanding=_without(state, event.effect_id)), ()


def _call_model(state: TaskState) -> CallModel:
    return CallModel(_UNASSIGNED, state.model, state.system, state.messages, state.tools)


def _next_model_call(state: TaskState, cfg: KernelConfig) -> Result:
    if state.steps >= cfg.max_steps:
        return _finish(
            state, TaskStatus.FAILED, f"step budget exceeded: {cfg.max_steps} model calls"
        )
    state = replace(state, steps=state.steps + 1)
    return state, (_call_model(state),)


def _finish(state: TaskState, status: TaskStatus, summary: str) -> Result:
    return replace(state, status=status, summary=summary), (Finish(_UNASSIGNED, status, summary),)


def _with_tool_message(state: TaskState, call_id: str, content: str, is_error: bool) -> TaskState:
    message = Message("tool", content, call_id=call_id, is_error=is_error)
    return replace(state, messages=(*state.messages, message))


def _without(state: TaskState, effect_id: str) -> dict[str, Effect]:
    return {k: v for k, v in state.outstanding.items() if k != effect_id}
