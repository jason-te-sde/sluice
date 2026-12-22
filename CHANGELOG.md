# Changelog

## Unreleased

### Other

- Benchmarks: the crash drill and recovery re-run at v0.2.0 on a DigitalOcean c-4 Droplet, against local Postgres and against a managed PostgreSQL over TLS. Both drills: 200 kills, 0 duplicate commits. Recovery: 300 of 300 trials completed.
- Benchmarks: a crash-drill soak at v0.2.0. It ran 108 drills back to back (21,600 kills) with 0 duplicate commits, then a cloud-account lock cut it short at 18.6 of the planned 72 hours.
- Benchmarks: v0.1.0 and v0.2.0 compared on one c-4 Droplet (blocks v0.1.0, v0.2.0, v0.1.0). Throughput shows no measurable change. Recovery is level, or about 2% slower at v0.2.0, so the lower recovery times of the earlier v0.2.0 pass came from its host, not the code.
- Benchmarks: the full 72-hour crash-drill soak at v0.2.0, on the same Droplet. 415 drills back to back, 83,000 kills, 0 duplicate commits, 0 failed trials.
- Docs: a shorter README. The architecture and test details moved to `docs/architecture.md` and `docs/testing.md`, and the benchmark tables to a summary at the top of `docs/benchmarks/results.md`.

## 0.2.0

### Security

- `append_external` admits only `ApprovalDecided` and `Cancelled`, with checked field types and a lossless codec round trip; anything else raises `ExternalEventRefused` and stores nothing. Before, it took any kind, including the ones only a worker writes, and a badly typed field (such as a string `expires_at`) broke every later fold.
- The worker checks that the approval record answers the request whose decision the kernel accepted. Before, a copy of an earlier decision with its `request_id` rewritten to the open request could authorize a second write of an identical plan.
- Each approval grant (an approval and an action's index) is used once: a key is dispatched again only after a reconcile written by a worker found it absent. Before, an outcome-unknown and an `Absent` appended from outside made the worker repeat a write.
- The worker accepts an event id already in the log only when it holds its own event (same epoch, equal apart from `at`); otherwise the run stops with `EventIdConflict`. Before, an event appended under a worker's predictable id passed for its dispatch marker or commit, and the write ran again on every loop.

### Changed

These break code built on 0.1.0:

- `ExecuteAction` has a required `request_id`; `TaskState` has `approval_request_id`.
- `verify_execution` takes a required `history` (the log read before the dispatch marker).
- `append_external` raises `ExternalEventRefused` for anything but a well-typed decision or cancel. An `EventStore` implemented outside sluice must call `check_external` first in its `append_external`; the shared store contract (`tests/store_contract.py`) checks it.
- `decide` raises `ExternalEventRefused` for such a decision and then stores no approval record.

Compatible:

- `ActionDispatched` records `approval_id` and `index`; markers written by 0.1.0 decode with `""` and `-1`.
- Simulator: fault `rebound_replay` (on by default) and the `p_squat_event_id` profile, `SimResult.stopped_by`, flaws `unchecked_grant` and `trust_duplicate_event`, and `flaws.DEFENDED` for the flaws the real worker stops on its own.

### Other

- Benchmarks: a Linux pass at v0.1.0 on a DigitalOcean c-4 Droplet. It re-runs the crash drill on the current worker (200 kills, 0 duplicate commits) and adds recovery, per-step overhead and throughput on Linux, a recovery row against a managed PostgreSQL over TLS, and a 5,000-seed simulator soak.
- The OpenAI-compatible live contract test passed against DeepSeek V4 Flash on DigitalOcean serverless inference.

## 0.1.0

First release.

- Pure kernel: `step(state, event, cfg)` returns the next state and a tuple of effects, with no IO, clock or randomness, and an import allow-list enforced by a test.
- Event log with optimistic versions and leases with a fencing epoch, in memory and in Postgres.
- Effect pump (worker) with a dispatch marker before every external write, reconcile before retry, and a lease margin before dispatch.
- Plan approvals bound to an HMAC plan hash and to the request they answer, with expiry, revocation and an execution-time check. Per-proposal idempotency keys.
- `@tool` decorator with read and write levels and JSON Schema from pydantic models, and an MCP client whose tool levels come from local configuration.
- Anthropic and OpenAI-compatible model adapters, and a scripted model.
- OpenTelemetry GenAI spans per effect.
- Seeded fault-injection simulator checking invariants R1 to R8, and eight deliberate flaws that each turn it red.
- Benchmarks: recovery time, per-step overhead, throughput and a 200-kill crash drill.
- A runnable in-memory quickstart, a clean-clone check, design records and a threat model.
