# Contributing

## Setup

You need Python 3.12 and [uv](https://docs.astral.sh/uv/).

```
uv sync --locked
uv run pytest -q
```

The default test run needs no database and no API keys. Tests that need Postgres or a model API skip themselves.

## The gate

A change is ready when all of these pass:

```
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy
```

`mypy` runs in strict mode over `src` and `tests`. Ruff enforces docstrings (Google style) in `src` and `examples`.

## Integration tests

They need a Postgres. `scripts/pgtest.sh` starts a throwaway cluster in `.pgtest/` (it uses `initdb` and `pg_ctl` from your PATH):

```
scripts/pgtest.sh start
SLUICE_TEST_DSN="$(scripts/pgtest.sh dsn)" uv run pytest -m integration
scripts/pgtest.sh stop
```

## Soak and flaw suites

```
SLUICE_SOAK_SEEDS=500 uv run pytest tests/sim -m soak
SLUICE_FLAW_SEEDS=200 uv run pytest tests/flaws
```

A failing seed replays exactly. Run it by itself to debug it.

## Rules that are checked

- `sluice.core` imports only the allow-list in `tests/unit/test_purity.py`: no IO, no time, no randomness, no environment. Times are integer epoch milliseconds carried by events.
- Library code never prints; `sluice.cli` does.
- Secrets never reach logs, spans, reprs or error messages.
- A new behavior that the invariants should cover gets a simulator fault or an invariant clause, and a bug fix starts with a test that fails.
- Everything in the repository is English.

## Commits and pull requests

Use conventional commit subjects (`feat(core): ...`, `fix(worker): ...`, `docs: ...`). Keep a change to one concern, and say in the description what you measured.
