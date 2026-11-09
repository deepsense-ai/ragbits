"""The server's environment configuration, as an extension reads it (ADR 0255)."""

from __future__ import annotations

from rb2.config import (
    allowed_origins,
    base_url,
    base_url_is_insecure,
    base_url_is_local,
    configured,
    cookie_path,
    cookies_secure,
    default_tenant,
    default_user,
    load_env,
    pydantic_ai_model,
    validate_return_to,
)
from rb2.core.config import (
    hourly_cap,
    max_request_bytes,
    pending_share_ttl_days,
    share_actions_per_hour,
    share_lookups_per_hour,
    turns_per_hour,
)
from rb2.history.config import (
    annotations_classify_timeout_s,
    annotations_refresh_interval_s,
    launcher_target,
)

__all__ = [
    "allowed_origins",
    "annotations_classify_timeout_s",
    "annotations_refresh_interval_s",
    "base_url",
    "base_url_is_insecure",
    "base_url_is_local",
    "configured",
    "cookie_path",
    "cookies_secure",
    "default_tenant",
    "default_user",
    "hourly_cap",
    "launcher_target",
    "load_env",
    "max_request_bytes",
    "pydantic_ai_model",
    "pending_share_ttl_days",
    "share_actions_per_hour",
    "share_lookups_per_hour",
    "turns_per_hour",
    "validate_return_to",
]
