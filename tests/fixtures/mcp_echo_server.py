"""Stdio MCP server used by the MCP source tests."""

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

server = MCPServer("echo")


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


if __name__ == "__main__":
    server.run()
