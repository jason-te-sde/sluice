"""Adapter for OpenAI-compatible chat completions (OpenAI, Ollama, vLLM, DigitalOcean)."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Any, NoReturn, cast

import httpx

from sluice.core.canon import storable_json, storable_text
from sluice.core.model import JSON, Message, ToolCall, ToolSpec
from sluice.models.base import ModelError, ModelReply


def to_provider_messages(system: str, messages: Sequence[Message]) -> list[dict[str, Any]]:
    """Map conversation messages to chat completion messages."""
    out: list[dict[str, Any]] = []
    if system:
        out.append({"role": "system", "content": system})
    for m in messages:
        if m.role == "tool":
            out.append({"role": "tool", "tool_call_id": m.call_id, "content": m.content})
        elif m.role == "assistant":
            msg: dict[str, Any] = {"role": "assistant", "content": m.content}
            if m.tool_calls:
                msg["tool_calls"] = [
                    {
                        "id": c.call_id,
                        "type": "function",
                        "function": {"name": c.tool, "arguments": json.dumps(c.args)},
                    }
                    for c in m.tool_calls
                ]
            out.append(msg)
        else:
            out.append({"role": "user", "content": m.content})
    return out


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"arguments contain {name}, which is not a JSON number")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"arguments contain {text}, which is out of range for a float")
    return value


def _parse_call(raw: dict[str, Any]) -> ToolCall:
    """Parse one tool call; bad arguments become ``args_error``, a bad call a ModelError."""
    try:
        call_id, fn = raw["id"], raw["function"]
        name, arguments = fn["name"], fn["arguments"]
    except KeyError as exc:
        raise ModelError(f"malformed tool call: missing {exc}", transient=False) from None
    except TypeError:
        raise ModelError("malformed tool call: not a JSON object", transient=False) from None
    if not (isinstance(call_id, str) and isinstance(name, str)):
        raise ModelError("malformed tool call: id and name must be strings", transient=False)
    call_id, name = storable_text(call_id), storable_text(name)
    try:
        args = json.loads(arguments, parse_constant=_reject_constant, parse_float=_finite_float)
        if not isinstance(args, dict):
            raise TypeError(f"arguments must be a JSON object, got {type(args).__name__}")
    except (ValueError, TypeError) as exc:
        return ToolCall(call_id, name, {}, args_error=storable_text(str(exc)))
    return ToolCall(call_id, name, cast("dict[str, JSON]", storable_json(args)))


class OpenAICompatAdapter:
    """Posts to `{base_url}/chat/completions` over httpx."""

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        *,
        http: httpx.Client | None = None,
        max_tokens: int | None = None,
        provider: str = "openai",
        timeout_s: float = 120.0,
    ) -> None:
        """Create an adapter for the endpoint at `base_url`."""
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._api_key = api_key
        self._http = http if http is not None else httpx.Client(timeout=timeout_s)
        self._max_tokens = max_tokens
        self.provider = provider

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Run one turn; sampling parameters are never sent."""
        body: dict[str, Any] = {
            "model": model,
            "messages": to_provider_messages(system, messages),
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": t.input_schema,
                    },
                }
                for t in tools
            ]
        if self._max_tokens is not None:
            body["max_tokens"] = self._max_tokens
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        try:
            response = self._http.post(self._url, json=body, headers=headers)
        except httpx.TransportError as exc:
            raise ModelError(f"transport failure: {exc}", transient=True) from exc
        status = response.status_code
        if status >= 400:
            raise ModelError(
                f"{self.provider} returned {status}: {self._excerpt(response.text)}",
                transient=status == 429 or status >= 500,
            )
        try:
            data = response.json()
            message = data["choices"][0]["message"]
            text = message.get("content") or ""
            usage = data.get("usage") or {}
            input_tokens = int(usage.get("prompt_tokens") or 0)
            output_tokens = int(usage.get("completion_tokens") or 0)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ModelError(f"malformed response: {exc}", transient=False) from exc
        return ModelReply(
            storable_text(text) if isinstance(text, str) else text,
            tuple(_parse_call(c) for c in message.get("tool_calls") or ()),
            input_tokens,
            output_tokens,
        )

    def _excerpt(self, body: str) -> str:
        """Return the start of an error body, with the API key redacted before it is cut."""
        if self._api_key:
            body = body.replace(self._api_key, "[redacted]")
        return storable_text(body[:200])
