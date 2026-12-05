"""Run one task end to end in memory: read, propose two writes, approve, finish.

No network and no database. A scripted model stands in for a real one.
"""

from __future__ import annotations

import sys

from pydantic import BaseModel

from sluice.approvals.decide import decide
from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.events import (
    ActionCommitted,
    ActionDispatched,
    ActionsPrepared,
    ApprovalDecided,
    Event,
    ModelReplied,
    Submitted,
    ToolReturned,
)
from sluice.core.model import JSON, Action, Decision, TaskStatus, ToolCall
from sluice.models.base import ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.store.memory import MemoryStore
from sluice.tools import Absent, Committed, ReconcileResult, TargetChanged, ToolRegistry, tool
from sluice.worker.ports import SystemClock
from sluice.worker.pump import Worker

TASK = "demo-1"


class TicketRef(BaseModel):
    """Arguments that name one ticket."""

    ref: str


class SetStatusArgs(BaseModel):
    """Arguments of the status change."""

    ref: str
    status: str


TICKETS = {"T-1": "open", "T-2": "open"}
VERSIONS = {"T-1": 0, "T-2": 0}
RECEIPTS: dict[str, str] = {}


@tool(level="read")
def get_ticket(args: TicketRef) -> str:
    """Return a ticket's current status."""
    return f"{args.ref} is {TICKETS[args.ref]}"


@tool(level="write", name="set_status")
class SetStatus:
    """Change a ticket's status."""

    Args = SetStatusArgs

    def target(self, args: dict[str, JSON]) -> str | None:
        """Name the object the write touches."""
        return f"ticket:{args['ref']}"

    def read_version(self, target_ref: str) -> str | None:
        """Return the target's current version, read from the system itself."""
        return str(VERSIONS[target_ref.removeprefix("ticket:")])

    def execute(self, action: Action, key: str) -> str:
        """Apply the write once per idempotency key."""
        ref = str(action.args["ref"])
        if str(VERSIONS[ref]) != action.target_version:
            raise TargetChanged(str(VERSIONS[ref]))
        TICKETS[ref] = str(action.args["status"])
        VERSIONS[ref] += 1
        RECEIPTS[key] = f"{ref} -> {TICKETS[ref]}"
        return RECEIPTS[key]

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Say whether the write behind this key took effect."""
        return Committed(RECEIPTS[key]) if key in RECEIPTS else Absent()


class PrintingSink:
    """Collects approval requests and prints the final notification."""

    def __init__(self) -> None:
        """Create a sink with no requests."""
        self.requests: list[RequestApproval] = []

    def request(self, task_id: str, effect: RequestApproval) -> None:
        """Remember the approval card once."""
        if all(r.effect_id != effect.effect_id for r in self.requests):
            self.requests.append(effect)

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        """Ignore notifications; the audit trail shows them."""


def describe(event: Event) -> str:
    """Return a one-line summary of an event for the audit trail."""
    match event:
        case Submitted():
            return f"request: {event.request}"
        case ModelReplied():
            names = ", ".join(c.tool for c in event.tool_calls) or "final answer"
            return f"model: {names}"
        case ToolReturned():
            return f"read result: {event.content}"
        case ActionsPrepared():
            return f"{len(event.actions)} writes bound to target versions"
        case ApprovalDecided():
            return f"{event.decision.value} by {event.approver}"
        case ActionDispatched():
            return "dispatch marker written before the call"
        case ActionCommitted():
            return f"committed: {event.result}"
        case _:
            return ""


def main() -> int:
    """Run the demo and return the exit status."""
    cfg = KernelConfig(binding_key=b"quickstart-binding-key")
    store = MemoryStore()
    approvals = MemoryApprovals()
    sink = PrintingSink()
    clock = SystemClock()
    registry = ToolRegistry()
    registry.register(get_ticket)
    registry.register(SetStatus())
    store.create_task(
        Submitted(
            "demo-1:submitted",
            clock.now_ms(),
            TASK,
            "Close tickets T-1 and T-2 if T-1 is open",
            "scripted",
            registry.specs(),
        )
    )
    model = ScriptedModel(
        [
            ModelReply("", (ToolCall("r1", "get_ticket", {"ref": "T-1"}),), 12, 6),
            ModelReply(
                "",
                (
                    ToolCall("w1", "set_status", {"ref": "T-1", "status": "closed"}),
                    ToolCall("w2", "set_status", {"ref": "T-2", "status": "closed"}),
                ),
                14,
                9,
            ),
            ModelReply("Closed T-1 and T-2.", (), 10, 5),
        ]
    )
    worker = Worker(
        worker_id="quickstart",
        store=store,
        cfg=cfg,
        model=model,
        tools=registry,
        approvals=approvals,
        authorize=lambda approver, action: True,
        approval_sink=sink,
        notify_sink=sink,
        clock=clock,
    )

    state = worker.run(TASK)
    (card,) = sink.requests
    print(f"task is {state.status.name}; nothing has been written yet")
    print("approval card:")
    for number, action in enumerate(card.plan, start=1):
        print(
            f"  {number}. {action.tool} {action.args} (target {action.target_ref}"
            f" at version {action.target_version})"
        )
    print(f"  plan hash: {card.plan_hash}")

    decide(
        store=store,
        registry=approvals,
        cfg=cfg,
        task_id=TASK,
        plan_hash=card.plan_hash,
        approver="alice",
        decision=Decision.APPROVE,
        now_ms=clock.now_ms(),
    )
    state = worker.run(TASK)

    print("audit trail:")
    for stored in store.read(TASK):
        line = describe(stored.event)
        print(f"  {stored.seq:>2}  {type(stored.event).__name__:<20} {line}".rstrip())
    print(f"status: {state.status.name}")
    return (
        0
        if state.status is TaskStatus.DONE and TICKETS == {"T-1": "closed", "T-2": "closed"}
        else 1
    )


if __name__ == "__main__":
    sys.exit(main())
