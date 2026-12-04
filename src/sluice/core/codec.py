"""Event codec: canonical JSON with a ``kind`` discriminator."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from enum import Enum
from typing import Any, cast

from sluice.core import events as ev
from sluice.core.canon import canonical_json
from sluice.core.model import JSON, Action, Decision, Outcome, ToolCall, ToolSpec
from sluice.core.model import Level as _Level

_KINDS: dict[str, type[ev.Event]] = {
    cls.__name__: cls
    for cls in (
        ev.Submitted,
        ev.ModelReplied,
        ev.ModelFailed,
        ev.ToolReturned,
        ev.ActionsPrepared,
        ev.PrepareFailed,
        ev.ApprovalDecided,
        ev.ActionDispatched,
        ev.ActionCommitted,
        ev.ActionRejected,
        ev.ActionStale,
        ev.ActionOutcomeUnknown,
        ev.ReconcileResolved,
        ev.Cancelled,
        ev.TimerFired,
        ev.EffectDone,
    )
}


class CodecError(ValueError):
    """Raised when bytes do not decode to a known event."""


def _plain(value: object) -> JSON:
    if isinstance(value, Enum):
        return cast(str, value.value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    return cast(JSON, value)


def encode_event(e: ev.Event) -> bytes:
    """Encode an event as canonical JSON with a ``kind`` key holding the class name."""
    body = _plain(e)
    assert isinstance(body, dict)
    return canonical_json({"kind": type(e).__name__, **body})


def _build[T](cls: type[T], raw: Any) -> T:
    names = {f.name for f in fields(cls)}  # type: ignore[arg-type]
    return cls(**{k: v for k, v in raw.items() if k in names})


def _spec(raw: Any) -> ToolSpec:
    return _build(ToolSpec, {**raw, "level": _Level(raw["level"])})


def _tuple_of[T](make: Callable[[Any], T]) -> Callable[[Any], tuple[T, ...]]:
    return lambda raw: tuple(make(r) for r in raw)


def _call(raw: Any) -> ToolCall:
    return _build(ToolCall, raw)


def _action(raw: Any) -> Action:
    return _build(Action, raw)


_NESTED: dict[str, Callable[[Any], Any]] = {
    "tools": _tuple_of(_spec),
    "tool_calls": _tuple_of(_call),
    "actions": _tuple_of(_action),
    "modified": lambda raw: None if raw is None else _tuple_of(_action)(raw),
    "decision": Decision,
    "outcome": Outcome,
}


def decode_event(data: bytes) -> ev.Event:
    """Decode bytes produced by :func:`encode_event`.

    Args:
        data: Canonical JSON bytes.

    Returns:
        The event, with tuples and enums restored.

    Raises:
        CodecError: If the bytes are not JSON, the kind is unknown, or fields are wrong.
    """
    try:
        raw = json.loads(data)
    except ValueError as exc:
        raise CodecError(f"event is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict) or "kind" not in raw:
        raise CodecError("event JSON has no 'kind' key")
    kind = raw["kind"]
    cls = _KINDS.get(kind) if isinstance(kind, str) else None
    if cls is None:
        raise CodecError(f"unknown event kind {kind!r}")
    try:
        kwargs = {
            f.name: _NESTED[f.name](raw[f.name]) if f.name in _NESTED else raw[f.name]
            for f in fields(cls)
            if f.name in raw
        }
        return cls(**kwargs)
    except (KeyError, TypeError, ValueError) as exc:
        raise CodecError(f"cannot decode event kind {kind!r}: {exc}") from exc
