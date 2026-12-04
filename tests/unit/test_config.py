import pytest

from sluice.core.config import KernelConfig


def test_config_rejects_short_key() -> None:
    with pytest.raises(ValueError, match="16"):
        KernelConfig(binding_key=b"x" * 15)


def test_config_rejects_short_backoff() -> None:
    with pytest.raises(ValueError, match="7"):
        KernelConfig(binding_key=b"x" * 16, reconcile_max_attempts=7)


def test_config_repr_hides_key() -> None:
    cfg = KernelConfig(binding_key=b"super-secret-key-value")
    assert "super-secret" not in repr(cfg)
    assert "binding_key" not in repr(cfg)
