"""The simulator's own machinery: wiring, halting at the first violation, fault counters."""

from __future__ import annotations

from sluice.core.model import TERMINAL, Action, TaskStatus
from sluice.testkit.mockext import MockExternal
from sluice.testkit.sim import Components, SimConfig, run_seed

FAULTS = {
    "crash",
    "pause_takeover",
    "timeout_after_commit",
    "timeout_before_commit",
    "refuse",
    "bump",
    "replay_approval",
    "late_approval",
    "cancel",
    "index_lag",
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
