from __future__ import annotations

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from sluice.core.model import TaskStatus, ToolCall
from sluice.models.scripted import ScriptedModel
from tests.unit.fakes import TASK, World, reply


def tracer_and_exporter() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def test_spans_follow_gen_ai_conventions() -> None:
    provider, exporter = tracer_and_exporter()
    world = World(request="secret request")
    model = ScriptedModel([reply(calls=[ToolCall("c1", "search", {"query": "x"})]), reply("done")])
    state = world.worker(model, tracer=provider.get_tracer("sluice")).run(TASK)
    assert state.status is TaskStatus.DONE
    spans = exporter.get_finished_spans()
    by_name = {s.name: s for s in spans}
    assert "chat m" in by_name
    assert "execute_tool search" in by_name
    chat = dict(by_name["chat m"].attributes or {})
    assert chat["gen_ai.operation.name"] == "chat"
    assert chat["gen_ai.provider.name"] == "scripted"
    assert chat["gen_ai.request.model"] == "m"
    assert chat["gen_ai.usage.input_tokens"] == 5
    assert chat["gen_ai.usage.output_tokens"] == 2
    tool = dict(by_name["execute_tool search"].attributes or {})
    assert tool["gen_ai.operation.name"] == "execute_tool"
    assert tool["gen_ai.tool.name"] == "search"
    assert tool["gen_ai.tool.call.id"] == "c1"
    for span in spans:
        attrs = dict(span.attributes or {})
        assert attrs["sluice.task_id"] == TASK
        assert attrs["sluice.epoch"] == 1
        assert str(attrs["sluice.effect"])
        assert str(attrs["sluice.effect_id"]).startswith(f"{TASK}:")
        assert all(
            "secret request" not in str(v) and "result for" not in str(v) for v in attrs.values()
        )


def test_failed_tool_call_sets_error_status() -> None:
    provider, exporter = tracer_and_exporter()
    world = World()
    model = ScriptedModel([reply(calls=[ToolCall("c1", "search", {})]), reply("ok")])
    world.worker(model, tracer=provider.get_tracer("sluice")).run(TASK)
    (span,) = [s for s in exporter.get_finished_spans() if s.name == "execute_tool search"]
    assert span.status.status_code is StatusCode.ERROR


def test_write_spans_carry_key_and_outcome() -> None:
    from tests.unit.test_worker import WRITE, approve

    provider, exporter = tracer_and_exporter()
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("done")])
    worker = world.worker(model, tracer=provider.get_tracer("sluice"))
    worker.run(TASK)
    approve(world)
    worker.run(TASK)
    (span,) = [s for s in exporter.get_finished_spans() if s.name == "execute_tool set_field"]
    attrs = dict(span.attributes or {})
    assert len(str(attrs["sluice.idempotency_key"])) == 64
    assert attrs["sluice.outcome"] == "committed"
