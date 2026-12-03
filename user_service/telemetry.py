import json
import logging
import os
from datetime import UTC, datetime

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.instrumentation.grpc import (
    GrpcInstrumentorClient,
    GrpcInstrumentorServer,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_INITIALIZED_SERVICES: set[str] = set()
_GRPC_SERVER_INSTRUMENTED = False
_GRPC_CLIENT_INSTRUMENTED = False


class OTelTraceContextFilter(logging.Filter):
    """Додає trace_id та span_id з поточного OpenTelemetry span у записи логів."""

    def filter(self, record: logging.LogRecord) -> bool:
        span = trace.get_current_span()
        span_context = span.get_span_context() if span is not None else None

        if span_context is not None and span_context.is_valid:
            record.trace_id = f"{span_context.trace_id:032x}"
            record.span_id = f"{span_context.span_id:016x}"
        else:
            record.trace_id = "0"
            record.span_id = "0"

        return True


class JsonLogFormatter(logging.Formatter):
    """Форматує логи у JSON з прив'язкою до trace_id та span_id."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "service": getattr(record, "service_name", record.name),
            "logger": record.name,
            "message": record.getMessage(),
            "trace_id": getattr(record, "trace_id", "0"),
            "span_id": getattr(record, "span_id", "0"),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_json_logging(
    service_name: str, level: int = logging.INFO
) -> logging.Logger:
    """Налаштовує кореляційне JSON-логування для сервісу."""
    logger = logging.getLogger(service_name)
    logger.setLevel(level)
    logger.propagate = False

    if not any(isinstance(f, OTelTraceContextFilter) for f in logger.filters):
        logger.addFilter(OTelTraceContextFilter())

    if not any(getattr(h, "_otel_json_handler", False) for h in logger.handlers):
        handler = logging.StreamHandler()
        handler.setLevel(level)
        handler.setFormatter(JsonLogFormatter())
        handler._otel_json_handler = True  # type: ignore[attr-defined]
        logger.addHandler(handler)

    return logger


def init_telemetry(
    service_name: str,
    flask_app=None,
    *,
    instrument_grpc_client: bool = False,
    instrument_grpc_server: bool = False,
) -> tuple[trace.Tracer, metrics.Meter, logging.Logger]:
    """Ініціалізує OTel Tracing, Metrics, інструментацію Flask/gRPC та JSON-логи."""
    global _GRPC_CLIENT_INSTRUMENTED, _GRPC_SERVER_INSTRUMENTED

    if service_name not in _INITIALIZED_SERVICES:
        endpoint = os.getenv(
            "OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4317"
        )
        resource = Resource.create({"service.name": service_name})

        tracer_provider = TracerProvider(resource=resource)
        trace_exporter = OTLPSpanExporter(endpoint=endpoint, insecure=True)
        tracer_provider.add_span_processor(BatchSpanProcessor(trace_exporter))
        trace.set_tracer_provider(tracer_provider)

        metric_reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=endpoint, insecure=True),
            export_interval_millis=5000,
        )
        meter_provider = MeterProvider(
            resource=resource, metric_readers=[metric_reader]
        )
        metrics.set_meter_provider(meter_provider)
        _INITIALIZED_SERVICES.add(service_name)

    if flask_app is not None and not getattr(flask_app, "_otel_instrumented", False):
        FlaskInstrumentor().instrument_app(flask_app)
        flask_app._otel_instrumented = True

    if instrument_grpc_client and not _GRPC_CLIENT_INSTRUMENTED:
        GrpcInstrumentorClient().instrument()
        _GRPC_CLIENT_INSTRUMENTED = True

    if instrument_grpc_server and not _GRPC_SERVER_INSTRUMENTED:
        GrpcInstrumentorServer().instrument()
        _GRPC_SERVER_INSTRUMENTED = True

    logger = configure_json_logging(service_name)
    tracer = trace.get_tracer(service_name)
    meter = metrics.get_meter(service_name)
    return tracer, meter, logger
