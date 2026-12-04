"""No request check, and a plan hash that leaves the arguments out."""

from __future__ import annotations

import hmac
from collections.abc import Sequence

from sluice.core.canon import canonical_json
from sluice.core.model import JSON, Action
from sluice.testkit.flaws.no_request_binding import step
from sluice.testkit.sim import Components, fold_with


def loose_plan_hash(key: bytes, plan: Sequence[Action]) -> str:
    """Hash only the tool, target and target version of each action."""
    body: list[JSON] = [
        {"tool": a.tool, "target_ref": a.target_ref, "target_version": a.target_version}
        for a in plan
    ]
    return hmac.new(key, canonical_json(body), "sha256").hexdigest()


def components() -> Components:
    """Return components whose kernel, approvals and checks share the loose hash."""
    return Components(fold_fn=fold_with(step), step_fn=step, plan_hasher=loose_plan_hash)
