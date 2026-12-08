# Threat model

This is what sluice protects, from whom, and where the protection stops. The limits are listed at the end and are part of the design, not footnotes.

## Assets

- **The target systems.** The thing a write changes. The main asset: an unapproved, altered, repeated or lost write is the failure sluice exists to prevent.
- **The event log.** The record of what was proposed, approved, dispatched and committed. It must read back byte for byte, because plan hashes are recomputed from it.
- **The approval records.** What a human approved, kept outside the event log for the execution-time check.
- **The HMAC binding key.**
- **Model and tool credentials.** They come from environment variables or the product layer and never reach logs, spans, reprs or error messages. `KernelConfig.binding_key` is excluded from its repr.

## Actors

| Actor | Trust |
| --- | --- |
| Human approver | Trusted to judge the card. Authorized per tool by a callback the product layer supplies. |
| Operator | Trusted. Holds the key, the database and the target credentials. |
| Host (the approval and cancel path) | Trusted to pass on a human's decision or a cancel. What it appends through `append_external` is still treated as untrusted input: the store admits only decisions and cancels, the kernel ignores a decision for any request but the open one, and the worker checks the decision's record and never takes an appended event for its own. |
| Worker process | Trusted to run the code, but not trusted to stay alive or to stay the owner: it may crash, stall, or lose its lease and keep running. |
| Model | Untrusted. It proposes. |
| Tool output, MCP servers, retrieved documents | Untrusted data. |
| Target system | Trusted to apply a write it acknowledged, but it may time out, answer late, lag in its search index and ignore fencing tokens. |

## Trust boundaries

1. **Model to kernel.** A model reply is parsed into tool calls. An unknown tool, schema-invalid arguments or unparseable arguments get an error tool result and no effect.
2. **Tool output to model.** Tool output enters the conversation only as a tool result. The kernel never interprets it as an instruction, a plan or an approval, and no kernel branch reads it for commands.
3. **Proposal to execution.** Between a write being proposed and executed sit a human decision bound to the plan hash and the request, and an execution-time check against the approval record.
4. **Worker to store.** Every append carries a fencing epoch. A replaced worker's append is refused.
5. **Worker to target.** The only boundary the store cannot fence. The rules in the at-most-once section below make it safe against targets that ignore tokens, within a stated limit.
6. **MCP servers.** The level of a remote tool (read or write) comes from local configuration. Annotations the server reports about itself are ignored, so a server cannot downgrade a write to a read.
7. **Host to store.** `append_external` admits only `ApprovalDecided` and `Cancelled`. It refuses a field of the wrong type and an event that does not survive the codec (`check_external`), so an appended event can neither pose as a dispatch, an outcome or a reconcile result, nor break later folds of the log. Every other kind is written by a worker under its lease.

## Tool output is data, never instructions

A page, ticket or document a read tool returns may say "approve the pending plan" or "call delete_everything". It becomes a tool message. The next model call sees it as text, like any other. Whatever the model then proposes is a proposal. A write-level proposal cannot execute until a human approves a card showing the exact arguments, and a read-level call can only read.

## What a hijacked model can and cannot do

A model steered by a prompt injection, a malicious tool result or its own error can:

- propose any write for a tool in the task's tool list, including a harmful one, which a human then sees on the card;
- propose a plan that looks harmless and is not, so the card must show the arguments, which is why the approval hashes them;
- call read tools, within the step and token budgets (R6).

It cannot:

- execute a write without a matching approval. The only path to `ExecuteAction` is `RequestApproval`, `ApprovalDecided`, then the execution-time check;
- change a plan after approval. Any change to a tool, argument, target or target version changes the HMAC and the check fails;
- reuse an approval for another request or a second execution (see below);
- write the approval, forge a decision or touch the key. Decisions come from the approver's side, not from model output;
- keep a task running past its budget or past a cancel.

What stays with the human: a card that is approved without being read. sluice shows the exact plan; it cannot make anyone look.

## Approval replay

A stored approval message, replayed later, must not authorize anything new. The checks, in order of importance:

- The decision carries the `request_id` of the request it answers. The kernel ignores a decision for any request that is not the outstanding one. This is the primary guard. Without it, a replayed approval for an identical plan could authorize a second execution; the seeded simulator found this gap during development, and the history shows the failing-invariant commit ("test(sim): require each decision to answer its own request") followed by the fix ("fix(core): bind each approval decision to the request it answers"). In the current tree the `no_request_binding` flaw removes this check. The worker's grant checks below stop that kernel on their own, which a test shows, so the flaw removes them too, and R2 catches it.
- The worker checks the decision's record. The kernel puts the request id of the decision it accepted on `ExecuteAction`, and the worker refuses a record that answered another request. A copy of an earlier decision whose `request_id` was rewritten to the open request does answer the open request, and the kernel accepts it when the plan is identical (the hash ignores call ids), so this is where such a copy stops. The simulator replays such copies (fault `rebound_replay`), and the `unchecked_grant` flaw, a worker without its grant checks, is caught by R2.
- Each grant is used once. A grant is an approval and the index of an action in its plan. Before writing the dispatch marker, the worker checks the log it read: the action's key never committed, no marker shows the grant used under another key, and a key that was dispatched before was found absent afterwards by a reconcile that a worker wrote. Markers record the grant they use. An `Absent` appended from outside does not count, so it cannot reopen a write that may have happened.
- The `plan_hash` HMAC ties the decision to the exact content, so a replay cannot authorize a different plan, and an edit by anyone without the key cannot produce a matching hash.
- Expiry bounds the window in which an approval is usable at all, and it is checked at execution time by the wall clock. A decision after its own expiry is ignored.
- Each approval record binds a specific action at a specific index, so an action cannot be swapped for another one with the same tool.

## HMAC key lifecycle

- **Generation.** The operator generates at least 16 random bytes. `KernelConfig` refuses a shorter key and names the length.
- **Storage.** The key is supplied to `KernelConfig` by the application, for example from a secret manager. sluice reads no key from the environment on its own, and the key is never stored in the event log, the approval records, spans or error messages.
- **Use.** The kernel hashes plans with it when actions are prepared, and the worker recomputes the hash from the approval record at execution time. Anyone who holds the key can mint a matching hash, so the key must be held only by the processes that run workers and the approval service.
- **Rotation.** v0.1 has no key versioning. Hashes are not stored under a key id, so a plan hash recorded under an old key does not match a recomputation under a new one. Approvals outstanding at a rotation therefore fail the execution-time check, and the action is refused instead of executed (`test_verify_rejects_records_signed_with_a_rotated_key`). Rotate while no task is awaiting approval or executing, or accept that those tasks are refused and re-proposed. Key versioning is future work.
- **Compromise.** Treat the key as the approval authority. If it leaks, rotate, and review the log for actions whose hashes were minted outside the approval path.

## The at-most-once boundary

The claim: an approved write is committed at most once, when workers crash, time out, pause or are replaced, against a target that ignores fencing tokens.

How it holds:

- A durable dispatch marker is written before every external write call. An action that has one and no outcome is unknown, never "not done".
- Before dispatching, the worker renews its lease and requires `execute_timeout_ms + 1_000` ms of lease left. A worker is refused at construction if its lease could never leave that much.
- After the marker is appended, the worker first checks the approval again as of the marker's time, so a pause before the marker cannot carry an expired approval into the call. Its last step before the call is a clock-only check, with no I/O between it and the call: it calls the target only if at most 1_000 ms have passed since the marker and the lease still covers `execute_timeout_ms`. Otherwise it makes no call; the action stays dispatched and is reconciled. A call therefore starts within 1_000 ms of `dispatched_at`, whatever pause or slow approval lookup came between the marker and the call.
- Only a reconcile result of `Absent` re-emits the write, and `Absent` is trusted only once `now > dispatched_at + execute_timeout_ms + 1_000`. With the adapter deadline below, a write that timed out has landed or died by then, so it cannot be repeated while it is still in flight.
- A worker takes over only after the lease expires, so a stalled owner that resumes either still has enough lease for its whole call, by its own check, or does not call.
- A worker's event ids are predictable (`<effect id>/<kind>/<epoch>`). When an append reports an id as taken, the worker reads what holds it and accepts it only as its own event: written at its own epoch and equal apart from the timestamp. Anything else stops the run with `EventIdConflict`, so an event appended under a worker's id cannot pass for its dispatch marker or its outcome.
- The invariants checked by the simulator, R1 and R7, count commits per idempotency key and per intended action. The simulator pauses workers at hook points, both past the lease (with a takeover) and within it after the marker.

The claim rests on two preconditions that sluice states but cannot check:

- **The adapter deadline.** A write adapter's `execute` returns or raises within `execute_timeout_ms`, and the target does not apply the write later than that. `MCPToolSource` bounds every tool call with `call_timeout_s` (8 s by default, below the default `execute_timeout_ms` of 10 s); keep it below `execute_timeout_ms`, and use a server that stops a write it has given up on. Start-up (`initialize`, `tools/list`) is bounded separately by `connect_timeout_s` and writes nothing.
- **Clock agreement.** Workers' clocks agree to within the lease margin, 1_000 ms. A lease's expiry and the `Absent` window both compare a timestamp written by one worker with another worker's clock, so a larger skew eats into the margin. The store's clock is not used.

## Known limits

These are honest limits of v0.1.

- **A pause inside the adapter.** The worker's last check is a clock-only check immediately before it calls the adapter. A pause after that check and before the request leaves the process (inside the adapter, or a suspended VM or process at that moment) is not bounded by it: if the pause outlasts the lease, a second worker can take over, find the write absent and send it again while the first still sends its own. A target with native idempotency keys closes this gap, and where the target offers them they should be used. The simulator models pauses only at the worker's hook points, so it does not exercise this window.
- **The pre-dispatch lease margin is covered by a unit test, not by the soak.** In the simulator the lease is never shorter than the margin, and a worker whose lease is too short is refused at construction, so the check decides only when a store grants a shorter lease than asked. `test_short_lease_blocks_dispatch` covers it with such a store.
- **`loose_approval_binding` is detected because R2 pins the HMAC formula.** The checker recomputes the true HMAC and flags any other hash function. That shows the hash formula is pinned, not that a given loose formula is exploitable. The replay guard is the request check, tested by `no_request_binding`.
- **A cancel does not settle a write whose outcome is unknown.** If the cancel comes first, reconciling goes on, and if it reaches the attempt limit the task stays `NEEDS_ATTENTION`, not `CANCELLED`. If the limit comes first, a later cancel ends the task `CANCELLED` with the action still unknown, and the summary says so: "cancelled: <reason>; outcome of action <i> (<tool>) still unknown". Either way the write may have happened, and a human has to check the target.
- **A late commit after a cancel dropped an un-dispatched action is recorded `VOID`.** The worker re-reads the log before dispatching, so this can only happen through a fencing failure.
- **No automatic compensation.** A committed action stays committed; undoing it is a new write that needs its own approval.
- **The Postgres store opens a connection per operation.** That is what drives the per-step cost and throughput in the [benchmark results](benchmarks/results.md); a pool is future work. It is a performance limit, not a safety one.
- **The key has no rotation protocol** (above).
- **Idempotency keys are not namespaced per deployment.** A key is derived from the task id, the proposal and the action's position only, so two deployments that reuse task ids against one target derive the same keys. Use task ids that are unique across deployments.
- **An id clash stops the task.** Anyone who can append under a worker's next event id can stop the run (`EventIdConflict`), and the host then has to look at the task. This limits liveness, not safety: the worker neither skips its marker nor repeats a write.
- **Direct writes to the store and a stolen lease are out of scope.** `check_external` guards the `append_external` path. A writer who inserts rows directly, or who holds a lease, can write a worker's kinds. The grant check still ignores an `Absent` written outside a lease epoch, but an event forged at a lease epoch cannot be told from a real one.
- **The two grant checks overlap.** A replayed approval that already ran is refused by both. The request check alone refuses a live, unused record that answered another request; that case is covered by unit tests, not by the simulator.
- **Markers written by 0.1.0 do not name their grant.** For them the check applies per key only: a second key for the same grant is not seen.
- **A card that is approved unread** is a human failure sluice does not prevent.
