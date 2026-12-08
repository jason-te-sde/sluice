"""Postgres event store and approval registry.

Every write to one task serializes on a row lock of ``sluice_tasks``. A lease row whose
``worker_id`` is empty records a released lease: the epoch survives so it never repeats.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from dataclasses import asdict
from importlib import resources
from typing import cast

import psycopg
from psycopg import errors

from sluice.approvals.records import ApprovalRecord
from sluice.core.canon import canonical_json
from sluice.core.codec import decode_event, encode_event
from sluice.core.events import Event, Submitted
from sluice.core.model import JSON, Action
from sluice.store.base import (
    EXTERNAL_EPOCH,
    DuplicateEvent,
    Lease,
    LeaseLost,
    StaleEpoch,
    StoredEvent,
    TaskExists,
    TaskNotFound,
    VersionConflict,
    check_external,
)

_RELEASED = ""


def migrate(dsn: str) -> None:
    """Create the sluice tables if they do not exist. Safe to run repeatedly."""
    ddl = resources.files("sluice.store").joinpath("schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(dsn) as conn:
        conn.execute(ddl.encode())


def _lock_task(conn: psycopg.Connection, task_id: str) -> None:
    row = conn.execute("SELECT 1 FROM sluice_tasks WHERE task_id=%s FOR UPDATE", (task_id,))
    if row.fetchone() is None:
        raise TaskNotFound(f"task {task_id!r} not found")


def _insert(conn: psycopg.Connection, task_id: str, seq: int, epoch: int, event: Event) -> None:
    conn.execute(
        "INSERT INTO sluice_events (task_id, seq, event_id, epoch, kind, body) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (task_id, seq, event.event_id, epoch, type(event).__name__, encode_event(event).decode()),
    )


class PostgresStore:
    """EventStore backed by Postgres; a connection is opened per operation."""

    def __init__(self, dsn: str) -> None:
        """Remember the connection string. Run ``migrate`` first."""
        self._dsn = dsn

    @property
    def dsn(self) -> str:
        """The connection string this store opens connections with."""
        return self._dsn

    def create_task(self, submitted: Submitted) -> None:
        """Store the submission as seq 1, epoch 0."""
        with psycopg.connect(self._dsn) as conn:
            try:
                conn.execute(
                    "INSERT INTO sluice_tasks (task_id, created_at_ms) VALUES (%s, %s)",
                    (submitted.task_id, time.time_ns() // 1_000_000),
                )
            except errors.UniqueViolation:
                raise TaskExists(f"task {submitted.task_id!r} already exists") from None
            _insert(conn, submitted.task_id, 1, 0, submitted)

    def read(self, task_id: str) -> list[StoredEvent]:
        """Return the whole log in seq order."""
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute(
                "SELECT seq, epoch, body FROM sluice_events WHERE task_id=%s ORDER BY seq",
                (task_id,),
            ).fetchall()
        if not rows:
            raise TaskNotFound(f"task {task_id!r} not found")
        return [StoredEvent(seq, epoch, decode_event(body.encode())) for seq, epoch, body in rows]

    def _write(
        self,
        task_id: str,
        events: Sequence[Event],
        expected_version: int,
        epoch: int,
        *,
        fenced: bool,
    ) -> None:
        with psycopg.connect(self._dsn) as conn:
            _lock_task(conn, task_id)
            if fenced:
                held = conn.execute(
                    "SELECT worker_id, epoch FROM sluice_leases WHERE task_id=%s", (task_id,)
                ).fetchone()
                if held is None or held[0] == _RELEASED or held[1] != epoch:
                    raise StaleEpoch(task_id, epoch, 0 if held is None else held[1])
            row = conn.execute(
                "SELECT coalesce(max(seq), 0) FROM sluice_events WHERE task_id=%s", (task_id,)
            ).fetchone()
            assert row is not None
            version = row[0]
            if expected_version != version:
                raise VersionConflict(expected_version, version)
            for i, event in enumerate(events):
                try:
                    with conn.transaction():
                        _insert(conn, task_id, version + i + 1, epoch, event)
                except errors.UniqueViolation as exc:
                    if exc.diag.constraint_name == "sluice_events_pkey":
                        raise VersionConflict(expected_version, version) from None
                    raise DuplicateEvent(event.event_id) from None

    def append(
        self, task_id: str, events: Sequence[Event], *, expected_version: int, epoch: int
    ) -> int:
        """Append events all-or-nothing, fenced by a held lease with an equal epoch."""
        self._write(task_id, events, expected_version, epoch, fenced=True)
        return expected_version + len(events)

    def append_external(self, task_id: str, event: Event, *, expected_version: int) -> int:
        """Append one event with epoch -1 and no lease. See ``check_external``."""
        check_external(event)
        self._write(task_id, [event], expected_version, EXTERNAL_EPOCH, fenced=False)
        return expected_version + 1

    def acquire_lease(
        self, task_id: str, worker_id: str, *, now_ms: int, ttl_ms: int
    ) -> Lease | None:
        """Grant a lease if none is held or the held one expired."""
        with psycopg.connect(self._dsn) as conn:
            _lock_task(conn, task_id)
            row = conn.execute(
                "SELECT worker_id, epoch, expires_at_ms FROM sluice_leases WHERE task_id=%s",
                (task_id,),
            ).fetchone()
            if row is not None and row[0] != _RELEASED and row[2] > now_ms:
                return None
            epoch = 1 if row is None else row[1] + 1
            conn.execute(
                "INSERT INTO sluice_leases (task_id, worker_id, epoch, expires_at_ms) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (task_id) DO UPDATE SET "
                "worker_id=EXCLUDED.worker_id, epoch=EXCLUDED.epoch, "
                "expires_at_ms=EXCLUDED.expires_at_ms",
                (task_id, worker_id, epoch, now_ms + ttl_ms),
            )
            return Lease(task_id, worker_id, epoch, now_ms + ttl_ms)

    def renew_lease(self, lease: Lease, *, now_ms: int, ttl_ms: int) -> Lease:
        """Extend a live lease, or raise LeaseLost."""
        with psycopg.connect(self._dsn) as conn:
            _lock_task(conn, lease.task_id)
            row = conn.execute(
                "SELECT worker_id, epoch, expires_at_ms FROM sluice_leases WHERE task_id=%s",
                (lease.task_id,),
            ).fetchone()
            if row is None or row[0] == _RELEASED or row[1] != lease.epoch or row[2] <= now_ms:
                raise LeaseLost(f"task {lease.task_id}: lease epoch {lease.epoch} is gone")
            conn.execute(
                "UPDATE sluice_leases SET expires_at_ms=%s WHERE task_id=%s",
                (now_ms + ttl_ms, lease.task_id),
            )
            return Lease(lease.task_id, row[0], lease.epoch, now_ms + ttl_ms)

    def release_lease(self, lease: Lease) -> None:
        """Give the lease up unless it was already replaced."""
        with psycopg.connect(self._dsn) as conn:
            _lock_task(conn, lease.task_id)
            conn.execute(
                "UPDATE sluice_leases SET worker_id=%s, expires_at_ms=0 "
                "WHERE task_id=%s AND epoch=%s",
                (_RELEASED, lease.task_id, lease.epoch),
            )

    def lease(self, task_id: str) -> Lease | None:
        """Return the held lease record, if any."""
        with psycopg.connect(self._dsn) as conn:
            _lock_task(conn, task_id)
            row = conn.execute(
                "SELECT worker_id, epoch, expires_at_ms FROM sluice_leases WHERE task_id=%s",
                (task_id,),
            ).fetchone()
        if row is None or row[0] == _RELEASED:
            return None
        return Lease(task_id, row[0], row[1], row[2])

    def task_ids(self) -> list[str]:
        """Return task ids in creation order."""
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute(
                "SELECT task_id FROM sluice_tasks ORDER BY created_at_ms, task_id"
            ).fetchall()
        return [r[0] for r in rows]


class PostgresApprovals:
    """ApprovalRegistry backed by Postgres."""

    def __init__(self, dsn: str) -> None:
        """Remember the connection string. Run ``migrate`` first."""
        self._dsn = dsn

    def put(self, record: ApprovalRecord) -> None:
        """Store or replace a record."""
        plan = canonical_json([cast("JSON", asdict(a)) for a in record.plan]).decode()
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "INSERT INTO sluice_approvals (approval_id, task_id, request_id, plan_hash, "
                "approver, decided_at_ms, expires_at_ms, plan, revoked) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (approval_id) DO UPDATE SET task_id=EXCLUDED.task_id, "
                "request_id=EXCLUDED.request_id, plan_hash=EXCLUDED.plan_hash, "
                "approver=EXCLUDED.approver, decided_at_ms=EXCLUDED.decided_at_ms, "
                "expires_at_ms=EXCLUDED.expires_at_ms, plan=EXCLUDED.plan, "
                "revoked=EXCLUDED.revoked",
                (
                    record.approval_id,
                    record.task_id,
                    record.request_id,
                    record.plan_hash,
                    record.approver,
                    record.decided_at,
                    record.expires_at,
                    plan,
                    record.revoked,
                ),
            )

    def get(self, approval_id: str) -> ApprovalRecord | None:
        """Return a record, or None if unknown."""
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute(
                "SELECT task_id, request_id, plan_hash, approver, decided_at_ms, expires_at_ms, "
                "plan, revoked FROM sluice_approvals WHERE approval_id=%s",
                (approval_id,),
            ).fetchone()
        if row is None:
            return None
        plan = tuple(Action(**a) for a in json.loads(row[6]))
        return ApprovalRecord(
            approval_id, row[0], row[1], row[2], row[3], row[4], row[5], plan, row[7]
        )

    def revoke(self, approval_id: str) -> None:
        """Mark a record revoked. Unknown ids are ignored."""
        with psycopg.connect(self._dsn) as conn:
            conn.execute(
                "UPDATE sluice_approvals SET revoked=true WHERE approval_id=%s", (approval_id,)
            )
