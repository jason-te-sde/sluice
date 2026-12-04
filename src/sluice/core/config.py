"""Kernel configuration: the binding key and the budgets."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from sluice.core.canon import plan_hash
from sluice.core.model import Action

MIN_KEY_BYTES = 16


@dataclass(frozen=True, slots=True)
class KernelConfig:
    """Configuration passed to the kernel's step function.

    Attributes:
        binding_key: HMAC key for plan hashes. Never shown in reprs.
        max_steps: Maximum model calls per task.
        max_tokens: Maximum total tokens per task.
        reconcile_max_attempts: Reconcile attempts before escalating.
        reconcile_backoff_ms: Delay before each reconcile attempt.
        execute_timeout_ms: Timeout of one external write call.
        plan_hasher: Plan hash function. Tests may substitute a flawed one.
    """

    binding_key: bytes = field(repr=False)
    max_steps: int = 32
    max_tokens: int = 200_000
    reconcile_max_attempts: int = 6
    reconcile_backoff_ms: tuple[int, ...] = (1_000, 2_000, 4_000, 8_000, 16_000, 32_000)
    execute_timeout_ms: int = 10_000
    plan_hasher: Callable[[bytes, Sequence[Action]], str] = field(
        default=plan_hash, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        """Validate the key length and the backoff schedule."""
        if len(self.binding_key) < MIN_KEY_BYTES:
            raise ValueError(
                f"binding_key is {len(self.binding_key)} bytes; at least {MIN_KEY_BYTES} required"
            )
        if len(self.reconcile_backoff_ms) < self.reconcile_max_attempts:
            raise ValueError(
                f"reconcile_backoff_ms has {len(self.reconcile_backoff_ms)} entries; "
                f"reconcile_max_attempts={self.reconcile_max_attempts} needs at least that many"
            )
