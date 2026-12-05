"""A deterministic model for tests."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sluice.core.model import Message, ToolSpec
from sluice.models.base import ModelError, ModelReply


class ScriptExhausted(IndexError):  # noqa: N818
    """Raised when a scripted model is called more often than it has replies."""


@dataclass(frozen=True, slots=True)
class Request:
    """One recorded call to a scripted model."""

    model: str
    system: str
    messages: tuple[Message, ...]
    tools: tuple[ToolSpec, ...]


class ScriptedModel:
    """Replays a fixed list of replies and errors, recording every request."""

    provider = "scripted"

    def __init__(self, replies: Sequence[ModelReply | ModelError]) -> None:
        """Create a model that answers with `replies` in order."""
        self._replies = list(replies)
        self._next = 0
        self.requests: list[Request] = []

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Record the request and return or raise the next scripted outcome."""
        self.requests.append(Request(model, system, tuple(messages), tuple(tools)))
        if self._next >= len(self._replies):
            raise ScriptExhausted(
                f"scripted model called {self._next + 1} times but has {len(self._replies)} replies"
            )
        outcome = self._replies[self._next]
        self._next += 1
        if isinstance(outcome, ModelError):
            raise outcome
        return outcome
