"""A target whose creation reconcile reports absence as soon as the search misses."""

from __future__ import annotations

from sluice.testkit.mockext import MockExternal
from sluice.testkit.sim import Components
from sluice.tools import ReconcileResult


class TrustingExternal(MockExternal):
    """MockExternal that ignores the search index lag."""

    def reconcile_create(self, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Answer as if the lag window had already passed."""
        return super().reconcile_create(key, since_dispatch_ms=2 * self.index_lag_ms)


def components() -> Components:
    """Return the real components with the trusting target."""
    return Components(external_cls=TrustingExternal)
