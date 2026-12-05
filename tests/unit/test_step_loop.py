from dataclasses import replace

from sluice.core.config import KernelConfig
from sluice.core.effects import CallModel, CallTool, Finish, PrepareActions
from sluice.core.events import Event
from sluice.core.model import Level, Message, TaskStatus, ToolSpec
from sluice.core.state import TaskState
from sluice.core.step import fold, step
from tests.unit.helpers import (
    call,
    effect_done,
    model_failed,
    replied,
    returned,
    run,
    submitted,
)

cfg = KernelConfig(binding_key=b"k" * 16)
SPECS = (
    ToolSpec("search", Level.READ, "Search.", {}),
    ToolSpec("set_field", Level.WRITE, "Set.", {}),
)


def test_submitted_emits_first_model_call() -> None:
    s, fx = step(TaskState.initial("t1"), submitted("t1", "hi", tools=SPECS), cfg)
    assert fx == (CallModel("t1:1:0", "m", "", (Message("user", "hi"),), SPECS),)
    assert (s.status, s.steps, list(s.outstanding)) == (TaskStatus.RUNNING, 1, ["t1:1:0"])


def test_read_calls_then_results_then_next_model_call() -> None:
    s = run(
        cfg,
        submitted("t1", "hi", tools=SPECS),
        replied("t1:1:0", calls=[call("c1", "search"), call("c2", "search")]),
    )
    assert [type(e) for e in s.outstanding.values()] == [CallTool, CallTool]
    s, fx = step(s, returned("t1:2:0", "r1"), cfg)
    assert fx == ()
    s, fx = step(s, returned("t1:2:1", "r2"), cfg)
    assert isinstance(fx[0], CallModel)
    assert [(m.role, m.call_id, m.content) for m in fx[0].messages[-2:]] == [
        ("tool", "c1", "r1"),
        ("tool", "c2", "r2"),
    ]


def test_reply_without_tool_calls_finishes_done() -> None:
    s = run(cfg, submitted("t1", "hi", tools=SPECS))
    s, fx = step(s, replied("t1:1:0", "all done"), cfg)
    assert fx == (Finish("t1:2:0", TaskStatus.DONE, "all done"),)
    assert s.status == TaskStatus.DONE
    assert s.summary == "all done"


def test_unknown_tool_gets_error_result_and_loop_continues() -> None:
    s = run(cfg, submitted("t1", "hi", tools=SPECS))
    s, fx = step(s, replied("t1:1:0", calls=[call("c1", "nope")]), cfg)
    assert len(fx) == 1
    assert isinstance(fx[0], CallModel)
    assert fx[0].messages[-1] == Message("tool", "unknown tool: nope", call_id="c1", is_error=True)
    assert s.pending == ()


def test_unparseable_arguments_get_error_result() -> None:
    s = run(cfg, submitted("t1", "hi", tools=SPECS))
    s, fx = step(
        s, replied("t1:1:0", calls=[call("c1", "search", args_error="Expecting value")]), cfg
    )
    assert len(fx) == 1
    assert isinstance(fx[0], CallModel)
    assert fx[0].messages[-1] == Message(
        "tool", "invalid JSON arguments: Expecting value", call_id="c1", is_error=True
    )


def test_step_budget_finishes_failed() -> None:
    small = KernelConfig(binding_key=b"k" * 16, max_steps=2)
    s = run(
        small,
        submitted("t1", "hi", tools=SPECS),
        replied("t1:1:0", calls=[call("c1", "search")]),
        returned("t1:2:0", "r"),
    )
    assert s.steps == 2
    s, fx = step(s, replied("t1:3:0", calls=[call("c2", "search")]), small)
    assert [type(e) for e in fx] == [CallTool]
    s, fx = step(s, returned("t1:4:0", "r"), small)
    assert fx == (Finish("t1:5:0", TaskStatus.FAILED, "step budget exceeded: 2 model calls"),)


def test_token_budget_finishes_failed() -> None:
    small = KernelConfig(binding_key=b"k" * 16, max_tokens=100)
    s = run(small, submitted("t1", "hi", tools=SPECS))
    s, fx = step(s, replied("t1:1:0", "x", input_tokens=80, output_tokens=30), small)
    assert fx == (Finish("t1:2:0", TaskStatus.FAILED, "token budget exceeded: 110 > 100"),)
    assert s.tokens == 110


def test_model_failed_finishes_failed() -> None:
    s = run(cfg, submitted("t1", "hi", tools=SPECS))
    s, fx = step(s, model_failed("t1:1:0", "timeout"), cfg)
    assert fx == (Finish("t1:2:0", TaskStatus.FAILED, "model failed: timeout"),)
    assert s.status == TaskStatus.FAILED


def test_result_for_unknown_effect_is_ignored() -> None:
    s = run(cfg, submitted("t1", "hi", tools=SPECS))
    s2, fx = step(s, returned("t1:9:9", "?"), cfg)
    assert fx == ()
    assert s2 == replace(s, version=s.version + 1)


def test_terminal_state_ignores_events() -> None:
    s = run(cfg, submitted("t1", "hi", tools=SPECS), replied("t1:1:0", "done"))
    assert list(s.outstanding) == ["t1:2:0"]
    s2, fx = step(s, returned("t1:2:0", "stray"), cfg)
    assert fx == ()
    assert s2 == replace(s, version=s.version + 1)
    s3, fx = step(s2, effect_done("t1:2:0"), cfg)
    assert fx == ()
    assert s3.outstanding == {}
    assert s3.status == TaskStatus.DONE


def test_write_calls_emit_one_prepare_actions() -> None:
    s = run(cfg, submitted("t1", "hi", tools=SPECS))
    w1, w2 = call("w1", "set_field"), call("w2", "set_field")
    r1 = call("r1", "search")
    s, fx = step(s, replied("t1:1:0", calls=[r1, w1, w2]), cfg)
    assert fx == (CallTool("t1:2:0", r1), PrepareActions("t1:2:1", (w1, w2)))
    assert s.pending == ("r1", "w1", "w2")


def test_fold_equals_incremental_steps() -> None:
    events: list[Event] = [
        submitted("t1", "hi", tools=SPECS),
        replied("t1:1:0", calls=[call("c1", "search")]),
        returned("t1:2:0", "r"),
        replied("t1:3:0", "fin"),
    ]
    assert fold("t1", events, cfg) == run(cfg, *events)


def test_repeated_call_id_in_one_reply_gets_an_error_result_and_no_effect() -> None:
    s = run(cfg, submitted("t1", "hi", tools=SPECS))
    calls = [call("dup", "search"), call("dup", "search", {"q": "other"})]
    s, fx = step(s, replied("t1:1:0", calls=calls), cfg)
    assert [type(e) for e in fx] == [CallTool]
    assert s.pending == ("dup",)
    assert s.messages[-1] == Message("tool", "duplicate call id: dup", call_id="dup", is_error=True)
    s, fx = step(s, returned(fx[0].effect_id, "r1"), cfg)
    assert [type(e) for e in fx] == [CallModel]
    assert [type(e) for e in s.outstanding.values()] == [CallModel]
