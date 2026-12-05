# 0001. A pure kernel

Status: accepted

## Context

An agent task is a long conversation between a model, tools and people, and any process in it can die at any moment. The decisions that matter for safety are made in one place: what to do next after something happened, whether a write may run, whether an outcome is known. If that logic is mixed with network calls, clocks and threads, it can only be tested by running it, and a crash test can only show what one run did.

## Decision

The decision logic is one function in `sluice.core`:

```
step(state, event, cfg) -> (state', effects)
```

- It does no IO and reads no clock, no random source and no environment. Times are integer epoch milliseconds carried by events.
- `state` is a frozen value. The state of a task is `fold(events)`, so recovery is a replay of the log.
- `cfg` (`KernelConfig`) holds the HMAC key and the budgets. The key cannot live in the state or in an event, because both are persisted and replayed.
- `tests/unit/test_purity.py` parses every module under `sluice.core` and fails if one imports anything outside a short allow-list (`__future__`, `dataclasses`, `enum`, `typing`, `collections`, `hashlib`, `hmac`, `json`, `math`, `itertools`, `functools` and `sluice`).
- Everything with a side effect lives outside, in the worker, which turns effects into calls and the results back into events.

## Consequences

- Replay is exact. A state rebuilt from the log equals the state the worker held, and invariant R4 checks that after every append, with the log passed through the codec first.
- A simulator can drive the real kernel with a virtual clock and two random streams derived from one seed, so a failing seed replays exactly.
- A broken kernel can be injected as a plain function. The flaws in `src/sluice/testkit/flaws/` replace `step` and the fold.
- The cost is discipline. New behavior is a new event or effect type plus a handler, never a call from inside the kernel, and anything the kernel needs to know about the world must arrive as an event. Reading the target version of a write is an example: it is an effect (`PrepareActions`), because the version has to come from the target system at proposal time and not from the model.
