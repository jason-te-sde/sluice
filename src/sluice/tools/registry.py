"""The tool registry: validation, read dispatch and write preparation.

Everything a tool hands back (results, target references, versions and error text)
passes through :func:`~sluice.core.canon.storable_text` here, so it can always be
appended to the event log.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable
from typing import cast

from sluice.core.canon import storable_json, storable_text
from sluice.core.model import JSON, Action, Level, ToolCall, ToolSpec
from sluice.tools.adapter import (
    ActionRefused,
    Committed,
    OutcomeUnknown,
    PrepareError,
    ReconcileResult,
    TargetChanged,
    ToolArgsInvalid,
    ToolCallFailed,
    UnknownTool,
    WriteAdapter,
)
from sluice.tools.decorator import ToolDef


class ToolRegistry:
    """Holds tools by name and routes calls to them."""

    def __init__(self) -> None:
        """Create an empty registry."""
        self._tools: dict[str, ToolDef] = {}

    def register(self, obj: object) -> None:
        """Register a decorated function, an instance of a decorated class, or a ToolDef."""
        if isinstance(obj, ToolDef):
            definition = obj
        else:
            found = getattr(obj, "__sluice_tool__", None)
            if not isinstance(found, ToolDef):
                raise TypeError(f"{obj!r} is not decorated with @tool and is not a ToolDef")
            definition = found
            if definition.level is Level.WRITE:
                if isinstance(obj, type):
                    raise TypeError(
                        f"register an instance of {obj.__qualname__}, not the class itself"
                    )
                definition = dataclasses.replace(definition, impl=obj)
        if definition.name in self._tools:
            raise ValueError(f"tool {definition.name!r} is already registered")
        self._tools[definition.name] = definition

    def specs(self) -> tuple[ToolSpec, ...]:
        """Return every tool's spec, sorted by name."""
        return tuple(self._tools[n].spec for n in sorted(self._tools))

    def level(self, name: str) -> Level:
        """Return the level of a registered tool."""
        return self._get(name).level

    def _get(self, name: str) -> ToolDef:
        found = self._tools.get(name)
        if found is None:
            raise UnknownTool(f"unknown tool {name!r}")
        return found

    def _validate(self, definition: ToolDef, call: ToolCall) -> dict[str, object]:
        try:
            return cast("dict[str, object]", definition.validate(call.args))
        except ToolArgsInvalid as exc:
            message = f"tool {definition.name!r}: invalid arguments: {exc}"
            raise ToolArgsInvalid(storable_text(message)) from None

    def call_read(self, call: ToolCall) -> str:
        """Validate and run a read tool.

        Raises:
            UnknownTool: No such read tool.
            ToolArgsInvalid: The arguments fail the schema.
            ToolCallFailed: The tool ran and failed.
        """
        definition = self._get(call.tool)
        if definition.level is not Level.READ:
            raise UnknownTool(f"tool {call.tool!r} is not a read tool")
        args = self._validate(definition, call)
        run = cast("Callable[[dict[str, object]], str]", definition.impl)
        try:
            return storable_text(run(args))
        except ToolCallFailed as exc:
            raise ToolCallFailed(storable_text(exc.message)) from exc
        except Exception as exc:
            raise ToolCallFailed(storable_text(f"tool {call.tool!r} failed: {exc}")) from exc

    def _adapter(self, name: str) -> WriteAdapter:
        definition = self._get(name)
        if definition.level is not Level.WRITE:
            raise UnknownTool(f"tool {name!r} is not a write tool")
        return cast("WriteAdapter", definition.impl)

    def prepare(self, calls: Iterable[ToolCall]) -> tuple[Action, ...]:
        """Validate write calls and bind each to its target's current version.

        Raises:
            PrepareError: A call is unknown, not a write, invalid, or its target unreadable.
        """
        actions: list[Action] = []
        for call in calls:
            try:
                adapter = self._adapter(call.tool)
                args = cast("dict[str, JSON]", self._validate(self._get(call.tool), call))
                ref = adapter.target(args)
                version = adapter.read_version(ref) if ref is not None else None
            except Exception as exc:
                message = f"call {call.call_id!r} ({call.tool}): {exc}"
                raise PrepareError(storable_text(message)) from exc
            actions.append(
                Action(
                    call.call_id,
                    call.tool,
                    cast("dict[str, JSON]", storable_json(args)),
                    _storable_or_none(ref),
                    _storable_or_none(version),
                )
            )
        return tuple(actions)

    def execute(self, action: Action, key: str) -> str:
        """Run a prepared write with its idempotency key.

        The adapter's own ``TargetChanged``, ``ActionRefused`` and ``OutcomeUnknown``
        propagate with their text made storable.
        """
        adapter = self._adapter(action.tool)
        try:
            return storable_text(adapter.execute(action, key))
        except TargetChanged as exc:
            raise TargetChanged(_storable_or_none(exc.current_version)) from exc
        except ActionRefused as exc:
            raise ActionRefused(storable_text(exc.reason)) from exc
        except OutcomeUnknown as exc:
            raise OutcomeUnknown(storable_text(exc.reason)) from exc

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Ask the adapter whether a dispatched write was applied."""
        found = self._adapter(action.tool).reconcile(action, key, since_dispatch_ms)
        if isinstance(found, Committed):
            return Committed(storable_text(found.result))
        return found


def _storable_or_none(text: str | None) -> str | None:
    return None if text is None else storable_text(text)
