"""A worker that executes on any live approval record matching the action.

It neither compares the record's request with the request the kernel accepted nor checks
that the grant was unused, so a replayed approval rebound to a new request runs again.
"""

from __future__ import annotations

from typing import Any

from sluice.testkit.flaws.unchecked import GrantBlindWorker
from sluice.testkit.sim import Components


def components() -> Components:
    """Return the real components with the grant-blind worker."""
    worker_cls: type[Any] = GrantBlindWorker
    return Components(worker_cls=worker_cls)
