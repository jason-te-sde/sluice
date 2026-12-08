"""Each invariant fed a minimal hand-built history that breaks exactly that invariant."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from sluice.approvals.records import ApprovalRecord, MemoryApprovals
from sluice.core.canon import idempotency_key, plan_hash
from sluice.core.config import KernelConfig
from sluice.core.effects import CallModel, Effect, ExecuteAction, RequestApproval
from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionOutcomeUnknown,
    ActionsPrepared,
    Cancelled,
    Event,
    ReconcileResolved,
    Submitted,
    TimerFired,
)
from sluice.core.model import Action, Decision, Level, Message, Outcome, ToolCall, ToolSpec
from sluice.core.state import TaskState
from sluice.core.step import fold
from sluice.store.base import StoredEvent
from sluice.testkit.invariants import ApproverDecision, check
from sluice.testkit.mockext import Commit

TASK = "t1"
CFG = KernelConfig(binding_key=b"k" * 16)
SET = Action("c1", "set_field", {"ref": "a", "field": "status", "value": "open"}, "a", "1")
CREATE = Action("c2", "create_object", {"parent": "a", "title": "note"}, None, None)
PLAN = (SET, CREATE)
HASH = plan_hash(CFG.binding_key, PLAN)
PREP = f"{TASK}:2:0"
REQ = f"{TASK}:3:0"
K0 = idempotency_key(TASK, PREP, 0)
K1 = idempotency_key(TASK, PREP, 1)
K0_RETRY = idempotency_key(TASK, PREP + "-retry", 0)
EXPIRES = 100_000
SUBMITTED = Submitted("s", 0, TASK, "go", "m", ())


def stored(*entries: tuple[int, Event]) -> list[StoredEvent]:
    return [StoredEvent(seq, epoch, event) for seq, (epoch, event) in enumerate(entries, 1)]


def execute(key: str, index: int, action: Action, approval_id: str = "apr-1") -> ExecuteAction:
    return ExecuteAction(f"{TASK}:{index}:0", key, index, action, HASH, approval_id, REQ)


@dataclass
class History:
    """A two-action plan, approved once, executed in order, each action committed once."""

    log: list[StoredEvent] = field(
        default_factory=lambda: stored(
            (0, SUBMITTED),
            (1, ActionDispatched("d0", 10, K0)),
            (1, ActionCommitted("m0", 10, K0, "ok")),
            (2, ActionDispatched("d1", 20, K1)),
            (2, ActionCommitted("m1", 20, K1, "ok")),
        )
    )
    commits: list[Commit] = field(
        default_factory=lambda: [
            Commit(K0, "set_field", "a", dict(SET.args), 10),
            Commit(K1, "create_object", "obj1", dict(CREATE.args), 20),
        ]
    )
    registry: MemoryApprovals = field(default_factory=MemoryApprovals)
    approver_log: list[ApproverDecision] = field(
        default_factory=lambda: [
            ApproverDecision("apr-1", REQ, HASH, PLAN, Decision.APPROVE, EXPIRES)
        ]
    )
    emitted: list[tuple[int, Effect]] = field(
        default_factory=lambda: [
            (3, RequestApproval(REQ, PLAN, HASH)),
            (4, execute(K0, 0, SET)),
            (6, execute(K1, 1, CREATE)),
        ]
    )
    online: dict[int, TaskState] = field(default_factory=lambda: {1: fold(TASK, [SUBMITTED], CFG)})
    cfg: KernelConfig = CFG

    def __post_init__(self) -> None:
        self.registry.put(ApprovalRecord("apr-1", TASK, REQ, HASH, "alice", 0, EXPIRES, PLAN))

    def codes(self) -> list[str]:
        found = check(
            log=self.log,
            commits=self.commits,
            registry=self.registry,
            approver_log=self.approver_log,
            emitted=self.emitted,
            online=self.online,
            cfg=self.cfg,
        )
        return [v.code for v in found]


def test_clean_history_has_no_violations() -> None:
    assert History().codes() == []


def test_r1_detects_double_commit() -> None:
    h = History()
    h.commits.append(Commit(K1, "create_object", "obj2", dict(CREATE.args), 30))
    assert h.codes() == ["R1"]


def test_r1_detects_a_retry_under_a_fresh_key() -> None:
    h = History()
    h.log = stored(
        (0, SUBMITTED),
        (1, ActionDispatched("d0", 10, K0)),
        (1, ActionDispatched("d0b", 11, K0_RETRY)),
        (1, ActionCommitted("m0", 11, K0_RETRY, "ok")),
        (2, ActionDispatched("d1", 20, K1)),
        (2, ActionCommitted("m1", 20, K1, "ok")),
    )
    h.emitted.insert(2, (5, execute(K0_RETRY, 0, SET)))
    h.commits.insert(1, Commit(K0_RETRY, "set_field", "a", dict(SET.args), 11))
    assert h.codes() == ["R1"]


def test_r2_detects_commit_without_approval_record() -> None:
    h = History()
    h.emitted[2] = (6, execute(K1, 1, CREATE, approval_id="apr-unknown"))
    assert h.codes() == ["R2"]


def test_r2_detects_a_decision_for_another_request() -> None:
    h = History()
    h.approver_log[0] = replace(h.approver_log[0], request_id=f"{TASK}:1:0")
    assert h.codes() == ["R2", "R2"]


def test_r2_accepts_the_latest_request_for_a_remainder_reapproval() -> None:
    h = History()
    again, rest = f"{TASK}:5:0", plan_hash(CFG.binding_key, (CREATE,))
    h.emitted.insert(2, (5, RequestApproval(again, (CREATE,), rest)))
    h.approver_log.append(
        ApproverDecision("apr-2", again, rest, (CREATE,), Decision.APPROVE, EXPIRES)
    )
    h.registry.put(ApprovalRecord("apr-2", TASK, again, rest, "alice", 0, EXPIRES, (CREATE,)))
    h.emitted[3] = (
        6,
        replace(execute(K1, 1, CREATE, approval_id="apr-2"), plan_hash=rest, index=0),
    )
    assert h.codes() == []


def test_r2_detects_commit_without_execute_effect() -> None:
    h = History()
    del h.emitted[2]
    assert h.codes() == ["R2"]


def test_r2_detects_commit_under_a_rejected_decision() -> None:
    h = History()
    h.approver_log[0] = ApproverDecision("apr-1", REQ, HASH, PLAN, Decision.REJECT, EXPIRES)
    h.commits = h.commits[:1]
    assert h.codes() == ["R2"]


def test_r2_detects_hash_that_does_not_bind_the_seen_plan() -> None:
    h = History()
    unbound = "0" * 64
    h.registry.put(ApprovalRecord("apr-1", TASK, REQ, unbound, "alice", 0, 100_000, PLAN))
    h.emitted[1] = (4, replace(execute(K0, 0, SET), plan_hash=unbound))
    h.commits = h.commits[:1]
    assert h.codes() == ["R2"]


def test_r2_detects_executed_args_differing_from_the_seen_plan() -> None:
    h = History()
    edited = replace(CREATE, args={"parent": "a", "title": "something else"})
    h.emitted[2] = (6, execute(K1, 1, edited))
    h.commits[1] = Commit(K1, "create_object", "obj1", dict(edited.args), 20)
    assert h.codes() == ["R2"]


def test_r2_detects_target_receiving_other_args_than_the_effect() -> None:
    h = History()
    h.commits[0] = Commit(K0, "set_field", "a", {**SET.args, "value": "closed"}, 10)
    assert h.codes() == ["R2"]


def test_r2_detects_out_of_order_dispatch() -> None:
    h = History()
    h.log = stored(
        (0, SUBMITTED),
        (0, ActionsPrepared("p", 0, PREP, PLAN)),
        (1, ActionDispatched("d1", 10, K1)),
        (1, ActionCommitted("m1", 10, K1, "ok")),
        (2, ActionDispatched("d0", 20, K0)),
        (2, ActionCommitted("m0", 20, K0, "ok")),
    )
    assert h.codes() == ["R2"]


def test_r2_detects_dispatch_after_the_approver_set_expiry() -> None:
    h = History()
    h.approver_log[0] = ApproverDecision("apr-1", REQ, HASH, PLAN, Decision.APPROVE, 19)
    assert h.codes() == ["R2"]


def test_r2_allows_dispatch_at_the_expiry_instant() -> None:
    h = History()
    h.approver_log[0] = ApproverDecision("apr-1", REQ, HASH, PLAN, Decision.APPROVE, 20)
    assert h.codes() == []


def test_r3_detects_epoch_going_backwards() -> None:
    h = History()
    h.log = stored(
        (0, SUBMITTED),
        (2, TimerFired("x1", 1, "a")),
        (-1, TimerFired("x2", 2, "b")),
        (2, TimerFired("x3", 3, "c")),
        (1, TimerFired("x4", 4, "d")),
    )
    h.commits = []
    assert h.codes() == ["R3"]


def test_r4_detects_online_state_differing_from_replay() -> None:
    h = History()
    h.online = {1: replace(fold(TASK, [SUBMITTED], CFG), steps=5)}
    assert h.codes() == ["R4"]


def test_r4_replays_the_log_through_the_codec() -> None:
    h = History()
    # A tuple is not JSON: the codec writes it as a list, so the replay differs.
    schema: dict[str, Any] = {"enum": ("open", "closed")}
    lossy = Submitted("s", 0, TASK, "go", "m", (ToolSpec("t", Level.READ, "d", schema),))
    h.log = stored((0, lossy))
    h.commits = []
    h.online = {1: fold(TASK, [lossy], CFG)}
    assert h.codes() == ["R4"]


def model_call(n: int, *messages: Message) -> tuple[int, Effect]:
    return (n, CallModel(f"{TASK}:{n}:0", "m", "", (Message("user", "go"), *messages), ()))


def test_r5_detects_tool_call_without_result() -> None:
    h = History()
    calls = (ToolCall("r1", "get_object", {"ref": "a"}), ToolCall("r2", "get_object", {}))
    h.emitted.append(
        model_call(9, Message("assistant", "", calls), Message("tool", "x", call_id="r1"))
    )
    assert h.codes() == ["R5"]


def test_r5_detects_tool_result_without_call() -> None:
    h = History()
    h.emitted.append(model_call(9, Message("tool", "x", call_id="r9")))
    assert h.codes() == ["R5"]


def test_r5_detects_two_results_for_one_call() -> None:
    h = History()
    calls = (ToolCall("r1", "get_object", {"ref": "a"}),)
    h.emitted.append(
        model_call(
            9,
            Message("assistant", "", calls),
            Message("tool", "x", call_id="r1"),
            Message("tool", "y", call_id="r1"),
        )
    )
    assert h.codes() == ["R5"]


def test_r5_allows_a_repeated_call_id_with_one_result_per_call() -> None:
    h = History()
    calls = (ToolCall("dup", "get_object", {"ref": "a"}), ToolCall("dup", "get_object", {}))
    h.emitted.append(
        model_call(
            9,
            Message("assistant", "", calls),
            Message("tool", "duplicate call id: dup", call_id="dup", is_error=True),
            Message("tool", "x", call_id="dup"),
        )
    )
    assert h.codes() == []


def test_r5_detects_a_repeated_call_id_missing_one_result() -> None:
    h = History()
    calls = (ToolCall("dup", "get_object", {"ref": "a"}), ToolCall("dup", "get_object", {}))
    h.emitted.append(
        model_call(9, Message("assistant", "", calls), Message("tool", "x", call_id="dup"))
    )
    assert h.codes() == ["R5"]


def test_r6_detects_too_many_model_calls() -> None:
    h = History(cfg=KernelConfig(binding_key=CFG.binding_key, max_steps=2))
    h.emitted.extend(model_call(n) for n in (5, 6, 7))
    assert h.codes() == ["R6"]


def test_r6_allows_exactly_max_steps_model_calls() -> None:
    h = History(cfg=KernelConfig(binding_key=CFG.binding_key, max_steps=2))
    h.emitted.extend(model_call(n) for n in (5, 6))
    assert h.codes() == []


def test_r7_detects_dispatch_while_outcome_unknown() -> None:
    h = History()
    h.log = stored(
        (0, SUBMITTED),
        (1, ActionDispatched("d0", 10, K0)),
        (1, ActionOutcomeUnknown("u0", 11, K0, "timeout")),
        (1, ReconcileResolved("r0", 12, K0, Outcome.STILL_UNKNOWN)),
        (2, ActionDispatched("d0b", 13, K0)),
    )
    h.commits = []
    assert h.codes() == ["R7"]


def test_r7_allows_dispatch_after_absent() -> None:
    h = History()
    h.log = stored(
        (0, SUBMITTED),
        (1, ActionDispatched("d0", 10, K0)),
        (1, ActionOutcomeUnknown("u0", 11, K0, "timeout")),
        (1, ReconcileResolved("r0", 12, K0, Outcome.ABSENT)),
        (2, ActionDispatched("d0b", 13, K0)),
    )
    h.commits = []
    assert h.codes() == []


def test_r7_detects_a_retry_under_a_fresh_key_while_unknown() -> None:
    h = History()
    h.log = stored(
        (0, SUBMITTED),
        (1, ActionDispatched("d0", 10, K0)),
        (1, ActionOutcomeUnknown("u0", 11, K0, "timeout")),
        (2, ActionDispatched("d0b", 13, K0_RETRY)),
    )
    h.emitted.append((3, execute(K0_RETRY, 0, SET)))
    h.commits = []
    assert h.codes() == ["R7"]


def test_r8_detects_dispatch_after_cancel() -> None:
    h = History()
    h.log = stored(
        (0, SUBMITTED),
        (-1, Cancelled("x", 5, "stop")),
        (1, ActionDispatched("d0", 10, K0)),
    )
    h.commits = []
    assert h.codes() == ["R8"]
