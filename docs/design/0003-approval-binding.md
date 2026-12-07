# 0003. Approval binding

Status: accepted, revised during the build (the revisions are described below)

## Context

A human approves what the card shows. A write that runs afterwards must be that write, against the version of the target the human could have seen, and an approval must not be usable twice. A model that can influence the plan, or an attacker who can replay stored messages, must not be able to turn one approval into another action or a second execution.

## Decision

An approval covers a plan, an ordered list of actions. It is bound four ways.

1. **To the content.** `plan_hash = HMAC-SHA256(key, canonical_json([body(a) for a in plan]))`, where the body of an action is `{tool, args, target_ref, target_version}`. The model-assigned `call_id` is not hashed. Canonical JSON has sorted keys, no whitespace, UTF-8 without escaping and no NaN, so the bytes read back from storage hash to the same value. Hashing the arguments pins exactly what was approved, and including `target_version` ties the approval to the state of the target when the plan was proposed.
2. **To the request.** `ApprovalDecided` carries the `request_id` of the `RequestApproval` it answers, and the kernel ignores a decision whose `request_id` is not the outstanding request. This is the primary guard against a replayed approval.
3. **To time and person.** The record carries an expiry and the approver. The worker checks, outside the event log and immediately before each write: the record exists, is not revoked, is not expired by the wall clock, answers the request whose decision the kernel accepted, still hashes to the plan under the current key, contains this exact action at this index, and the approver may run this tool (a callback supplied by the product layer).
4. **To one use.** A grant, an approval and an action's index in its plan, authorizes one dispatch. The worker checks the log it read before writing its dispatch marker: the key never committed, no marker shows the grant used under another key, and a key dispatched before was found absent since by a reconcile a worker wrote. Markers record the grant they use.

Other rules:

- A decision delivered twice, after its own expiry, or for an older plan hash is ignored and the task keeps waiting on the current plan.
- If the approval has expired when the kernel advances to the next action of a plan (the event that resolved the previous action is later than the expiry), the remaining actions go back for approval as a new plan and are never executed on the old approval.
- If the approval was still valid when the kernel emitted the next `ExecuteAction` but the worker's wall clock finds it expired at execution, the worker records `ActionRejected` ("approval invalid: expired …"). That action is rejected, the rest of the plan is voided and the task goes to `NEEDS_ATTENTION`; nothing is executed on the expired approval.
- If the approval expires after the worker's first check but before its dispatch marker, the worker's second check, as of the marker's time, refuses the call. The action stays dispatched, is reconciled, and the remainder goes back for a new approval (see [0004](0004-reconcile-before-retry.md), rule 6).
- An approver can edit the plan. The edited plan must have the same calls one for one; it gets a new hash and a new record, and the old approval is superseded.
- A target that changed between proposal and execution voids that action and the ones after it; the remainder is proposed again. Actions already committed stay.

### What the simulator changed

- **Request binding was added after a replay.** The first design bound approvals to the plan hash only. With a task that proposes a byte-identical plan twice, the simulator showed a replayed earlier approval authorizing the second proposal, so one human approval ran two executions. The history shows it as a commit that makes the simulator fail the approval-binding invariant ("test(sim): require each decision to answer its own request") followed by the fix ("fix(core): bind each approval decision to the request it answers"). In the current tree, the `no_request_binding` flaw, which removes the request check, is caught by R2 in the flaw suite. Decisions now carry `request_id` and the check is R2's last clause.
- **The worker checks the record's request and a grant's single use.** Adversarial tests in a product built on sluice found that the kernel accepts a copy of an earlier decision whose `request_id` was rewritten to the open request, since the copy then answers it, and that a forged outcome-unknown plus `Absent` made the worker repeat a write. The record check and the single-use check (rules 3 and 4) close both at execution time, and `append_external` now admits only decisions and cancels. The simulator replays rebound copies (fault `rebound_replay`). Because these checks also stop the `blind_retry`, `replay_resends` and `no_request_binding` flaws on their own, those flaws now remove the checks as well, and separate tests show the real worker stopping them.
- **Idempotency keys moved from the plan hash to the proposal.** Keys derived from the plan hash collide when a task proposes the same plan twice. Keys are now `H(task_id, PrepareActions effect id, index)`, assigned when the actions are prepared and carried through modified approvals and remainder re-approvals. They are still deterministic under replay.

## Consequences

- The request check, not the hash, stops replays. The hash stops content substitution and edits; it is defense in depth against replay.
- `loose_approval_binding`, a variant that hashes only `(tool, target_ref, target_version)` and drops the request check, is caught because R2 recomputes the HMAC with the specified formula. That is evidence that approvals must carry the full-content hash, not a demonstrated exploit by itself; `no_request_binding` is the flaw that shows the request check is tested.
- The key must be managed. See the [threat model](../threat-model.md).

## Alternatives considered

- **Bind to the plan hash only.** Simpler, and wrong, as above.
- **A signed token per approval.** It would need its own replay protection and storage, and the event log already gives a total order to bind to.
- **One approval per action.** Safer to reason about and unusable for a plan of five or fifty related writes. A plan approval with per-action versions keeps the card readable.
