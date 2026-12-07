"""Seed sweep: the real components hold R1-R8 under every injected fault."""

from __future__ import annotations

import os
from collections import Counter

import pytest

from sluice.approvals.verify import OTHER_REQUEST, REUSED
from sluice.core.events import ActionDispatched, ActionRejected, ReconcileResolved
from sluice.core.model import Outcome, TaskStatus
from sluice.testkit.sim import (
    WORKER_HOOK_POINTS,
    SimConfig,
    SimResult,
    run_seed,
    unstorable_events,
)


def assert_clean(results: list[SimResult]) -> None:
    bad = [(r.seed, r.violations[0]) for r in results if r.violations]
    assert not bad, f"first failing seed {bad[0][0]}: {bad[0][1]}"
    # A result stored in its error form breaks no invariant, so it is checked here.
    errors = [(r.seed, unstorable_events(r.events)) for r in results]
    errors = [(seed, found) for seed, found in errors if found]
    assert not errors, f"seed {errors[0][0]} stored a result as an error: {errors[0][1][0]}"


@pytest.mark.soak
def test_soak_seeds_hold_all_invariants() -> None:
    n = int(os.environ.get("SLUICE_SOAK_SEEDS", "50"))
    assert_clean([run_seed(SimConfig(seed=s)) for s in range(n)])


@pytest.mark.soak
def test_soak_grant_checks_never_refuse_a_legitimate_write() -> None:
    # Without rebound replays nothing forges a grant, so a refusal by the request or reuse
    # check would be a false alarm. It breaks no invariant (the task only stops), hence
    # this separate check, over every hook point a pause may hit. It is capped at 1,000
    # seeds so the nightly 5,000-seed run stays well inside its job timeout.
    n = min(int(os.environ.get("SLUICE_SOAK_SEEDS", "50")), 1_000)
    results = [
        run_seed(SimConfig(seed=s, p_rebound_replay=0.0, pause_within_lease_at=WORKER_HOOK_POINTS))
        for s in range(n)
    ]
    assert_clean(results)
    false_alarms = [
        (r.seed, se.event.reason)
        for r in results
        for se in r.events
        if isinstance(se.event, ActionRejected)
        and (REUSED in se.event.reason or OTHER_REQUEST in se.event.reason)
    ]
    assert not false_alarms, f"seed {false_alarms[0][0]}: {false_alarms[0][1]}"
    dispatches = sum(isinstance(se.event, ActionDispatched) for r in results for se in r.events)
    absent = sum(
        isinstance(se.event, ReconcileResolved) and se.event.outcome is Outcome.ABSENT
        for r in results
        for se in r.events
    )
    assert dispatches > n, dispatches
    assert absent > 0, "no reconcile found a write absent, so no re-dispatch was checked"


@pytest.mark.soak
def test_soak_exercises_the_hard_paths() -> None:
    results = [run_seed(SimConfig(seed=s)) for s in range(50)]
    fired: Counter[str] = sum((r.faults_fired for r in results), Counter())
    for fault in (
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
        "repeat_plan",
    ):
        assert fired[fault] > 0, fault
    statuses = {r.final_status for r in results}
    assert {TaskStatus.DONE, TaskStatus.NEEDS_ATTENTION, TaskStatus.CANCELLED} <= statuses


@pytest.mark.soak
def test_soak_small_step_budget() -> None:
    results = [run_seed(SimConfig(seed=s, max_steps=4)) for s in range(50)]
    assert_clean(results)
    exhausted = [
        r
        for r in results
        if r.final_status is TaskStatus.FAILED and r.summary.startswith("step budget exceeded")
    ]
    assert len(exhausted) >= 5


def test_same_seed_same_result() -> None:
    first = run_seed(SimConfig(seed=11))
    again = run_seed(SimConfig(seed=11))
    assert first == again
    assert len(first.events) > 5
    assert first != run_seed(SimConfig(seed=12))


@pytest.mark.soak
def test_soak_pause_at_every_hook() -> None:
    # A pause within the lease may come at any hook point, including between the
    # approval check and the dispatch marker. Seeds 81, 155 and 158 found that gap.
    results = [
        run_seed(SimConfig(seed=s, pause_within_lease_at=WORKER_HOOK_POINTS)) for s in range(200)
    ]
    assert_clean(results)
    assert sum(r.faults_fired["pause_within_lease"] for r in results) > 0
