"""The model adapter contract."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from sluice.core.model import JSON, Message, ToolCall, ToolSpec


@dataclass(frozen=True, slots=True)
class ModelReply:
    """One completed model turn.

    Attributes:
        text: Concatenated text of the reply.
        tool_calls: Tool calls proposed by the model, in provider order.
        input_tokens: Prompt tokens billed for this turn.
        output_tokens: Completion tokens billed for this turn.
        raw: Provider-specific blocks to replay verbatim on the next turn.
    """

    text: str
    tool_calls: tuple[ToolCall, ...]
    input_tokens: int
    output_tokens: int
    raw: JSON = None


class ModelError(Exception):
    """A failed model call.

    Attributes:
        transient: Whether retrying the same request may succeed.
    """

    def __init__(self, message: str, *, transient: bool) -> None:
        """Create the error with its retry classification."""
        super().__init__(message)
        self.transient = transient


class ModelAdapter(Protocol):
    """A client for one model provider."""

    provider: str

    def complete(
        self,
        model: str,
        system: str,
        messages: Sequence[Message],
        tools: Sequence[ToolSpec],
    ) -> ModelReply:
        """Run one model turn.

        Args:
            model: Provider model identifier.
            system: System prompt; empty means none.
            messages: Conversation so far.
            tools: Tools the model may call.

        Returns:
            The model's reply.

        Raises:
            ModelError: If the call failed or the model refused.
        """
        ...
