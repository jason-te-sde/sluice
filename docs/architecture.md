# Architecture

How sluice is put together: the modules, the invariants the simulator checks, approval binding and reconcile before retry. The design records under [`design/`](design/) give the reasons and the alternatives.

## Modules

```
src/sluice/
  core/       pure kernel: step(state, event, cfg) -> (state', effects); no IO, time or randomness
  store/      append-only event log with optimistic versions, plus leases with a fencing epoch
              (in-memory store and Postgres store)
  worker/     effect pump: take the lease, replay the log, run outstanding effects, append results
  approvals/  plan hashing (HMAC), approval records, expiry, revocation, execution-time checks
  tools/      @tool decorator (read or write level, JSON Schema from pydantic), MCP client
  models/     Anthropic adapter, OpenAI-compatible adapter, scripted model for tests
  otel/       one span per effect, following the OpenTelemetry GenAI conventions
  testkit/    seeded simulator, fault injection, invariants R1-R8, deliberate flaws
  bench/      the four benchmarks in benchmarks/protocol.md
```

- **The kernel is a function.** It takes the current state, one event and a config, and returns the next state and a tuple of effects (call the model, run a read tool, ask for approval, execute one action, reconcile, notify, finish). Times are carried by events, so replaying a log always gives the same state. A test enforces which modules `sluice.core` may import. See [0001](design/0001-pure-kernel.md) and [0002](design/0002-effects-as-values.md).
- **State is a fold over the log.** Each task has an append-only event stream in Postgres. A worker takes a lease whose epoch only increases, and every append carries that epoch, so the database refuses a worker that has been replaced.
- **Write tools are gated by construction.** A write-level tool call can only leave the kernel as `RequestApproval`, then `ApprovalDecided`, then `ExecuteAction`. No other branch builds an `ExecuteAction`.
- **Tool output is data.** It enters the conversation as a tool result and is never parsed as an instruction.

## Invariants

The seeded simulator checks these after every event, in plain words:

| Rule | What it says |
| --- | --- |
| R1 | At most one commit per idempotency key, and at most one per intended action. |
| R2 | Approval binding: the executed action hashes to the approved plan, matches what the approver saw, runs in plan order, starts before the approval expires, and is covered by a decision that answered that action's own request. |
| R3 | Worker epochs never decrease along the log: once a newer lease holder has appended, no older one appends again. The store contract tests cover the fence itself, that an append under a lost lease is refused. |
| R4 | The state held while running equals a replay of the stored log, after the log has been through the codec. |
| R5 | Every tool call gets exactly one result before the next model call; a call id the model repeats gets one result per call. |
| R6 | A task stays within its step budget. |
| R7 | No write between "outcome unknown" and a reconcile result of "absent", for the key or for the intended action. |
| R8 | No write is dispatched after a cancel. |

## Approval binding

An approval covers a plan, an ordered list of writes. Each action is bound to the target version read from the target system at proposal time, so a plan that went stale is voided and re-proposed instead of executed.

- The approval binds to `plan_hash`, an HMAC over the canonical JSON of every action's `tool`, `args`, `target_ref` and `target_version`. Hashing the arguments pins the exact content the human saw.
- The approval also binds to the specific `RequestApproval` it answers (`request_id`). This is the primary guard against a replayed approval: without it, a replayed approval for an identical plan could authorize a second execution, and the simulator found this gap during development: its history shows a commit that makes the simulator fail the approval-binding invariant ("test(sim): require each decision to answer its own request") followed by the fix ("fix(core): bind each approval decision to the request it answers"). In the current tree, the `no_request_binding` flaw, which removes the request check (and the worker's grant checks, which would stop it on their own), is caught by R2 in the flaw suite.
- Before each write the worker also checks that the approval record answers the request whose decision the kernel accepted, and that the grant (the approval and the action's index) has not been used: a key is dispatched again only after a worker's reconcile found it absent. A worker's event ids are predictable, so an id already taken is accepted only when it holds the worker's own event; anything else stops the run. `append_external` admits only decisions and cancels, with checked field types.
- Before every write, the worker checks the approval record outside the event log: it exists, is not expired or revoked, hashes to the plan, holds this exact action, and the approver may run that tool.
- Idempotency keys are assigned per proposal as `H(task_id, PrepareActions effect id, index)`. Modified approvals and remainder re-approvals carry them forward. The simulator found that keys derived from the plan hash collide when a task proposes the same plan twice.

Details and alternatives: [0003](design/0003-approval-binding.md).

## Reconcile before retry

A write that times out may or may not have happened. sluice never guesses:

1. A durable `ActionDispatched` marker is appended before every external write call.
2. A dispatched action with no recorded outcome (a crash, a timeout, a takeover) becomes "outcome unknown" and is reconciled by asking the target system.
3. Only a reconcile result of `Absent` re-emits the write, and `Absent` is trusted only once `now > dispatched_at + execute_timeout_ms + 1_000`, because a slow write can still land after its caller gave up.
4. Before dispatching, the worker renews its lease and requires `execute_timeout_ms + 1_000` ms of lease left.
5. After the marker, the worker checks the approval again, then, as its last step before the call, checks only the clock: it calls the target only if the call starts within 1_000 ms of the marker with the lease still covering `execute_timeout_ms`; otherwise the action goes to reconcile. The window in rule 3 is measured from the call, so neither a pause after the marker nor a slow approval lookup can shorten it.
6. After the reconcile attempt limit, the task goes to `NEEDS_ATTENTION` for a human. v0.1 does no automatic compensation.

Details: [0004](design/0004-reconcile-before-retry.md). The boundary of the at-most-once claim is stated in the [threat model](threat-model.md#the-at-most-once-boundary).
