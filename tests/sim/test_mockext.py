"""The mock target system: versions, faults, no key deduplication, and a lagging index."""

from __future__ import annotations

import json

import pytest

from sluice.core.model import Action, ToolCall
from sluice.testkit.mockext import ExecFault, MockExternal
from sluice.tools import (
    Absent,
    ActionRefused,
    Committed,
    OutcomeUnknown,
    StillUnknown,
    TargetChanged,
    ToolRegistry,
)

LAG = 1_500


class Clock:
    def __init__(self) -> None:
        self.now = 1_000

    def now_ms(self) -> int:
        return self.now


def world() -> tuple[Clock, MockExternal, ToolRegistry]:
    clock = Clock()
    external = MockExternal(clock, index_lag_ms=LAG)
    registry = ToolRegistry()
    for t in external.tools():
        registry.register(t)
    return clock, external, registry


def set_call(ref: str = "a", value: str = "open") -> ToolCall:
    return ToolCall("c1", "set_field", {"ref": ref, "field": "status", "value": value})


def create_call(title: str = "note") -> ToolCall:
    return ToolCall("c2", "create_object", {"parent": "a", "title": title})


def prepared(registry: ToolRegistry, call: ToolCall) -> Action:
    (action,) = registry.prepare([call])
    return action


def test_set_field_binds_to_version_and_commits_once() -> None:
    _, external, registry = world()
    action = prepared(registry, set_call())
    assert (action.target_ref, action.target_version) == ("a", "0")
    registry.execute(action, "k1")
    assert [(c.key, c.tool, c.ref, c.args) for c in external.commits] == [
        ("k1", "set_field", "a", {"ref": "a", "field": "status", "value": "open"})
    ]
    read = json.loads(registry.call_read(ToolCall("r", "get_object", {"ref": "a"})))
    assert read == {"ref": "a", "version": 1, "fields": {"status": "open"}}


def test_set_field_refuses_a_moved_target() -> None:
    _, external, registry = world()
    action = prepared(registry, set_call())
    external.bump("a")
    with pytest.raises(TargetChanged) as raised:
        registry.execute(action, "k1")
    assert raised.value.current_version == "1"
    assert external.commits == []


def test_set_field_reconcile_looks_for_the_key() -> None:
    _, external, registry = world()
    action = prepared(registry, set_call())
    assert registry.reconcile(action, "k1", since_dispatch_ms=0) == Absent()
    registry.execute(action, "k1")
    assert isinstance(registry.reconcile(action, "k1", since_dispatch_ms=0), Committed)
    assert external.reconciles == 2


def test_timeout_before_commit_leaves_no_commit() -> None:
    _, external, registry = world()
    external.next_fault = lambda: ExecFault.TIMEOUT_BEFORE_COMMIT
    with pytest.raises(OutcomeUnknown):
        registry.execute(prepared(registry, set_call()), "k1")
    assert external.commits == []


def test_timeout_after_commit_keeps_the_commit() -> None:
    _, external, registry = world()
    external.next_fault = lambda: ExecFault.TIMEOUT_AFTER_COMMIT
    with pytest.raises(OutcomeUnknown):
        registry.execute(prepared(registry, set_call()), "k1")
    assert [c.key for c in external.commits] == ["k1"]


def test_refuse_leaves_no_commit() -> None:
    _, external, registry = world()
    external.next_fault = lambda: ExecFault.REFUSE
    with pytest.raises(ActionRefused):
        registry.execute(prepared(registry, create_call()), "k1")
    assert external.commits == []


def test_commits_are_not_deduplicated_by_key() -> None:
    _, external, registry = world()
    action = prepared(registry, create_call())
    registry.execute(action, "k1")
    registry.execute(action, "k1")
    assert [c.key for c in external.commits] == ["k1", "k1"]
    assert len({c.ref for c in external.commits}) == 2


def test_created_object_is_searchable_only_after_the_index_lag() -> None:
    clock, external, registry = world()
    registry.execute(prepared(registry, create_call()), "k1")
    assert external.search("k1") == []
    clock.now += LAG - 1
    assert external.search("k1") == []
    clock.now += 1
    assert external.search("k1") == [external.commits[0].ref]


def test_create_reconcile_is_unknown_inside_twice_the_lag_then_absent() -> None:
    _, external, registry = world()
    action = prepared(registry, create_call())
    assert registry.reconcile(action, "k1", since_dispatch_ms=2 * LAG - 1) == StillUnknown()
    assert registry.reconcile(action, "k1", since_dispatch_ms=2 * LAG) == Absent()
    assert external.index_lag_hits == 0


def test_create_reconcile_counts_index_lag_while_the_commit_is_hidden() -> None:
    clock, external, registry = world()
    external.next_fault = lambda: ExecFault.TIMEOUT_AFTER_COMMIT
    action = prepared(registry, create_call())
    with pytest.raises(OutcomeUnknown):
        registry.execute(action, "k1")
    assert registry.reconcile(action, "k1", since_dispatch_ms=0) == StillUnknown()
    assert external.index_lag_hits == 1
    clock.now += LAG
    assert isinstance(registry.reconcile(action, "k1", since_dispatch_ms=LAG), Committed)
    assert external.index_lag_hits == 1


def test_a_late_landing_write_is_absent_until_it_lands() -> None:
    clock, external, registry = world()
    external.next_fault = lambda: ExecFault.TIMEOUT_LANDS_LATE
    external.next_delay_ms = lambda: 300
    action = prepared(registry, set_call())
    sent_at = clock.now
    with pytest.raises(OutcomeUnknown):
        registry.execute(action, "k1")
    assert external.commits == []
    clock.now += 299
    assert registry.reconcile(action, "k1", since_dispatch_ms=299) == Absent()
    clock.now += 1
    assert isinstance(registry.reconcile(action, "k1", since_dispatch_ms=300), Committed)
    assert [(c.key, c.at) for c in external.commits] == [("k1", sent_at + 300)]


def test_apply_due_lands_writes_without_a_reconcile() -> None:
    clock, external, registry = world()
    external.next_fault = lambda: ExecFault.TIMEOUT_LANDS_LATE
    external.next_delay_ms = lambda: 10
    with pytest.raises(OutcomeUnknown):
        registry.execute(prepared(registry, create_call()), "k1")
    external.apply_due(clock.now + 9)
    assert external.commits == []
    external.apply_due(clock.now + 10)
    assert [c.key for c in external.commits] == ["k1"]


def test_a_late_landing_write_applies_even_if_the_target_moved_meanwhile() -> None:
    clock, external, registry = world()
    external.next_fault = lambda: ExecFault.TIMEOUT_LANDS_LATE
    external.next_delay_ms = lambda: 50
    with pytest.raises(OutcomeUnknown):
        registry.execute(prepared(registry, set_call()), "k1")
    external.bump("a")
    clock.now += 50
    read = json.loads(registry.call_read(ToolCall("r", "get_object", {"ref": "a"})))
    assert read == {"ref": "a", "version": 2, "fields": {"status": "open"}}
    assert [c.key for c in external.commits] == ["k1"]
