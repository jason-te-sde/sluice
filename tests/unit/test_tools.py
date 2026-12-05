import pytest
from pydantic import BaseModel, Field

from sluice.core.model import JSON, Action, Level, ToolCall
from sluice.tools.adapter import (
    Absent,
    Committed,
    PrepareError,
    ReconcileResult,
    ToolArgsInvalid,
    ToolCallFailed,
    UnknownTool,
)
from sluice.tools.decorator import tool, tool_def
from sluice.tools.registry import ToolRegistry


class SearchArgs(BaseModel):
    query: str
    limit: int = 5


@tool(level="read")
def search(args: SearchArgs) -> str:
    """Search the knowledge base."""
    return f"{args.query}:{args.limit}"


@tool(level="read")
def boom(args: SearchArgs) -> str:
    """Always fails."""
    raise RuntimeError("backend down")


class RenameWrite:
    """Rename a record."""

    class Args(BaseModel):
        record: str
        title: str

    def target(self, args: dict[str, JSON]) -> str | None:
        return f"record:{args['record']}"

    def read_version(self, target_ref: str) -> str | None:
        return "v7"

    def execute(self, action: Action, key: str) -> str:
        return f"renamed {key}"

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        return Absent()


def test_read_tool_schema_from_pydantic_model() -> None:
    spec = tool_def(search).spec
    assert spec.input_schema["properties"]["query"]["type"] == "string"  # type: ignore[index,call-overload]
    assert spec.level is Level.READ
    assert spec.name == "search"
    assert spec.description == "Search the knowledge base."


def test_tool_requires_docstring() -> None:
    with pytest.raises(TypeError, match="docstring"):

        @tool(level="read")
        def nodoc(args: SearchArgs) -> str:
            return ""


def test_read_tool_requires_single_model_parameter() -> None:
    with pytest.raises(TypeError, match="exactly one parameter"):

        @tool(level="read")
        def two(a: SearchArgs, b: SearchArgs) -> str:
            """Two params."""
            return ""

    with pytest.raises(TypeError, match="BaseModel"):

        @tool(level="read")
        def plain(a: str) -> str:
            """Plain param."""
            return a


def test_write_class_must_implement_adapter() -> None:
    with pytest.raises(TypeError, match="reconcile"):

        @tool(level="write")
        class Broken:
            """Missing reconcile."""

            class Args(BaseModel):
                x: str

            def target(self, args: dict[str, JSON]) -> str | None:
                return None

            def read_version(self, target_ref: str) -> str | None:
                return None

            def execute(self, action: Action, key: str) -> str:
                return ""


def test_write_class_default_name_is_snake_case() -> None:
    decorated = tool(level="write")(RenameWrite)
    assert tool_def(decorated).name == "rename_write"


def test_call_read_reports_invalid_args() -> None:
    reg = ToolRegistry()
    reg.register(search)
    with pytest.raises(ToolArgsInvalid) as info:
        reg.call_read(ToolCall("c1", "search", {"limit": 2}))
    assert "search" in str(info.value)
    assert "query" in str(info.value)


def test_call_read_unknown_tool_and_failure() -> None:
    reg = ToolRegistry()
    reg.register(boom)
    reg.register(search)
    with pytest.raises(UnknownTool):
        reg.call_read(ToolCall("c1", "nope", {}))
    with pytest.raises(ToolCallFailed, match="backend down"):
        reg.call_read(ToolCall("c2", "boom", {"query": "x"}))
    assert reg.call_read(ToolCall("c3", "search", {"query": "é"})) == "é:5"


def test_call_read_refuses_write_tool() -> None:
    reg = ToolRegistry()
    reg.register(tool(level="write")(RenameWrite)())
    with pytest.raises(UnknownTool, match="not a read tool"):
        reg.call_read(ToolCall("c1", "rename_write", {"record": "r", "title": "t"}))


def test_prepare_normalizes_args_and_reads_target_version() -> None:
    reg = ToolRegistry()
    reg.register(tool(level="write")(RenameWrite)())
    actions = reg.prepare(
        (ToolCall("c1", "rename_write", {"record": "r1", "title": "Zoë", "extra": 1}),)
    )
    assert actions == (
        Action("c1", "rename_write", {"record": "r1", "title": "Zoë"}, "record:r1", "v7"),
    )
    assert reg.execute(actions[0], "k1") == "renamed k1"
    assert isinstance(reg.reconcile(actions[0], "k1", 5), Absent)
    assert reg.level("rename_write") is Level.WRITE


def test_prepare_errors_name_the_call() -> None:
    reg = ToolRegistry()
    reg.register(tool(level="write")(RenameWrite)())
    reg.register(search)
    with pytest.raises(PrepareError, match="c9"):
        reg.prepare((ToolCall("c9", "rename_write", {"record": "r"}),))
    with pytest.raises(PrepareError, match="c8"):
        reg.prepare((ToolCall("c8", "ghost", {}),))
    with pytest.raises(PrepareError, match="c7"):
        reg.prepare((ToolCall("c7", "search", {"query": "x"}),))


def test_duplicate_tool_name_rejected() -> None:
    reg = ToolRegistry()
    reg.register(search)
    with pytest.raises(ValueError, match="search"):
        reg.register(search)


def test_specs_sorted_by_name() -> None:
    reg = ToolRegistry()
    reg.register(search)
    reg.register(boom)
    assert [s.name for s in reg.specs()] == ["boom", "search"]


class Window(BaseModel):
    start: str = Field(alias="from")


@tool(level="read")
def history(args: Window) -> str:
    """Return history from a date."""
    return f"from {args.start}"


class RangeWrite:
    """Archive records from a date."""

    Args = Window

    def target(self, args: dict[str, JSON]) -> str | None:
        return f"range:{args['from']}"

    def read_version(self, target_ref: str) -> str | None:
        return "v1"

    def execute(self, action: Action, key: str) -> str:
        return "archived"

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        return Absent()


def test_aliased_fields_work_for_reads_and_writes() -> None:
    reg = ToolRegistry()
    reg.register(history)
    reg.register(tool(level="write")(RangeWrite)())
    properties = tool_def(history).input_schema["properties"]
    assert isinstance(properties, dict)
    assert list(properties) == ["from"]
    assert reg.call_read(ToolCall("c1", "history", {"from": "2026-01-01"})) == "from 2026-01-01"
    (action,) = reg.prepare((ToolCall("c2", "range_write", {"from": "2026-01-01"}),))
    assert action.args == {"from": "2026-01-01"}
    assert action.target_ref == "range:2026-01-01"


LONE = "\ud83d"


@tool(level="read")
def garbled(args: SearchArgs) -> str:
    """Return text with a lone surrogate."""
    return f"{args.query}{LONE}"


class GarbledWrite(RenameWrite):
    """Rename and answer with a lone surrogate."""

    def target(self, args: dict[str, JSON]) -> str | None:
        return f"record:{args['record']}{LONE}"

    def read_version(self, target_ref: str) -> str | None:
        return f"v{LONE}"

    def execute(self, action: Action, key: str) -> str:
        return f"renamed{LONE}"

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        return Committed(f"renamed{LONE}")


def test_tool_output_is_made_storable_at_the_registry() -> None:
    reg = ToolRegistry()
    reg.register(garbled)
    reg.register(tool(level="write")(GarbledWrite)())
    assert reg.call_read(ToolCall("c1", "garbled", {"query": "q"})) == "q?"
    (action,) = reg.prepare((ToolCall("c2", "garbled_write", {"record": "r", "title": "t"}),))
    assert (action.target_ref, action.target_version) == ("record:r?", "v?")
    assert reg.execute(action, "k") == "renamed?"
    assert reg.reconcile(action, "k", 0) == Committed("renamed?")
