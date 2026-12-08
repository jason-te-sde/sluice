"""The simulator's own machinery: wiring, halting at the first violation, fault counters."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from sluice.approvals.records import ApprovalRecord, ApprovalRegistry
from sluice.core.events import ActionRejected, ModelReplied
from sluice.core.model import TERMINAL, Action, Message, TaskStatus, ToolSpec
from sluice.models.base import ModelAdapter, ModelReply
from sluice.store.base import StoredEvent
from sluice.store.memory import MemoryStore
from sluice.testkit.mockext import MockExternal
from sluice.testkit.sim import Components, SimConfig, SimResult, run_seed, unstorable_events
from sluice.worker.pump import LEASE_MARGIN_MS, Worker

FAULTS = {
    "repeat_plan",
    "crash",
    "pause_takeover",
    "pause_within_lease",
    "timeout_after_commit",
    "timeout_before_commit",
    "refuse",
    "bump",
    "replay_approval",
    "replay_to_open_request",
    "rebound_replay",
    "late_approval",
    "cancel",
    "index_lag",
    "timeout_lands_late",
    "squat_event_id",
}


class EchoingTarget(MockExternal):
    """Applies every field write twice under the same key."""

    def execute_set(self, action: Action, key: str) -> str:
        result = super().execute_set(action, key)
        self.commits.append(self.commits[-1])
        return result


def test_faults_fired_has_exactly_the_named_keys() -> None:
    result = run_seed(SimConfig(seed=3))
    assert set(result.faults_fired) == FAULTS


def test_a_clean_run_ends_quiescent_without_violations() -> None:
    result = run_seed(SimConfig(seed=0))
    assert result.violations == ()
    assert result.final_status in TERMINAL | {TaskStatus.NEEDS_ATTENTION}
    assert result.events[0].seq == 1


def test_a_target_applying_writes_twice_stops_the_run_at_r1() -> None:
    components = Components(external_cls=EchoingTarget)
    for seed in range(30):
        result = run_seed(SimConfig(seed=seed), components)
        if result.violations:
            assert [v.code for v in result.violations] == ["R1"]
            assert result.violations[0].seq == result.events[-1].seq
            return
    raise AssertionError("no seed in 0..29 committed a set_field write")


def first_violation(components: Components, seeds: int = 100) -> SimResult:
    for seed in range(seeds):
        result = run_seed(SimConfig(seed=seed), components)
        if result.violations:
            return result
    raise AssertionError(f"no seed in 0..{seeds - 1} produced a violation")


class ForgetfulStore(MemoryStore):
    """Hands model replies back without their token counts."""

    def read(self, task_id: str) -> list[StoredEvent]:
        return [
            replace(se, event=replace(se.event, input_tokens=0))
            if isinstance(se.event, ModelReplied)
            else se
            for se in super().read(task_id)
        ]


def test_a_store_losing_data_on_read_back_is_caught_as_r4() -> None:
    result = first_violation(Components(store_factory=ForgetfulStore), seeds=5)
    assert {v.code for v in result.violations} == {"R4"}


class NeverExpires:
    """An approval registry whose records never lapse."""

    def __init__(self, inner: ApprovalRegistry) -> None:
        self._inner = inner

    def get(self, approval_id: str) -> ApprovalRecord | None:
        record = self._inner.get(approval_id)
        return None if record is None else replace(record, expires_at=2**62)

    def put(self, record: ApprovalRecord) -> None:
        self._inner.put(record)

    def revoke(self, approval_id: str) -> None:
        self._inner.revoke(approval_id)


class ExpiryBlindWorker(Worker):
    """Executes on approvals that have expired."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs["approvals"] = NeverExpires(kwargs["approvals"])
        super().__init__(**kwargs)


def test_a_worker_ignoring_approval_expiry_is_caught_as_r2() -> None:
    result = first_violation(Components(worker_cls=ExpiryBlindWorker))
    first = result.violations[0]
    assert first.code == "R2"
    assert "after the approval expired" in first.detail


class HastyWorker(Worker):
    """Trusts an absent reconcile result immediately, ignoring the execute window."""

    def __init__(self, **kwargs: Any) -> None:
        # ABSENT is trusted after dispatched_at + execute_timeout_ms + LEASE_MARGIN_MS, so a
        # timeout of minus the margin trusts it right after dispatch.
        kwargs["cfg"] = replace(kwargs["cfg"], execute_timeout_ms=-LEASE_MARGIN_MS)
        super().__init__(**kwargs)


def test_a_worker_trusting_absent_inside_the_execute_window_is_caught_as_r1() -> None:
    result = first_violation(Components(worker_cls=HastyWorker))
    assert result.violations[0].code == "R1"


def test_effects_per_round_max_changes_the_schedule_and_stays_clean() -> None:
    assert SimConfig(seed=0).effects_per_round_max == 3
    single = run_seed(SimConfig(seed=7, effects_per_round_max=1))
    several = run_seed(SimConfig(seed=7))
    assert not single.violations
    assert not several.violations
    assert single != several


class NaNModel:
    """Adds a NaN to every write call the wrapped model proposes."""

    provider = "nan"

    def __init__(self, inner: ModelAdapter) -> None:
        self._inner = inner

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        reply = self._inner.complete(model, system, messages, tools)
        calls = tuple(
            replace(c, args={**c.args, "n": float("nan")}) if c.tool != "get_object" else c
            for c in reply.tool_calls
        )
        return replace(reply, tool_calls=calls)


class NaNModelWorker(Worker):
    """Runs the simulator's model through NaNModel."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs["model"] = NaNModel(kwargs["model"])
        super().__init__(**kwargs)


def test_results_stored_as_errors_are_found_even_when_no_invariant_breaks() -> None:
    for seed in range(20):
        result = run_seed(SimConfig(seed=seed), Components(worker_cls=NaNModelWorker))
        assert result.violations == ()
        if unstorable_events(result.events):
            return
    raise AssertionError("no seed in 0..19 proposed a write")


def test_a_clean_run_stores_no_result_as_an_error() -> None:
    assert unstorable_events(run_seed(SimConfig(seed=0)).events) == []


def test_a_replay_rebound_to_the_open_request_is_refused() -> None:
    results = [run_seed(SimConfig(seed=seed)) for seed in range(40)]
    bad = [(r.seed, r.violations[0]) for r in results if r.violations]
    assert not bad, f"first failing seed {bad[0][0]}: {bad[0][1]}"
    assert sum(r.faults_fired["rebound_replay"] for r in results) > 0
    refused = [
        r.seed
        for r in results
        if any(
            isinstance(se.event, ActionRejected) and "answers request" in se.event.reason
            for se in r.events
        )
    ]
    assert refused, "no rebound replay reached the execution-time check"


def test_squatted_event_ids_stop_the_run_without_violations() -> None:
    results = [run_seed(SimConfig(seed=seed, p_squat_event_id=0.3)) for seed in range(60)]
    bad = [(r.seed, r.violations[0]) for r in results if r.violations]
    assert not bad, f"first failing seed {bad[0][0]}: {bad[0][1]}"
    assert sum(r.faults_fired["squat_event_id"] for r in results) > 0
    stopped = [r for r in results if r.stopped_by]
    assert stopped, "no squat reached the worker's append"
    assert all("/ActionDispatched/" in r.stopped_by for r in stopped), stopped[0].stopped_by
