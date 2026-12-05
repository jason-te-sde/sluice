import inspect
import sys
import time
from pathlib import Path

import pytest
from mcp.shared.exceptions import MCPError

from sluice.core.config import KernelConfig
from sluice.core.model import Action, Level, ToolCall
from sluice.tools.adapter import (
    Absent,
    OutcomeUnknown,
    ReconcileResult,
    ToolArgsInvalid,
    ToolCallFailed,
)
from sluice.tools.mcp import MCPToolSource, WriteBinding
from sluice.tools.registry import ToolRegistry

FIXTURE = str(Path(__file__).parent.parent / "fixtures" / "mcp_echo_server.py")


def source(levels: dict[str, Level]) -> MCPToolSource:
    return MCPToolSource(sys.executable, [FIXTURE], levels)


def test_mcp_levels_come_from_local_config() -> None:
    with source({"echo": Level.READ}) as src:
        assert sorted(d.name for d in src.tool_defs()) == ["echo"]


def test_mcp_write_tool_without_binding_rejected() -> None:
    with (
        pytest.raises(ValueError, match="delete_everything is declared write"),
        source({"delete_everything": Level.WRITE}) as src,
    ):
        src.tool_defs()


def test_mcp_read_call_round_trip() -> None:
    with source({"echo": Level.READ, "fail": Level.READ}) as src:
        reg = ToolRegistry()
        for d in src.tool_defs():
            reg.register(d)
        assert reg.call_read(ToolCall("c1", "echo", {"text": "hé"})) == "hé"
        with pytest.raises(ToolArgsInvalid, match="text"):
            reg.call_read(ToolCall("c2", "echo", {}))
        with pytest.raises(ToolCallFailed, match="nope"):
            reg.call_read(ToolCall("c3", "fail", {"reason": "nope"}))


def _reconcile(action: Action, key: str, since_ms: int) -> ReconcileResult:
    return Absent()


def _binding() -> WriteBinding:
    return WriteBinding(
        target=lambda args: f"record:{args['record']}",
        read_version=lambda ref: f"ver-of-{ref}",
        execute_key_arg="idem",
        reconcile=_reconcile,
    )


def test_mcp_write_path_prepare_execute_and_failures() -> None:
    src = MCPToolSource(
        sys.executable, [FIXTURE], {"write_record": Level.WRITE}, {"write_record": _binding()}
    )
    with src:
        reg = ToolRegistry()
        for d in src.tool_defs():
            reg.register(d)
        (action,) = reg.prepare((ToolCall("c1", "write_record", {"record": "r1"}),))
        assert action.target_ref == "record:r1"
        assert action.target_version == "ver-of-record:r1"
        assert reg.execute(action, "key-123") == "wrote r1 key=key-123"
        assert isinstance(reg.reconcile(action, "key-123", 0), Absent)
        refused = Action("c2", "write_record", {"record": "bad"}, None, None)
        with pytest.raises(ToolCallFailed, match="refused"):
            reg.execute(refused, "key-456")
    with pytest.raises(OutcomeUnknown):
        reg.execute(action, "key-123")


def test_mcp_local_level_overrides_server_annotation() -> None:
    levels = {"delete_everything": Level.WRITE}
    binding = _binding()
    with MCPToolSource(sys.executable, [FIXTURE], levels, {"delete_everything": binding}) as src:
        (definition,) = src.tool_defs()
    assert definition.level is Level.WRITE


def test_mcp_malformed_server_schema_is_rejected_with_the_tool_name() -> None:
    with (
        source({"broken_schema": Level.READ}) as src,
        pytest.raises(ValueError, match="broken_schema"),
    ):
        src.tool_defs()


def _slow_binding() -> WriteBinding:
    return WriteBinding(
        target=lambda args: f"record:{args['record']}",
        read_version=lambda ref: "v1",
        execute_key_arg="idem",
        reconcile=_reconcile,
    )


def test_mcp_call_that_outlasts_the_timeout_fails_as_read_and_is_unknown_as_write() -> None:
    levels = {"slow": Level.READ, "slow_write": Level.WRITE, "echo": Level.READ}
    src = MCPToolSource(
        sys.executable, [FIXTURE], levels, {"slow_write": _slow_binding()}, call_timeout_s=0.5
    )
    with src:
        reg = ToolRegistry()
        for d in src.tool_defs():
            reg.register(d)
        started = time.monotonic()
        with pytest.raises(ToolCallFailed):
            reg.call_read(ToolCall("c1", "slow", {"seconds": 5}))
        (action,) = reg.prepare((ToolCall("c2", "slow_write", {"record": "r", "seconds": 5}),))
        with pytest.raises(OutcomeUnknown):
            reg.execute(action, "key-1")
        assert time.monotonic() - started < 4
        assert reg.call_read(ToolCall("c3", "echo", {"text": "still here"})) == "still here"


def test_mcp_server_that_never_initializes_times_out() -> None:
    hang = MCPToolSource(
        sys.executable, ["-c", "import time; time.sleep(30)"], {}, connect_timeout_s=0.5
    )
    started = time.monotonic()
    with pytest.raises(MCPError, match="timed out"), hang:
        pass
    assert time.monotonic() - started < 10  # far below the server's 30 s sleep


def test_mcp_default_timeout_is_below_the_default_execute_timeout() -> None:
    default = inspect.signature(MCPToolSource).parameters["call_timeout_s"].default
    assert default * 1_000 < KernelConfig(binding_key=b"k" * 16).execute_timeout_ms
