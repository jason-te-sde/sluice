"""Canonical JSON and the HMAC bindings built on it."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Sequence

from sluice.core.model import JSON, Action


def canonical_json(obj: JSON) -> bytes:
    """Serialize to canonical JSON: sorted keys, no spaces, UTF-8, no NaN.

    Args:
        obj: A JSON value.

    Returns:
        The canonical UTF-8 bytes.

    Raises:
        ValueError: If the value contains NaN or infinity.
    """
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def action_body(a: Action) -> dict[str, JSON]:
    """Return the hashed part of an action. The call id is deliberately excluded."""
    return {
        "tool": a.tool,
        "args": a.args,
        "target_ref": a.target_ref,
        "target_version": a.target_version,
    }


def plan_hash(key: bytes, plan: Sequence[Action]) -> str:
    """Compute the HMAC-SHA256 of a plan, binding tool, args, target and order."""
    body: JSON = [action_body(a) for a in plan]
    return hmac.new(key, canonical_json(body), "sha256").hexdigest()


def idempotency_key(task_id: str, scope: str, index: int) -> str:
    """Derive the idempotency key of the action at ``index`` within one proposal.

    ``scope`` identifies the proposal, so two byte-identical proposals never share keys.
    """
    return hashlib.sha256(canonical_json([task_id, scope, index])).hexdigest()
