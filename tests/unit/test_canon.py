from dataclasses import replace

import pytest

from sluice.core.canon import action_body, canonical_json, idempotency_key, plan_hash
from sluice.core.model import Action

KEY = b"test-key"
V = "2026-12-01T10:00:00.000+0000"
A0 = Action("c1", "update_fields", {"issue": "LK-1", "priority": "High"}, "LK-1", V)
A1 = Action("c2", "add_comment", {"issue": "LK-1", "body": "Raised to High"}, "LK-1", V)


def test_canonical_json_sorts_keys_and_keeps_unicode() -> None:
    expected = '{"a":[1,2.5,null,true],"b":"é"}'.encode()
    assert canonical_json({"b": "é", "a": [1, 2.5, None, True]}) == expected


def test_canonical_json_rejects_nan() -> None:
    with pytest.raises(ValueError, match="Out of range"):
        canonical_json({"x": float("nan")})


def test_action_body_is_canonical() -> None:
    assert canonical_json(action_body(A0)) == (
        b'{"args":{"issue":"LK-1","priority":"High"},"target_ref":"LK-1",'
        b'"target_version":"2026-12-01T10:00:00.000+0000","tool":"update_fields"}'
    )


def test_plan_hash_vector() -> None:
    assert (
        plan_hash(KEY, [A0, A1])
        == "543a525cc1e764f251c60a3499431cd94f17402cc35e05e03e935b0942a79062"
    )


def test_plan_hash_binds_args() -> None:
    low = Action("c1", "update_fields", {"issue": "LK-1", "priority": "Low"}, "LK-1", V)
    assert (
        plan_hash(KEY, [low, A1])
        == "50cf9f5962b52f21889110d27841eae6d40291ae66dcd2b4a01d34ef8827f684"
    )


def test_plan_hash_binds_order() -> None:
    assert (
        plan_hash(KEY, [A1, A0])
        == "5e091a9db4116874511c6129ae1738086366f4ddae76e10d6d7aa7e19a5058df"
    )


def test_plan_hash_ignores_call_id() -> None:
    assert plan_hash(KEY, [replace(A0, call_id="zz"), A1]) == plan_hash(KEY, [A0, A1])


def test_idempotency_key_vectors() -> None:
    h = "543a525cc1e764f251c60a3499431cd94f17402cc35e05e03e935b0942a79062"
    assert (
        idempotency_key("task-1", h, 0)
        == "28087a3651efda92d741304ea71b7fe28a79c89a05ba6453fa3d833a5769b91e"
    )
    assert (
        idempotency_key("task-1", h, 1)
        == "e1672ed715cf0c8ca01cdf7d952d4c0ec673897293105a3c33aa6b160dcbc823"
    )
