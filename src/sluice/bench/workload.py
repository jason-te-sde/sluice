"""A zero-cost workload: a model that always asks for a no-op read tool."""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import UTC, datetime

from pydantic import BaseModel

from sluice.core.config import KernelConfig
from sluice.core.events import Submitted
from sluice.core.model import Message, ToolCall, ToolSpec
from sluice.models.base import ModelReply
from sluice.tools import ToolRegistry, tool

BENCH_KEY = b"sluice-benchmark-key"


class NoopArgs(BaseModel):
    """Arguments of ``noop``: none."""


@tool(level="read")
def noop(args: NoopArgs) -> str:
    """Do nothing and return at once."""
    return "ok"


def noop_registry() -> ToolRegistry:
    """Return a registry holding only the no-op read tool."""
    registry = ToolRegistry()
    registry.register(noop)
    return registry


def bench_config(max_steps: int) -> KernelConfig:
    """Return the kernel configuration the benchmarks use, with a given step budget."""
    return KernelConfig(binding_key=BENCH_KEY, max_steps=max_steps, max_tokens=1_000_000_000)


class ReadLoopModel:
    """A model with no latency that answers every turn with one no-op tool call."""

    provider = "scripted"

    def __init__(self) -> None:
        """Start counting calls."""
        self._n = 0

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Return a reply that calls ``noop``."""
        self._n += 1
        return ModelReply("", (ToolCall(f"r{self._n}", "noop", {}),), 10, 5)


def submission(task_id: str, registry: ToolRegistry) -> Submitted:
    """Build the submission of a benchmark task."""
    return Submitted(
        f"{task_id}:submitted",
        time.time_ns() // 1_000_000,
        task_id,
        "read forever",
        "bench",
        registry.specs(),
    )


def utc_now() -> str:
    """Return the current UTC time as an ISO 8601 string."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def run_id() -> str:
    """Return a short id that keeps task ids of separate runs apart."""
    return format(time.time_ns() // 1_000_000, "x")
