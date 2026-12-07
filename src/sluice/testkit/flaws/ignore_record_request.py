"""A worker that executes on an approval record answering another request."""

from __future__ import annotations

from typing import Any

from sluice.testkit.flaws.unchecked import RequestBlindWorker
from sluice.testkit.sim import Components


def components() -> Components:
    """Return the real components with the request-blind worker."""
    worker_cls: type[Any] = RequestBlindWorker
    return Components(worker_cls=worker_cls)
