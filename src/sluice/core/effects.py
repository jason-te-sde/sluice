"""Effects: the side effects the kernel asks the worker to perform."""

from __future__ import annotations

from dataclasses import dataclass

from sluice.core.model import Action, Message, TaskStatus, ToolCall, ToolSpec


@dataclass(frozen=True, slots=True)
class _Head:
    effect_id: str


@dataclass(frozen=True, slots=True)
class CallModel(_Head):
    """Ask the model for the next turn."""

    model: str
    system: str
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...]


@dataclass(frozen=True, slots=True)
class CallTool(_Head):
    """Run a read tool."""

    call: ToolCall


@dataclass(frozen=True, slots=True)
class PrepareActions(_Head):
    """Resolve write calls into actions bound to target versions."""

    calls: tuple[ToolCall, ...]


@dataclass(frozen=True, slots=True)
class RequestApproval(_Head):
    """Ask a human to approve a plan."""

    plan: tuple[Action, ...]
    plan_hash: str


@dataclass(frozen=True, slots=True)
class ExecuteAction(_Head):
    """Perform one approved write.

    ``plan_hash`` is the hash of the approved plan, which is the approver's edited plan
    when the decision modified it, not necessarily the hash the decision answered.
    ``request_id`` is the request that the decision the kernel accepted answered; the
    worker requires the approval record to name the same request.
    """

    key: str
    index: int
    action: Action
    plan_hash: str
    approval_id: str
    request_id: str


@dataclass(frozen=True, slots=True)
class Reconcile(_Head):
    """Find out whether a dispatched write took effect."""

    key: str
    index: int
    action: Action
    attempt: int
    dispatched_at: int


@dataclass(frozen=True, slots=True)
class SetTimer(_Head):
    """Fire a TimerFired event at the given time."""

    timer_id: str
    fire_at: int


@dataclass(frozen=True, slots=True)
class Notify(_Head):
    """Tell a human something."""

    kind: str
    text: str


@dataclass(frozen=True, slots=True)
class Finish(_Head):
    """Record the final status of the task."""

    status: TaskStatus
    summary: str


type Effect = (
    CallModel
    | CallTool
    | PrepareActions
    | RequestApproval
    | ExecuteAction
    | Reconcile
    | SetTimer
    | Notify
    | Finish
)
