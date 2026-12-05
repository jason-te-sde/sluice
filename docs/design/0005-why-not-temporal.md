# 0005. Why not Temporal

Status: accepted

## Context

Temporal is the established answer to durable execution, and an agent loop looks like a workflow. The question deserves a straight answer.

## What Temporal provides

- **Durable execution.** Workflow code is replayed from an event history after a crash, with deterministic constraints on that code.
- **Retries and timeouts** for activities, with backoff policies.
- **Timers and signals**, so a workflow can sleep for days and wait for a human.
- **Visibility, versioning and a large operational ecosystem.**

## Decision

sluice does not use Temporal and does not wrap it.

The subject of this project is the part Temporal leaves to the application: what makes an approved external write run once, and only as approved. Three mechanisms have to be visible and testable in the code, not hidden behind a retry policy.

- **Approval binding.** The hash, the request binding and the execution-time check are the product. A workflow signal carrying "approved" would put them in application code that no framework checks.
- **Reconcile semantics.** Temporal retries an activity by default and expects idempotent activities. sluice treats an unknown outcome as a state of its own and refuses to retry until a reconcile says `Absent`, once the write's own timeout has passed. That rule is the kernel's, and the simulator tests it.
- **Fencing.** Every append is fenced by a lease epoch, and the margin rules above are enforced by the worker. These are the kind of invariants that a runtime hides, and here they are what is under test.

A pure kernel with the invariants checked by a seeded simulator is also a different testing story: the real code runs under injected faults, every seed replays exactly, and a deliberately broken variant is shown to turn the suite red. With a hosted engine the engine's guarantees are assumed, not tested.

## When Temporal would be the right call

- A team that needs durable execution for many kinds of workflows, not one agent loop, and wants the operations tooling, versioning and multi-language SDKs.
- Long timers, schedules, large fan-out and cross-service orchestration at a scale where running your own pump is the wrong use of time.
- Activities that are already idempotent against targets with native idempotency keys, where the approval and reconcile concerns are small.

In those cases use Temporal and put approval binding in an activity. The rules in [0003](0003-approval-binding.md) and [0004](0004-reconcile-before-retry.md) still apply; they would be yours to implement and to test.

## Consequences

sluice carries its own event log, leases and pump, about 2,500 lines (kernel, store, worker and approvals) that the project must keep correct. The simulator and the flaw suite exist because of that.
