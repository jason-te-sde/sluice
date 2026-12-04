"""Helpers to run, watch and kill ``crashdemo`` worker processes."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Sequence

import psycopg

from sluice.core.model import JSON
from sluice.store.postgres import PostgresStore

LEASE_MARGIN_MS = 50
POLL_S = 0.002


class Child:
    """A running ``crashdemo`` process whose output is read line by line with a deadline."""

    def __init__(self, dsn: str, task_id: str, extra: Sequence[str]) -> None:
        """Start ``python -m sluice.testkit.crashdemo`` on a task with extra options."""
        cmd = [
            sys.executable,
            "-m",
            "sluice.testkit.crashdemo",
            "--dsn",
            dsn,
            "--task",
            task_id,
            *extra,
        ]
        self.spawned_ns = time.time_ns()
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0
        )
        self._buffer = b""
        self.tail: list[str] = []

    def alive(self) -> bool:
        """Return whether the process is still running."""
        return self._proc.poll() is None

    def returncode(self) -> int | None:
        """Return the exit status, or None while running."""
        return self._proc.poll()

    def read_line(self, timeout_s: float) -> str | None:
        """Return the next output line, or None on end of output or timeout."""
        assert self._proc.stdout is not None
        fd = self._proc.stdout.fileno()
        deadline = time.monotonic() + timeout_s
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                return None
            chunk = os.read(fd, 4096)
            if not chunk:
                return None
            self._buffer += chunk
        raw, _, self._buffer = self._buffer.partition(b"\n")
        line = raw.decode(errors="replace").strip()
        self.tail = [*self.tail[-9:], line]
        return line

    def read_until(self, prefix: str, timeout_s: float) -> str | None:
        """Return the first output line that starts with ``prefix``, or None."""
        deadline = time.monotonic() + timeout_s
        while (remaining := deadline - time.monotonic()) > 0:
            line = self.read_line(remaining)
            if line is None:
                return None
            if line.startswith(prefix):
                return line
        return None

    def wait(self, timeout_s: float) -> int | None:
        """Wait for the process to exit; return its status, or None on timeout."""
        try:
            return self._proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return None

    def kill(self) -> None:
        """Send SIGKILL, reap the process and close the pipe."""
        if self._proc.poll() is None:
            self._proc.send_signal(signal.SIGKILL)
        self._proc.wait()
        if self._proc.stdout is not None:
            self._proc.stdout.close()


def parse_timing(line: str) -> dict[str, int]:
    """Parse a ``timing {...}`` line printed by ``crashdemo --timing``."""
    data: dict[str, JSON] = json.loads(line.removeprefix("timing "))
    return {k: int(str(v)) for k, v in data.items()}


def count_events(conn: psycopg.Connection, task_id: str) -> int:
    """Return how many events a task's log holds."""
    row = conn.execute("SELECT count(*) FROM sluice_events WHERE task_id=%s", (task_id,))
    found = row.fetchone()
    assert found is not None
    return int(found[0])


def wait_lease_expired(store: PostgresStore, task_id: str) -> None:
    """Block until the task's lease has expired, plus a small margin."""
    while True:
        lease = store.lease(task_id)
        if lease is None:
            return
        remaining_ms = lease.expires_at + LEASE_MARGIN_MS - time.time_ns() // 1_000_000
        if remaining_ms <= 0:
            return
        time.sleep(min(remaining_ms / 1000, 0.05))
