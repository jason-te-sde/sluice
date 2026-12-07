"""Tests for the approval registry, decide and verify_execution."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest

from sluice.approvals.decide import ApprovalMismatch, decide
from sluice.approvals.records import ApprovalRecord, MemoryApprovals
from sluice.approvals.verify import verify_execution
from sluice.core.config import KernelConfig
from sluice.core.effects import ExecuteAction, PrepareActions, RequestApproval
from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionOutcomeUnknown,
    ApprovalDecided,
    Event,
    ReconcileResolved,
)
from sluice.core.model import Action, Decision, Outcome, TaskStatus
from sluice.core.step import fold
from sluice.store.base import EXTERNAL_EPOCH, ExternalEventRefused, StoredEvent, VersionConflict
from sluice.store.memory import MemoryStore
from tests.unit.helpers import SPECS, action_for, prepared, replied, submitted, w

CFG = KernelConfig(binding_key=b"k" * 16)
OTHER = "approval apr-1 answers request t1:3:0, not t1:9:0"


def _awaiting_store() -> tuple[MemoryStore, str, tuple[Action, ...]]:
    store = MemoryStore()
    calls = [w("c1", args={"ref": "r1", "v": 1}), w("c2", args={"ref": "r2", "v": 2})]
    store.create_task(submitted("t1", "go", tools=SPECS))
    lease = store.acquire_lease("t1", "w", now_ms=0, ttl_ms=1_000)
    assert lease is not None
    store.append("t1", [replied("t1:1:0", calls=calls)], expected_version=1, epoch=lease.epoch)
    state = fold("t1", [e.event for e in store.read("t1")], CFG)
    (prep_id,) = [k for k, e in state.outstanding.items() if isinstance(e, PrepareActions)]
    actions = tuple(action_for(c) for c in calls)
    store.append("t1", [prepared(prep_id, actions)], expected_version=2, epoch=lease.epoch)
    state = fold("t1", [e.event for e in store.read("t1")], CFG)
    assert state.status is TaskStatus.AWAITING_APPROVAL
    assert state.plan_hash is not None
    return store, state.plan_hash, actions


def test_decide_binds_the_decision_to_the_outstanding_request() -> None:
    store, digest, _ = _awaiting_store()
    registry = MemoryApprovals()
    state = fold("t1", [se.event for se in store.read("t1")], CFG)
    (request,) = [k for k, e in state.outstanding.items() if isinstance(e, RequestApproval)]
    event = decide(
        store=store,
        registry=registry,
        cfg=CFG,
        task_id="t1",
        plan_hash=digest,
        approver="alice",
        decision=Decision.APPROVE,
        now_ms=10,
    )
    assert event.request_id == request
    record = registry.get(event.approval_id)
    assert record is not None
    assert record.request_id == request


def test_decide_raises_when_no_request_is_outstanding() -> None:
    store = MemoryStore()
    store.create_task(submitted("t1", "go", tools=SPECS))
    registry = MemoryApprovals()
    with pytest.raises(ApprovalMismatch):
        decide(
            store=store,
            registry=registry,
            cfg=CFG,
            task_id="t1",
            plan_hash="whatever",
            approver="alice",
            decision=Decision.APPROVE,
            now_ms=10,
        )
    assert len(store.read("t1")) == 1


def test_decide_rejects_mismatched_hash() -> None:
    store, digest, _ = _awaiting_store()
    registry = MemoryApprovals()
    with pytest.raises(ApprovalMismatch) as info:
        decide(
            store=store,
            registry=registry,
            cfg=CFG,
            task_id="t1",
            plan_hash="deadbeef",
            approver="alice",
            decision=Decision.APPROVE,
            now_ms=10,
        )
    assert "deadbeef" in str(info.value)
    assert digest in str(info.value)
    assert len(store.read("t1")) == 3


def test_decide_rejects_when_not_awaiting() -> None:
    store = MemoryStore()
    store.create_task(submitted("t1", "go", tools=SPECS))
    with pytest.raises(ApprovalMismatch):
        decide(
            store=store,
            registry=MemoryApprovals(),
            cfg=CFG,
            task_id="t1",
            plan_hash="x",
            approver="alice",
            decision=Decision.APPROVE,
            now_ms=10,
        )


def test_decide_records_and_appends() -> None:
    store, digest, actions = _awaiting_store()
    registry = MemoryApprovals()
    ev = decide(
        store=store,
        registry=registry,
        cfg=CFG,
        task_id="t1",
        plan_hash=digest,
        approver="alice",
        decision=Decision.APPROVE,
        now_ms=1_000,
        ttl_ms=500,
    )
    assert ev.approval_id.startswith("apr_")
    assert len(ev.approval_id) == len("apr_") + 24
    assert ev.event_id == f"{ev.approval_id}:{Decision.APPROVE}"
    assert (ev.at, ev.expires_at) == (1_000, 1_500)
    record = registry.get(ev.approval_id)
    assert record is not None
    assert record.plan == actions
    assert (record.plan_hash, record.approver, record.task_id) == (digest, "alice", "t1")
    stored = store.read("t1")
    assert stored[-1].event == ev
    assert stored[-1].epoch == -1
    assert fold("t1", [e.event for e in stored], CFG).status is TaskStatus.EXECUTING


def test_decide_reject_stores_no_record() -> None:
    store, digest, _ = _awaiting_store()
    registry = MemoryApprovals()
    ev = decide(
        store=store,
        registry=registry,
        cfg=CFG,
        task_id="t1",
        plan_hash=digest,
        approver="bob",
        decision=Decision.REJECT,
        now_ms=5,
        reason="no",
    )
    assert registry.get(ev.approval_id) is None
    assert ev.reason == "no"


def test_decide_binds_modified_plan() -> None:
    store, digest, actions = _awaiting_store()
    registry = MemoryApprovals()
    edited = (replace(actions[0], args={"ref": "r1", "v": 99}), actions[1])
    ev = decide(
        store=store,
        registry=registry,
        cfg=CFG,
        task_id="t1",
        plan_hash=digest,
        approver="alice",
        decision=Decision.APPROVE,
        now_ms=1,
        modified=edited,
    )
    bound = CFG.plan_hasher(CFG.binding_key, edited)
    record = registry.get(ev.approval_id)
    assert record is not None
    assert record.plan_hash == bound
    assert record.plan == edited
    assert ev.plan_hash == digest
    assert ev.modified == edited


class RecordingApprovals(MemoryApprovals):
    def __init__(self) -> None:
        super().__init__()
        self.puts: list[ApprovalRecord] = []

    def put(self, record: ApprovalRecord) -> None:
        self.puts.append(record)
        super().put(record)


def test_decide_refused_by_the_store_leaves_no_approval_record() -> None:
    store, digest, _ = _awaiting_store()
    registry = RecordingApprovals()
    with pytest.raises(ExternalEventRefused):
        decide(
            store=store,
            registry=registry,
            cfg=CFG,
            task_id="t1",
            plan_hash=digest,
            approver="alice",
            decision=Decision.APPROVE,
            now_ms=10,
            reason="bad \ud83d",
        )
    assert registry.puts == [], "a live approval record outlived the refused decision"
    assert len(store.read("t1")) == 3


def test_decide_retries_on_version_conflict() -> None:
    store, digest, _ = _awaiting_store()
    real = store.append_external
    calls = {"n": 0}

    def flaky(task_id: str, event: object, *, expected_version: int) -> int:
        calls["n"] += 1
        if calls["n"] < 3:
            raise VersionConflict(expected_version, expected_version + 1)
        return real(task_id, event, expected_version=expected_version)  # type: ignore[arg-type]

    store.append_external = flaky  # type: ignore[method-assign]
    ev = decide(
        store=store,
        registry=MemoryApprovals(),
        cfg=CFG,
        task_id="t1",
        plan_hash=digest,
        approver="alice",
        decision=Decision.APPROVE,
        now_ms=1,
    )
    assert calls["n"] == 3
    assert isinstance(store.read("t1")[-1].event, ApprovalDecided)
    assert store.read("t1")[-1].event == ev


def _record_and_effect() -> tuple[ApprovalRecord, ExecuteAction]:
    plan = (
        action_for(w("c1", args={"ref": "r1", "v": 1})),
        action_for(w("c2", args={"ref": "r2", "v": "é"})),
    )
    digest = CFG.plan_hasher(CFG.binding_key, plan)
    record = ApprovalRecord("apr-1", "t1", "t1:3:0", digest, "alice", 100, 1_000, plan)
    effect = ExecuteAction("t1:5:0", "key", 1, plan[1], digest, "apr-1", "t1:3:0")
    return record, effect


def _allow(approver: str, action: Action) -> bool:
    return True


def test_verify_passes_for_matching_record() -> None:
    record, effect = _record_and_effect()
    registry = MemoryApprovals()
    registry.put(record)
    assert (
        verify_execution(
            registry=registry, cfg=CFG, effect=effect, now_ms=999, authorize=_allow, history=()
        )
        is None
    )
    other_call_id = replace(effect, action=replace(effect.action, call_id="different"))
    assert (
        verify_execution(
            registry=registry,
            cfg=CFG,
            effect=other_call_id,
            now_ms=999,
            authorize=_allow,
            history=(),
        )
        is None
    )


def test_verify_rejects_records_signed_with_a_rotated_key() -> None:
    record, effect = _record_and_effect()
    registry = MemoryApprovals()
    registry.put(record)
    rotated = KernelConfig(binding_key=b"another-key-16-by")
    reason = verify_execution(
        registry=registry, cfg=rotated, effect=effect, now_ms=999, authorize=_allow, history=()
    )
    assert reason == "hash mismatch"


def _missing(r: ApprovalRecord, e: ExecuteAction) -> tuple[ApprovalRecord | None, ExecuteAction]:
    return None, e


def _revoked(r: ApprovalRecord, e: ExecuteAction) -> tuple[ApprovalRecord | None, ExecuteAction]:
    return replace(r, revoked=True), e


def _wrong_effect_hash(
    r: ApprovalRecord, e: ExecuteAction
) -> tuple[ApprovalRecord | None, ExecuteAction]:
    return r, replace(e, plan_hash="other")


def _tampered_record_plan(
    r: ApprovalRecord, e: ExecuteAction
) -> tuple[ApprovalRecord | None, ExecuteAction]:
    tampered = (r.plan[0], replace(r.plan[1], args={"ref": "r2", "v": "evil"}))
    return replace(r, plan=tampered), e


def _tampered_effect_args(
    r: ApprovalRecord, e: ExecuteAction
) -> tuple[ApprovalRecord | None, ExecuteAction]:
    return r, replace(e, action=replace(e.action, args={"ref": "r2", "v": "evil"}))


def _other_request(
    r: ApprovalRecord, e: ExecuteAction
) -> tuple[ApprovalRecord | None, ExecuteAction]:
    return r, replace(e, request_id="t1:9:0")


def _other_request_and_plan(
    r: ApprovalRecord, e: ExecuteAction
) -> tuple[ApprovalRecord | None, ExecuteAction]:
    return _tampered_record_plan(*_other_request(r, e))  # type: ignore[arg-type]


def _wrong_index_action(
    r: ApprovalRecord, e: ExecuteAction
) -> tuple[ApprovalRecord | None, ExecuteAction]:
    return r, replace(e, action=r.plan[0])


@pytest.mark.parametrize(
    ("mutate", "now_ms", "authorized", "reason"),
    [
        pytest.param(_missing, 500, True, "no approval record apr-1", id="missing"),
        pytest.param(_revoked, 500, True, "revoked", id="revoked"),
        pytest.param(lambda r, e: (r, e), 1_001, True, "expired at 1000, now 1001", id="expired"),
        pytest.param(_wrong_effect_hash, 500, True, "hash mismatch", id="effect-hash"),
        pytest.param(_tampered_record_plan, 500, True, "hash mismatch", id="record-plan-tampered"),
        pytest.param(_tampered_effect_args, 500, True, "hash mismatch", id="args-tampered"),
        pytest.param(_wrong_index_action, 500, True, "hash mismatch", id="wrong-index"),
        pytest.param(_other_request, 500, True, OTHER, id="request-mismatch"),
        pytest.param(_other_request_and_plan, 500, True, OTHER, id="request-checked-first"),
        pytest.param(
            lambda r, e: (r, e), 500, False, "approver alice may not run set_field", id="forbidden"
        ),
    ],
)
def test_verify_detects_each_failure(
    mutate: Callable[[ApprovalRecord, ExecuteAction], tuple[ApprovalRecord | None, ExecuteAction]],
    now_ms: int,
    authorized: bool,
    reason: str,
) -> None:
    record, effect = _record_and_effect()
    mutated, effect = mutate(record, effect)
    registry = MemoryApprovals()
    if mutated is not None:
        registry.put(mutated)
    got = verify_execution(
        registry=registry,
        cfg=CFG,
        effect=effect,
        now_ms=now_ms,
        authorize=lambda approver, action: authorized,
        history=(),
    )
    assert got == reason


def _log(*entries: tuple[int, Event]) -> list[StoredEvent]:
    return [StoredEvent(seq, epoch, event) for seq, (epoch, event) in enumerate(entries, 2)]


def _marker(key: str = "key", approval_id: str = "apr-1", index: int = 1) -> ActionDispatched:
    return ActionDispatched(f"m-{key}-{approval_id}", 10, key, approval_id, index)


def _unknown(key: str = "key") -> ActionOutcomeUnknown:
    return ActionOutcomeUnknown(f"u-{key}", 20, key, "timeout")


def _resolved(outcome: Outcome, key: str = "key") -> ReconcileResolved:
    return ReconcileResolved(f"r-{key}-{outcome}", 30, key, outcome, "")


def _committed() -> ActionCommitted:
    return ActionCommitted("c", 20, "key", "ok")


DISPATCHED = "already used: key key was dispatched and not found absent since"
COMMITTED = "already used: key key committed"
WORKER, LATER_WORKER, OUTSIDE = 1, 2, EXTERNAL_EPOCH

REUSE_CASES: list[tuple[str, list[StoredEvent], str | None]] = [
    ("fresh", _log(), None),
    ("dispatched-not-absent", _log((WORKER, _marker())), DISPATCHED),
    (
        "absent-by-worker",
        _log((WORKER, _marker()), (WORKER, _unknown()), (LATER_WORKER, _resolved(Outcome.ABSENT))),
        None,
    ),
    (
        "absent-from-outside",
        _log((WORKER, _marker()), (OUTSIDE, _unknown()), (OUTSIDE, _resolved(Outcome.ABSENT))),
        DISPATCHED,
    ),
    (
        "absent-for-another-key",
        _log((WORKER, _marker()), (WORKER, _resolved(Outcome.ABSENT, key="other"))),
        DISPATCHED,
    ),
    (
        "dispatched-again-after-absent",
        _log(
            (WORKER, _marker()),
            (LATER_WORKER, _resolved(Outcome.ABSENT)),
            (LATER_WORKER, replace(_marker(), event_id="m-again")),
        ),
        DISPATCHED,
    ),
    ("committed", _log((WORKER, _marker()), (WORKER, _committed())), COMMITTED),
    (
        "reconcile-committed",
        _log((WORKER, _marker()), (WORKER, _unknown()), (WORKER, _resolved(Outcome.COMMITTED))),
        COMMITTED,
    ),
    (
        "committed-then-absent",
        _log(
            (WORKER, _marker()), (WORKER, _committed()), (LATER_WORKER, _resolved(Outcome.ABSENT))
        ),
        COMMITTED,
    ),
    (
        "other-key-same-slot",
        _log((WORKER, _marker(key="other"))),
        "already used: approval apr-1 ran action 1 under key other",
    ),
    ("other-key-other-approval", _log((WORKER, _marker(key="other", approval_id="apr-0"))), None),
    ("legacy-marker-other-key", _log((WORKER, ActionDispatched("m", 10, "other"))), None),
    ("legacy-marker-same-key", _log((WORKER, ActionDispatched("m", 10, "key"))), DISPATCHED),
]


@pytest.mark.parametrize(
    ("history", "reason"),
    [(h, r) for _, h, r in REUSE_CASES],
    ids=[name for name, _, _ in REUSE_CASES],
)
def test_verify_allows_each_grant_once(history: list[StoredEvent], reason: str | None) -> None:
    record, effect = _record_and_effect()
    registry = MemoryApprovals()
    registry.put(record)
    got = verify_execution(
        registry=registry, cfg=CFG, effect=effect, now_ms=999, authorize=_allow, history=history
    )
    assert got == reason


def test_revoke_marks_record() -> None:
    record, _ = _record_and_effect()
    registry = MemoryApprovals()
    registry.put(record)
    registry.revoke("apr-1")
    stored = registry.get("apr-1")
    assert stored is not None
    assert stored.revoked
    registry.revoke("unknown")
