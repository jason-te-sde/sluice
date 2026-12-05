from __future__ import annotations

import os

import psycopg
import pytest

from sluice.store.postgres import migrate


@pytest.fixture
def dsn() -> str:
    """A migrated database with every sluice table emptied."""
    value = os.environ.get("SLUICE_TEST_DSN")
    if not value:
        pytest.skip("SLUICE_TEST_DSN is not set")
    migrate(value)
    with psycopg.connect(value) as conn:
        conn.execute("DROP TABLE IF EXISTS sluice_mock_commits, sluice_mock_objects")
        conn.execute(
            "TRUNCATE sluice_approvals, sluice_leases, sluice_events, sluice_tasks CASCADE"
        )
    return value
