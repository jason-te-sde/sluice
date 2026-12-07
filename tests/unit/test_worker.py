from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

import jsonschema
import pytest

from sluice.approvals.decide import decide
from sluice.approvals.records import ApprovalRecord
from sluice.core.codec import encode_event
from sluice.core.effects import ExecuteAction, RequestApproval, SetTimer
from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionOutcomeUnknown,
    ActionRejected,
    ActionsPrepared,
    ActionStale,
    ApprovalDecided,
    Event,
    ModelFailed,
    ModelReplied,
    PrepareFailed,
    ReconcileResolved,
    TimerFired,
    ToolReturned,
)
from sluice.core.model import (
    JSON,
    Action,
    ActionState,
    Decision,
    Level,
    Outcome,
    TaskStatus,
    ToolCall,
    ToolSpec,
)
from sluice.core.step import fold
from sluice.models.base import ModelError
from sluice.models.scripted import ScriptedModel
from sluice.store.base import EXTERNAL_EPOCH, DuplicateEvent, Lease
from sluice.store.memory import MemoryStore
from sluice.tools import Absent, ReconcileResult, ToolDef
from sluice.tools.mcp import _schema_validator
from sluice.worker.pump import LEASE_MARGIN_MS, EventIdConflict, Worker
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


class StingyStore(MemoryStore):
    """Grants renewals shorter than asked, as a store with its own lease cap might."""

    def renew_lease(self, lease: Lease, *, now_ms: int, ttl_ms: int) -> Lease:
        return super().renew_lease(lease, now_ms=now_ms, ttl_ms=5_000)


def test_short_lease_blocks_dispatch() -> None:
    world = World(store=StingyStore())
    model = ScriptedModel([reply(calls=[WRITE]), reply("never")])
    to_approval(world, model)
    approve(world)
    state = world.worker(model, worker_id="w2").run(TASK)
    assert state.status is TaskStatus.EXECUTING
    assert world.target.commits == []
    assert not [e for e in world.events() if isinstance(e, ActionDispatched)]
    assert world.store.lease(TASK) is None


def test_lease_shorter_than_the_timeout_plus_the_margin_is_refused() -> None:
    world = World()
    with pytest.raises(ValueError, match=r"lease_ttl_ms=10999 .* execute_timeout_ms=10000"):
        world.worker(ScriptedModel([]), lease_ttl_ms=10_999)
    world.worker(ScriptedModel([]), lease_ttl_ms=11_000)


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


def test_paused_after_dispatch_past_lease_does_not_execute() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    to_approval(world, model)
    approve(world)

    def pause(point: str, worker: Worker) -> None:
        if point == "after_dispatch":
            world.clock.now = 31_000

    world.worker(model, worker_id="w2", hook=pause).run(TASK)
    assert world.target.commits == []
    assert isinstance(world.events()[-1], ActionDispatched)
    state = world.worker(model, worker_id="w3").run(TASK)
    kinds = [type(e) for e in world.events()]
    assert kinds.index(ActionDispatched) < kinds.index(ActionOutcomeUnknown)
    assert kinds.index(ActionOutcomeUnknown) < kinds.index(ReconcileResolved)
    assert state.status is TaskStatus.DONE
    assert len(world.target.commits) == 1


def test_transient_model_error_is_retried_once_then_succeeds() -> None:
    world = World()
    model = ScriptedModel([ModelError("busy", transient=True), reply("fine")])
    state = world.worker(model).run(TASK)
    assert state.status is TaskStatus.DONE
    assert len(model.requests) == 2
    assert [e for e in world.events() if isinstance(e, ModelReplied)]


def test_transient_errors_beyond_the_retry_budget_fail_the_model_call() -> None:
    world = World()
    model = ScriptedModel([ModelError("busy", transient=True)] * 4 + [reply("unused")])
    world.worker(model).run(TASK)
    assert len(model.requests) == 4
    (failed,) = [e for e in world.events() if isinstance(e, ModelFailed)]
    assert failed.reason.startswith("model error: ")


def test_non_transient_model_error_fails_without_retry() -> None:
    world = World()
    model = ScriptedModel([ModelError("refused", transient=False), reply("unused")])
    world.worker(model).run(TASK)
    assert len(model.requests) == 1
    assert [e for e in world.events() if isinstance(e, ModelFailed)]


def test_unregistered_read_tool_becomes_unknown_tool_result() -> None:
    ghost = ToolSpec("ghost", Level.READ, "Ghost.", {})
    world = World(extra_specs=(ghost,))
    model = ScriptedModel([reply(calls=[ToolCall("c1", "ghost", {})]), reply("ok")])
    world.worker(model).run(TASK)
    (returned,) = [e for e in world.events() if isinstance(e, ToolReturned)]
    assert not returned.ok
    assert returned.content.startswith("unknown tool: ")


def test_failing_read_tool_becomes_tool_failed_result() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[ToolCall("c1", "boom", {"query": "x"})]), reply("ok")])
    world.worker(model).run(TASK)
    (returned,) = [e for e in world.events() if isinstance(e, ToolReturned)]
    assert not returned.ok
    assert returned.content.startswith("tool failed: ")


def execute_with(world: World, setup: Callable[[], None]) -> None:
    model = ScriptedModel([reply(calls=[WRITE]), reply("end")])
    worker = to_approval(world, model)
    approve(world)
    setup()
    worker.run(TASK)


def test_changed_target_becomes_action_stale() -> None:
    world = World()
    execute_with(world, lambda: world.target.versions.update({"field:a": 5}))
    (stale,) = [e for e in world.events() if isinstance(e, ActionStale)]
    assert stale.current_version == "5"
    assert world.target.commits == []


def test_refused_write_becomes_action_rejected_with_its_reason() -> None:
    world = World()
    execute_with(world, lambda: setattr(world.target, "fault", "refused"))
    (rejected,) = [e for e in world.events() if isinstance(e, ActionRejected)]
    assert rejected.reason == "denied"
    assert world.target.commits == []


def test_unexpected_execute_error_becomes_outcome_unknown() -> None:
    world = World()
    execute_with(world, lambda: setattr(world.target, "fault", "boom"))
    (unknown,) = [e for e in world.events() if isinstance(e, ActionOutcomeUnknown)]
    assert unknown.reason == "unexpected error: RuntimeError"
    assert "exploded" not in unknown.reason


def test_prepare_error_becomes_prepare_failed() -> None:
    world = World()
    bad = ToolCall("c2", "set_field", {})
    model = ScriptedModel([reply(calls=[bad]), reply("end")])
    world.worker(model).run(TASK)
    assert [e for e in world.events() if isinstance(e, PrepareFailed)]
    assert world.approval_sink.requests == []


def test_reconcile_receives_time_since_dispatch() -> None:
    world = World()
    worker = park_unknown(world)
    world.clock.now = 20_000
    worker.run(TASK)
    assert world.target.reconcile_since == [0, 20_000]


def test_pause_after_the_marker_longer_than_the_margin_skips_the_call() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    to_approval(world, model)
    approve(world)

    def pause(point: str, worker: Worker) -> None:
        if point == "after_dispatch":
            world.clock.now += LEASE_MARGIN_MS + 1

    state = world.worker(model, worker_id="w2", hook=pause).run(TASK)
    assert world.target.commits == []
    assert isinstance(world.events()[-1], ActionDispatched)
    assert state.action_states == (ActionState.DISPATCHED,)
    assert world.store.lease(TASK) is None
    (dispatched,) = [e for e in world.events() if isinstance(e, ActionDispatched)]
    world.clock.now = dispatched.at + world.cfg.execute_timeout_ms + LEASE_MARGIN_MS + 1
    state = world.worker(model, worker_id="w3").run(TASK)
    assert state.status is TaskStatus.DONE
    assert len(world.target.commits) == 1


def test_marker_leaving_less_lease_than_the_timeout_skips_the_call() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    to_approval(world, model)
    approve(world)
    ttl = 30_000

    def pause(point: str, worker: Worker) -> None:
        if point == "before_dispatch":
            world.clock.now += ttl - world.cfg.execute_timeout_ms + 1

    state = world.worker(model, worker_id="w2", lease_ttl_ms=ttl, hook=pause).run(TASK)
    assert world.target.commits == []
    assert isinstance(world.events()[-1], ActionDispatched)
    assert state.action_states == (ActionState.DISPATCHED,)


def test_absent_is_trusted_only_after_the_timeout_plus_the_margin() -> None:
    world = World()
    worker = park_unknown(world)
    timeout = world.cfg.execute_timeout_ms
    world.clock.now = timeout
    worker.run(TASK)
    outcomes = [e.outcome for e in world.events() if isinstance(e, ReconcileResolved)]
    assert outcomes == [Outcome.STILL_UNKNOWN, Outcome.STILL_UNKNOWN]
    assert world.target.commits == []
    world.clock.now = timeout + LEASE_MARGIN_MS + 2_000
    state = worker.run(TASK)
    outcomes = [e.outcome for e in world.events() if isinstance(e, ReconcileResolved)]
    assert outcomes[-1] is Outcome.ABSENT
    assert state.status is TaskStatus.DONE
    assert len(world.target.commits) == 1


def test_a_run_that_fails_releases_its_lease() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[READ]), reply("done")])

    def fail(point: str, worker: Worker) -> None:
        if point == "after_append":
            raise RuntimeError("bug")

    with pytest.raises(RuntimeError, match="bug"):
        world.worker(model, hook=fail).run(TASK)
    assert world.store.lease(TASK) is None
    state = world.worker(model, worker_id="w2").run(TASK)
    assert state.status is TaskStatus.DONE


def stored_events_encode(world: World) -> bool:
    for se in world.store.read(TASK):
        encode_event(se.event)
    return True


NUMBER_SCHEMA: dict[str, JSON] = {
    "type": "object",
    "properties": {"ref": {"type": "string"}, "n": {"type": "number"}},
    "required": ["ref", "n"],
}


class NumberTarget:
    """A jsonschema-validated write, as an MCP server's tool is."""

    def __init__(self) -> None:
        self.commits: list[str] = []

    def target(self, args: dict[str, JSON]) -> str | None:
        return f"num:{args['ref']}"

    def read_version(self, target_ref: str) -> str | None:
        return "0"

    def execute(self, action: Action, key: str) -> str:
        self.commits.append(key)
        return "set"

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        return Absent()


def number_world() -> tuple[World, NumberTarget]:
    target = NumberTarget()
    definition = ToolDef(
        "set_number",
        Level.WRITE,
        "Set a number.",
        NUMBER_SCHEMA,
        _schema_validator(jsonschema.Draft202012Validator(NUMBER_SCHEMA)),
        target,
    )
    world = World(extra_specs=(definition.spec,))
    world.registry.register(definition)
    return world, target


def test_a_model_reply_that_cannot_be_stored_becomes_model_failed() -> None:
    world, target = number_world()
    nan_call = ToolCall("c1", "set_number", {"ref": "a", "n": float("nan")})
    state = world.worker(ScriptedModel([reply(calls=[nan_call])])).run(TASK)
    assert state.status is TaskStatus.FAILED
    (failed,) = [e for e in world.events() if isinstance(e, ModelFailed)]
    assert failed.reason.startswith("model reply could not be stored: ")
    assert not [e for e in world.events() if isinstance(e, ModelReplied)]
    assert target.commits == []
    assert stored_events_encode(world)


def test_nan_args_of_a_jsonschema_write_reaching_prepare_become_prepare_failed() -> None:
    world, target = number_world()
    nan_call = ToolCall("c1", "set_number", {"ref": "a", "n": float("nan")})
    # A reply already in the log (the memory store does not encode) reaches prepare.
    lease = world.store.acquire_lease(TASK, "setup", now_ms=0, ttl_ms=1)
    assert lease is not None
    world.store.append(
        TASK,
        [ModelReplied("r1", 1, f"{TASK}:1:0", "", (nan_call,), 1, 1)],
        expected_version=1,
        epoch=lease.epoch,
    )
    world.store.release_lease(lease)
    world.worker(ScriptedModel([reply("gave up")])).run(TASK)
    (failed,) = [e for e in world.events() if isinstance(e, PrepareFailed)]
    assert failed.reason.startswith("prepared actions could not be stored: ")
    assert not [e for e in world.events() if isinstance(e, ActionsPrepared)]
    assert world.approval_sink.requests == []
    assert target.commits == []


def test_tool_output_that_cannot_be_stored_becomes_an_error_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    monkeypatch.setattr(world.registry, "call_read", lambda call: "bad \ud83d text")
    model = ScriptedModel([reply(calls=[READ]), reply("ok")])
    state = world.worker(model).run(TASK)
    assert state.status is TaskStatus.DONE
    (returned,) = [e for e in world.events() if isinstance(e, ToolReturned)]
    assert not returned.ok
    assert returned.content.startswith("tool output could not be stored: ")
    assert stored_events_encode(world)


def test_a_write_outcome_that_cannot_be_stored_stays_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    worker = to_approval(world, model)
    approve(world)
    monkeypatch.setattr(world.registry, "execute", lambda action, key: "done \ud83d")
    worker.run(TASK)
    (unknown,) = [e for e in world.events() if isinstance(e, ActionOutcomeUnknown)]
    assert unknown.reason.startswith("outcome could not be stored: ")
    assert not [e for e in world.events() if isinstance(e, ActionCommitted)]
    assert stored_events_encode(world)


def test_a_decision_copied_onto_a_later_request_is_refused_at_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    again = ToolCall("c3", "set_field", {"ref": "a", "value": "1"})
    model = ScriptedModel([reply(calls=[WRITE]), reply(calls=[again]), reply("done")])
    executed: list[str] = []

    def execute(action: Action, key: str) -> str:
        # The target keeps its version, so the second proposal is byte-identical to the first.
        executed.append(key)
        return "set a"

    monkeypatch.setattr(world.registry, "execute", execute)
    worker = to_approval(world, model)
    approve(world)
    state = worker.run(TASK)
    assert state.status is TaskStatus.AWAITING_APPROVAL
    assert len(executed) == 1
    (first,) = [e for e in world.events() if isinstance(e, ApprovalDecided)]
    (open_request,) = [k for k, e in state.outstanding.items() if isinstance(e, RequestApproval)]
    assert state.plan_hash == first.plan_hash
    copy = replace(first, event_id="copied", request_id=open_request)
    world.store.append_external(TASK, copy, expected_version=state.version)
    state = worker.run(TASK)
    assert len(executed) == 1, "the copied decision authorized a second write"
    (refused,) = [e for e in world.events() if isinstance(e, ActionRejected)]
    assert "answers request" in refused.reason
    assert state.status is TaskStatus.NEEDS_ATTENTION


def test_the_dispatch_marker_names_its_approval_and_index() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    worker = to_approval(world, model)
    approve(world)
    worker.run(TASK)
    (decision,) = [e for e in world.events() if isinstance(e, ApprovalDecided)]
    (marker,) = [e for e in world.events() if isinstance(e, ActionDispatched)]
    assert (marker.approval_id, marker.index) == (decision.approval_id, 0)


class DirectWriteStore(MemoryStore):
    """Appends external events unchecked, like a write straight into the database."""

    def append_external(self, task_id: str, event: Any, *, expected_version: int) -> int:
        stored = self._write(task_id, [event], expected_version, EXTERNAL_EPOCH, fenced=False)
        self._notify(task_id, stored)
        return expected_version + 1


def test_a_forged_absent_does_not_repeat_the_write(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World(store=DirectWriteStore())
    model = ScriptedModel([reply(calls=[WRITE]), reply("written"), reply("again")])
    executed: list[str] = []

    def execute(action: Action, key: str) -> str:
        executed.append(key)
        return "set a"

    monkeypatch.setattr(world.registry, "execute", execute)
    to_approval(world, model)
    approve(world)
    forged: list[str] = []

    def forge(point: str, worker: Worker) -> None:
        # After the target applied the write and before the worker records it.
        if point != "after_execute" or forged:
            return
        state = fold(TASK, world.events(), world.cfg)
        key = state.action_keys[0]
        forged.append(key)
        unknown = ActionOutcomeUnknown("forged-1", 1, key, "forged")
        absent = ReconcileResolved("forged-2", 1, key, Outcome.ABSENT)
        world.store.append_external(TASK, unknown, expected_version=state.version)
        world.store.append_external(TASK, absent, expected_version=state.version + 1)

    state = world.worker(model, worker_id="w2", hook=forge).run(TASK)
    assert forged, "the forged events were never appended"
    assert executed == forged, "a forged ABSENT re-ran the write"
    (refused,) = [e for e in world.events() if isinstance(e, ActionRejected)]
    assert refused.reason.startswith("approval invalid: already used")
    assert state.status is TaskStatus.NEEDS_ATTENTION


def test_a_squatted_event_id_stops_the_run_instead_of_repeating_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    executed: list[str] = []

    def execute(action: Action, key: str) -> str:
        executed.append(key)
        return "set a"

    monkeypatch.setattr(world.registry, "execute", execute)
    to_approval(world, model)
    approve(world)
    state = fold(TASK, world.events(), world.cfg)
    (eid,) = [k for k, e in state.outstanding.items() if isinstance(e, ExecuteAction)]
    epoch = 2  # the first run held epoch 1, so the next lease is epoch 2
    marker_id, commit_id = (
        f"{eid}/{kind}/{epoch}" for kind in ("ActionDispatched", "ActionCommitted")
    )
    for n, event_id in enumerate((marker_id, commit_id)):
        squat = ApprovalDecided(event_id, 1, "x", "no-such-request", Decision.REJECT, "s", "m", 2)
        world.store.append_external(TASK, squat, expected_version=state.version + n)
    conflict: EventIdConflict | None = None
    try:
        world.worker(model, worker_id="w2").run(TASK, max_effects=20)
    except EventIdConflict as exc:
        conflict = exc
    assert executed == [], f"the worker wrote {len(executed)} times under one approval"
    assert conflict is not None
    assert conflict.event_id == marker_id
    assert world.store.lease(TASK) is None


class AckLostStore(MemoryStore):
    """Stores one tool result, then reports its id as a duplicate.

    That is what a client sees when it retries after a lost acknowledgement; the stored copy
    carries an earlier timestamp than the retry.
    """

    def __init__(self) -> None:
        super().__init__()
        self.lost = 0

    def append(
        self, task_id: str, events: Sequence[Event], *, expected_version: int, epoch: int
    ) -> int:
        if self.lost or not any(isinstance(e, ToolReturned) for e in events):
            return super().append(task_id, events, expected_version=expected_version, epoch=epoch)
        self.lost += 1
        earlier = [replace(e, at=e.at - 1) for e in events]
        super().append(task_id, earlier, expected_version=expected_version, epoch=epoch)
        raise DuplicateEvent(events[0].event_id)


class EarlierMarkerStore(MemoryStore):
    """Stores a dispatch marker 2 s earlier than asked, then reports its id as a duplicate."""

    def append(
        self, task_id: str, events: Sequence[Event], *, expected_version: int, epoch: int
    ) -> int:
        if not any(isinstance(e, ActionDispatched) for e in events):
            return super().append(task_id, events, expected_version=expected_version, epoch=epoch)
        earlier = [replace(e, at=e.at - 2_000) for e in events]
        super().append(task_id, earlier, expected_version=expected_version, epoch=epoch)
        raise DuplicateEvent(events[0].event_id)


def test_the_call_is_timed_from_the_marker_in_the_log() -> None:
    world = World(store=EarlierMarkerStore())
    world.clock.now = 10_000
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    to_approval(world, model)
    approve(world)
    state = world.worker(model, worker_id="w2").run(TASK)
    (marker,) = [e for e in world.events() if isinstance(e, ActionDispatched)]
    assert world.clock.now - marker.at > LEASE_MARGIN_MS
    assert world.target.commits == [], "the call started after its window, timed from the log"
    assert state.action_states == (ActionState.DISPATCHED,)


def test_a_duplicate_of_the_workers_own_event_is_accepted() -> None:
    store = AckLostStore()
    world = World(store=store)
    state = world.worker(ScriptedModel([reply(calls=[READ]), reply("all done")])).run(TASK)
    assert store.lost == 1
    assert state.status is TaskStatus.DONE


def test_marker_written_after_the_approval_expired_skips_the_call() -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    to_approval(world, model)
    approve(world, ttl_ms=1_000)

    def pause(point: str, worker: Worker) -> None:
        if point == "before_dispatch":
            world.clock.now += 1_500

    state = world.worker(model, worker_id="w2", hook=pause).run(TASK)
    assert world.target.commits == []
    assert isinstance(world.events()[-1], ActionDispatched)
    assert state.action_states == (ActionState.DISPATCHED,)
    (dispatched,) = [e for e in world.events() if isinstance(e, ActionDispatched)]
    world.clock.now = dispatched.at + world.cfg.execute_timeout_ms + LEASE_MARGIN_MS + 1
    state = world.worker(model, worker_id="w3").run(TASK)
    assert state.status is TaskStatus.AWAITING_APPROVAL
    assert world.target.commits == []
    assert len(world.approval_sink.requests) == 2


def test_a_slow_approval_lookup_after_the_marker_skips_the_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    model = ScriptedModel([reply(calls=[WRITE]), reply("written")])
    to_approval(world, model)
    approve(world)
    lookup = world.approvals.get

    def slow_get(approval_id: str) -> ApprovalRecord | None:
        world.clock.now += 5_000  # a stalled database round trip
        return lookup(approval_id)

    monkeypatch.setattr(world.approvals, "get", slow_get)
    state = world.worker(model, worker_id="w2").run(TASK)
    assert world.target.commits == []
    assert isinstance(world.events()[-1], ActionDispatched)
    assert state.action_states == (ActionState.DISPATCHED,)


def test_absent_exactly_at_the_end_of_the_window_is_not_trusted() -> None:
    world = World()
    worker = park_unknown(world)
    world.clock.now = world.cfg.execute_timeout_ms + LEASE_MARGIN_MS
    worker.run(TASK)
    outcomes = [e.outcome for e in world.events() if isinstance(e, ReconcileResolved)]
    assert outcomes == [Outcome.STILL_UNKNOWN, Outcome.STILL_UNKNOWN]
    assert world.target.commits == []
