# Testing

```bash
uv run pytest -q -m "not integration and not soak and not live"   # unit tests, as in CI
uv run pytest tests/sim -m soak -q        # simulator soak, seed count from SLUICE_SOAK_SEEDS
uv run pytest tests/flaws -q              # deliberate flaws, seed count from SLUICE_FLAW_SEEDS
scripts/pgtest.sh start                   # throwaway local Postgres; `scripts/pgtest.sh dsn` prints its DSN
SLUICE_TEST_DSN="$(scripts/pgtest.sh dsn)" uv run pytest -m integration -q
uv run pytest tests/live -m live -q -rs   # real model APIs, skips without keys
```

CI runs 500 soak seeds and 200 flaw seeds on every push. The nightly run uses 5,000 soak seeds and runs the live model contract tests.

## Seeded simulator

`src/sluice/testkit/sim.py` drives the real kernel, worker, store and approvals against a mock target system, with virtual time and random streams derived from the seed, and checks R1 to R8 (see [architecture](architecture.md#invariants)) after every append. Faults: worker crash, a pause that outlasts the lease and a takeover, a pause within the lease (after the dispatch marker, or at every hook point in a stressed profile), timeout before and after the commit, a late-landing write, refusal, a concurrent change to the target, approval replay (to an old request and to an open request, sometimes with the request id rewritten to the open one), late approval, cancel, search-index lag, a repeated plan, and in a profile, event ids taken from outside. CI runs 500 seeds; the nightly run uses 5,000.

## Ten deliberate flaws

Each broken variant lives in `src/sluice/testkit/flaws/` and must turn the simulator red on the invariant it targets (listed in `src/sluice/testkit/flaws/__init__.py` and `tests/flaws/test_flaws.py`):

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

## Real Postgres

The integration tests run the store contract against Postgres and SIGKILL a worker process at a seeded point, then resume it.

## Model contract tests

One suite is shared across the Anthropic and OpenAI-compatible adapters. The live tests call real APIs and skip without keys; the OpenAI-compatible one has passed against DeepSeek V4 Flash on DigitalOcean serverless inference.

## Clean clone

`scripts/clean_clone.sh` clones the checkout into a temporary directory and runs the quick-start lines from the README verbatim, with no database or keys. CI does the same on every push.
