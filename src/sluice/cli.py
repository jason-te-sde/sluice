"""The ``sluice`` command line."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from sluice.store.postgres import migrate


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line and return the exit status."""
    parser = argparse.ArgumentParser(prog="sluice")
    sub = parser.add_subparsers(dest="command", required=True)
    db = sub.add_parser("db", help="database commands")
    db_sub = db.add_subparsers(dest="db_command", required=True)
    mig = db_sub.add_parser("migrate", help="create the sluice tables")
    mig.add_argument("--dsn", required=True, help="Postgres connection string")
    args = parser.parse_args(argv)
    if args.command == "db" and args.db_command == "migrate":
        migrate(args.dsn)
        print("migrated")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
