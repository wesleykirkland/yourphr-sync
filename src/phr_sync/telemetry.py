"""OpenTelemetry for phr-sync: traces, metrics and trace-stamped logs, pushed over OTLP.

Configured by the standard OpenTelemetry variables - nothing here names an
endpoint, and with none set telemetry stays off:

  OTEL_SERVICE_NAME=phr-sync
  OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
  OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318
  OTEL_TRACES_EXPORTER=otlp / OTEL_METRICS_EXPORTER=otlp   ("none" turns one off)
  OTEL_SDK_DISABLED=true                                    (everything off)

- **Traces**: a span per pass, per source and per step (export, transform, each
  import chunk, events), and a client span for every httpx call to YourPHR and
  Health Assistant. Spans carry counts, ids and statuses only - never record
  content (bodies are not captured; URLs carry ids, no values).
- **Metrics**: every series of :class:`phr_sync.metrics.Metrics`, as observable
  instruments read at each export. A counter ``phr_sync_x_total`` is exported as
  ``phr_sync_x`` (a monotonic sum), which a Prometheus-compatible backend (the
  collector's prometheusremotewrite, Prometheus' OTLP receiver) turns back into
  ``phr_sync_x_total``. No unit is set: unit "1" would gain a ``_ratio`` suffix.
- **Logs** stay on stdout; every line ends with ``trace_id=<hex>`` while a span is
  active, so a log backend can link it to the trace (Grafana: Loki -> Tempo).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

from phr_sync import __version__ as VERSION
from phr_sync.metrics import KINDS, Metrics

tracer = trace.get_tracer("phr_sync", VERSION)
log = logging.getLogger("phr_sync")

_providers: list[Any] = []


def _enabled(signal: str) -> bool:
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        return False
    if not (
        os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        or os.environ.get(f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT")
    ):
        return False
    return os.environ.get(f"OTEL_{signal.upper()}_EXPORTER", "otlp").lower() != "none"


def setup(metrics: Metrics) -> None:
    """Start the providers the environment asks for. Safe to call without any."""
    from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource

    resource = Resource.create(
        {
            SERVICE_NAME: os.environ.get("OTEL_SERVICE_NAME", "phr-sync"),
            SERVICE_VERSION: VERSION,
        }
    )
    if _enabled("traces"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=resource)
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)
        HTTPXClientInstrumentor().instrument(tracer_provider=provider)
        _providers.append(provider)
    if _enabled("metrics"):
        from opentelemetry import metrics as otel_metrics
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        interval = int(os.environ.get("OTEL_METRIC_EXPORT_INTERVAL", "30000"))
        reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(), export_interval_millis=interval
        )
        provider = MeterProvider(resource=resource, metric_readers=[reader])
        otel_metrics.set_meter_provider(provider)
        register(provider.get_meter("phr_sync", VERSION), metrics)
        _providers.append(provider)
    logging.getLogger().handlers and _stamp_logs()
    log.info(
        "telemetry: traces %s, metrics %s",
        "on" if _enabled("traces") else "off",
        "on" if _enabled("metrics") else "off",
    )


def register(meter: Any, metrics: Metrics) -> None:
    """One observable instrument per known series, read from ``metrics``."""
    from opentelemetry.metrics import CallbackOptions, Observation

    for name, (kind, text) in KINDS.items():

        def callback(_options: CallbackOptions, name: str = name) -> Iterator[Observation]:
            for labels, value in metrics.series(name):
                yield Observation(value, dict(labels))

        if kind == "counter":
            meter.create_observable_counter(
                name.removesuffix("_total"), callbacks=[callback], description=text
            )
        else:
            meter.create_observable_gauge(name, callbacks=[callback], description=text)


def shutdown() -> None:
    """Flush and stop (a `once` run exits right after its pass)."""
    for provider in _providers:
        try:
            provider.force_flush()
            provider.shutdown()
        except Exception:
            log.warning("telemetry: flush failed", exc_info=True)


class _TraceStamp(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        ctx = trace.get_current_span().get_span_context()
        record.trace = f" trace_id={ctx.trace_id:032x}" if ctx.is_valid else ""
        return True


def _stamp_logs() -> None:
    for handler in logging.getLogger().handlers:
        handler.addFilter(_TraceStamp())
        fmt = handler.formatter._fmt if handler.formatter else "%(message)s"
        if "%(trace)s" not in (fmt or ""):
            handler.setFormatter(logging.Formatter((fmt or "%(message)s") + "%(trace)s"))


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Span]:
    """A span that records an exception and marks itself failed when one escapes."""
    with tracer.start_as_current_span(
        name, attributes={k: v for k, v in attributes.items() if v is not None}
    ) as current:
        try:
            yield current
        except Exception as exc:
            current.record_exception(exc)
            current.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise


def fail(current: Span, reason: str) -> None:
    """Mark ``current`` failed without an exception (a step that returned False)."""
    current.set_status(Status(StatusCode.ERROR, reason))
