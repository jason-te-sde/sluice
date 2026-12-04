"""A model adapter that answers any conversation with seeded random turns."""

from __future__ import annotations

import random
from collections.abc import Sequence

from sluice.core.model import JSON, Message, ToolCall, ToolSpec
from sluice.models.base import ModelReply

FIELDS = ("status", "owner", "priority")
P_FINAL = 0.1
P_READ = 0.3


class ReactiveModel:
    """A stand-in model that never runs out of replies.

    Each call answers with one of: a final answer, one or two ``get_object`` reads,
    or one to three writes (``set_field`` and ``create_object``, possibly mixed),
    on refs drawn from ``refs``. All choices come from the shared ``rng``.
    """

    provider = "scripted"

    def __init__(self, rng: random.Random, refs: Sequence[str]) -> None:
        """Create a model.

        Args:
            rng: The simulator's random source.
            refs: Object references the model may read and write.
        """
        self._rng = rng
        self._refs = tuple(refs)
        self._calls = 0

    def _call(self, tool: str, args: dict[str, JSON]) -> ToolCall:
        self._calls += 1
        return ToolCall(f"c{self._calls}", tool, args)

    def _write(self) -> ToolCall:
        ref = self._rng.choice(self._refs)
        if self._rng.random() < 0.5:
            value = f"v{self._rng.randint(1, 9)}"
            return self._call(
                "set_field", {"ref": ref, "field": self._rng.choice(FIELDS), "value": value}
            )
        return self._call("create_object", {"parent": ref, "title": f"item {self._calls + 1}"})

    def complete(
        self, model: str, system: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
    ) -> ModelReply:
        """Return the next turn; the arguments only shape the final answer's text."""
        total = self._rng.randint(50, 400)
        tokens_in = total * 3 // 4
        roll = self._rng.random()
        calls: tuple[ToolCall, ...]
        if roll < P_FINAL:
            text, calls = f"finished after {len(messages)} messages", ()
        elif roll < P_FINAL + P_READ:
            reads = self._rng.randint(1, 2)
            text = ""
            calls = tuple(
                self._call("get_object", {"ref": self._rng.choice(self._refs)})
                for _ in range(reads)
            )
        else:
            text = ""
            calls = tuple(self._write() for _ in range(self._rng.randint(1, 3)))
        return ModelReply(text, calls, tokens_in, total - tokens_in)
