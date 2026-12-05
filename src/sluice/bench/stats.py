"""Summary statistics and the environment block shared by every benchmark."""

from __future__ import annotations

import math
import os
import platform
import subprocess
import sys
from collections.abc import Sequence

import psycopg

from sluice.core.model import JSON


def percentile(values: Sequence[float], q: float) -> float:
    """Return the nearest-rank percentile: the value at rank ``ceil(q * n)`` of the sorted values.

    Args:
        values: The samples; must not be empty.
        q: The quantile, between 0 and 1 inclusive.

    Raises:
        ValueError: ``values`` is empty or ``q`` is outside [0, 1].
    """
    if not values:
        raise ValueError("percentile of an empty sequence")
    if not 0.0 <= q <= 1.0:
        raise ValueError(f"quantile {q} is outside [0, 1]")
    ordered = sorted(values)
    # The small offset keeps float products such as 0.07 * 100 = 7.000000000000001 on rank 7.
    rank = max(1, math.ceil(q * len(ordered) - 1e-9))
    return ordered[rank - 1]


def summarize(values: Sequence[float]) -> dict[str, JSON]:
    """Return the sample count and the p50 and p99 of ``values``."""
    return {"n": len(values), "p50": percentile(values, 0.5), "p99": percentile(values, 0.99)}


def git_sha() -> str:
    """Return the HEAD commit of the working tree, or ``unknown`` outside a checkout."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return out.stdout.strip()


def environment(dsn: str) -> dict[str, JSON]:
    """Describe the machine and software a benchmark ran on. Contains no file paths."""
    with psycopg.connect(dsn) as conn:
        row = conn.execute("SHOW server_version").fetchone()
    assert row is not None
    return {
        "python": sys.version.split()[0],
        "postgres": str(row[0]),
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "git_sha": git_sha(),
    }
