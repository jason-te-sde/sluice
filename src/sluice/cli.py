"""The ``sluice`` command line."""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from sluice.store.postgres import migrate

BENCHMARKS = ("recovery", "step_overhead", "throughput", "drill")


def _bench(name: str, dsn: str, out: Path, seed: int) -> int:
    module = importlib.import_module(f"sluice.bench.{name}")
    result = module.run(dsn, seed=seed)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {out}")  # noqa: T201
    found = result["results"]
    if name == "drill" and isinstance(found, dict) and found["duplicate_commits"]:
        print("DUPLICATE COMMITS FOUND: see duplicate_keys in the result", file=sys.stderr)  # noqa: T201
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return the exit status."""
    parser = argparse.ArgumentParser(prog="sluice")
    sub = parser.add_subparsers(dest="command", required=True)
    db = sub.add_parser("db", help="database commands")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    mig = db_sub.add_parser("migrate", help="create the sluice tables")
    mig.add_argument("--dsn", required=True, help="Postgres connection string")
    bench = sub.add_parser("bench", help="run a benchmark and write its result JSON")
    bench.add_argument("name", choices=BENCHMARKS)
    bench.add_argument("--dsn", required=True, help="Postgres connection string")
    bench.add_argument("--out", required=True, help="path of the result JSON")
    bench.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    if args.command == "bench":
        return _bench(args.name, args.dsn, Path(args.out), args.seed)
    if args.command == "db" and args.db_command == "migrate":
        migrate(args.dsn)
        print("migrated")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
