"""The tool registry: validation, read dispatch and write preparation."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable
from typing import cast

from sluice.core.model import JSON, Action, Level, ToolCall, ToolSpec
from sluice.tools.adapter import (
    PrepareError,
    ReconcileResult,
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
            raise ToolArgsInvalid(f"tool {definition.name!r}: invalid arguments: {exc}") from None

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
            return run(args)
        except ToolCallFailed:
            raise
        except Exception as exc:
            raise ToolCallFailed(f"tool {call.tool!r} failed: {exc}") from exc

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
                raise PrepareError(f"call {call.call_id!r} ({call.tool}): {exc}") from exc
            actions.append(Action(call.call_id, call.tool, args, ref, version))
        return tuple(actions)

    def execute(self, action: Action, key: str) -> str:
        """Run a prepared write with its idempotency key."""
        return self._adapter(action.tool).execute(action, key)

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Ask the adapter whether a dispatched write was applied."""
        return self._adapter(action.tool).reconcile(action, key, since_dispatch_ms)
