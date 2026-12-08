"""Task state: the value the kernel folds events into."""

from __future__ import annotations

from dataclasses import dataclass, field

from sluice.core.effects import Effect
from sluice.core.model import Action, ActionState, Message, TaskStatus, ToolSpec


@dataclass(frozen=True, slots=True)
class TaskState:
    """Everything the kernel knows about one task.

    Frozen: a new state is made for every event. Dict fields are never mutated in place.

    Attributes:
        task_id: Identifier of the task.
        version: Number of events folded so far.
        status: Lifecycle status.
        model: Model name from the submission.
        system: System prompt from the submission.
        tools: Tools offered to the model.
        messages: Conversation so far.
        pending: Call ids of the latest assistant reply that have no tool message yet.
        steps: Model calls made.
        tokens: Tokens used so far.
        plan: Prepared write actions awaiting approval or execution.
        plan_hash: Binding hash of the current plan.
        approval_id: Identifier of the current approval.
        approval_request_id: Effect id of the approval request that the accepted decision
            answered; set and cleared with ``approval_id``.
        approval_expires_at: Expiry of the current approval in epoch milliseconds.
        action_states: Per-action lifecycle states, aligned with plan.
        action_keys: Idempotency key per action, aligned with plan; assigned once per proposal.
        reconcile_attempts: Reconcile attempts per action key.
        dispatched_at: Dispatch time per action key in epoch milliseconds.
        cancelled: Whether cancellation was requested.
        cancel_reason: Reason given for cancellation.
        outstanding: Effects awaiting a result, in insertion order.
        summary: Final summary text.
    """

    task_id: str
    version: int = 0
    status: TaskStatus = TaskStatus.NEW
    model: str = ""
    system: str = ""
    tools: tuple[ToolSpec, ...] = ()
    messages: tuple[Message, ...] = ()
    pending: tuple[str, ...] = ()
    steps: int = 0
    tokens: int = 0
    plan: tuple[Action, ...] = ()
    plan_hash: str | None = None
    approval_id: str | None = None
    approval_request_id: str | None = None
    approval_expires_at: int | None = None
    action_states: tuple[ActionState, ...] = ()
    action_keys: tuple[str, ...] = ()
    reconcile_attempts: dict[str, int] = field(default_factory=dict)
    dispatched_at: dict[str, int] = field(default_factory=dict)
    cancelled: bool = False
    cancel_reason: str = ""
    outstanding: dict[str, Effect] = field(default_factory=dict)
    summary: str = ""

    @classmethod
    def initial(cls, task_id: str) -> TaskState:
        """Return the state of a task that has not been submitted yet."""
        return cls(task_id=task_id)
