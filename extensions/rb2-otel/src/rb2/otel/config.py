"""OTel configuration — opt-in, resolved from env (reuses ``history.config.load_env``)."""

from __future__ import annotations

import os

from rb2.history.config import load_env


def otel_enabled() -> bool:
    """Master switch. Off unless ``OTEL_ENABLED`` is a truthy value (``1/true/yes/on``)."""
    load_env()
    return os.getenv("OTEL_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def otlp_endpoint() -> str:
    """OTLP/HTTP traces endpoint. Defaults to a local collector's standard port."""
    load_env()
    return os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318").rstrip("/")


def service_name() -> str:
    load_env()
    return os.getenv("OTEL_SERVICE_NAME", "ragbits-serve")
