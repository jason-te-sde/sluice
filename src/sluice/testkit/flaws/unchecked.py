"""Workers with execution-time checks removed.

Before every write the real worker checks that the approval record answers the request the
kernel accepted and that the grant (the approval and the action's index) was not used
before. Those checks also stop several broken kernels and workers. A flaw whose broken
component the real worker would stop pairs it with one of these, so the suite still shows
that the invariant catches what the broken component does; ``flaws.DEFENDED`` lists those
flaws, and the tests show the real worker stopping them.

The two checks overlap: a replayed approval that already ran is refused by both. The request
check alone also refuses a live, unused record that answered another request (unit tested),
and the reuse check alone refuses a second dispatch the kernel asks for.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from sluice.core.effects import ExecuteAction
from sluice.store.base import StoredEvent
from sluice.worker.pump import Worker


class RequestBlindWorker(Worker):
    """A worker that does not compare the record's request with the accepted one."""

    def _verify(
        self, effect: ExecuteAction, now_ms: int, history: Sequence[StoredEvent]
    ) -> str | None:
        """Check the approval as if the record answered the request the kernel accepted."""
        record = self._approvals.get(effect.approval_id)
        if record is not None:
            effect = replace(effect, request_id=record.request_id)
        return super()._verify(effect, now_ms, history)


class ReuseBlindWorker(Worker):
    """A worker that does not look at the log before using an approval grant."""

    def _verify(
        self, effect: ExecuteAction, now_ms: int, history: Sequence[StoredEvent]
    ) -> str | None:
        """Check the approval as if nothing had been dispatched or committed yet."""
        return super()._verify(effect, now_ms, ())


class GrantBlindWorker(RequestBlindWorker, ReuseBlindWorker):
    """A worker with both checks removed: any live record matching the action will do."""
