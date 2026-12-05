# 0004. Reconcile before retry

Status: accepted

## Context

An external write that times out, or whose worker dies, has an unknown outcome. Repeating it can duplicate the write; not repeating it can lose it. The system also has to cope with a worker that stalled, lost its lease and then resumed, while a second worker took over.

## Decision

Write tools implement two methods, `execute(action, key)` and `reconcile(action, key, since_dispatch_ms)`. Reconcile returns `Committed(result)`, `Absent` or `StillUnknown`, and each target system decides how to find out.

The worker and kernel follow these rules for every action:

1. **Mark before the call.** A durable `ActionDispatched` event is appended before any external write call.
2. **Unknown by default.** An action with a dispatch marker and no recorded outcome (a timeout, a crash, a lost lease) becomes `ActionOutcomeUnknown`. The kernel then emits `Reconcile`.
3. **Retry only on proof of absence.** Only a reconcile result of `Absent` re-emits the write. `StillUnknown` backs off and reconciles again (1, 2, 4, 8, 16 and 32 seconds by default, six attempts).
4. **A slow write can still land.** `Absent` is trusted only once `now >= dispatched_at + execute_timeout_ms`. Before that, a write that timed out may still be in flight, and its commit would be a duplicate.
5. **Lease margin.** Immediately before dispatch, the worker renews its lease and requires at least `execute_timeout_ms + 1_000` ms left. A worker that cannot have that does not dispatch.
6. **Fencing.** Every append carries the lease epoch. A worker that lost its lease gets `StaleEpoch` on its next append, stops, and makes no further external call.
7. **Give up to a human.** After the attempt limit, the task is `NEEDS_ATTENTION` and the audit trail shows which actions committed and which did not. There is no automatic compensation in v0.1, because a compensation is itself a write that needs approval.
8. **Cancel.** After a `Cancelled` is accepted the kernel issues no new `ExecuteAction`. A write already in flight is still reconciled, since cancelling does not undo it.

Rules 4 and 5 together are what make takeover safe against targets that ignore fencing tokens. Pauses are modelled only at named hook points; rule 5 bounds how long a paused worker can still be trusted to be the owner, and the limit is stated in the [threat model](../threat-model.md).

## Consequences

- A crash at any point costs a reconcile, not a duplicate. The crash drill in the [results](../benchmarks/results.md) (200 kills, 0 duplicate commits, 207 reconciles) is the measurement.
- Each target needs a real `reconcile`. For a creation without a natural key this is a lookup that must tolerate an index that lags; `trust_search_index` is the flaw that does not.
- A target with native idempotency keys makes the dispatch window safe by itself and is the right place to use them.
