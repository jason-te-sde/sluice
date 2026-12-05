"""Adapter for the Anthropic Messages API, built on the official SDK."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import anthropic

from sluice.core.canon import storable_json, storable_text
from sluice.core.model import JSON, Message, ToolCall, ToolSpec
from sluice.models.base import ModelError, ModelReply


def _tool_result(m: Message) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": m.call_id,
        "content": m.content,
        "is_error": m.is_error,
    }


def _assistant_content(m: Message) -> JSON | list[dict[str, Any]]:
    if isinstance(m.raw, list):
        return m.raw
    blocks: list[dict[str, Any]] = []
    if m.content:
        blocks.append({"type": "text", "text": m.content})
    blocks.extend(
        {"type": "tool_use", "id": c.call_id, "name": c.tool, "input": c.args} for c in m.tool_calls
    )
    return blocks


def to_provider_messages(messages: Sequence[Message]) -> list[dict[str, Any]]:
    """Map conversation messages to Anthropic messages, grouping tool results."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "user":
            out.append({"role": "user", "content": m.content})
        elif m.role == "assistant":
            out.append({"role": "assistant", "content": _assistant_content(m)})
        elif out and out[-1]["role"] == "user" and _is_result_run(out[-1]):
            out[-1]["content"].append(_tool_result(m))
        else:
            out.append({"role": "user", "content": [_tool_result(m)]})
    return out


def _is_result_run(message: dict[str, Any]) -> bool:
    content = message["content"]
    return isinstance(content, list) and all(b.get("type") == "tool_result" for b in content)


class AnthropicAdapter:
    """Calls `client.messages.create` and maps the result to a `ModelReply`."""

    provider = "anthropic"

    def __init__(self, client: anthropic.Anthropic | None = None, *, max_tokens: int = 16_000):
        """Create an adapter; the default client reads `ANTHROPIC_API_KEY`."""
        self._client = client if client is not None else anthropic.Anthropic()
        self._max_tokens = max_tokens

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Run one turn; sampling and thinking parameters are never sent."""
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": self._max_tokens,
            "messages": to_provider_messages(messages),
        }
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.input_schema}
                for t in tools
            ]
        try:
            response = self._client.messages.create(**kwargs)
        except anthropic.RateLimitError as exc:
            raise ModelError(f"rate limited: {exc}", transient=True) from exc
        except anthropic.APIConnectionError as exc:
            raise ModelError(f"connection failed: {exc}", transient=True) from exc
        except anthropic.APIStatusError as exc:
            raise ModelError(
                f"anthropic returned {exc.status_code}: {storable_text(str(exc)[:200])}",
                transient=exc.status_code >= 500,
            ) from exc
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            raise ModelError(f"refused ({category})", transient=False)
        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in response.content:
            if block.type == "text":
                texts.append(storable_text(block.text))
            elif block.type == "tool_use":
                args = storable_json(block.input) if isinstance(block.input, dict) else {}
                assert isinstance(args, dict)
                calls.append(ToolCall(storable_text(block.id), storable_text(block.name), args))
        raw = storable_json(
            [b.model_dump(mode="json", exclude_none=True) for b in response.content]
        )
        usage = response.usage
        return ModelReply(
            "".join(texts),
            tuple(calls),
            int(usage.input_tokens or 0),
            int(usage.output_tokens or 0),
            raw,
        )
