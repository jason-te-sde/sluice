"""The write-adapter contract and the errors tools raise."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sluice.core.model import JSON, Action


class TargetChanged(Exception):  # noqa: N818
    """The target moved away from the version the approval covered."""

    def __init__(self, current_version: str | None) -> None:
        """Record the version found on the target now."""
        super().__init__(f"target changed, current version is {current_version!r}")
        self.current_version = current_version


class ActionRefused(Exception):  # noqa: N818
    """The target definitely refused the write."""

    def __init__(self, reason: str) -> None:
        """Record why the write was refused."""
        super().__init__(reason)
        self.reason = reason


class OutcomeUnknown(Exception):  # noqa: N818
    """The write may or may not have been applied."""

    def __init__(self, reason: str) -> None:
        """Record why the outcome is unknown."""
        super().__init__(reason)
        self.reason = reason


class ToolCallFailed(Exception):  # noqa: N818
    """A tool ran and failed."""

    def __init__(self, message: str) -> None:
        """Record the failure message."""
        super().__init__(message)
        self.message = message


class ToolArgsInvalid(Exception):  # noqa: N818
    """Arguments did not satisfy the tool's input schema."""


class UnknownTool(Exception):  # noqa: N818
    """No tool of the requested name (and level) is registered."""


class PrepareError(Exception):
    """A call could not be turned into a prepared action."""


@dataclass(frozen=True, slots=True)
class Committed:
    """Reconcile found the write applied."""

    result: str


@dataclass(frozen=True, slots=True)
class Absent:
    """Reconcile found no trace of the write."""


@dataclass(frozen=True, slots=True)
class StillUnknown:
    """Reconcile could not tell."""


type ReconcileResult = Committed | Absent | StillUnknown


class WriteAdapter(Protocol):
    """What every write tool implements."""

    def target(self, args: dict[str, JSON]) -> str | None:
        """Return the reference of the object the normalized args write to."""
        ...

    def read_version(self, target_ref: str) -> str | None:
        """Return the target's current version."""
        ...

    def execute(self, action: Action, key: str) -> str:
        """Apply the action once, using key as the idempotency key.

        This must return or raise within the kernel's ``execute_timeout_ms``, and the target
        must not apply the write any later than that. The worker trusts a reconcile result
        of ``Absent`` after ``dispatched_at + execute_timeout_ms + LEASE_MARGIN_MS``, so a
        write that lands after its deadline could be applied a second time. On a timeout,
        raise ``OutcomeUnknown``.
        """
        ...

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Find out whether an action dispatched earlier was applied."""
        ...
