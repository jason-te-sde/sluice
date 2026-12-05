"""The reactive model: seeded, unique call ids, valid calls of every kind."""

from __future__ import annotations

import random

from sluice.core.model import Level, Message
from sluice.models.base import ModelReply
from sluice.testkit.mockext import MockExternal
from sluice.testkit.reactive import ReactiveModel
from sluice.tools import ToolRegistry

REFS = ("a", "b", "c")


class Clock:
    def now_ms(self) -> int:
        return 0


def registry() -> ToolRegistry:
    reg = ToolRegistry()
    for t in MockExternal(Clock(), index_lag_ms=1).tools():
        reg.register(t)
    return reg


def replies(seed: int, n: int) -> list[ModelReply]:
    model = ReactiveModel(random.Random(seed), REFS)
    specs = registry().specs()
    return [model.complete("m", "", (Message("user", "go"),), specs) for _ in range(n)]


def test_same_seed_gives_same_replies() -> None:
    assert replies(7, 30) == replies(7, 30)
    assert replies(7, 30) != replies(8, 30)


def test_provider_is_scripted() -> None:
    assert ReactiveModel(random.Random(0), REFS).provider == "scripted"


def test_call_ids_never_repeat() -> None:
    ids = [c.call_id for r in replies(1, 200) for c in r.tool_calls]
    assert len(ids) > 100
    assert len(ids) == len(set(ids))
    assert all(i.startswith("c") and i[1:].isdigit() for i in ids)


def test_tokens_per_call_stay_between_50_and_400() -> None:
    totals = [r.input_tokens + r.output_tokens for r in replies(2, 300)]
    assert min(totals) >= 50
    assert max(totals) <= 400
    assert len(set(totals)) > 10


def test_each_reply_is_final_reads_or_writes_with_valid_arguments() -> None:
    reg = registry()
    kinds: set[str] = set()
    mixed = False
    for r in replies(3, 300):
        levels = {reg.level(c.tool) for c in r.tool_calls}
        if not r.tool_calls:
            kinds.add("final")
            assert r.text
        elif levels == {Level.READ}:
            kinds.add("read")
            assert 1 <= len(r.tool_calls) <= 2
            for c in r.tool_calls:
                assert c.args["ref"] in REFS
                reg.call_read(c)
        else:
            assert levels == {Level.WRITE}
            kinds.add("write")
            assert 1 <= len(r.tool_calls) <= 3
            assert len(reg.prepare(r.tool_calls)) == len(r.tool_calls)
            mixed = mixed or len({c.tool for c in r.tool_calls}) == 2
    assert kinds == {"final", "read", "write"}
    assert mixed
