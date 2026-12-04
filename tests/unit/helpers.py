"""Event builders with automatic ids and timestamps."""

from __future__ import annotations

from collections.abc import Sequence
from itertools import count

from sluice.core.config import KernelConfig
from sluice.core.events import EffectDone, Event, ModelFailed, ModelReplied, Submitted, ToolReturned
from sluice.core.model import JSON, ToolCall, ToolSpec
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
