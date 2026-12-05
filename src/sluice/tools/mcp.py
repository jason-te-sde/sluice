"""An MCP client tool source whose tool levels come from local config."""

from __future__ import annotations

import contextlib
import functools
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Self, cast

import anyio.from_thread
import jsonschema
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import PaginatedRequestParams

from sluice.core.model import JSON, Action, Level
from sluice.tools.adapter import (
    OutcomeUnknown,
    ReconcileResult,
    ToolArgsInvalid,
    ToolCallFailed,
)
from sluice.tools.decorator import ToolDef


@dataclass(frozen=True, slots=True)
class WriteBinding:
    """How a write-level MCP tool meets the write-adapter contract.

    Attributes:
        target: Returns the target reference for normalized args.
        read_version: Returns the target's current version.
        execute_key_arg: Name of the tool argument that carries the idempotency key,
            or None when the tool takes none.
        reconcile: Decides whether a dispatched call was applied.
    """

    target: Callable[[dict[str, JSON]], str | None]
    read_version: Callable[[str], str | None]
    execute_key_arg: str | None
    reconcile: Callable[[Action, str, int], ReconcileResult]


class _MCPWrite:
    def __init__(self, source: MCPToolSource, name: str, binding: WriteBinding) -> None:
        self._source = source
        self._name = name
        self._binding = binding

    def target(self, args: dict[str, JSON]) -> str | None:
        return self._binding.target(args)

    def read_version(self, target_ref: str) -> str | None:
        return self._binding.read_version(target_ref)

    def execute(self, action: Action, key: str) -> str:
        args = dict(action.args)
        if self._binding.execute_key_arg is not None:
            args[self._binding.execute_key_arg] = key
        try:
            return self._source.call(self._name, args)
        except ToolCallFailed:
            raise
        except Exception as exc:
            raise OutcomeUnknown(f"MCP call to {self._name} did not complete: {exc}") from exc

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        return self._binding.reconcile(action, key, since_dispatch_ms)


class MCPToolSource:
    """Tools served by an MCP server over stdio, with levels taken from local config.

    Server-declared annotations are ignored: only the names in ``levels`` are exposed.
    Use as a context manager; calls are synchronous.

    ``call_timeout_s`` bounds each tool call. A read that times out fails with
    ``ToolCallFailed``; a write that times out has an unknown outcome
    (``OutcomeUnknown``) and is reconciled. It is the write-adapter deadline: keep it
    below the kernel's ``execute_timeout_ms`` and use a server that does not apply a
    write after it. The default, 8 s, stays below the default ``execute_timeout_ms`` of
    10 s. ``connect_timeout_s`` bounds start-up, ``initialize`` and ``tools/list``, which
    writes nothing; it is generous because spawning the server can be slow on a cold
    machine.
    """

    def __init__(
        self,
        command: str,
        args: Sequence[str],
        levels: Mapping[str, Level],
        write_bindings: Mapping[str, WriteBinding] | None = None,
        *,
        call_timeout_s: float = 8.0,
        connect_timeout_s: float = 30.0,
    ) -> None:
        """Configure the source; nothing is spawned until ``__enter__``."""
        self._params = StdioServerParameters(command=command, args=list(args))
        self._levels = dict(levels)
        self._bindings = dict(write_bindings or {})
        self._timeout_s = call_timeout_s
        self._connect_timeout_s = connect_timeout_s
        self._stack: contextlib.ExitStack | None = None
        self._portal: Any = None
        self._session: ClientSession | None = None
        self._tools: list[Any] = []

    @contextlib.asynccontextmanager
    async def _open(self) -> AsyncIterator[tuple[ClientSession, list[Any]]]:
        async with (
            stdio_client(self._params) as (read, write),
            ClientSession(read, write, read_timeout_seconds=self._connect_timeout_s) as session,
        ):
            await session.initialize()
            tools: list[Any] = []
            cursor: str | None = None
            while True:
                page = await session.list_tools(
                    params=PaginatedRequestParams(cursor=cursor) if cursor else None
                )
                tools.extend(page.tools)
                cursor = page.next_cursor
                if cursor is None:
                    break
            yield session, tools

    def __enter__(self) -> Self:
        """Spawn the server and list its tools.

        Raises:
            MCPError: The server did not answer ``initialize`` or ``tools/list`` in time,
                or refused them. A failure inside the client's task groups is raised as
                the single error it wraps.
        """
        try:
            with contextlib.ExitStack() as stack:
                portal = stack.enter_context(anyio.from_thread.start_blocking_portal())
                self._session, self._tools = stack.enter_context(
                    portal.wrap_async_context_manager(self._open())
                )
                self._portal = portal
                self._stack = stack.pop_all()
        except BaseExceptionGroup as group:
            leaf = _single_leaf(group)
            if leaf is group:
                raise
            raise leaf from group
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the session and stop the server process."""
        stack, self._stack = self._stack, None
        self._session = None
        if stack is not None:
            stack.close()

    def call(self, name: str, args: dict[str, JSON]) -> str:
        """Call a tool and return its joined text content.

        Raises:
            ToolCallFailed: The result is flagged ``isError``.
        """
        if self._session is None:
            raise RuntimeError("MCPToolSource is not open")
        result = self._portal.call(
            functools.partial(
                self._session.call_tool, name, args, read_timeout_seconds=self._timeout_s
            )
        )
        text = "\n".join(
            block.text for block in result.content if getattr(block, "type", None) == "text"
        )
        if result.is_error:
            raise ToolCallFailed(text)
        return text

    def tool_defs(self) -> list[ToolDef]:
        """Return the configured tools the server actually offers.

        Raises:
            ValueError: A write-level tool has no write binding, or the server's input
                schema for a configured tool is not a valid JSON Schema.
        """
        defs: list[ToolDef] = []
        for remote in self._tools:
            name: str = remote.name
            level = self._levels.get(name)
            if level is None:
                continue
            schema = cast("dict[str, JSON]", dict(remote.input_schema))
            try:
                jsonschema.Draft202012Validator.check_schema(schema)
            except jsonschema.SchemaError as exc:
                raise ValueError(
                    f"MCP tool {name} has an invalid input schema: {exc.message}"
                ) from None
            validator = jsonschema.Draft202012Validator(schema)
            impl: object
            if level is Level.WRITE:
                binding = self._bindings.get(name)
                if binding is None:
                    raise ValueError(f"MCP tool {name} is declared write but has no write binding")
                impl = _MCPWrite(self, name, binding)
            else:
                impl = self._reader(name)
            defs.append(
                ToolDef(
                    name,
                    level,
                    remote.description or name,
                    schema,
                    _schema_validator(validator),
                    impl,
                )
            )
        return defs

    def _reader(self, name: str) -> Callable[[dict[str, JSON]], str]:
        return lambda args: self.call(name, args)


def _single_leaf(group: BaseExceptionGroup[BaseException]) -> BaseException:
    """Return the only error nested in ``group``, or ``group`` if it holds several."""
    found: BaseException = group
    while isinstance(found, BaseExceptionGroup) and len(found.exceptions) == 1:
        found = found.exceptions[0]
    return found


def _schema_validator(
    validator: jsonschema.Draft202012Validator,
) -> Callable[[dict[str, JSON]], dict[str, JSON]]:
    def validate(raw: dict[str, JSON]) -> dict[str, JSON]:
        errors = sorted(validator.iter_errors(raw), key=lambda e: list(e.absolute_path))
        if errors:
            raise ToolArgsInvalid(
                "; ".join(
                    f"{'.'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}"
                    for e in errors
                )
            )
        return dict(raw)

    return validate
