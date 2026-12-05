# 0004. Reconcile before retry

Status: accepted

## Context

An external write that times out, or whose worker dies, has an unknown outcome. Repeating it can duplicate the write; not repeating it can lose it. The system also has to cope with a worker that stalled, lost its lease and then resumed, while a second worker took over.

## Decision

Write tools implement two methods, `execute(action, key)` and `reconcile(action, key, since_dispatch_ms)`. Reconcile returns `Committed(result)`, `Absent` or `StillUnknown`, and each target system decides how to find out.

`execute` has a deadline: it must return or raise within `execute_timeout_ms`, and the target must not apply the write later than that. The rules below rely on it. A write that can land after its deadline can be applied twice.

The worker and kernel follow these rules for every action:

1. **Mark before the call.** A durable `ActionDispatched` event is appended before any external write call.
2. **Unknown by default.** An action with a dispatch marker and no recorded outcome (a timeout, a crash, a lost lease) becomes `ActionOutcomeUnknown`. The kernel then emits `Reconcile`.
3. **Retry only on proof of absence.** Only a reconcile result of `Absent` re-emits the write. `StillUnknown` backs off and reconciles again: by default there are six attempts, the first at once and the other five after waits of 1, 2, 4, 8 and 16 seconds. The waits before the last attempt must add up to more than `execute_timeout_ms + 1_000` (by default 31 s against 11 s); otherwise an unknown outcome reaches `NEEDS_ATTENTION` before `Absent` can ever be trusted.
4. **A slow write can still land.** `Absent` is trusted only once `now > dispatched_at + execute_timeout_ms + 1_000`. Before that, a write that timed out may still be in flight, and its commit would be a duplicate.
5. **Lease margin.** Immediately before dispatch, the worker renews its lease and requires at least `execute_timeout_ms + 1_000` ms left. A worker that cannot have that does not dispatch, and a worker configured with a shorter lease is refused when it is created.
6. **Call promptly or not at all.** After the marker is appended, the worker first checks the approval again as of the marker's time; if it expired before the marker, there is no call, and after reconcile the remainder goes back for approval. The last step before the call is a clock-only check, with no I/O between it and the call: if more than 1_000 ms have passed since the marker, or the lease no longer covers `execute_timeout_ms`, the worker does not call the target, and the action stays dispatched and goes to reconcile. So a call starts at most 1_000 ms after `dispatched_at`, and by the adapter's deadline its write has landed or died by `dispatched_at + execute_timeout_ms + 1_000`, after which rule 4 trusts `Absent`.
7. **Fencing.** Every append carries the lease epoch. A worker that lost its lease gets `StaleEpoch` on its next append, stops, and makes no further external call.
8. **Give up to a human.** After the attempt limit, the task is `NEEDS_ATTENTION` and the audit trail shows which actions committed and which did not. There is no automatic compensation in v0.1, because a compensation is itself a write that needs approval.
9. **Cancel.** After a `Cancelled` is accepted the kernel issues no new `ExecuteAction`. A write already in flight is still reconciled, since cancelling does not undo it.

Rules 4, 5 and 6 together are what make takeover safe against targets that ignore fencing tokens: they measure the window from the call, not from the marker, so a pause between the marker and the call cannot shorten it. Pauses are modelled only at named hook points, including a pause after the marker that stays within the lease. The remaining gap, a pause inside the adapter after the final clock-only check, and the clock agreement the rules assume are stated in the [threat model](../threat-model.md).

## Consequences

- A crash at any point costs a reconcile, not a duplicate. The crash drill in the [results](../benchmarks/results.md) (200 kills, 0 duplicate commits, 207 reconciles) is the measurement; it ran before rules 4 and 6 took their current form.
- Each target needs a real `reconcile`. For a creation without a natural key this is a lookup that must tolerate an index that lags; `trust_search_index` is the flaw that does not.
- A target with native idempotency keys makes the dispatch window safe by itself and is the right place to use them.
