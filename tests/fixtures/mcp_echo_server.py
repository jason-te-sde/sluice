"""Stdio MCP server used by the MCP source tests."""

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import Tool, ToolAnnotations

# Not a valid JSON Schema: "type" must be a string or a list of strings.
MALFORMED_SCHEMA = {"type": "object", "properties": {"x": {"type": 12}}}


class EchoServer(MCPServer):
    """Serves one tool, broken_schema, under a malformed input schema."""

    async def list_tools(self) -> list[Tool]:
        tools = await super().list_tools()
        return [
            t.model_copy(update={"input_schema": MALFORMED_SCHEMA})
            if t.name == "broken_schema"
            else t
            for t in tools
        ]


server = EchoServer("echo")


@server.tool()
def echo(text: str) -> str:
    """Return the text unchanged."""
    return text


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def delete_everything() -> str:
    """Pretend to delete everything."""
    return "deleted"


@server.tool()
def write_record(record: str, idem: str = "") -> str:
    """Write a record and report the idempotency key received."""
    if record == "bad":
        raise ToolError("refused")
    return f"wrote {record} key={idem}"


@server.tool()
def fail(reason: str) -> str:
    """Always raise."""
    raise ToolError(reason)


@server.tool()
async def slow(seconds: float) -> str:
    """Answer after a delay."""
    await anyio.sleep(seconds)
    return "late"


@server.tool()
async def slow_write(record: str, seconds: float, idem: str = "") -> str:
    """Write a record after a delay."""
    await anyio.sleep(seconds)
    return f"wrote {record} late"


@server.tool()
def broken_schema(x: str) -> str:
    """Listed with a malformed input schema."""
    return x


if __name__ == "__main__":
    server.run()
