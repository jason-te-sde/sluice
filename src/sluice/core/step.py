"""The pure kernel: ``step(state, event, cfg)`` returns the next state and effects."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace

from sluice.core.config import KernelConfig
from sluice.core.effects import (
    CallModel,
    CallTool,
    Effect,
    Finish,
    Notify,
    PrepareActions,
)
from sluice.core.events import (
    EffectDone,
    Event,
    ModelFailed,
    ModelReplied,
    Submitted,
    ToolReturned,
)
from sluice.core.model import TERMINAL, Level, Message, TaskStatus, ToolCall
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
        case EffectDone():
            return _on_effect_done(state, event)
        case _:
            return state, ()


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
    for tc in calls:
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
