from __future__ import annotations

import contextlib
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

import psycopg
import pytest

from sluice.core.events import ActionDispatched, ReconcileResolved
from sluice.core.model import TERMINAL, ActionState, TaskStatus
from sluice.core.step import fold
from sluice.store.postgres import PostgresStore
from sluice.testkit.crashdemo import demo_config

pytestmark = pytest.mark.integration

SRC = str(Path(__file__).resolve().parents[2] / "src")
LEASE_TTL_S = 1.5
EXPECTED_EVENTS = 12  # submit, model, prepared, approval, 3 x (dispatch, commit), model, done
POLL_S = 0.003
WAIT_S = 30.0

# Filled in as seeds run: all seeds seen, and those whose recovery went through reconcile.
SEEN_SEEDS: set[int] = set()
RECONCILED_SEEDS: set[int] = set()


def _start(dsn: str, task: str, seed: int) -> subprocess.Popen[str]:
    env = {**os.environ, "PYTHONPATH": SRC}
    cmd = [sys.executable, "-m", "sluice.testkit.crashdemo", "--dsn", dsn, "--task", task]
    return subprocess.Popen(
        [*cmd, "--seed", str(seed)],
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )


def _stop(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait()
    if proc.stdout is not None:
        proc.stdout.close()


def _wait_events(store: PostgresStore, task: str, count: int) -> None:
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        with contextlib.suppress(Exception):
            if len(store.read(task)) >= count:
                return
        time.sleep(POLL_S)
    raise AssertionError(f"task {task} never reached {count} events")


@pytest.mark.parametrize("seed", range(10))
def test_sigkill_mid_task_never_commits_twice(dsn: str, seed: int) -> None:
    task = f"crash-{seed}"
    store = PostgresStore(dsn)
    kill_after = random.Random(seed).randint(3, EXPECTED_EVENTS - 3)

    first = _start(dsn, task, seed)
    try:
        assert first.stdout is not None
        assert first.stdout.readline().strip() == "ready"
        _wait_events(store, task, kill_after)
        first.send_signal(signal.SIGKILL)
        first.wait()
    finally:
        _stop(first)
    killed = [se.event for se in store.read(task)]
    assert fold(task, killed, demo_config()).status not in TERMINAL
    time.sleep(LEASE_TTL_S + 0.1)

    second = _start(dsn, task, seed)
    try:
        out, _ = second.communicate(timeout=60)
        assert second.returncode == 0, out
    finally:
        _stop(second)
    assert out.strip().splitlines()[-1] == "done"

    events = [se.event for se in store.read(task)]
    state = fold(task, events, demo_config())
    assert state.status is TaskStatus.DONE
    assert state.action_states
    assert all(s is ActionState.COMMITTED for s in state.action_states)
    planned = {e.key for e in events if isinstance(e, ActionDispatched)}
    assert len(planned) == 3
    with psycopg.connect(dsn) as conn:
        committed = [r[0] for r in conn.execute("SELECT key FROM sluice_mock_commits")]
    assert sorted(committed) == sorted(planned)
    reconciled = sum(isinstance(e, ReconcileResolved) for e in events)
    if reconciled:
        RECONCILED_SEEDS.add(seed)
    print(  # noqa: T201
        f"seed={seed} kill_after={kill_after} killed_at={len(killed)} "
        f"events={len(events)} reconciled={reconciled} commits={len(committed)}"
    )
    SEEN_SEEDS.add(seed)
    if len(SEEN_SEEDS) == 10:
        assert RECONCILED_SEEDS, "no seed was killed inside the dispatched window"
