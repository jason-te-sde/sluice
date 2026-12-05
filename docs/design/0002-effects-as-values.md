# 0002. Effects are values

Status: accepted

## Context

If the kernel called a model or a tool itself it would stop being pure. If it handed the worker a callback, the intent would exist only in memory and be lost in a crash.

## Decision

The kernel returns effects as plain frozen dataclasses: `CallModel`, `CallTool`, `PrepareActions`, `RequestApproval`, `ExecuteAction`, `Reconcile`, `SetTimer`, `Notify` and `Finish`. The state keeps the effects that have no result yet in `state.outstanding`, in insertion order.

- An effect id is `f"{task_id}:{version}:{n}"`. `version` is the state version after the event that produced the effect, and `n` is its position in that step's effect tuple. Ids are therefore deterministic, and a replay produces the same ids.
- The worker's loop is: renew the lease, fold the log, pick one outstanding effect, run it, append the result as an event. An effect leaves `outstanding` only when its result event is folded.
- After a crash, the next worker folds the log and finds the same outstanding effects. A read or a model call is simply made again. A write is never simply made again (see [0004](0004-reconcile-before-retry.md)).
- `Notify` and `Finish` are acknowledged with an `EffectDone` event, so a notification acknowledged before a restart is not delivered again. Delivery is still at least once: a crash between the sink call and the `EffectDone` append delivers the notification again, so the notification sink, like the approval sink, must be idempotent by `effect_id`.
- The only place that builds an `ExecuteAction` is the step that advances an approved plan. A write-level tool call can therefore leave the kernel only along `RequestApproval`, `ApprovalDecided`, `ExecuteAction`.
- Tool calls that cannot run are answered inside the kernel: an unknown tool, arguments that fail the schema or unparseable JSON arguments get an error tool result and no effect.

## Consequences

- The simulator and the unit tests assert on effects directly, without running anything.
- A pump can be written for another runtime (threads, async, a queue consumer) without touching the kernel.
- Effects must be idempotent or reconcilable by id, which is why the sinks for approval requests and notifications are documented as idempotent by `effect_id` and why writes carry keys.
