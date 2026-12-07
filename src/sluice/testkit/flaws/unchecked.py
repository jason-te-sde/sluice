"""Workers with one execution-time check removed.

The real worker checks every write against the approval record before it dispatches, and
that check also stops several broken kernels and workers. A flaw whose broken component
the real worker would stop pairs it with one of these, so the suite still shows that the
invariant catches what the broken component does; ``flaws.DEFENDED`` lists those flaws and
the tests show the real worker stopping them.
"""

from __future__ import annotations

from dataclasses import replace

from sluice.core.effects import ExecuteAction
from sluice.worker.pump import Worker


class RequestBlindWorker(Worker):
    """A worker that does not compare the record's request with the accepted one."""

    def _verify(self, effect: ExecuteAction, now_ms: int) -> str | None:
        """Check the approval as if the record answered the request the kernel accepted."""
        record = self._approvals.get(effect.approval_id)
        if record is not None:
            effect = replace(effect, request_id=record.request_id)
        return super()._verify(effect, now_ms)
