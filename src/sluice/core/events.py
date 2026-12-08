"""Events: the durable facts the kernel folds into state."""

from __future__ import annotations

from dataclasses import dataclass

from sluice.core.model import JSON, Action, Decision, Outcome, ToolCall, ToolSpec


@dataclass(frozen=True, slots=True)
class _Head:
    event_id: str
    at: int


@dataclass(frozen=True, slots=True)
class Submitted(_Head):
    """A task was submitted."""

    task_id: str
    request: str
    model: str
    tools: tuple[ToolSpec, ...]
    system: str = ""


@dataclass(frozen=True, slots=True)
class ModelReplied(_Head):
    """The model answered a CallModel effect."""

    effect_id: str
    text: str
    tool_calls: tuple[ToolCall, ...]
    input_tokens: int
    output_tokens: int
    raw: JSON = None


@dataclass(frozen=True, slots=True)
class ModelFailed(_Head):
    """The model call failed after retries."""

    effect_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class ToolReturned(_Head):
    """A read tool returned."""

    effect_id: str
    ok: bool
    content: str


@dataclass(frozen=True, slots=True)
class ActionsPrepared(_Head):
    """Write calls were resolved into actions bound to target versions."""

    effect_id: str
    actions: tuple[Action, ...]


@dataclass(frozen=True, slots=True)
class PrepareFailed(_Head):
    """Preparing the write calls failed."""

    effect_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class ApprovalDecided(_Head):
    """A human approved or rejected a plan.

    ``plan_hash`` is the hash of the proposal the decision answers, the plan on the card.
    When ``modified`` is set, the approved plan is the edited one and its hash differs:
    that hash is the one in ``ApprovalRecord.plan_hash`` and ``ExecuteAction.plan_hash``.

    ``request_id`` is the effect id of the ``RequestApproval`` the decision answers, so a
    copy of the decision cannot authorize a later proposal of the same plan.
    """

    plan_hash: str
    request_id: str
    decision: Decision
    approval_id: str
    approver: str
    expires_at: int
    reason: str = ""
    modified: tuple[Action, ...] | None = None


@dataclass(frozen=True, slots=True)
class ActionDispatched(_Head):
    """Durable marker written before an external write call.

    ``approval_id`` and ``index`` name the grant the call uses: the approval and the
    position of the action in its plan. Markers written before they were recorded decode
    with ``""`` and ``-1``.
    """

    key: str
    approval_id: str = ""
    index: int = -1


@dataclass(frozen=True, slots=True)
class ActionCommitted(_Head):
    """The target confirmed the write."""

    key: str
    result: str


@dataclass(frozen=True, slots=True)
class ActionRejected(_Head):
    """The target definitively refused the write."""

    key: str
    reason: str


@dataclass(frozen=True, slots=True)
class ActionStale(_Head):
    """The target changed since the action was prepared."""

    key: str
    current_version: str | None


@dataclass(frozen=True, slots=True)
class ActionOutcomeUnknown(_Head):
    """The outcome of a dispatched write could not be determined."""

    key: str
    reason: str


@dataclass(frozen=True, slots=True)
class ReconcileResolved(_Head):
    """A reconcile attempt finished."""

    key: str
    outcome: Outcome
    result: str = ""


@dataclass(frozen=True, slots=True)
class Cancelled(_Head):
    """The task was cancelled."""

    reason: str


@dataclass(frozen=True, slots=True)
class TimerFired(_Head):
    """A timer set by SetTimer elapsed."""

    timer_id: str


@dataclass(frozen=True, slots=True)
class EffectDone(_Head):
    """Acknowledges a Notify or Finish effect."""

    effect_id: str


type Event = (
    Submitted
    | ModelReplied
    | ModelFailed
    | ToolReturned
    | ActionsPrepared
    | PrepareFailed
    | ApprovalDecided
    | ActionDispatched
    | ActionCommitted
    | ActionRejected
    | ActionStale
    | ActionOutcomeUnknown
    | ReconcileResolved
    | Cancelled
    | TimerFired
    | EffectDone
)
