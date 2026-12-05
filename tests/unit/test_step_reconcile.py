from hypothesis import given, settings
from hypothesis import strategies as st

from sluice.core.config import KernelConfig
from sluice.core.effects import (
    CallModel,
    CallTool,
    ExecuteAction,
    Finish,
    Notify,
    PrepareActions,
    Reconcile,
    RequestApproval,
    SetTimer,
)
from sluice.core.events import Event
from sluice.core.model import ActionState, Decision, Outcome, TaskStatus
from sluice.core.state import TaskState
from sluice.core.step import step
from tests.unit.helpers import (
    SPECS,
    action_for,
    ask,
    awaiting,
    call,
    cancelled,
    decided,
    dispatched,
    prepared,
    replied,
    resolved,
    submitted,
    timer_fired,
    unknown,
    w,
)

cfg = KernelConfig(binding_key=b"k" * 16)
BACKOFF = (1_000, 2_000, 4_000, 8_000, 16_000, 32_000)


def key(s: TaskState, i: int) -> str:
    return s.action_keys[i]


def executing(n: int = 1, *, expires_at: int = 10_000_000) -> TaskState:
    s = awaiting([w(f"c{i}", "set_field", {"ref": f"o{i}", "v": i}) for i in range(n)])
    s, _ = step(
        s,
        decided(s.plan_hash, Decision.APPROVE, "apr-1", expires_at=expires_at, request_id=ask(s)),
        cfg,
    )
    return s


def unknown_state(n: int = 1) -> TaskState:
    s = executing(n)
    k = key(s, 0)
    s, _ = step(s, dispatched(k, at=500), cfg)
    s, _ = step(s, unknown(k, at=900), cfg)
    return s


def outstanding_of(s: TaskState, kind: type) -> list:  # type: ignore[type-arg]
    return [e for e in s.outstanding.values() if isinstance(e, kind)]


def tool_msgs(s: TaskState) -> list[tuple[str | None, str, bool]]:
    return [(m.call_id, m.content, m.is_error) for m in s.messages if m.role == "tool"]


def test_unknown_outcome_reconciles_before_any_retry() -> None:
    s = executing()
    k = key(s, 0)
    s, _ = step(s, dispatched(k, at=500), cfg)
    s, fx = step(s, unknown(k, at=900), cfg)
    assert len(fx) == 1
    (rec,) = fx
    assert isinstance(rec, Reconcile)
    assert (rec.key, rec.index, rec.attempt, rec.dispatched_at) == (k, 0, 1, 500)
    assert rec.action == s.plan[0]
    assert s.action_states == (ActionState.UNKNOWN,)
    assert s.reconcile_attempts[k] == 1
    assert outstanding_of(s, ExecuteAction) == []
    assert outstanding_of(s, Reconcile) == [rec]


def test_unknown_without_dispatch_marker_uses_event_time() -> None:
    s = executing()
    k = key(s, 0)
    s, fx = step(s, unknown(k, at=900), cfg)
    assert isinstance(fx[0], Reconcile)
    assert fx[0].dispatched_at == 900


def test_unknown_for_no_outstanding_execute_is_ignored() -> None:
    s = unknown_state()
    s2, fx = step(s, unknown(key(s, 0), at=950), cfg)
    assert fx == ()
    assert s2.action_states == s.action_states
    s3, fx = step(s, unknown("no-such-key", at=950), cfg)
    assert fx == ()
    assert s3.outstanding == s.outstanding


def test_reconcile_committed_counts_as_commit() -> None:
    s = unknown_state(2)
    k = key(s, 0)
    s, fx = step(s, resolved(k, Outcome.COMMITTED, at=2_000), cfg)
    assert s.action_states == (ActionState.COMMITTED, ActionState.PENDING)
    assert tool_msgs(s) == [("c0", "", False)]
    assert outstanding_of(s, Reconcile) == []
    (nxt,) = fx
    assert isinstance(nxt, ExecuteAction)
    assert nxt.key == key(s, 1)


def test_reconcile_committed_carries_result_text() -> None:
    s = unknown_state()
    s, fx = step(s, resolved(key(s, 0), Outcome.COMMITTED, "applied", at=2_000), cfg)
    assert tool_msgs(s) == [("c0", "applied", False)]
    assert s.status is TaskStatus.RUNNING
    assert [type(e) for e in fx] == [CallModel]


def test_reconcile_absent_retries_with_same_key() -> None:
    s = unknown_state()
    k = key(s, 0)
    s, fx = step(s, resolved(k, Outcome.ABSENT, at=2_000), cfg)
    (ex,) = fx
    assert isinstance(ex, ExecuteAction)
    assert ex.key == k
    assert ex.index == 0
    assert s.action_states == (ActionState.PENDING,)
    assert outstanding_of(s, Reconcile) == []
    assert outstanding_of(s, ExecuteAction) == [ex]


def test_resolved_for_unknown_key_is_ignored() -> None:
    s = unknown_state()
    s2, fx = step(s, resolved("no-such-key", Outcome.ABSENT, at=2_000), cfg)
    assert fx == ()
    assert s2.outstanding == s.outstanding
    assert s2.action_states == s.action_states


def test_still_unknown_backs_off_with_configured_delays() -> None:
    s = unknown_state()
    k = key(s, 0)
    at = 5_000
    fire_ats = []
    for n in range(1, 6):
        s, fx = step(s, resolved(k, Outcome.STILL_UNKNOWN, at=at), cfg)
        (timer,) = fx
        assert isinstance(timer, SetTimer)
        assert timer.timer_id == f"reconcile:{k}:{n + 1}"
        assert s.reconcile_attempts[k] == n + 1
        fire_ats.append(timer.fire_at)
        assert outstanding_of(s, Reconcile) == []
        assert outstanding_of(s, SetTimer) == [timer]
        s, fx = step(s, timer_fired(timer.timer_id, at=timer.fire_at), cfg)
        (rec,) = fx
        assert isinstance(rec, Reconcile)
        assert rec.attempt == n + 1
        assert rec.key == k
        assert rec.index == 0
        assert rec.dispatched_at == 500
        assert outstanding_of(s, SetTimer) == []
        at += 100
    assert fire_ats == [5_000 + 1_000, 5_100 + 2_000, 5_200 + 4_000, 5_300 + 8_000, 5_400 + 16_000]
    assert BACKOFF[:5] == (1_000, 2_000, 4_000, 8_000, 16_000)


def test_still_unknown_past_limit_needs_attention() -> None:
    s = unknown_state()
    k = key(s, 0)
    for _ in range(5):
        s, _ = step(s, resolved(k, Outcome.STILL_UNKNOWN, at=5_000), cfg)
        (timer,) = outstanding_of(s, SetTimer)
        s, _ = step(s, timer_fired(timer.timer_id, at=9_000), cfg)
    s, fx = step(s, resolved(k, Outcome.STILL_UNKNOWN, at=50_000), cfg)
    assert s.status is TaskStatus.NEEDS_ATTENTION
    (note,) = fx
    assert isinstance(note, Notify)
    assert note.kind == "needs_attention"
    assert note.text == "outcome of action 0 (set_field) still unknown after 6 reconcile attempts"
    assert outstanding_of(s, SetTimer) == []
    assert outstanding_of(s, Reconcile) == []
    assert s.action_states == (ActionState.UNKNOWN,)


def test_absent_after_cancel_does_not_retry() -> None:
    s = unknown_state(2)
    k = key(s, 0)
    s, fx = step(s, cancelled("stop", at=1_000), cfg)
    assert fx == ()
    s, fx = step(s, resolved(k, Outcome.ABSENT, at=2_000), cfg)
    assert [type(e) for e in fx] == [Finish]
    assert s.status is TaskStatus.CANCELLED
    assert s.action_states == (ActionState.VOID, ActionState.VOID)
    assert ("c0", "cancelled; the action never took effect", True) in tool_msgs(s)
    assert not outstanding_of(s, ExecuteAction)


def test_absent_after_approval_expiry_requests_reapproval() -> None:
    s = executing(2, expires_at=3_000)
    k = key(s, 0)
    s, _ = step(s, dispatched(k, at=500), cfg)
    s, _ = step(s, unknown(k, at=900), cfg)
    s, fx = step(s, resolved(k, Outcome.ABSENT, at=4_000), cfg)
    (req,) = fx
    assert isinstance(req, RequestApproval)
    assert s.status is TaskStatus.AWAITING_APPROVAL
    assert len(req.plan) == 2
    assert s.action_states == (ActionState.PENDING, ActionState.PENDING)
    assert not outstanding_of(s, ExecuteAction)


def test_timer_fired_for_unknown_timer_is_ignored() -> None:
    s = unknown_state()
    s2, fx = step(s, timer_fired("reconcile:nope:2", at=9_000), cfg)
    assert fx == ()
    assert s2.outstanding == s.outstanding


def test_cancel_in_every_finishing_branch_drops_model_and_tool_calls() -> None:
    s = TaskState.initial("t1")
    s, _ = step(s, submitted("t1", "go", tools=SPECS), cfg)
    calls = [call("r1", "search", {"q": "x"}), w("c1", "set_field", {"ref": "o1"})]
    s, fx = step(s, replied("t1:1:0", calls=calls), cfg)
    assert [type(e) for e in fx] == [CallTool, PrepareActions]
    prep_id = fx[1].effect_id
    s, _ = step(s, prepared(prep_id, [action_for(calls[1])]), cfg)
    assert s.status is TaskStatus.AWAITING_APPROVAL
    assert outstanding_of(s, CallTool)
    s, fx = step(s, cancelled("stop"), cfg)
    assert s.status is TaskStatus.CANCELLED
    assert [type(e) for e in s.outstanding.values()] == [Finish]
    assert [type(e) for e in fx] == [Finish]


# --- property: no write for a key between its unknown outcome and an ABSENT result ---


@settings(max_examples=200, deadline=None)
@given(data=st.data())
def test_no_write_between_unknown_and_absent(data: st.DataObject) -> None:
    s = executing(2, expires_at=data.draw(st.sampled_from([3_000, 10**9])))
    k0 = key(s, 0)
    s, _ = step(s, dispatched(k0, at=500), cfg)
    s, _ = step(s, unknown(k0, at=900), cfg)
    clock = 1_000
    for _ in range(data.draw(st.integers(1, 25))):
        clock += data.draw(st.integers(1, 5_000))
        kind = data.draw(
            st.sampled_from(["still", "absent", "committed", "timer", "cancel", "dup", "other"])
        )
        ev: Event
        if kind == "still":
            ev = resolved(k0, Outcome.STILL_UNKNOWN, at=clock)
        elif kind == "absent":
            ev = resolved(k0, Outcome.ABSENT, at=clock)
        elif kind == "committed":
            ev = resolved(k0, Outcome.COMMITTED, "ok", at=clock)
        elif kind == "cancel":
            ev = cancelled("stop", at=clock)
        elif kind == "dup":
            ev = unknown(k0, at=clock)
        elif kind == "other":
            ev = dispatched(k0, at=clock)
        else:
            timers = outstanding_of(s, SetTimer)
            if not timers:
                continue
            ev = timer_fired(timers[0].timer_id, at=clock)
        gated = k0 in {e.key for e in outstanding_of(s, Reconcile)} or bool(
            outstanding_of(s, SetTimer)
        )
        s, fx = step(s, ev, cfg)
        absent = (
            isinstance(ev, type(resolved("x", Outcome.ABSENT))) and ev.outcome is Outcome.ABSENT
        )
        for e in fx:
            if isinstance(e, ExecuteAction) and e.key == k0:
                assert gated
                assert absent


def exhaust_reconcile(s: TaskState) -> TaskState:
    k = key(s, 0)
    for _ in range(5):
        s, _ = step(s, resolved(k, Outcome.STILL_UNKNOWN, at=5_000), cfg)
        (timer,) = outstanding_of(s, SetTimer)
        s, _ = step(s, timer_fired(timer.timer_id, at=9_000), cfg)
    s, _ = step(s, resolved(k, Outcome.STILL_UNKNOWN, at=50_000), cfg)
    assert s.status is TaskStatus.NEEDS_ATTENTION
    return s


def test_cancel_after_the_reconcile_limit_says_the_outcome_is_still_unknown() -> None:
    s = exhaust_reconcile(unknown_state())
    s, fx = step(s, cancelled("stop", at=60_000), cfg)
    assert s.status is TaskStatus.CANCELLED
    expected = "cancelled: stop; outcome of action 0 (set_field) still unknown"
    assert s.summary == expected
    assert fx == (Finish(fx[0].effect_id, TaskStatus.CANCELLED, expected),)
    assert s.action_states == (ActionState.UNKNOWN,)
