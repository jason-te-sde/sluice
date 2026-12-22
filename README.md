# sluice

[![ci](https://github.com/jason-te-sde/sluice/actions/workflows/ci.yml/badge.svg)](https://github.com/jason-te-sde/sluice/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

sluice is a durable runtime for AI agents that write to outside systems. A write runs only after a human approves the exact plan, and it runs at most once even when workers crash, stall or lose their lease.

The kernel is a pure function, `step(state, event, cfg) -> (state', effects)`, with no IO, time or randomness. A task's state is a replay of its event log in Postgres, so any worker can resume a task after a crash. A seeded fault simulator drives the real kernel, worker and store, and checks eight invariants after every event.

## Features

- Pure, replayable kernel. Effects are values that a worker runs.
- Append-only event log in Postgres, with leases fenced by an epoch that only increases.
- Approvals bound by HMAC to the exact plan (tool, arguments, target and target version) and to the request they answer.
- Reconcile before retry: a write whose outcome is unknown is checked against the target before it can run again.
- `@tool` decorator with read and write levels, and an MCP client.
- Anthropic and OpenAI-compatible model adapters, plus a scripted model for tests.
- One OpenTelemetry span per effect, following the GenAI conventions.
- A seeded simulator with fault injection, and ten deliberately broken variants that it must catch.

## Quick start

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

<!-- quickstart:start -->
```bash
uv sync --locked
uv run python examples/quickstart.py
uv run pytest -q
```
<!-- quickstart:end -->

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

CI runs these three lines in a fresh clone on every push. The Postgres, soak and flaw suites are described in [testing](docs/testing.md).

## Invariants

The simulator checks these after every event. The full wording is in [architecture](docs/architecture.md#invariants).

| Rule | What it says |
| --- | --- |
| R1 | At most one commit per idempotency key, and at most one per intended action. |
| R2 | The executed action matches the approved plan and the request it answers, runs in plan order, and starts before the approval expires. |
| R3 | Worker epochs never decrease along the log. |
| R4 | The state held while running equals a replay of the stored log. |
| R5 | Every tool call gets exactly one result before the next model call. |
| R6 | A task stays within its step budget. |
| R7 | No write between "outcome unknown" and a reconcile result of "absent". |
| R8 | No write is dispatched after a cancel. |

## Performance

v0.2.0 on one DigitalOcean c-4 Droplet (4 dedicated vCPUs, Xeon Platinum 8168), one worker, Postgres 17.12 on the same machine:

| Measure | Result |
| --- | --- |
| Crash-drill soak, 72 h: SIGKILL the worker at random moments, three-action plans, injected timeouts | 83,000 kills, 83,000 tasks DONE, 249,000 commits, 0 duplicate commits |
| Recovery, lease acquired to first append, p50 | 19.8 ms at 10 events, 27.0 ms at 100, 80.6 ms at 1,000 |
| Throughput, steps/s | 12.4 with 1 task, 22.7 with 10, 27.8 with 100 |

With the store and target in a DigitalOcean Managed PostgreSQL 17.12 over TLS, the 200-kill crash drill also ended with 0 duplicate commits. Every pass, the method and the raw data are in [benchmark results](docs/benchmarks/results.md).

## Documentation

- [Architecture](docs/architecture.md): modules, invariants, approval binding, reconcile before retry
- Design records: [0001 pure kernel](docs/design/0001-pure-kernel.md), [0002 effects as values](docs/design/0002-effects-as-values.md), [0003 approval binding](docs/design/0003-approval-binding.md), [0004 reconcile before retry](docs/design/0004-reconcile-before-retry.md), [0005 why not Temporal](docs/design/0005-why-not-temporal.md)
- [Threat model](docs/threat-model.md)
- [Testing](docs/testing.md)
- [Benchmark protocol](docs/benchmarks/protocol.md) and [results](docs/benchmarks/results.md)
- [Changelog](CHANGELOG.md), [contributing](CONTRIBUTING.md), [security policy](SECURITY.md)

## Limitations

- At most once rests on two preconditions: a write adapter returns within `execute_timeout_ms` and the target does not apply the write later, and worker clocks agree to within 1 s.
- A pause inside an adapter, after the worker's last check and longer than the lease, can let a second worker send the same write. Targets with native idempotency keys close this gap.
- No automatic compensation. After the reconcile attempt limit, a task goes to `NEEDS_ATTENTION` for a human.
- The Postgres store opens a connection per operation, which dominates per-step cost and throughput. There is no pool yet.
- Not published to PyPI. Install from source.

The full list is in the [threat model](docs/threat-model.md#known-limits).

## License

MIT. See [LICENSE](LICENSE).
