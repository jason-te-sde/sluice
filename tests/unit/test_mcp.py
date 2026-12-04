import sys
from pathlib import Path

import pytest

from sluice.core.model import Level, ToolCall
from sluice.tools.adapter import ToolArgsInvalid, ToolCallFailed
from sluice.tools.mcp import MCPToolSource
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
