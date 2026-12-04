"""Core value types shared by events, effects and the kernel."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

type JSON = bool | int | float | str | list[JSON] | dict[str, JSON] | None


class Level(StrEnum):
    """Whether a tool only reads or also writes to its target system."""

    READ = "read"
    WRITE = "write"


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """A tool the model may call."""

    name: str
    level: Level
    description: str
    input_schema: dict[str, JSON]


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A tool call proposed by the model.

    Attributes:
        call_id: Model-assigned identifier of the call.
        tool: Name of the requested tool.
        args: Parsed arguments.
        args_error: Set when the arguments could not be parsed or validated.
    """

    call_id: str
    tool: str
    args: dict[str, JSON]
    args_error: str | None = None


@dataclass(frozen=True, slots=True)
class Action:
    """A prepared write bound to a specific version of its target."""

    call_id: str
    tool: str
    args: dict[str, JSON]
    target_ref: str | None
    target_version: str | None


@dataclass(frozen=True, slots=True)
class Message:
    """One conversation message."""

    role: Literal["user", "assistant", "tool"]
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    call_id: str | None = None
    is_error: bool = False
    raw: JSON = None


class TaskStatus(StrEnum):
    """Lifecycle status of a task."""

    NEW = "new"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    EXECUTING = "executing"
    NEEDS_ATTENTION = "needs_attention"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL = frozenset({TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED})


class ActionState(StrEnum):
    """Lifecycle state of one action in a plan."""

    PENDING = "pending"
    DISPATCHED = "dispatched"
    UNKNOWN = "unknown"
    COMMITTED = "committed"
    REJECTED = "rejected"
    VOID = "void"


class Decision(StrEnum):
    """A human decision on a plan."""

    APPROVE = "approve"
    REJECT = "reject"


class Outcome(StrEnum):
    """Result of reconciling an action whose outcome was unknown."""

    COMMITTED = "committed"
    ABSENT = "absent"
    STILL_UNKNOWN = "still_unknown"
