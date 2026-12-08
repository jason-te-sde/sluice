"""Each deliberately broken component must turn the simulator red on the invariant it targets."""

from __future__ import annotations

import os
from typing import Any

import pytest

from sluice.approvals.verify import OTHER_REQUEST, REUSED
from sluice.core.events import ActionRejected
from sluice.testkit.flaws import ALL, DEFENDED
from sluice.testkit.sim import SimConfig, run_seed

EXPECTED = {
    "blind_retry": {"R7", "R1"},
    "no_request_binding": {"R2"},
    "loose_approval_binding": {"R2"},
    "unfenced_lease": {"R3", "R1"},
    "replay_resends": {"R1"},
    "ignore_cancel": {"R8"},
    "drop_tool_result": {"R5"},
    "trust_search_index": {"R1"},
    "unchecked_grant": {"R2"},
    "trust_duplicate_event": {"R1"},
}

# Cancels are rare at the default rate, so ignore_cancel needs a cancel-heavy profile, and
# event ids are taken from outside only in the squat profile.
# no_request_binding runs without rebound replays, which the real kernel accepts too, so
# what the suite catches is the flawed kernel accepting unchanged replays.
PROFILE: dict[str, dict[str, Any]] = {
    "ignore_cancel": {"p_cancel": 0.04},
    "no_request_binding": {"p_rebound_replay": 0.0},
    "trust_duplicate_event": {"p_squat_event_id": 0.3},
}

# The words of the real worker's refusal that stops each defended flaw.
STOPPED_BY = {
    "blind_retry": REUSED,
    "replay_resends": REUSED,
    "no_request_binding": OTHER_REQUEST,
}


def test_every_flaw_has_an_expectation() -> None:
    assert set(ALL) == set(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_flaw_turns_suite_red(name: str) -> None:
    n = int(os.environ.get("SLUICE_FLAW_SEEDS", "200"))
    for seed in range(n):
        r = run_seed(SimConfig(seed=seed, **PROFILE.get(name, {})), ALL[name]())
        if any(v.code in EXPECTED[name] for v in r.violations):
            return
    pytest.fail(f"{name}: no seed in 0..{n - 1} produced {sorted(EXPECTED[name])}")


def test_every_defended_flaw_names_its_refusal() -> None:
    assert set(DEFENDED) == set(STOPPED_BY)
    assert set(DEFENDED) <= set(ALL)


@pytest.mark.parametrize("name", sorted(STOPPED_BY))
def test_the_real_worker_stops_a_defended_flaw(name: str) -> None:
    n = int(os.environ.get("SLUICE_DEFENDED_SEEDS", "40"))
    refused = 0
    for seed in range(n):
        r = run_seed(SimConfig(seed=seed, **PROFILE.get(name, {})), DEFENDED[name]())
        assert not r.violations, f"{name}, seed {seed}: {r.violations[0]}"
        refused += sum(
            isinstance(se.event, ActionRejected) and STOPPED_BY[name] in se.event.reason
            for se in r.events
        )
    assert refused > 0, f"{name}: the worker's check never fired in seeds 0..{n - 1}"
