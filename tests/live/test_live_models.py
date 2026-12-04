from __future__ import annotations

import os

import pytest

from sluice.core.model import Level, Message, ToolSpec
from sluice.models.anthropic import AnthropicAdapter
from sluice.models.base import ModelAdapter
from sluice.models.openai_compat import OpenAICompatAdapter

pytestmark = pytest.mark.live

TOOLS = (
    ToolSpec(
        name="get_time",
        level=Level.READ,
        description="Return the current time in an IANA time zone.",
        input_schema={
            "type": "object",
            "properties": {"zone": {"type": "string"}},
            "required": ["zone"],
        },
    ),
)


def require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        pytest.skip(f"{name} is not set")
    return value


def run_tool_loop(adapter: ModelAdapter, model: str) -> None:
    system = "Use the get_time tool to answer time questions."
    history = [Message("user", "What time is it in UTC? Use the tool.")]
    first = adapter.complete(model, system, history, TOOLS)
    assert first.tool_calls, "model did not call the tool"
    call = first.tool_calls[0]
    assert call.tool == "get_time"
    history.append(Message("assistant", first.text, first.tool_calls, raw=first.raw))
    history.append(Message("tool", "2026-01-01T12:00:00Z", call_id=call.call_id))
    final = adapter.complete(model, system, history, TOOLS)
    assert final.text.strip()


def test_anthropic_tool_loop() -> None:
    require("ANTHROPIC_API_KEY")
    model = os.environ.get("SLUICE_LIVE_ANTHROPIC_MODEL", "claude-haiku-5-5")
    run_tool_loop(AnthropicAdapter(), model)


def test_openai_compat_tool_loop() -> None:
    base_url = require("SLUICE_OPENAI_BASE_URL")
    api_key = require("SLUICE_OPENAI_API_KEY")
    model = require("SLUICE_OPENAI_MODEL")
    run_tool_loop(OpenAICompatAdapter(base_url, api_key), model)
