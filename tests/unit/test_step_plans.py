from dataclasses import replace

from hypothesis import given, settings
from hypothesis import strategies as st

from sluice.core.canon import idempotency_key, plan_hash
from sluice.core.config import KernelConfig
from sluice.core.effects import (
    CallModel,
    CallTool,
    ExecuteAction,
    Finish,
    Notify,
    PrepareActions,
    RequestApproval,
)
from sluice.core.model import Action, ActionState, Decision, TaskStatus, ToolCall
from sluice.core.state import TaskState
from sluice.core.step import step
from tests.unit.helpers import (
    SPECS,
    action_for,
    ask,
    awaiting,
    call,
    cancelled,
    committed,
    decided,
    dispatched,
    prepare_failed,
    prepared,
    rejected,
    replied,
    stale,
    submitted,
    w,
)

cfg = KernelConfig(binding_key=b"k" * 16)


def two() -> TaskState:
    return awaiting(
        [
            w("c1", "set_field", {"ref": "o1", "v": 1}),
            w("c2", "set_field", {"ref": "o2", "v": 2}),
        ]
    )


def approved(s: TaskState, *, expires_at: int = 10_000, at: int = 0) -> TaskState:
    s, _ = step(
        s,
        decided(
            s.plan_hash, Decision.APPROVE, "apr-1", expires_at=expires_at, at=at, request_id=ask(s)
        ),
        cfg,
    )
    return s


def key(s: TaskState, i: int) -> str:
    return s.action_keys[i]


def tool_msgs(s: TaskState) -> list[tuple[str | None, str]]:
    return [(m.call_id, m.content) for m in s.messages if m.role == "tool"]


def test_prepared_actions_request_approval_with_bound_hash() -> None:
    s = two()
    assert s.status is TaskStatus.AWAITING_APPROVAL
    assert s.action_states == (ActionState.PENDING, ActionState.PENDING)
    (req,) = [e for e in s.outstanding.values() if isinstance(e, RequestApproval)]
    assert req.plan == s.plan
    assert req.plan_hash == plan_hash(cfg.binding_key, s.plan) == s.plan_hash


def test_mismatched_prepared_actions_are_handled_like_prepare_failed() -> None:
    st_ = TaskState.initial("t1")
    st_, _ = step(st_, submitted("t1", "go", tools=SPECS), cfg)
    calls = [w("c1", "set_field", {"ref": "o1"})]
    st_, _ = step(st_, replied("t1:1:0", calls=calls), cfg)
    bad = replace(action_for(calls[0]), call_id="other")
    st_, fx = step(st_, prepared("t1:2:0", [bad]), cfg)
    assert st_.plan == ()
    assert tool_msgs(st_) == [
        ("c1", "could not prepare action: prepared actions do not match calls")
    ]
    assert isinstance(fx[0], CallModel)


def test_prepare_failed_returns_error_and_calls_model() -> None:
    st_ = TaskState.initial("t1")
    st_, _ = step(st_, submitted("t1", "go", tools=SPECS), cfg)
    st_, _ = step(st_, replied("t1:1:0", calls=[w("c1")]), cfg)
    st_, fx = step(st_, prepare_failed("t1:2:0", "no such order"), cfg)
    assert tool_msgs(st_) == [("c1", "could not prepare action: no such order")]
    assert st_.messages[-1].is_error
    assert isinstance(fx[0], CallModel)
    assert not any(isinstance(e, PrepareActions) for e in st_.outstanding.values())


def test_prepare_failed_waits_for_pending_reads() -> None:
    st_ = TaskState.initial("t1")
    st_, _ = step(st_, submitted("t1", "go", tools=SPECS), cfg)
    st_, _ = step(st_, replied("t1:1:0", calls=[w("c1"), call("c2", "search")]), cfg)
    st_, fx = step(st_, prepare_failed("t1:2:1", "boom"), cfg)
    assert fx == ()
    assert st_.pending == ("c2",)


def test_approve_executes_first_action_with_idempotency_key() -> None:
    s = two()
    s, fx = step(
        s,
        decided(s.plan_hash, Decision.APPROVE, "apr-1", expires_at=10_000, request_id=ask(s)),
        cfg,
    )
    (ex,) = fx
    assert isinstance(ex, ExecuteAction)
    assert (ex.index, ex.approval_id, ex.key) == (
        0,
        "apr-1",
        idempotency_key("t1", "t1:2:0", 0),
    )
    assert s.status is TaskStatus.EXECUTING
    assert not any(isinstance(e, RequestApproval) for e in s.outstanding.values())


def test_execute_carries_the_request_its_approval_answered() -> None:
    s = two()
    request = ask(s)
    s, fx = step(
        s,
        decided(s.plan_hash, Decision.APPROVE, "apr-1", expires_at=10_000, request_id=request),
        cfg,
    )
    (ex,) = fx
    assert isinstance(ex, ExecuteAction)
    assert ex.request_id == request
    assert s.approval_request_id == request


def test_remainder_reapproval_replaces_the_answered_request() -> None:
    s = approved(two(), expires_at=1_000, at=0)
    key0 = key(s, 0)
    s, _ = step(s, dispatched(key0, at=10), cfg)
    s, _ = step(s, committed(key0, "ok", at=1_500), cfg)
    assert (s.approval_id, s.approval_request_id) == (None, None)
    second = ask(s)
    s, fx = step(
        s,
        decided(
            s.plan_hash, Decision.APPROVE, "apr-2", expires_at=10_000, at=1_600, request_id=second
        ),
        cfg,
    )
    (ex,) = fx
    assert isinstance(ex, ExecuteAction)
    assert (ex.approval_id, ex.request_id) == ("apr-2", second)


def test_actions_execute_in_order_one_at_a_time() -> None:
    s = approved(two())
    s, fx = step(s, dispatched(key(s, 0)), cfg)
    assert fx == ()
    assert s.action_states[0] is ActionState.DISPATCHED
    assert s.dispatched_at[key(s, 0)] == 0
    s, fx = step(s, committed(key(s, 0), "r1"), cfg)
    (ex,) = fx
    assert isinstance(ex, ExecuteAction)
    assert ex.index == 1
    assert ex.key == key(s, 1)
    assert s.action_states == (ActionState.COMMITTED, ActionState.PENDING)
    assert tool_msgs(s) == [("c1", "r1")]
    s, _ = step(s, dispatched(key(s, 1)), cfg)
    s, fx = step(s, committed(key(s, 1), "r2"), cfg)
    assert isinstance(fx[0], CallModel)
    assert s.status is TaskStatus.RUNNING
    assert s.pending == ()
    assert tool_msgs(s) == [("c1", "r1"), ("c2", "r2")]
    assert not any(isinstance(e, ExecuteAction) for e in s.outstanding.values())


def test_reject_returns_error_results_and_calls_model() -> None:
    s = two()
    s, fx = step(
        s,
        decided(s.plan_hash, Decision.REJECT, "apr-1", reason="too risky", request_id=ask(s)),
        cfg,
    )
    assert [c for c, _ in tool_msgs(s)] == ["c1", "c2"]
    assert all(t.startswith("rejected by alice: ") for _, t in tool_msgs(s))
    assert tool_msgs(s)[0][1] == "rejected by alice: too risky"
    assert s.action_states == (ActionState.VOID, ActionState.VOID)
    assert s.status is TaskStatus.RUNNING
    assert isinstance(fx[0], CallModel)
    assert len(fx) == 1


def test_modified_approval_rebinds_hash() -> None:
    s = two()
    original = s.plan_hash
    mod = (replace(s.plan[0], args={"ref": "o1", "v": 99}), s.plan[1])
    s, fx = step(
        s, decided(original, Decision.APPROVE, "apr-1", modified=mod, request_id=ask(s)), cfg
    )
    (ex,) = fx
    assert isinstance(ex, ExecuteAction)
    assert ex.action.args == {"ref": "o1", "v": 99}
    assert s.plan == mod
    assert s.plan_hash == plan_hash(cfg.binding_key, mod) != original
    assert ex.plan_hash == s.plan_hash


def test_modified_approval_with_different_calls_is_ignored() -> None:
    s = two()
    bad = (replace(s.plan[0], tool="other"), s.plan[1])
    s2, fx = step(s, decided(s.plan_hash, Decision.APPROVE, modified=bad, request_id=ask(s)), cfg)
    assert fx == ()
    assert s2.status is TaskStatus.AWAITING_APPROVAL
    assert s2.plan == s.plan


def test_stale_duplicate_and_late_approvals_are_ignored() -> None:
    # an old plan hash
    s = two()
    s2, fx = step(s, decided("0" * 64, Decision.APPROVE), cfg)
    assert fx == ()
    assert s2.status is TaskStatus.AWAITING_APPROVAL
    # a decision after its own expiry
    s3, fx = step(
        s, decided(s.plan_hash, Decision.APPROVE, expires_at=100, at=101, request_id=ask(s)), cfg
    )
    assert fx == ()
    assert s3.status is TaskStatus.AWAITING_APPROVAL
    # a second identical decision after the first was accepted
    first = decided(s.plan_hash, Decision.APPROVE, "apr-1", request_id=ask(s))
    s4, _ = step(s, first, cfg)
    assert s4.status is TaskStatus.EXECUTING
    s5, fx = step(s4, replace(first, event_id="dup"), cfg)
    assert fx == ()
    assert replace(s5, version=s4.version) == s4


def test_target_changed_voids_rest_and_reproposes() -> None:
    s = approved(two())
    s, _ = step(s, dispatched(key(s, 0)), cfg)
    s, fx = step(s, stale(key(s, 0), "v7"), cfg)
    assert s.action_states == (ActionState.VOID, ActionState.VOID)
    assert [t for _, t in tool_msgs(s)] == [
        "target o1 changed (now v7); read it again and propose again",
        "target o2 changed (now v7); read it again and propose again",
    ]
    assert s.status is TaskStatus.RUNNING
    assert isinstance(fx[0], CallModel)


def test_action_rejected_parks_task_needing_attention() -> None:
    s = approved(two())
    s, fx = step(s, rejected(key(s, 0), "forbidden"), cfg)
    assert s.status is TaskStatus.NEEDS_ATTENTION
    assert s.action_states == (ActionState.REJECTED, ActionState.VOID)
    assert tool_msgs(s) == [
        ("c1", "rejected by target system: forbidden"),
        ("c2", "not executed: an earlier action in this plan failed"),
    ]
    (n,) = fx
    assert isinstance(n, Notify)
    assert (n.kind, n.text) == ("needs_attention", "action 0 (set_field) failed: forbidden")


def test_approval_expiry_between_actions_requests_approval_for_remainder() -> None:
    s = approved(two(), expires_at=1_000, at=0)
    key0 = key(s, 0)
    s, _ = step(s, dispatched(key0, at=10), cfg)
    s, fx = step(s, committed(key0, "ok", at=1_500), cfg)
    (req,) = fx
    assert isinstance(req, RequestApproval)
    assert req.plan == (s.plan[0],)
    assert req.plan[0].call_id == "c2"
    assert req.plan_hash == plan_hash(cfg.binding_key, req.plan)
    assert s.status is TaskStatus.AWAITING_APPROVAL
    assert s.action_states == (ActionState.PENDING,)
    assert not any(isinstance(e, ExecuteAction) for e in s.outstanding.values())


def test_cancel_while_awaiting_approval_finishes_cancelled() -> None:
    s = two()
    s, fx = step(s, cancelled("user quit"), cfg)
    assert s.status is TaskStatus.CANCELLED
    assert fx == (
        Finish("t1:" + str(s.version) + ":0", TaskStatus.CANCELLED, "cancelled: user quit"),
    )
    assert s.action_states == (ActionState.VOID, ActionState.VOID)
    assert [t for _, t in tool_msgs(s)] == ["cancelled before execution"] * 2
    assert not any(isinstance(e, RequestApproval) for e in s.outstanding.values())


def test_cancel_during_execution_waits_for_in_flight_then_finishes() -> None:
    s = approved(two())
    s, _ = step(s, dispatched(key(s, 0)), cfg)
    s, fx = step(s, cancelled("stop"), cfg)
    assert fx == ()
    assert s.status is TaskStatus.EXECUTING
    assert s.action_states == (ActionState.DISPATCHED, ActionState.VOID)
    s, fx = step(s, committed(key(s, 0), "done"), cfg)
    assert len(fx) == 1
    assert isinstance(fx[0], Finish)
    assert fx[0].status is TaskStatus.CANCELLED
    assert fx[0].summary == "cancelled: stop"
    assert s.status is TaskStatus.CANCELLED


def test_cancel_during_execution_with_nothing_in_flight_finishes_now() -> None:
    s = approved(two())
    s, fx = step(s, cancelled("stop"), cfg)
    assert [type(e) for e in fx] == [Finish]
    assert s.status is TaskStatus.CANCELLED
    assert not any(isinstance(e, ExecuteAction) for e in s.outstanding.values())


def test_dispatch_marker_after_cancel_is_ignored() -> None:
    s = approved(two())
    k0 = key(s, 0)
    s, _ = step(s, cancelled("stop"), cfg)
    s2, fx = step(s, dispatched(k0), cfg)
    assert fx == ()
    assert s2.action_states == s.action_states


def test_cancel_while_running_drops_calls_and_finishes() -> None:
    s = TaskState.initial("t1")
    s, _ = step(s, submitted("t1", "go", tools=SPECS), cfg)
    s, fx = step(s, cancelled("stop"), cfg)
    assert [type(e) for e in fx] == [Finish]
    assert s.status is TaskStatus.CANCELLED
    assert not any(
        isinstance(e, CallModel | CallTool | PrepareActions) for e in s.outstanding.values()
    )


# --- property: an ExecuteAction only ever follows a matching, accepted approval ---

_KEYS = b"k" * 16


@settings(max_examples=150, deadline=None)
@given(data=st.data())
def test_execute_only_follows_matching_approval(data: st.DataObject) -> None:
    s = TaskState.initial("t1")
    s, _ = step(s, submitted("t1", "go", tools=SPECS), cfg)
    approved_hashes: dict[str, str] = {}  # plan hash -> approval id
    clock = 0
    for n in range(data.draw(st.integers(1, 20))):
        clock += 100
        kind = data.draw(
            st.sampled_from(
                [
                    "reply",
                    "prepared",
                    "approve",
                    "reject",
                    "dispatched",
                    "committed",
                    "stale",
                    "rejected",
                    "cancel",
                ]
            )
        )
        prev = s
        ev = _build(kind, s, data, clock, n)
        if ev is None:
            continue
        s, fx = step(s, ev, cfg)
        if (
            isinstance(ev, type(decided(None, Decision.APPROVE)))
            and ev.decision is Decision.APPROVE
            and prev.status is TaskStatus.AWAITING_APPROVAL
            and s.status is TaskStatus.EXECUTING
        ):
            assert ev.plan_hash == prev.plan_hash
            basis = ev.modified if ev.modified is not None else prev.plan
            approved_hashes[plan_hash(_KEYS, basis)] = ev.approval_id
        for e in fx:
            if isinstance(e, ExecuteAction):
                assert e.plan_hash in approved_hashes
                assert e.approval_id == approved_hashes[e.plan_hash]
                assert e.plan_hash == plan_hash(_KEYS, s.plan)


def _build(kind: str, s: TaskState, data: st.DataObject, clock: int, n: int):  # type: ignore[no-untyped-def]
    outstanding = list(s.outstanding.items())
    if kind == "reply":
        ids = [k for k, e in outstanding if isinstance(e, CallModel)]
        if not ids:
            return None
        count = data.draw(st.integers(1, 2))
        calls = [w(f"c{n}-{i}", "set_field", {"ref": f"o{i}", "v": n}) for i in range(count)]
        return replied(ids[0], calls=calls)
    if kind == "prepared":
        preps = [(k, e) for k, e in outstanding if isinstance(e, PrepareActions)]
        if not preps:
            return None
        pid, prep = preps[0]
        return prepared(pid, [action_for(c) for c in prep.calls], at=clock)
    if kind in ("approve", "reject"):
        choice = data.draw(st.sampled_from(["current", "modified", "random"]))
        modified: tuple[Action, ...] | None = None
        h = s.plan_hash or "x"
        if choice == "modified" and s.plan:
            modified = (replace(s.plan[0], args={"changed": n}), *s.plan[1:])
            h = plan_hash(_KEYS, modified) if data.draw(st.booleans()) else h
        elif choice == "random":
            h = data.draw(st.text("0123456789abcdef", min_size=8, max_size=8))
        expires = data.draw(st.sampled_from([clock - 50, clock + 50, 10**6]))
        return decided(
            h,
            Decision.APPROVE if kind == "approve" else Decision.REJECT,
            f"apr-{n}",
            request_id=_request_of(s),
            expires_at=expires,
            at=clock,
            modified=modified if kind == "approve" else None,
        )
    if kind == "cancel":
        return cancelled("stop", at=clock)
    execs = [e for _, e in outstanding if isinstance(e, ExecuteAction)]
    k = execs[0].key if execs else "no-such-key"
    if kind == "dispatched":
        return dispatched(k, at=clock)
    if kind == "committed":
        return committed(k, "ok", at=clock)
    if kind == "stale":
        return stale(k, "v9", at=clock)
    return rejected(k, "nope", at=clock)


def _request_of(s: TaskState) -> str:
    asked = [k for k, e in s.outstanding.items() if isinstance(e, RequestApproval)]
    return asked[0] if asked else "no-request"


def _propose_again(s: TaskState, calls: list[ToolCall]) -> TaskState:
    """Take a task whose plan just finished back through a model turn proposing ``calls``."""
    assert s.status is TaskStatus.RUNNING
    (model_id,) = [k for k, e in s.outstanding.items() if isinstance(e, CallModel)]
    s, _ = step(s, replied(model_id, calls=calls), cfg)
    (prep_id,) = [k for k, e in s.outstanding.items() if isinstance(e, PrepareActions)]
    s, _ = step(s, prepared(prep_id, [action_for(c) for c in calls]), cfg)
    return s


def test_identical_proposals_get_distinct_keys() -> None:
    first_calls = [w("c1", "set_field", {"ref": "o1", "v": 1})]
    s = awaiting(first_calls)
    s, fx = step(
        s,
        decided(s.plan_hash, Decision.APPROVE, "apr-1", expires_at=10_000, request_id=ask(s)),
        cfg,
    )
    (ex1,) = fx
    assert isinstance(ex1, ExecuteAction)
    s, _ = step(s, dispatched(ex1.key), cfg)
    s, _ = step(s, committed(ex1.key, "created"), cfg)
    s = _propose_again(s, [w("c2", "set_field", {"ref": "o1", "v": 1})])
    first_hash = ex1.plan_hash
    assert s.plan_hash == first_hash
    s, fx = step(
        s,
        decided(s.plan_hash, Decision.APPROVE, "apr-2", expires_at=10_000, request_id=ask(s)),
        cfg,
    )
    (ex2,) = fx
    assert isinstance(ex2, ExecuteAction)
    assert ex2.action.tool == ex1.action.tool
    assert ex2.action.args == ex1.action.args
    assert ex2.key != ex1.key


def test_decision_for_an_earlier_request_is_ignored() -> None:
    s = awaiting([w("c1", "set_field", {"ref": "o1", "v": 1})])
    first = decided(s.plan_hash, Decision.APPROVE, "apr-1", request_id=ask(s))
    s, fx = step(s, first, cfg)
    (ex1,) = fx
    assert isinstance(ex1, ExecuteAction)
    s, _ = step(s, dispatched(ex1.key), cfg)
    s, _ = step(s, committed(ex1.key, "created"), cfg)
    s = _propose_again(s, [w("c2", "set_field", {"ref": "o1", "v": 1})])
    assert s.plan_hash == ex1.plan_hash
    assert s.status is TaskStatus.AWAITING_APPROVAL
    s2, fx = step(s, replace(first, event_id="replayed"), cfg)
    assert fx == ()
    assert s2.status is TaskStatus.AWAITING_APPROVAL
    assert replace(s2, version=s.version) == s


def test_modified_approval_keeps_keys() -> None:
    s = two()
    before = s.action_keys
    mod = (replace(s.plan[0], args={"ref": "o1", "v": 99}), s.plan[1])
    s, fx = step(
        s, decided(s.plan_hash, Decision.APPROVE, "apr-1", modified=mod, request_id=ask(s)), cfg
    )
    (ex,) = fx
    assert isinstance(ex, ExecuteAction)
    assert s.action_keys == before
    assert ex.key == before[0]


def test_remainder_reapproval_keeps_original_keys() -> None:
    s = approved(two(), expires_at=1_000, at=0)
    before = s.action_keys
    s, _ = step(s, dispatched(before[0], at=10), cfg)
    s, fx = step(s, committed(before[0], "ok", at=1_500), cfg)
    assert isinstance(fx[0], RequestApproval)
    assert s.action_keys == (before[1],)
    s, fx = step(
        s,
        decided(
            s.plan_hash, Decision.APPROVE, "apr-2", expires_at=10_000, at=1_600, request_id=ask(s)
        ),
        cfg,
    )
    (ex,) = fx
    assert isinstance(ex, ExecuteAction)
    assert ex.key == before[1]


def test_keys_are_stable_under_replay() -> None:
    def run() -> TaskState:
        s = approved(two())
        s, _ = step(s, dispatched(s.action_keys[0]), cfg)
        s, _ = step(s, committed(s.action_keys[0], "r1"), cfg)
        return s

    a, b = run(), run()
    assert a.action_keys == b.action_keys
    assert len(set(a.action_keys)) == 2
