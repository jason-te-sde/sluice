from __future__ import annotations

import threading

import psycopg
import pytest

from sluice.approvals.records import ApprovalRecord
from sluice.core.canon import plan_hash
from sluice.core.codec import encode_event
from sluice.core.events import ActionsPrepared, Cancelled, Submitted, TimerFired
from sluice.core.model import Action
from sluice.store.base import EventStore, StaleEpoch, VersionConflict
from sluice.store.postgres import PostgresApprovals, PostgresStore, migrate
from tests.store_contract import StoreContract

pytestmark = pytest.mark.integration

KEY = b"k" * 16


class TestPostgresStore(StoreContract):
    @pytest.fixture(autouse=True)
    def _bind_dsn(self, dsn: str) -> None:
        self.dsn = dsn

    def make_store(self) -> EventStore:
        return PostgresStore(self.dsn)

    def test_event_bytes_round_trip_unicode(self) -> None:
        store = PostgresStore(self.dsn)
        store.create_task(Submitted("s", 1, "t1", "go", "m", ()))
        lease = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=1_000)
        assert lease is not None
        actions = (
            Action("c1", "set_field", {"t": "é", "l": [1, None]}, "ref", "3"),
            Action("c2", "set_field", {"t": "Ωß", "n": {"x": [None, "ü"]}}, None, None),
        )
        written = ActionsPrepared("p1", 2, "e1", actions)
        store.append("t1", [written], expected_version=1, epoch=lease.epoch)
        read = store.read("t1")[-1].event
        assert isinstance(read, ActionsPrepared)
        assert encode_event(read) == encode_event(written)
        assert plan_hash(KEY, read.actions) == plan_hash(KEY, actions)

    def test_concurrent_appends_one_wins(self) -> None:
        store = PostgresStore(self.dsn)
        store.create_task(Submitted("s", 1, "t1", "go", "m", ()))
        barrier = threading.Barrier(2)
        results: list[object] = []

        def worker(name: str) -> None:
            barrier.wait()
            try:
                results.append(
                    store.append_external("t1", Cancelled(name, 2, "x"), expected_version=1)
                )
            except VersionConflict as exc:
                results.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sorted(type(r).__name__ for r in results) == ["VersionConflict", "int"]
        assert len(store.read("t1")) == 2

    def test_old_epoch_append_rejected_after_takeover(self) -> None:
        store = PostgresStore(self.dsn)
        store.create_task(Submitted("s", 1, "t1", "go", "m", ()))
        old = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=100)
        assert old is not None
        new = store.acquire_lease("t1", "w2", now_ms=100, ttl_ms=100)
        assert new is not None
        with pytest.raises(StaleEpoch):
            store.append("t1", [TimerFired("late", 2, "x")], expected_version=1, epoch=old.epoch)
        assert len(store.read("t1")) == 1

    def test_migrate_is_idempotent(self) -> None:
        migrate(self.dsn)
        migrate(self.dsn)
        with psycopg.connect(self.dsn) as conn:
            row = conn.execute("SELECT count(*) FROM sluice_tasks").fetchone()
        assert row == (0,)


def test_postgres_approvals_round_trip(dsn: str) -> None:
    approvals = PostgresApprovals(dsn)
    plan = (
        Action("c1", "set_field", {"t": "é", "l": [1, None]}, "ref", "3"),
        Action("c2", "create_object", {"title": "x"}, None, None),
    )
    record = ApprovalRecord("apr1", "t1", "t1:4:0", "hash", "alice", 10, 20, plan)
    assert approvals.get("apr1") is None
    approvals.put(record)
    assert approvals.get("apr1") == record
    approvals.revoke("apr1")
    got = approvals.get("apr1")
    assert got is not None
    assert got.revoked
    assert got.plan == plan
    approvals.revoke("unknown")
    approvals.put(record)
    assert approvals.get("apr1") == record
