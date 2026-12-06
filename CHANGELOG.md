# Changelog

## Unreleased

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
