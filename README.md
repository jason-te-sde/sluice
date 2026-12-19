# sluice

A durable agent runtime with a pure, replayable kernel. A write to an outside system runs only under a human approval bound to the exact plan and to the exact request it answers, and it runs at most once per intended action when workers crash, stall or lose their lease. Every one of those rules is checked after every event by a seeded fault-injection simulator, and ten deliberately broken variants each turn that simulator red.

The invariants the simulator checks, in plain words:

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

## Quickstart

<!-- quickstart:start -->
```bash
uv sync --locked
uv run python examples/quickstart.py
uv run pytest -q
```
<!-- quickstart:end -->

`scripts/clean_clone.sh` clones the checkout into a temporary directory and runs these three lines from this file, and CI does the same on every push.

The example runs one task in memory with no network. A scripted model reads a ticket and proposes two writes; the script prints the approval card with its plan hash, approves it, runs the task to `DONE` and prints the audit trail (abridged here; the script prints every event):

```
task is AWAITING_APPROVAL; nothing has been written yet
approval card:
  1. set_status {'ref': 'T-1', 'status': 'closed'} (target ticket:T-1 at version 0)
  2. set_status {'ref': 'T-2', 'status': 'closed'} (target ticket:T-2 at version 0)
  plan hash: e69546b9cf72ac522892b3e9ad8fafa4055889caf2bdd9b6aaabd196c816b8d4
audit trail:
   1  Submitted            request: Close tickets T-1 and T-2 if T-1 is open
   ...
   7  ActionDispatched     dispatch marker written before the call
   8  ActionCommitted      committed: T-1 -> closed
   ...
status: DONE
```

## Architecture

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
  bench/      the four benchmarks below
```

- **The kernel is a function.** It takes the current state, one event and a config, and returns the next state and a tuple of effects (call the model, run a read tool, ask for approval, execute one action, reconcile, notify, finish). Times are carried by events, so replaying a log always gives the same state. A test enforces which modules `sluice.core` may import. See [0001](docs/design/0001-pure-kernel.md) and [0002](docs/design/0002-effects-as-values.md).
- **State is a fold over the log.** Each task has an append-only event stream in Postgres. A worker takes a lease whose epoch only increases, and every append carries that epoch, so the database refuses a worker that has been replaced.
- **Write tools are gated by construction.** A write-level tool call can only leave the kernel as `RequestApproval`, then `ApprovalDecided`, then `ExecuteAction`. No other branch builds an `ExecuteAction`.
- **Tool output is data.** It enters the conversation as a tool result and is never parsed as an instruction.

## Approval binding

An approval covers a plan, an ordered list of writes. Each action is bound to the target version read from the target system at proposal time, so a plan that went stale is voided and re-proposed instead of executed.

- The approval binds to `plan_hash`, an HMAC over the canonical JSON of every action's `tool`, `args`, `target_ref` and `target_version`. Hashing the arguments pins the exact content the human saw.
- The approval also binds to the specific `RequestApproval` it answers (`request_id`). This is the primary guard against a replayed approval: without it, a replayed approval for an identical plan could authorize a second execution, and the simulator found this gap during development: its history shows a commit that makes the simulator fail the approval-binding invariant ("test(sim): require each decision to answer its own request") followed by the fix ("fix(core): bind each approval decision to the request it answers"). In the current tree, the `no_request_binding` flaw, which removes the request check (and the worker's grant checks, which would stop it on their own), is caught by R2 in the flaw suite.
- Before each write the worker also checks that the approval record answers the request whose decision the kernel accepted, and that the grant (the approval and the action's index) has not been used: a key is dispatched again only after a worker's reconcile found it absent. A worker's event ids are predictable, so an id already taken is accepted only when it holds the worker's own event; anything else stops the run. `append_external` admits only decisions and cancels, with checked field types.
- Before every write, the worker checks the approval record outside the event log: it exists, is not expired or revoked, hashes to the plan, holds this exact action, and the approver may run that tool.
- Idempotency keys are assigned per proposal as `H(task_id, PrepareActions effect id, index)`. Modified approvals and remainder re-approvals carry them forward. The simulator found that keys derived from the plan hash collide when a task proposes the same plan twice.

Details and alternatives: [0003](docs/design/0003-approval-binding.md).

## Reconcile before retry

A write that times out may or may not have happened. sluice never guesses:

1. A durable `ActionDispatched` marker is appended before every external write call.
2. A dispatched action with no recorded outcome (a crash, a timeout, a takeover) becomes "outcome unknown" and is reconciled by asking the target system.
3. Only a reconcile result of `Absent` re-emits the write, and `Absent` is trusted only once `now > dispatched_at + execute_timeout_ms + 1_000`, because a slow write can still land after its caller gave up.
4. Before dispatching, the worker renews its lease and requires `execute_timeout_ms + 1_000` ms of lease left.
5. After the marker, the worker checks the approval again, then, as its last step before the call, checks only the clock: it calls the target only if the call starts within 1_000 ms of the marker with the lease still covering `execute_timeout_ms`; otherwise the action goes to reconcile. The window in rule 3 is measured from the call, so neither a pause after the marker nor a slow approval lookup can shorten it.
6. After the reconcile attempt limit, the task goes to `NEEDS_ATTENTION` for a human. v0.1 does no automatic compensation.

Details: [0004](docs/design/0004-reconcile-before-retry.md). The boundary of the at-most-once claim is stated in the [threat model](docs/threat-model.md).

## Benchmarks

One worker; the Postgres store opens a connection per operation. Full tables, method, machine state and deviations: [`docs/benchmarks/results.md`](docs/benchmarks/results.md).

On Linux, one DigitalOcean c-4 Droplet (4 dedicated vCPUs): v0.1.0 and v0.2.0 side by side, then a 72-hour soak at v0.2.0:

| Measure | Result |
| --- | --- |
| Crash-drill soak: the drill back to back for 72 h, seeds 1 to 415 | 415 runs, 83,000 SIGKILLs, 83,000 tasks DONE, 249,000 commits, 0 duplicate commits, 0 failed trials |
| Same-machine comparison: blocks v0.1.0, v0.2.0, v0.1.0, each running per-step overhead, throughput and recovery | Throughput: no measurable change. Recovery, lease acquired to first append: level at 10 events, p50 1 to 2% higher at 100 and 1,000. 24 of 33 figures show no measurable change; the other 9 moved both ways, by at most 6.2% |

At v0.2.0, on another c-4 with a different CPU model (Xeon 8280 against 8168). The same-machine comparison above shows that its lower recovery times came from the host, not the code:

| Measure | Result |
| --- | --- |
| Crash drill: 200 SIGKILLs at random moments, three-action plans, injected timeouts | 200 of 200 tasks DONE, 600 commits, 0 duplicate commits, 223 reconcile resolutions |
| Crash drill, store and target in a DigitalOcean Managed PostgreSQL 17.12 over TLS | 200 of 200 tasks DONE, 600 commits, 0 duplicate commits, 127 reconcile resolutions |
| Recovery, lease acquired to first append, local Postgres 17.12, 50 trials per size | p50 15.4 ms at 10 events, 20.2 ms at 100, 72.7 ms at 1,000 |
| Recovery, same measure, against the managed PostgreSQL | p50 98.4 ms at 10 events, 100.3 ms at 100, 167.0 ms at 1,000; 150 of 150 trials completed |

At v0.1.0, on a third c-4 (Xeon 8168, the CPU model of the first table):

| Measure | Result |
| --- | --- |
| Crash drill: 200 SIGKILLs at random moments, three-action plans, injected timeouts | 200 of 200 tasks DONE, 600 commits, 0 duplicate commits, 205 reconcile resolutions |
| Seeded simulator soak, R1 to R8 after every event | 5,000 seeds clean, plus the hook-point and step-budget sweeps |
| Recovery, lease acquired to first append, local Postgres 17.12, 50 trials per size | p50 21.5 ms at 10 events, 27.0 ms at 100, 83.0 ms at 1,000 |
| Recovery, same measure, worker on the c-4 and a DigitalOcean Managed PostgreSQL 17.12 over TLS | p50 86.4 ms at 10 events, 96.2 ms at 100, 160.8 ms at 1,000; 150 of 150 trials completed |
| Live model contract test, OpenAI-compatible adapter | tool loop passed on DeepSeek V4 Flash via DigitalOcean serverless inference |

On an Apple M2, 16 GB, local Postgres 17.10, first pass:

| Measure | Result |
| --- | --- |
| Recovery, lease acquired to first append, 50 trials per size | p50 8.7 ms and p99 11.3 ms at 10 events; p50 11.6 ms and p99 14.3 ms at 100; p50 35.9 ms and p99 43.2 ms at 1,000 |
| Per-step cost with Postgres, step plus append, 10,000 events | p50 2.9 ms, p99 5.4 ms (the kernel step alone: p50 51 µs). With the in-memory store: p50 106 µs, p99 229 µs |
| Throughput, one worker, 60 s per run | 20 steps/s with 1 task, 45 with 10 tasks, 60 with 100 tasks |
| Crash drill: 200 SIGKILLs at random moments, three-action plans, injected timeouts | 200 of 200 tasks DONE, 600 commits, 0 duplicate commits, 207 reconcile resolutions |

The per-step and throughput figures are dominated by the connection opened for each store operation; a connection pool is future work.

## Tests

- **Seeded simulator.** `src/sluice/testkit/sim.py` drives the real kernel, worker, store and approvals against a mock target system, with virtual time and random streams derived from the seed, and checks R1 to R8 after every append. Faults: worker crash, a pause that outlasts the lease and a takeover, a pause within the lease (after the dispatch marker, or at every hook point in a stressed profile), timeout before and after the commit, a late-landing write, refusal, a concurrent change to the target, approval replay (to an old request and to an open request, sometimes with the request id rewritten to the open one), late approval, cancel, search-index lag, a repeated plan, and in a profile, event ids taken from outside. CI runs 500 seeds; the nightly run uses 5,000.
- **Ten deliberate flaws.** Each broken variant lives in `src/sluice/testkit/flaws/` and must turn the simulator red on the invariant it targets (listed in `src/sluice/testkit/flaws/__init__.py` and `tests/flaws/test_flaws.py`):

  | Flaw | Caught by |
  | --- | --- |
  | `blind_retry`: retry without reconciling | R7 or R1 |
  | `no_request_binding`: ignore which request a decision answers | R2 |
  | `loose_approval_binding`: hash omits the arguments and the request check is gone | R2 |
  | `unfenced_lease`: appends are not fenced | R3 or R1 |
  | `replay_resends`: replay re-sends a dispatched write | R1 |
  | `ignore_cancel`: execute after a cancel | R8 |
  | `drop_tool_result`: a rejection loses its tool result | R5 |
  | `trust_search_index`: trust a lagging search index as "absent" | R1 |
  | `unchecked_grant`: execute on any live record that matches the action | R2 |
  | `trust_duplicate_event`: take an id already in the log for the worker's own event | R1 |

  A flaw counts as caught when some seed breaks one of the invariants listed for it. The worker's grant checks stop `blind_retry`, `replay_resends` and `no_request_binding` on their own, so those flaws also remove the checks; `tests/flaws` shows the real worker refusing each of them with no invariant broken.

- **Real Postgres.** The integration tests run the store contract against Postgres and SIGKILL a worker process at a seeded point, then resume it.
- **Model contract tests** share one suite across the Anthropic and OpenAI-compatible adapters. The live tests call real APIs and skip without keys; the OpenAI-compatible one has passed against DeepSeek V4 Flash on DigitalOcean serverless inference.

## Documentation

- Design records: [0001 pure kernel](docs/design/0001-pure-kernel.md), [0002 effects as values](docs/design/0002-effects-as-values.md), [0003 approval binding](docs/design/0003-approval-binding.md), [0004 reconcile before retry](docs/design/0004-reconcile-before-retry.md), [0005 why not Temporal](docs/design/0005-why-not-temporal.md)
- [Threat model](docs/threat-model.md)
- [Benchmark protocol](docs/benchmarks/protocol.md) and [results](docs/benchmarks/results.md)
- [Changelog](CHANGELOG.md), [contributing](CONTRIBUTING.md), [security policy](SECURITY.md)

## License

MIT. See [LICENSE](LICENSE).
