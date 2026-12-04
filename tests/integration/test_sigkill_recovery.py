from __future__ import annotations

import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

import psycopg
import pytest

from sluice.core.events import ReconcileResolved
from sluice.core.model import TaskStatus
from sluice.core.step import fold
from sluice.store.postgres import PostgresStore
from sluice.testkit.crashdemo import demo_config

pytestmark = pytest.mark.integration

SRC = str(Path(__file__).resolve().parents[2] / "src")
LEASE_TTL_S = 1.5


def _start(dsn: str, task: str, seed: int) -> subprocess.Popen[str]:
    env = {**os.environ, "PYTHONPATH": SRC}
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "sluice.testkit.crashdemo",
            "--dsn",
            dsn,
            "--task",
            task,
            "--seed",
            str(seed),
        ],
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )


def _wait_ready(proc: subprocess.Popen[str]) -> None:
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"


@pytest.mark.parametrize("seed", range(10))
def test_sigkill_mid_task_never_commits_twice(dsn: str, seed: int) -> None:
    task = f"crash-{seed}"
    rng = random.Random(seed)
    first = _start(dsn, task, seed)
    _wait_ready(first)
    time.sleep(rng.uniform(0.05, 0.4))
    killed_live = first.poll() is None
    first.send_signal(signal.SIGKILL)
    first.wait()
    time.sleep(LEASE_TTL_S + 0.1)

    second = _start(dsn, task, seed)
    out, _ = second.communicate(timeout=60)
    assert second.returncode == 0, out
    assert out.strip().splitlines()[-1] == "done"

    events = [se.event for se in PostgresStore(dsn).read(task)]
    assert fold(task, events, demo_config()).status is TaskStatus.DONE
    with psycopg.connect(dsn) as conn:
        keys = [r[0] for r in conn.execute("SELECT key FROM sluice_mock_commits")]
    reconciled = sum(isinstance(e, ReconcileResolved) for e in events)
    print(  # noqa: T201
        f"seed={seed} killed_live={killed_live} events={len(events)} "
        f"reconciled={reconciled} commits={len(keys)}"
    )
    assert len(keys) == 3
    assert len(set(keys)) == 3
