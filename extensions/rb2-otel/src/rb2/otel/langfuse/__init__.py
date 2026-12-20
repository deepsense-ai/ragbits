"""Langfuse backend wiring for the ragbits OTel exporter.

Langfuse ingests plain OTLP/HTTP at ``{host}/api/public/otel`` with HTTP Basic auth over the
project's public/secret key pair. This submodule only computes that endpoint + auth header and
hands them to the backend-agnostic :func:`rb2.otel.setup_otel` — nothing Langfuse-specific
leaks into the core, so the backend stays swappable.
"""

from __future__ import annotations

import base64
import os

from opentelemetry.sdk.trace import TracerProvider
from rb2.ext.config import load_env
from rb2.otel import setup_otel

__all__ = ["langfuse_configured", "langfuse_host", "langfuse_otlp_target", "setup_langfuse"]


def langfuse_host() -> str:
    load_env()
    return os.getenv("LANGFUSE_HOST", "http://localhost:3000").rstrip("/")


def _keys() -> tuple[str, str]:
    load_env()
    return os.getenv("LANGFUSE_PUBLIC_KEY", ""), os.getenv("LANGFUSE_SECRET_KEY", "")


def langfuse_configured() -> bool:
    """Whether a Langfuse key pair is present in the environment."""
    public_key, secret_key = _keys()
    return bool(public_key and secret_key)


def langfuse_otlp_target() -> tuple[str, dict[str, str]]:
    """The OTLP base endpoint and Basic-auth header for the configured Langfuse project.

    ``setup_otel`` appends ``/v1/traces`` to the returned base, matching Langfuse's OTLP route.
    """
    public_key, secret_key = _keys()
    token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
    endpoint = f"{langfuse_host()}/api/public/otel"
    return endpoint, {"Authorization": f"Basic {token}"}


def setup_langfuse() -> TracerProvider:
    """Install the global tracer provider pointed at Langfuse. Idempotent."""
    endpoint, headers = langfuse_otlp_target()
    return setup_otel(endpoint=endpoint, headers=headers)
