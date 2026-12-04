"""Each deliberately broken component must turn the simulator red on the invariant it targets."""

from __future__ import annotations

import os

import pytest

from sluice.testkit.flaws import ALL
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
}


def test_every_flaw_has_an_expectation() -> None:
    assert set(ALL) == set(EXPECTED)


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_flaw_turns_suite_red(name: str) -> None:
    n = int(os.environ.get("SLUICE_FLAW_SEEDS", "200"))
    for seed in range(n):
        r = run_seed(SimConfig(seed=seed), ALL[name]())
        if any(v.code in EXPECTED[name] for v in r.violations):
            return
    pytest.fail(f"{name}: no seed in 0..{n - 1} produced {sorted(EXPECTED[name])}")
