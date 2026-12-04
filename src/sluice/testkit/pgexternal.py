"""A Postgres-backed mock target system with injectable faults.

Mirrors :class:`sluice.testkit.mockext.MockExternal` for ``set_field`` and
``create_object``. The commits table has no unique key, so a duplicate execution stays
observable.
"""

from __future__ import annotations

import json
import random
import threading
import time
from typing import cast

import psycopg

from sluice.core.canon import canonical_json
from sluice.core.model import JSON, Action
from sluice.testkit.mockext import CreateObjectArgs, GetObjectArgs, SetFieldArgs
from sluice.tools import (
    Absent,
    ActionRefused,
    Committed,
    OutcomeUnknown,
    ReconcileResult,
    TargetChanged,
    tool,
)

_DDL = """
CREATE TABLE IF NOT EXISTS sluice_mock_objects (
  ref text PRIMARY KEY, version bigint NOT NULL, fields text NOT NULL);
CREATE TABLE IF NOT EXISTS sluice_mock_commits (
  id bigserial, key text NOT NULL, tool text NOT NULL, ref text NOT NULL,
  args text NOT NULL, at_ms bigint NOT NULL);
"""


def _receipt(tool_name: str, ref: str) -> str:
    return f"{tool_name} applied to {ref}"


class PgExternal:
    """A mock target whose objects and commits live in Postgres."""

    def __init__(
        self,
        dsn: str,
        *,
        seed: int = 0,
        timeout_before_rate: float = 0.0,
        timeout_after_rate: float = 0.0,
        refuse_rate: float = 0.0,
        latency_ms: int = 0,
    ) -> None:
        """Create a target.

        Args:
            dsn: Connection string.
            seed: Seed of the fault generator.
            timeout_before_rate: Chance a write times out before it commits.
            timeout_after_rate: Chance a write commits and then times out.
            refuse_rate: Chance the target refuses a write.
            latency_ms: Total time a write takes, half before and half after the commit.
        """
        self._dsn = dsn
        self._rng = random.Random(seed)
        self._lock = threading.Lock()
        self._rates = (timeout_before_rate, timeout_after_rate, refuse_rate)
        self._latency_s = latency_ms / 1000

    def setup(self) -> None:
        """Create the target's tables if needed."""
        with psycopg.connect(self._dsn) as conn:
            conn.execute(_DDL)

    def tools(self) -> list[object]:
        """Return the read tool and the two write tools, ready for ``ToolRegistry.register``."""
        external = self

        @tool(level="read")
        def get_object(args: GetObjectArgs) -> str:
            """Read one object of the target system."""
            return external.describe(args.ref)

        return [get_object, PgSetField(self), PgCreateObject(self)]

    def commit_keys(self) -> list[str]:
        """Return the key of every applied write, in order."""
        with psycopg.connect(self._dsn) as conn:
            rows = conn.execute("SELECT key FROM sluice_mock_commits ORDER BY id").fetchall()
        return [r[0] for r in rows]

    def version(self, ref: str) -> int:
        """Return an object's version; an object never written is at version 0."""
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute("SELECT version FROM sluice_mock_objects WHERE ref=%s", (ref,))
            found = row.fetchone()
        return 0 if found is None else cast(int, found[0])

    def describe(self, ref: str) -> str:
        """Return an object as canonical JSON."""
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute(
                "SELECT version, fields FROM sluice_mock_objects WHERE ref=%s", (ref,)
            ).fetchone()
        version, fields = (0, {}) if row is None else (row[0], json.loads(row[1]))
        return canonical_json({"ref": ref, "version": version, "fields": fields}).decode()

    def _fault(self) -> str:
        with self._lock:
            roll = self._rng.random()
        before, after, refuse = self._rates
        if roll < before:
            return "before"
        if roll < before + after:
            return "after"
        if roll < before + after + refuse:
            return "refuse"
        return "none"

    def _sleep(self) -> None:
        if self._latency_s:
            time.sleep(self._latency_s / 2)

    def _write(self, action: Action, key: str) -> str:
        fault = self._fault()
        if fault == "before":
            raise OutcomeUnknown("timed out before the write reached the target")
        if fault == "refuse":
            raise ActionRefused(f"the target refused {action.tool}")
        self._sleep()
        with psycopg.connect(self._dsn) as conn:
            if action.tool == "set_field":
                ref = action.target_ref or ""
                row = conn.execute(
                    "SELECT version, fields FROM sluice_mock_objects WHERE ref=%s FOR UPDATE",
                    (ref,),
                ).fetchone()
                version, fields = (0, {}) if row is None else (row[0], json.loads(row[1]))
                if str(version) != action.target_version:
                    raise TargetChanged(str(version))
                fields[str(action.args["field"])] = action.args["value"]
                conn.execute(
                    "INSERT INTO sluice_mock_objects (ref, version, fields) VALUES (%s, %s, %s) "
                    "ON CONFLICT (ref) DO UPDATE SET version=EXCLUDED.version, "
                    "fields=EXCLUDED.fields",
                    (ref, version + 1, canonical_json(fields).decode()),
                )
            else:
                # The new ref is count+1: two concurrent creations could collide on it. One
                # worker per target at a time (the demo and the drill) makes that safe.
                count = conn.execute("SELECT count(*) FROM sluice_mock_objects").fetchone()
                assert count is not None
                ref = f"obj{count[0] + 1}"
                conn.execute(
                    "INSERT INTO sluice_mock_objects (ref, version, fields) VALUES (%s, 1, %s)",
                    (ref, canonical_json({**action.args, "label": key}).decode()),
                )
            conn.execute(
                "INSERT INTO sluice_mock_commits (key, tool, ref, args, at_ms) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    key,
                    action.tool,
                    ref,
                    canonical_json(cast("JSON", action.args)).decode(),
                    time.time_ns() // 1_000_000,
                ),
            )
        self._sleep()
        if fault == "after":
            raise OutcomeUnknown("timed out after the write was applied")
        return _receipt(action.tool, ref)

    def execute(self, action: Action, key: str) -> str:
        """Apply a write; a set is refused if the target moved off the prepared version."""
        return self._write(action, key)

    def reconcile(self, key: str, tool_name: str) -> ReconcileResult:
        """Look for a commit with the key."""
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute(
                "SELECT ref FROM sluice_mock_commits WHERE key=%s AND tool=%s ORDER BY id LIMIT 1",
                (key, tool_name),
            ).fetchone()
        return Absent() if row is None else Committed(_receipt(tool_name, row[0]))


@tool(level="write", name="set_field")
class PgSetField:
    """Set one field of an object, if it is still at the version the plan was prepared on."""

    Args = SetFieldArgs

    def __init__(self, external: PgExternal) -> None:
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
        return self._external.execute(action, key)

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Look for a commit with the key."""
        return self._external.reconcile(key, "set_field")


@tool(level="write", name="create_object")
class PgCreateObject:
    """Create a new object under a parent."""

    Args = CreateObjectArgs

    def __init__(self, external: PgExternal) -> None:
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
        return self._external.execute(action, key)

    def reconcile(self, action: Action, key: str, since_dispatch_ms: int) -> ReconcileResult:
        """Look for a creation with the key."""
        return self._external.reconcile(key, "create_object")
