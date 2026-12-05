from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anthropic
import httpx
import httpx2
import pytest

from sluice.core.model import Level, Message, ToolCall, ToolSpec
from sluice.models.anthropic import AnthropicAdapter
from sluice.models.base import ModelAdapter, ModelError, ModelReply
from sluice.models.openai_compat import OpenAICompatAdapter
from sluice.models.scripted import ScriptedModel, ScriptExhausted

FIXTURES = Path(__file__).parent / "fixtures"
JSON_TYPE = {"content-type": "application/json"}

TOOLS = (
    ToolSpec(
        name="get_time",
        level=Level.READ,
        description="Current time in a zone.",
        input_schema={"type": "object", "properties": {"zone": {"type": "string"}}},
    ),
)


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


@dataclass
class Wire:
    """A mock transport that replays queued responses and records request bodies."""

    kind: str
    queue: list[tuple[int, Any]] = field(default_factory=list)
    bodies: list[dict[str, Any]] = field(default_factory=list)
    headers: list[httpx.Headers] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        status, body = self._record(request)
        return httpx.Response(status, content=self._bytes(body), headers=JSON_TYPE)

    def handler2(self, request: httpx2.Request) -> httpx2.Response:
        # The installed Anthropic SDK is built on httpx2, a separate package from httpx.
        status, body = self._record(request)
        return httpx2.Response(status, content=self._bytes(body), headers=JSON_TYPE)

    @staticmethod
    def _bytes(body: Any) -> bytes:
        # ASCII-escaped JSON, so a lone surrogate travels as the escape a server would send.
        return json.dumps(body).encode()

    def _record(self, request: Any) -> tuple[int, Any]:
        self.paths.append(request.url.path)
        self.bodies.append(json.loads(request.content))
        self.headers.append(request.headers)
        status, body = self.queue.pop(0)
        return status, body

    def reply(self, name: str, status: int = 200) -> None:
        self.queue.append((status, fixture(f"{self.kind}_{name}.json")))


Factory = Callable[[], tuple[ModelAdapter, Wire]]


def make_anthropic() -> tuple[ModelAdapter, Wire]:
    wire = Wire("anthropic")
    client = anthropic.Anthropic(
        api_key="test",
        base_url="http://anthropic.test",
        http_client=httpx2.Client(transport=httpx2.MockTransport(wire.handler2)),
        max_retries=0,
    )
    return AnthropicAdapter(client), wire


def make_openai() -> tuple[ModelAdapter, Wire]:
    wire = Wire("openai")
    http = httpx.Client(transport=httpx.MockTransport(wire.handler))
    return OpenAICompatAdapter("http://openai.test/v1/", "secret", http=http), wire


@pytest.fixture(params=["anthropic", "openai"])
def rig(request: pytest.FixtureRequest) -> tuple[ModelAdapter, Wire]:
    factory: Factory = make_anthropic if request.param == "anthropic" else make_openai
    return factory()


def ask(adapter: ModelAdapter, messages: list[Message], system: str = "be brief") -> ModelReply:
    return adapter.complete("some-model", system, messages, TOOLS)


def test_plain_text_reply(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    wire.reply("text")
    reply = ask(adapter, [Message("user", "hi")])
    assert reply.text == "Hello there"
    assert reply.tool_calls == ()
    assert (reply.input_tokens, reply.output_tokens) == (11, 7)


def test_parallel_tool_calls_parsed(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    wire.reply("tools")
    reply = ask(adapter, [Message("user", "time?")])
    assert reply.tool_calls == (
        ToolCall(
            "toolu_1" if adapter.provider == "anthropic" else "call_1", "get_time", {"zone": "UTC"}
        ),
        ToolCall(
            "toolu_2" if adapter.provider == "anthropic" else "call_2",
            "get_time",
            {"zone": "Asia/Tokyo"},
        ),
    )


def test_tool_results_sent_in_provider_shape(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    wire.reply("tools")
    wire.reply("text")
    first = ask(adapter, [Message("user", "time?")])
    id1, id2 = (c.call_id for c in first.tool_calls)
    history = [
        Message("user", "time?"),
        Message("assistant", first.text, first.tool_calls, raw=first.raw),
        Message("tool", "tokyo result", call_id=id2),
        Message("tool", "boom", call_id=id1, is_error=True),
    ]
    ask(adapter, history)
    sent = wire.bodies[1]["messages"]
    if adapter.provider == "anthropic":
        assert len(sent) == 3
        assert sent[2] == {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": id2,
                    "content": "tokyo result",
                    "is_error": False,
                },
                {"type": "tool_result", "tool_use_id": id1, "content": "boom", "is_error": True},
            ],
        }
    else:
        assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool", "tool"]
        assert sent[3] == {"role": "tool", "tool_call_id": id2, "content": "tokyo result"}
        assert sent[4] == {"role": "tool", "tool_call_id": id1, "content": "boom"}
        calls = sent[2]["tool_calls"]
        assert calls[0] == {
            "id": id1,
            "type": "function",
            "function": {"name": "get_time", "arguments": '{"zone": "UTC"}'},
        }


def test_assistant_raw_blocks_replayed_verbatim() -> None:
    adapter, wire = make_anthropic()
    wire.reply("tools")
    wire.reply("text")
    first = ask(adapter, [Message("user", "time?")])
    assert isinstance(first.raw, list)
    assert isinstance(first.raw[0], dict)
    assert first.raw[0]["type"] == "thinking"
    history = [
        Message("user", "time?"),
        Message("assistant", first.text, first.tool_calls, raw=first.raw),
        Message("tool", "a", call_id="toolu_1"),
        Message("tool", "b", call_id="toolu_2"),
    ]
    ask(adapter, history)
    assert wire.bodies[1]["messages"][1] == {"role": "assistant", "content": first.raw}


def test_assistant_without_raw_is_rebuilt() -> None:
    adapter, wire = make_anthropic()
    wire.reply("text")
    calls = (ToolCall("t1", "get_time", {"zone": "UTC"}),)
    ask(
        adapter,
        [
            Message("user", "x"),
            Message("assistant", "Checking.", calls),
            Message("tool", "ok", call_id="t1"),
        ],
    )
    assert wire.bodies[0]["messages"][1] == {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "t1", "name": "get_time", "input": {"zone": "UTC"}},
        ],
    }


def test_request_shape(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    wire.reply("text")
    ask(adapter, [Message("user", "hi")])
    body = wire.bodies[0]
    assert body["model"] == "some-model"
    if adapter.provider == "anthropic":
        assert wire.paths[0] == "/v1/messages"
        assert body["system"] == "be brief"
        assert body["max_tokens"] == 16_000
        assert body["tools"] == [
            {
                "name": "get_time",
                "description": "Current time in a zone.",
                "input_schema": TOOLS[0].input_schema,
            }
        ]
    else:
        assert wire.paths[0] == "/v1/chat/completions"
        assert wire.headers[0]["authorization"] == "Bearer secret"
        assert body["messages"][0] == {"role": "system", "content": "be brief"}
        assert "max_tokens" not in body
        assert body["tools"][0] == {
            "type": "function",
            "function": {
                "name": "get_time",
                "description": "Current time in a zone.",
                "parameters": TOOLS[0].input_schema,
            },
        }


def test_empty_system_and_tools_are_omitted(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    wire.reply("text")
    adapter.complete("some-model", "", [Message("user", "hi")], [])
    body = wire.bodies[0]
    assert "tools" not in body
    assert "system" not in body
    assert all(m["role"] != "system" for m in body["messages"])


def test_no_sampling_parameters_sent(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    wire.reply("text")
    ask(adapter, [Message("user", "hi")])
    for body in wire.bodies:
        assert not {"temperature", "top_p", "top_k", "thinking"} & body.keys()


def test_rate_limit_is_transient(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    wire.reply("rate_limit", status=429)
    with pytest.raises(ModelError) as info:
        ask(adapter, [Message("user", "hi")])
    assert info.value.transient is True


def test_server_error_is_transient(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    wire.reply("error", status=503)
    with pytest.raises(ModelError) as info:
        ask(adapter, [Message("user", "hi")])
    assert info.value.transient is True


def test_bad_request_is_not_transient(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    wire.reply("error", status=400)
    with pytest.raises(ModelError) as info:
        ask(adapter, [Message("user", "hi")])
    assert info.value.transient is False
    assert "400" in str(info.value)


def test_connection_failure_is_transient(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, _wire = rig

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    def boom2(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("down", request=request)

    if adapter.provider == "anthropic":
        client = anthropic.Anthropic(
            api_key="t",
            base_url="http://anthropic.test",
            http_client=httpx2.Client(transport=httpx2.MockTransport(boom2)),
            max_retries=0,
        )
        adapter = AnthropicAdapter(client)
    else:
        adapter = OpenAICompatAdapter(
            "http://openai.test/v1", None, http=httpx.Client(transport=httpx.MockTransport(boom))
        )
    with pytest.raises(ModelError) as info:
        ask(adapter, [Message("user", "hi")])
    assert info.value.transient is True


def test_refusal_is_not_transient() -> None:
    adapter, wire = make_anthropic()
    wire.reply("refusal")
    with pytest.raises(ModelError) as info:
        ask(adapter, [Message("user", "hi")])
    assert info.value.transient is False
    assert "refused (cyber)" in str(info.value)


def test_unparseable_arguments_become_args_error() -> None:
    adapter, wire = make_openai()
    wire.reply("bad_args")
    reply = ask(adapter, [Message("user", "hi")])
    (call,) = reply.tool_calls
    assert call.call_id == "call_9"
    assert call.args == {}
    assert call.args_error is not None
    assert reply.text == ""


def test_openai_without_key_sends_no_authorization() -> None:
    wire = Wire("openai")
    http = httpx.Client(transport=httpx.MockTransport(wire.handler))
    adapter = OpenAICompatAdapter("http://ollama.test/v1", None, http=http, max_tokens=64)
    wire.reply("text")
    ask(adapter, [Message("user", "hi")])
    assert "authorization" not in wire.headers[0]
    assert wire.bodies[0]["max_tokens"] == 64


def test_scripted_model_replays_and_records() -> None:
    reply = ModelReply("ok", (), 1, 2)
    failure = ModelError("flaky", transient=True)
    model = ScriptedModel([failure, reply])
    assert model.provider == "scripted"
    with pytest.raises(ModelError):
        model.complete("m", "s", [Message("user", "a")], TOOLS)
    assert model.complete("m", "s", [Message("user", "b")], ()) == reply
    assert [r.model for r in model.requests] == ["m", "m"]
    assert model.requests[1].messages[0].content == "b"
    with pytest.raises(ScriptExhausted):
        model.complete("m", "s", [], ())


def openai_reply(message: dict[str, Any], usage: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": "c9",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": usage if usage is not None else {"prompt_tokens": 1, "completion_tokens": 1},
    }


def one_call(arguments: str) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_time", "arguments": arguments},
            }
        ],
    }


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_numbers_in_arguments_become_args_error(constant: str) -> None:
    adapter, wire = make_openai()
    wire.queue.append((200, openai_reply(one_call(f'{{"zone": {constant}}}'))))
    (call,) = ask(adapter, [Message("user", "hi")]).tool_calls
    assert call.args == {}
    assert call.args_error is not None
    assert constant.lstrip("-") in call.args_error


@pytest.mark.parametrize("number", ["1e400", "-1e400"])
def test_out_of_range_floats_in_arguments_become_args_error(number: str) -> None:
    adapter, wire = make_openai()
    wire.queue.append((200, openai_reply(one_call(f'{{"zone": {number}}}'))))
    (call,) = ask(adapter, [Message("user", "hi")]).tool_calls
    assert call.args == {}
    assert call.args_error is not None
    assert number in call.args_error


@pytest.mark.parametrize("missing", ["id", "function"])
def test_tool_call_without_id_or_function_is_a_permanent_model_error(missing: str) -> None:
    adapter, wire = make_openai()
    message = one_call("{}")
    del message["tool_calls"][0][missing]
    wire.queue.append((200, openai_reply(message)))
    with pytest.raises(ModelError) as info:
        ask(adapter, [Message("user", "hi")])
    assert info.value.transient is False
    assert "malformed tool call" in str(info.value)


def test_null_token_counts_count_as_zero(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    if adapter.provider == "anthropic":
        body = fixture("anthropic_text.json")
        body["usage"] = {"input_tokens": None, "output_tokens": None}
    else:
        body = openai_reply({"role": "assistant", "content": "hi"})
        body["usage"] = {"prompt_tokens": None, "completion_tokens": None}
    wire.queue.append((200, body))
    reply = ask(adapter, [Message("user", "hi")])
    assert (reply.input_tokens, reply.output_tokens) == (0, 0)


def test_error_body_echoing_the_api_key_never_puts_it_in_the_message() -> None:
    key = "sk-test-0123456789abcdef"
    wire = Wire("openai")
    http = httpx.Client(transport=httpx.MockTransport(wire.handler))
    adapter = OpenAICompatAdapter("http://openai.test/v1", key, http=http)
    wire.queue.append((401, {"error": {"message": f"Incorrect API key provided: {key}."}}))
    with pytest.raises(ModelError) as info:
        ask(adapter, [Message("user", "hi")])
    assert key not in str(info.value)
    assert "Incorrect API key provided" in str(info.value)


LONE = "\ud83d"


def storable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def test_lone_surrogates_in_a_reply_are_replaced(rig: tuple[ModelAdapter, Wire]) -> None:
    adapter, wire = rig
    if adapter.provider == "anthropic":
        body = fixture("anthropic_tools.json")
        body["content"][1]["text"] = f"Checking{LONE}."
        body["content"][2]["input"] = {"zone": f"UTC{LONE}"}
    else:
        body = openai_reply(one_call(json.dumps({"zone": f"UTC{LONE}"})))
        body["choices"][0]["message"]["content"] = f"Checking{LONE}."
    wire.queue.append((200, body))
    reply = ask(adapter, [Message("user", "hi")])
    assert reply.text == "Checking?."
    assert reply.tool_calls[0].args == {"zone": "UTC?"}
    assert storable(json.dumps(reply.raw, ensure_ascii=False))
