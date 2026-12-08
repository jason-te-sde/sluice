import pytest
from hypothesis import given
from hypothesis import strategies as st

from sluice.core.codec import CodecError, decode_event, encode_event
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
from sluice.core.model import JSON, Action, Decision, Level, Outcome, ToolCall, ToolSpec

TEXT = st.text(max_size=12)
INTS = st.integers(min_value=-(2**53), max_value=2**53)
JSONS: st.SearchStrategy[JSON] = st.recursive(
    st.none() | st.booleans() | INTS | TEXT | st.floats(allow_nan=False, allow_infinity=False),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(TEXT, inner, max_size=3),
    max_leaves=8,
)
OBJS = st.dictionaries(TEXT, JSONS, max_size=3)
OPT_TEXT = st.none() | TEXT

SPECS = st.builds(
    ToolSpec, name=TEXT, level=st.sampled_from(Level), description=TEXT, input_schema=OBJS
)
CALLS = st.builds(ToolCall, call_id=TEXT, tool=TEXT, args=OBJS, args_error=OPT_TEXT)
ACTIONS = st.builds(
    Action, call_id=TEXT, tool=TEXT, args=OBJS, target_ref=OPT_TEXT, target_version=OPT_TEXT
)
TUPLES_SPEC = st.lists(SPECS, max_size=2).map(tuple)
TUPLES_CALL = st.lists(CALLS, max_size=2).map(tuple)
TUPLES_ACTION = st.lists(ACTIONS, max_size=2).map(tuple)
HEAD = {"event_id": TEXT, "at": INTS}

EVENTS: st.SearchStrategy[Event] = st.one_of(
    st.builds(
        Submitted, **HEAD, task_id=TEXT, request=TEXT, model=TEXT, tools=TUPLES_SPEC, system=TEXT
    ),
    st.builds(
        ModelReplied,
        **HEAD,
        effect_id=TEXT,
        text=TEXT,
        tool_calls=TUPLES_CALL,
        input_tokens=INTS,
        output_tokens=INTS,
        raw=JSONS,
    ),
    st.builds(ModelFailed, **HEAD, effect_id=TEXT, reason=TEXT),
    st.builds(ToolReturned, **HEAD, effect_id=TEXT, ok=st.booleans(), content=TEXT),
    st.builds(ActionsPrepared, **HEAD, effect_id=TEXT, actions=TUPLES_ACTION),
    st.builds(PrepareFailed, **HEAD, effect_id=TEXT, reason=TEXT),
    st.builds(
        ApprovalDecided,
        **HEAD,
        plan_hash=TEXT,
        request_id=TEXT,
        decision=st.sampled_from(Decision),
        approval_id=TEXT,
        approver=TEXT,
        expires_at=INTS,
        reason=TEXT,
        modified=st.none() | TUPLES_ACTION,
    ),
    st.builds(ActionDispatched, **HEAD, key=TEXT),
    st.builds(ActionCommitted, **HEAD, key=TEXT, result=TEXT),
    st.builds(ActionRejected, **HEAD, key=TEXT, reason=TEXT),
    st.builds(ActionStale, **HEAD, key=TEXT, current_version=OPT_TEXT),
    st.builds(ActionOutcomeUnknown, **HEAD, key=TEXT, reason=TEXT),
    st.builds(ReconcileResolved, **HEAD, key=TEXT, outcome=st.sampled_from(Outcome), result=TEXT),
    st.builds(Cancelled, **HEAD, reason=TEXT),
    st.builds(TimerFired, **HEAD, timer_id=TEXT),
    st.builds(EffectDone, **HEAD, effect_id=TEXT),
)


@given(EVENTS)
def test_codec_round_trip(e: Event) -> None:
    b = encode_event(e)
    assert decode_event(b) == e
    assert encode_event(decode_event(b)) == b


def test_decode_unknown_kind_names_it() -> None:
    with pytest.raises(CodecError, match="Nope"):
        decode_event(b'{"kind":"Nope"}')


def test_a_marker_written_before_it_named_its_approval_decodes() -> None:
    old = b'{"at":1,"event_id":"m","key":"k","kind":"ActionDispatched"}'
    marker = decode_event(old)
    assert marker == ActionDispatched("m", 1, "k")
    assert isinstance(marker, ActionDispatched)
    assert (marker.approval_id, marker.index) == ("", -1)
