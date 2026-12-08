"""Behavioural contract every EventStore implementation must satisfy."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import replace
from typing import Any, get_args

import pytest

from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionOutcomeUnknown,
    ActionRejected,
    ActionsPrepared,
    ActionStale,
    ApprovalDecided,
    Cancelled,
    EffectDone,
    Event,
    ModelFailed,
    ModelReplied,
    PrepareFailed,
    ReconcileResolved,
    Submitted,
    TimerFired,
    ToolReturned,
)
from sluice.core.model import Action, Decision, Outcome
from sluice.store.base import (
    EXTERNAL_KINDS,
    DuplicateEvent,
    EventStore,
    ExternalEventRefused,
    LeaseLost,
    StaleEpoch,
    TaskExists,
    TaskNotFound,
    VersionConflict,
)


def _submitted(task_id: str = "t1") -> Submitted:
    return Submitted("sub-" + task_id, 1, task_id, "go", "m", ())


def _timer(event_id: str) -> TimerFired:
    return TimerFired(event_id, 2, "timer")


ACTION = Action("c1", "set_field", {"ref": "a", "value": "1"}, "field:a", "0")


def _action(**changes: Any) -> Action:
    return replace(ACTION, **changes)


def _decision(**changes: Any) -> ApprovalDecided:
    base = ApprovalDecided(
        "d1", 5, "hash", "t1:3:0", Decision.APPROVE, "apr-1", "alice", 900, "", None
    )
    return replace(base, **changes)


EXTERNAL: dict[type[Event], Event] = {
    ApprovalDecided: _decision(modified=(ACTION,)),
    Cancelled: Cancelled("c1", 5, "stop"),
}

WORKER_ONLY: dict[type[Event], Event] = {
    Submitted: Submitted("s2", 5, "t1", "go", "m", ()),
    ModelReplied: ModelReplied("e1", 5, "t1:1:0", "hi", (), 1, 1),
    ModelFailed: ModelFailed("e2", 5, "t1:1:0", "down"),
    ToolReturned: ToolReturned("e3", 5, "t1:2:0", True, "ok"),
    ActionsPrepared: ActionsPrepared("e4", 5, "t1:2:0", (ACTION,)),
    PrepareFailed: PrepareFailed("e5", 5, "t1:2:0", "no"),
    ActionDispatched: ActionDispatched("e6", 5, "key"),
    ActionCommitted: ActionCommitted("e7", 5, "key", "done"),
    ActionRejected: ActionRejected("e8", 5, "key", "no"),
    ActionStale: ActionStale("e9", 5, "key", "1"),
    ActionOutcomeUnknown: ActionOutcomeUnknown("e10", 5, "key", "timeout"),
    ReconcileResolved: ReconcileResolved("e11", 5, "key", Outcome.ABSENT),
    TimerFired: _timer("e12"),
    EffectDone: EffectDone("e13", 5, "t1:4:0"),
}

MALFORMED: list[tuple[str, Event, str]] = [
    ("str-expires-at", _decision(expires_at="900"), "expires_at must be int"),
    ("bool-at", _decision(at=True), "at must be int"),
    ("int-event-id", _decision(event_id=5), "event_id must be str"),
    ("decision-plain-str", _decision(decision="reject"), "decision must be Decision"),
    ("modified-list", _decision(modified=[ACTION]), "modified must be"),
    ("modified-dict", _decision(modified=({"call_id": "c1"},)), "modified[0] must be Action"),
    ("int-call-id", _decision(modified=(_action(call_id=7),)), "call_id must be str"),
    ("args-list", _decision(modified=(_action(args=[1]),)), "args must be dict"),
    (
        "nan-in-args",
        _decision(modified=(_action(args={"v": float("nan")}),)),
        "event codec",
    ),
    (
        "tuple-in-args",
        _decision(modified=(_action(args={"v": (1, 2)}),)),
        "encoded and decoded",
    ),
    ("lone-surrogate", _decision(reason="bad \ud83d"), "event codec"),
    ("int-cancel-reason", Cancelled("c1", 5, 7), "reason must be str"),  # type: ignore[arg-type]
]


class StoreContract(ABC):
    """Mixin of contract tests; subclasses provide make_store()."""

    @abstractmethod
    def make_store(self) -> EventStore:
        """Return a fresh, empty store."""

    def test_create_and_read(self) -> None:
        store = self.make_store()
        sub = _submitted()
        store.create_task(sub)
        events = store.read("t1")
        assert [(e.seq, e.epoch, e.event) for e in events] == [(1, 0, sub)]
        assert store.task_ids() == ["t1"]
        with pytest.raises(TaskExists):
            store.create_task(sub)
        with pytest.raises(TaskNotFound):
            store.read("missing")

    def test_append_requires_expected_version(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        lease = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=100)
        assert lease is not None
        assert store.append("t1", [_timer("a")], expected_version=1, epoch=lease.epoch) == 2
        with pytest.raises(VersionConflict) as info:
            store.append("t1", [_timer("b")], expected_version=1, epoch=lease.epoch)
        assert (info.value.expected, info.value.actual) == (1, 2)
        assert [e.seq for e in store.read("t1")] == [1, 2]

    def test_append_requires_current_epoch(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        with pytest.raises(StaleEpoch):
            store.append("t1", [_timer("a")], expected_version=1, epoch=1)
        lease = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=100)
        assert lease is not None
        with pytest.raises(StaleEpoch) as info:
            store.append("t1", [_timer("a")], expected_version=1, epoch=lease.epoch + 1)
        assert info.value.current == lease.epoch
        assert len(store.read("t1")) == 1

    def test_duplicate_event_id_rejected_atomically(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        lease = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=100)
        assert lease is not None
        store.append("t1", [_timer("a")], expected_version=1, epoch=lease.epoch)
        with pytest.raises(DuplicateEvent) as info:
            store.append(
                "t1", [_timer("fresh"), _timer("a")], expected_version=2, epoch=lease.epoch
            )
        assert info.value.event_id == "a"
        assert [e.seq for e in store.read("t1")] == [1, 2]
        assert store.append("t1", [_timer("fresh")], expected_version=2, epoch=lease.epoch) == 3

    def test_lease_denied_while_held(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        first = store.acquire_lease("t1", "w1", now_ms=1_000, ttl_ms=500)
        assert first is not None
        assert first.epoch == 1
        assert first.expires_at == 1_500
        assert store.acquire_lease("t1", "w2", now_ms=1_499, ttl_ms=500) is None
        assert store.lease("t1") == first

    def test_takeover_after_expiry_increments_epoch(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        first = store.acquire_lease("t1", "w1", now_ms=1_000, ttl_ms=500)
        assert first is not None
        second = store.acquire_lease("t1", "w2", now_ms=1_500, ttl_ms=500)
        assert second is not None
        assert (first.epoch, second.epoch) == (1, 2)
        assert second.worker_id == "w2"
        assert store.lease("t1") == second

    def test_renew_after_takeover_raises_lease_lost(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        first = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=100)
        assert first is not None
        renewed = store.renew_lease(first, now_ms=50, ttl_ms=100)
        assert renewed.epoch == first.epoch
        assert renewed.expires_at == 150
        assert store.acquire_lease("t1", "w2", now_ms=150, ttl_ms=100) is not None
        with pytest.raises(LeaseLost):
            store.renew_lease(renewed, now_ms=160, ttl_ms=100)

    def test_renew_expired_lease_raises_lease_lost(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        lease = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=100)
        assert lease is not None
        with pytest.raises(LeaseLost):
            store.renew_lease(lease, now_ms=100, ttl_ms=100)

    def test_old_epoch_append_rejected_after_takeover(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        old = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=100)
        assert old is not None
        new = store.acquire_lease("t1", "w2", now_ms=100, ttl_ms=100)
        assert new is not None
        with pytest.raises(StaleEpoch) as info:
            store.append("t1", [_timer("late")], expected_version=1, epoch=old.epoch)
        assert (info.value.epoch, info.value.current) == (old.epoch, new.epoch)
        assert len(store.read("t1")) == 1
        assert store.append("t1", [_timer("ok")], expected_version=1, epoch=new.epoch) == 2

    def test_external_append_needs_no_lease(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        assert store.append_external("t1", Cancelled("c1", 5, "stop"), expected_version=1) == 2
        with pytest.raises(VersionConflict) as info:
            store.append_external("t1", Cancelled("c2", 6, "again"), expected_version=1)
        assert (info.value.expected, info.value.actual) == (1, 2)
        with pytest.raises(DuplicateEvent):
            store.append_external("t1", Cancelled("c1", 5, "stop"), expected_version=2)
        events = store.read("t1")
        assert [(e.seq, e.epoch) for e in events] == [(1, 0), (2, -1)]

    def test_samples_cover_every_event_kind(self) -> None:
        assert set(EXTERNAL) | set(WORKER_ONLY) == set(get_args(Event.__value__))
        assert set(EXTERNAL) == set(EXTERNAL_KINDS)

    def test_external_append_accepts_external_kinds(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        for version, event in enumerate(EXTERNAL.values(), start=1):
            assert store.append_external("t1", event, expected_version=version) == version + 1
        stored = store.read("t1")[1:]
        assert [(se.epoch, se.event) for se in stored] == [(-1, e) for e in EXTERNAL.values()]

    def test_external_append_refuses_worker_only_kinds(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        for kind, event in WORKER_ONLY.items():
            with pytest.raises(ExternalEventRefused) as info:
                store.append_external("t1", event, expected_version=1)
            assert info.value.kind == kind.__name__
        assert len(store.read("t1")) == 1

    @pytest.mark.parametrize(
        ("event", "problem"), [(e, p) for _, e, p in MALFORMED], ids=[n for n, _, _ in MALFORMED]
    )
    def test_external_append_refuses_malformed_fields(self, event: Event, problem: str) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        with pytest.raises(ExternalEventRefused) as info:
            store.append_external("t1", event, expected_version=1)
        assert problem in info.value.reason, info.value.reason
        assert len(store.read("t1")) == 1

    def test_external_append_refuses_nesting_too_deep_to_encode(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        nested: Any = 0
        for _ in range(50_000):
            nested = [nested]
        event = _decision(modified=(_action(args={"v": nested}),))
        with pytest.raises(ExternalEventRefused) as info:
            store.append_external("t1", event, expected_version=1)
        assert "event codec" in info.value.reason
        assert len(store.read("t1")) == 1

    def test_release_lets_next_worker_in(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        first = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=10_000)
        assert first is not None
        store.release_lease(first)
        assert store.lease("t1") is None
        second = store.acquire_lease("t1", "w2", now_ms=1, ttl_ms=10_000)
        assert second is not None
        assert second.epoch == 2
        with pytest.raises(StaleEpoch):
            store.append("t1", [_timer("x")], expected_version=1, epoch=first.epoch)

    def test_append_without_lease_rejected(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        with pytest.raises(StaleEpoch):
            store.append("t1", [_timer("a")], expected_version=1, epoch=0)
        assert len(store.read("t1")) == 1

    def test_append_after_release_rejected(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        lease = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=100)
        assert lease is not None
        store.release_lease(lease)
        with pytest.raises(StaleEpoch):
            store.append("t1", [_timer("a")], expected_version=1, epoch=lease.epoch)
        assert len(store.read("t1")) == 1

    def test_expired_lease_holder_can_append_until_takeover(self) -> None:
        store = self.make_store()
        store.create_task(_submitted())
        lease = store.acquire_lease("t1", "w1", now_ms=0, ttl_ms=100)
        assert lease is not None
        assert store.append("t1", [_timer("a")], expected_version=1, epoch=lease.epoch) == 2
        assert store.acquire_lease("t1", "w2", now_ms=500, ttl_ms=100) is not None
        with pytest.raises(StaleEpoch):
            store.append("t1", [_timer("b")], expected_version=2, epoch=lease.epoch)
