"""Small fakes shared by worker and tracing tests."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel

from sluice.approvals.records import MemoryApprovals
from sluice.core.config import KernelConfig
from sluice.core.effects import Finish, Notify, RequestApproval
from sluice.core.events import Submitted
from sluice.core.model import JSON, Action, ToolSpec
from sluice.models.base import ModelAdapter, ModelError, ModelReply
from sluice.models.scripted import ScriptedModel
from sluice.store.memory import MemoryStore
from sluice.tools import (
    Absent,
    ActionRefused,
    Committed,
    OutcomeUnknown,
    ReconcileResult,
    TargetChanged,
    ToolRegistry,
    tool,
)
from sluice.worker.pump import Worker

TASK = "t1"
KEY = b"k" * 16


class FakeClock:
    """A clock the test sets by hand."""

    def __init__(self, now: int = 0) -> None:
        self.now = now

    def now_ms(self) -> int:
        return self.now


class RecordingApprovalSink:
    """Remembers approval requests; repeated effect ids are ignored."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, RequestApproval]] = []

    def request(self, task_id: str, effect: RequestApproval) -> None:
        if all(e.effect_id != effect.effect_id for _, e in self.requests):
            self.requests.append((task_id, effect))


class RecordingNotifySink:
    """Remembers notifications."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Notify | Finish]] = []

    def notify(self, task_id: str, effect: Notify | Finish) -> None:
        self.sent.append((task_id, effect))


class SearchArgs(BaseModel):
    query: str


@tool(level="read")
def search(args: SearchArgs) -> str:
    """Search a fake index."""
    return f"result for {args.query}"


@tool(level="read")
def boom(args: SearchArgs) -> str:
    """Fail every time."""
    raise RuntimeError("index offline")


class SetFieldArgs(BaseModel):
    ref: str
    value: str


@tool(level="write", name="set_field")
class FakeTarget:
    """Set a field on a fake target system."""

    Args = SetFieldArgs

    def __init__(self) -> None:
        self.commits: list[str] = []
        self.versions: dict[str, int] = {}
        self.results: dict[str, str] = {}
        self.fault: str | None = None
        self.reconcile_since: list[int] = []

    def target(self, args: dict[str, JSON]) -> str | None:
        return f"field:{args['ref']}"

    def read_version(self, target_ref: str) -> str | None:
        return str(self.versions.get(target_ref, 0))

    def execute(self, action: Action, key: str) -> str:
        fault, self.fault = self.fault, None
        ref = action.target_ref or ""
        if fault == "unknown_before":
            raise OutcomeUnknown("timeout before commit")
        current = self.versions.get(ref, 0)
        if str(current) != action.target_version:
            raise TargetChanged(str(current))
        if fault == "boom":
            raise RuntimeError("target exploded")
        if fault == "refused":
            raise ActionRefused("denied")
        self.versions[ref] = current + 1
        self.commits.append(key)
        self.results[key] = f"set {ref}"
        if fault == "unknown_after":
            raise OutcomeUnknown("timeout after commit")
        return self.results[key]

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        self.reconcile_since.append(since_dispatch_ms)
        if key in self.results:
            return Committed(self.results[key])
        return Absent()


def reply(
    text: str = "", calls: Sequence[Any] = (), *, tokens_in: int = 5, tokens_out: int = 2
) -> ModelReply:
    return ModelReply(text, tuple(calls), tokens_in, tokens_out)


class World:
    """A store, approvals, a clock, a target and sinks wired together."""

    def __init__(
        self,
        request: str = "go",
        extra_specs: tuple[ToolSpec, ...] = (),
        store: MemoryStore | None = None,
    ) -> None:
        self.cfg = KernelConfig(binding_key=KEY)
        self.store = store if store is not None else MemoryStore()
        self.approvals = MemoryApprovals()
        self.clock = FakeClock()
        self.target = FakeTarget()
        self.approval_sink = RecordingApprovalSink()
        self.notify_sink = RecordingNotifySink()
        self.registry = ToolRegistry()
        self.registry.register(search)
        self.registry.register(boom)
        self.registry.register(self.target)
        self.store.create_task(
            Submitted("s1", 0, TASK, request, "m", (*self.registry.specs(), *extra_specs))
        )

    def worker(
        self,
        model: ModelAdapter | Sequence[ModelReply | ModelError],
        *,
        worker_id: str = "w1",
        lease_ttl_ms: int = 30_000,
        hook: Any = None,
        tracer: Any = None,
    ) -> Worker:
        adapter = model if hasattr(model, "complete") else ScriptedModel(model)
        return Worker(
            worker_id=worker_id,
            store=self.store,
            cfg=self.cfg,
            model=adapter,  # type: ignore[arg-type]
            tools=self.registry,
            approvals=self.approvals,
            authorize=lambda approver, action: True,
            approval_sink=self.approval_sink,
            notify_sink=self.notify_sink,
            clock=self.clock,
            lease_ttl_ms=lease_ttl_ms,
            tracer=tracer,
            hook=hook,
        )

    def events(self) -> list[Any]:
        return [se.event for se in self.store.read(TASK)]
