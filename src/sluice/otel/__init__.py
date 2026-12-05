"""OpenTelemetry helpers that follow the GenAI semantic conventions."""

from sluice.otel.tracing import effect_span, mark_error, set_attribute

__all__ = ["effect_span", "mark_error", "set_attribute"]
