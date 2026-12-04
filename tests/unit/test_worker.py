from __future__ import annotations

import pytest

from sluice.approvals.decide import decide
from sluice.core.effects import SetTimer
from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionOutcomeUnknown,
    ActionRejected,
    ReconcileResolved,
    TimerFired,
    ToolReturned,
)
from sluice.core.model import Decision, Outcome, TaskStatus, ToolCall
from sluice.core.step import fold
from sluice.models.scripted import ScriptedModel
from sluice.worker.pump import Worker
from tests.unit.fakes import TASK, World, reply

READ = ToolCall("c1", "search", {"query": "x"})
WRITE = ToolCall("c2", "set_field", {"ref": "a", "value": "1"})


def approve(world: World, *, ttl_ms: int = 900_000) -> None:
    state = fold(TASK, world.events(), world.cfg)
    assert state.status is TaskStatus.AWAITING_APPROVAL
    decide(
        store=world.store,
        registry=world.approvals,
        cfg=world.cfg,
        task_id=TASK,
        plan_hash=state.plan_hash or "",
        approver="alice",
        decision=Decision.APPROVE,
        now_ms=world.clock.now,
        ttl_ms=ttl_ms,
    )


def to_approval(world: World, model: ScriptedModel) -> Worker:
    worker = world.worker(model)
    state = worker.run(TASK)
    assert state.status is TaskStatus.AWAITING_APPROVAL
    return worker


def test_runs_read_loop_to_done() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[READ]), reply("all done")])
    state = world.worker(model).run(TASK)
    assert state.status is TaskStatus.DONE
    assert world.notify_sink.sent[-1][1].summary == "all done"  # type: ignore[union-attr]
    assert world.store.lease(TASK) is None


def test_write_waits_for_approval_then_executes_once() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    worker = world.worker(model)
    first = worker.run(TASK)
    assert first.status is TaskStatus.AWAITING_APPROVAL
    assert len(world.approval_sink.requests) == 1
    assert world.target.commits == []
    approve(world)
    last = worker.run(TASK)
    assert last.status is TaskStatus.DONE
    assert len(world.target.commits) == 1
    assert worker.last_state == fold(TASK, world.events(), world.cfg)


def test_invalid_read_args_become_error_result() -> None:
    world = World()
    bad = ToolCall("c1", "search", {})
    model = ScriptedModel([reply(calls=[bad]), reply("recovered")])
    state = world.worker(model).run(TASK)
    assert state.status is TaskStatus.DONE
    (returned,) = [e for e in world.events() if isinstance(e, ToolReturned)]
    assert not returned.ok
    assert returned.content.startswith("invalid arguments: ")


def test_unknown_tool_is_answered_by_the_kernel_without_an_effect() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[ToolCall("c1", "nope", {})]), reply("ok")])
    state = world.worker(model).run(TASK)
    assert state.status is TaskStatus.DONE
    assert not [e for e in world.events() if isinstance(e, ToolReturned)]
    assert model.requests[1].messages[-1].is_error


def test_expired_approval_rejected_at_execution() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("gave up")])
    worker = to_approval(world, model)
    approve(world, ttl_ms=1_000)
    world.clock.now = 2_000
    worker.run(TASK)
    rejected = [e for e in world.events() if isinstance(e, ActionRejected)]
    assert len(rejected) == 1
    assert rejected[0].reason.startswith("approval invalid: expired")
    assert world.target.commits == []
    assert not [e for e in world.events() if isinstance(e, ActionDispatched)]


def test_crash_after_execute_reconciles_instead_of_reexecuting() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    to_approval(world, model)
    approve(world)

    def crash(point: str, worker: Worker) -> None:
        if point == "after_execute":
            raise RuntimeError("crash")

    with pytest.raises(RuntimeError, match="crash"):
        world.worker(model, worker_id="w2", hook=crash).run(TASK)
    assert len(world.target.commits) == 1
    world.clock.now = 31_000
    state = world.worker(model, worker_id="w3").run(TASK)
    assert state.status is TaskStatus.DONE
    assert len(world.target.commits) == 1
    kinds = [type(e) for e in world.events()]
    assert kinds.index(ActionOutcomeUnknown) < kinds.index(ReconcileResolved)
    (resolved,) = [e for e in world.events() if isinstance(e, ReconcileResolved)]
    assert resolved.outcome is Outcome.COMMITTED
    assert not [e for e in world.events() if isinstance(e, ActionCommitted)]


def park_unknown(world: World) -> Worker:
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    worker = to_approval(world, model)
    approve(world)
    world.target.fault = "unknown_before"
    worker.run(TASK)
    return worker


def test_absent_inside_execute_window_reported_still_unknown() -> None:
    world = World()
    park_unknown(world)
    (resolved,) = [e for e in world.events() if isinstance(e, ReconcileResolved)]
    assert resolved.outcome is Outcome.STILL_UNKNOWN
    assert world.target.commits == []


def test_absent_after_window_retries_the_write_once() -> None:
    world = World()
    worker = park_unknown(world)
    world.clock.now = 20_000
    state = worker.run(TASK)
    outcomes = [e.outcome for e in world.events() if isinstance(e, ReconcileResolved)]
    assert outcomes == [Outcome.STILL_UNKNOWN, Outcome.ABSENT]
    assert state.status is TaskStatus.DONE
    assert len(world.target.commits) == 1


def test_stale_worker_stops_after_takeover() -> None:
    world = World()
    model_a = ScriptedModel([reply(calls=[WRITE]), reply("a must never ask for this")])
    model_b = ScriptedModel([reply("written")])
    paused: list[bool] = []

    def pause(point: str, worker: Worker) -> None:
        if point == "after_execute" and not paused:
            paused.append(True)
            world.clock.now = 31_000
            world.worker(model_b, worker_id="B").run(TASK)

    a = world.worker(model_a, worker_id="A", hook=pause)
    a.run(TASK)
    approve(world)
    a.run(TASK)
    assert paused
    assert len(world.target.commits) == 1
    assert len(model_a.requests) == 1
    stored = world.store.read(TASK)
    assert world.store.lease(TASK) is None
    a_events = [se.event for se in stored if se.epoch == 2]
    assert [type(e) for e in a_events] == [ActionDispatched]
    assert fold(TASK, [se.event for se in stored], world.cfg).status is TaskStatus.DONE


def test_short_lease_blocks_dispatch() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("never")])
    to_approval(world, model)
    approve(world)
    state = world.worker(model, worker_id="w2", lease_ttl_ms=5_000).run(TASK)
    assert state.status is TaskStatus.EXECUTING
    assert world.target.commits == []
    assert not [e for e in world.events() if isinstance(e, ActionDispatched)]
    assert world.store.lease(TASK) is None


def test_timer_not_due_parks_worker() -> None:
    world = World()
    worker = park_unknown(world)
    state = worker.run(TASK)
    (timer,) = [e for e in state.outstanding.values() if isinstance(e, SetTimer)]
    assert not [e for e in world.events() if isinstance(e, TimerFired)]
    world.clock.now = timer.fire_at
    worker.run(TASK)
    assert [e for e in world.events() if isinstance(e, TimerFired)]


def test_lease_held_elsewhere_returns_folded_state() -> None:
    world = World()
    lease = world.store.acquire_lease(TASK, "other", now_ms=0, ttl_ms=30_000)
    assert lease is not None
    model = ScriptedModel([])
    state = world.worker(model).run(TASK)
    assert state.version == 1
    assert model.requests == []
