"""Deliberately broken variants of the real components, for proving the simulator has teeth."""

from __future__ import annotations

from collections.abc import Callable

from sluice.testkit.flaws import (
    blind_retry,
    drop_tool_result,
    ignore_cancel,
    loose_approval_binding,
    no_request_binding,
    replay_resends,
    trust_duplicate_event,
    trust_search_index,
    unchecked_grant,
    unfenced_lease,
)
from sluice.testkit.sim import Components

ALL: dict[str, Callable[[], Components]] = {
    "blind_retry": blind_retry.components,
    "no_request_binding": no_request_binding.components,
    "loose_approval_binding": loose_approval_binding.components,
    "unfenced_lease": unfenced_lease.components,
    "replay_resends": replay_resends.components,
    "ignore_cancel": ignore_cancel.components,
    "drop_tool_result": drop_tool_result.components,
    "trust_search_index": trust_search_index.components,
    "unchecked_grant": unchecked_grant.components,
    "trust_duplicate_event": trust_duplicate_event.components,
}

DEFENDED: dict[str, Callable[[], Components]] = {
    "blind_retry": blind_retry.defended,
    "replay_resends": replay_resends.defended,
    "no_request_binding": no_request_binding.defended,
}
"""Flaws whose broken component the real worker stops: each pairs it with the real worker."""
