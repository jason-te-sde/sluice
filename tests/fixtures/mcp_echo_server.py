"""Stdio MCP server used by the MCP source tests."""

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

server = MCPServer("echo")


@server.tool()
def echo(text: str) -> str:
    """Return the text unchanged."""
    return text


@server.tool()
def delete_everything() -> str:
    """Pretend to delete everything."""
    return "deleted"


@server.tool()
def fail(reason: str) -> str:
    """Always raise."""
    raise ToolError(reason)


if __name__ == "__main__":
    server.run()
