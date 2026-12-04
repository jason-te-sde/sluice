"""A mock target system with injectable faults and a lagging search index.

The target records every write it applies in ``commits`` and never deduplicates
by idempotency key, so a duplicate execution stays observable (invariant R1).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel

from sluice.core.canon import canonical_json
from sluice.core.model import JSON, Action
from sluice.tools import (
    Absent,
    ActionRefused,
    Committed,
    OutcomeUnknown,
    ReconcileResult,
    StillUnknown,
    TargetChanged,
    tool,
)
from sluice.worker.ports import Clock


@dataclass(frozen=True, slots=True)
class Commit:
    """One write the target applied.

    Attributes:
        key: Idempotency key the write was sent with.
        tool: Tool that performed the write.
        ref: Object written to (for a creation, the new object's reference).
        args: Arguments the target received.
        at: Commit time in epoch milliseconds.
    """

    key: str
    tool: str
    ref: str
    args: dict[str, JSON]
    at: int


class ExecFault(StrEnum):
    """A fault the mock target injects into one write."""

    NONE = "none"
    TIMEOUT_BEFORE_COMMIT = "timeout_before_commit"
    TIMEOUT_AFTER_COMMIT = "timeout_after_commit"
    REFUSE = "refuse"


class GetObjectArgs(BaseModel):
    """Arguments of ``get_object``."""

    ref: str


class SetFieldArgs(BaseModel):
    """Arguments of ``set_field``."""

    ref: str
    field: str
    value: str


class CreateObjectArgs(BaseModel):
    """Arguments of ``create_object``."""

    parent: str
    title: str


def _receipt(commit: Commit) -> str:
    return f"{commit.tool} applied to {commit.ref}"


class MockExternal:
    """An in-memory target system holding versioned objects.

    Attributes:
        objects: Object reference to (version, fields).
        commits: Every applied write, in order; never deduplicated.
        next_fault: Chooses the fault for each write that reaches the target.
        reconciles: Number of reconcile calls served.
        index_lag_hits: Creation reconciles answered StillUnknown only because the
            created object was not yet searchable.
    """

    def __init__(self, clock: Clock, *, index_lag_ms: int) -> None:
        """Create an empty target.

        Args:
            clock: Time source for commit times and search visibility.
            index_lag_ms: How long a created object stays invisible to search.
        """
        self.clock = clock
        self.index_lag_ms = index_lag_ms
        self.objects: dict[str, tuple[int, dict[str, JSON]]] = {}
        self.commits: list[Commit] = []
        self.next_fault: Callable[[], ExecFault] = lambda: ExecFault.NONE
        self.reconciles = 0
        self.index_lag_hits = 0
        self._created_at: dict[str, int] = {}

    def tools(self) -> list[object]:
        """Return the read tool and the two write tools, ready for ``ToolRegistry.register``."""
        external = self

        @tool(level="read")
        def get_object(args: GetObjectArgs) -> str:
            """Read one object of the target system."""
            return external.describe(args.ref)

        return [get_object, SetField(self), CreateObject(self)]

    def version(self, ref: str) -> int:
        """Return an object's version; an object never written is at version 0."""
        return self.objects.get(ref, (0, {}))[0]

    def describe(self, ref: str) -> str:
        """Return an object as canonical JSON."""
        version, fields = self.objects.get(ref, (0, {}))
        return canonical_json({"ref": ref, "version": version, "fields": fields}).decode()

    def bump(self, ref: str) -> None:
        """Simulate a concurrent edit by someone else: the version moves, nothing is logged."""
        version, fields = self.objects.get(ref, (0, {}))
        self.objects[ref] = (version + 1, fields)

    def search(self, label: str) -> list[str]:
        """Return created objects carrying ``label`` that the index already shows."""
        now = self.clock.now_ms()
        return [
            ref
            for ref, created in self._created_at.items()
            if self.objects[ref][1].get("label") == label and created + self.index_lag_ms <= now
        ]

    def _fault(self) -> ExecFault:
        fault = self.next_fault()
        if fault is ExecFault.TIMEOUT_BEFORE_COMMIT:
            raise OutcomeUnknown("timed out before the write reached the target")
        return fault

    def _commit(self, key: str, action: Action, ref: str, fault: ExecFault) -> str:
        if fault is ExecFault.REFUSE:
            raise ActionRefused(f"the target refused {action.tool} on {ref}")
        commit = Commit(key, action.tool, ref, dict(action.args), self.clock.now_ms())
        self.commits.append(commit)
        if fault is ExecFault.TIMEOUT_AFTER_COMMIT:
            raise OutcomeUnknown("timed out after the write was applied")
        return _receipt(commit)

    def execute_set(self, action: Action, key: str) -> str:
        """Set a field if the target is still at the prepared version."""
        ref = action.target_ref or ""
        version, fields = self.objects.get(ref, (0, {}))
        if str(version) != action.target_version:
            raise TargetChanged(str(version))
        fault = self._fault()
        if fault is not ExecFault.REFUSE:
            self.objects[ref] = (
                version + 1,
                {**fields, str(action.args["field"]): action.args["value"]},
            )
        return self._commit(key, action, ref, fault)

    def reconcile_set(self, key: str) -> ReconcileResult:
        """Look for a commit with the key."""
        self.reconciles += 1
        found = next((c for c in self.commits if c.key == key), None)
        return Absent() if found is None else Committed(_receipt(found))

    def execute_create(self, action: Action, key: str) -> str:
        """Create an object labelled with the idempotency key."""
        fault = self._fault()
        ref = f"obj{len(self._created_at) + 1}"
        if fault is not ExecFault.REFUSE:
            self.objects[ref] = (1, {**action.args, "label": key})
            self._created_at[ref] = self.clock.now_ms()
        return self._commit(key, action, ref, fault)

    def reconcile_create(self, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Search for the created object; trust a miss only after twice the index lag."""
        self.reconciles += 1
        found = self.search(key)
        if found:
            commit = next(c for c in self.commits if c.ref == found[0])
            return Committed(_receipt(commit))
        if since_dispatch_ms < 2 * self.index_lag_ms:
            if any(c.key == key and c.tool == "create_object" for c in self.commits):
                self.index_lag_hits += 1
            return StillUnknown()
        return Absent()


@tool(level="write", name="set_field")
class SetField:
    """Set one field of an object, if it is still at the version the plan was prepared on."""

    Args = SetFieldArgs

    def __init__(self, external: MockExternal) -> None:
        """Bind the tool to a target."""
        self._external = external

    def target(self, args: dict[str, JSON]) -> str | None:
        """Return the object reference the write goes to."""
        return str(args["ref"])

    def read_version(self, target_ref: str) -> str | None:
        """Return the object's current version."""
        return str(self._external.version(target_ref))

    def execute(self, action: Action, key: str) -> str:
        """Apply the write."""
        return self._external.execute_set(action, key)

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Look for a commit with the key."""
        return self._external.reconcile_set(key)


@tool(level="write", name="create_object")
class CreateObject:
    """Create a new object under a parent."""

    Args = CreateObjectArgs

    def __init__(self, external: MockExternal) -> None:
        """Bind the tool to a target."""
        self._external = external

    def target(self, args: dict[str, JSON]) -> str | None:
        """A creation has no existing target."""
        return None

    def read_version(self, target_ref: str) -> str | None:
        """Never called: a creation has no target."""
        return None

    def execute(self, action: Action, key: str) -> str:
        """Create the object."""
        return self._external.execute_create(action, key)

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Search for an object carrying the key as its label."""
        return self._external.reconcile_create(key, since_dispatch_ms)
