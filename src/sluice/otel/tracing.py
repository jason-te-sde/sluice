"""Span helpers. Spans carry identifiers and outcomes, never content."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry.trace import Span, Status, StatusCode, Tracer

type Attribute = str | int | bool


@contextmanager
def effect_span(
    tracer: Tracer | None, name: str, attributes: Mapping[str, Attribute]
) -> Iterator[Span | None]:
    """Open a span for one executed effect, or do nothing without a tracer.

    Args:
        tracer: The tracer to use; None disables tracing.
        name: Span name.
        attributes: Initial attributes. Callers must not pass message content,
            tool arguments or tool results.

    Yields:
        The live span, or None when tracing is off.
    """
    if tracer is None:
        yield None
        return
    with tracer.start_as_current_span(
        name,
        attributes=dict(attributes),
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        yield span


def mark_error(span: Span | None, description: str) -> None:
    """Set the span status to ERROR with a short, content-free description."""
    if span is not None:
        span.set_status(Status(StatusCode.ERROR, description))


def set_attribute(span: Span | None, key: str, value: Attribute) -> None:
    """Set one attribute on a span when tracing is on."""
    if span is not None:
        span.set_attribute(key, value)
