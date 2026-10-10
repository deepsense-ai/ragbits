"""The environment this distribution reads: which Google client this server is, and the groups service."""

from __future__ import annotations

import os

from rb2.adapters.pydantic import build_context, build_tools


def google_client_id() -> str | None:
    load_env()
    return configured(os.getenv("GOOGLE_CLIENT_ID"))


def google_client_secret() -> str | None:
    load_env()
    return configured(os.getenv("GOOGLE_CLIENT_SECRET"))


def ggg_url() -> str | None:
    """Google Groups resolution service base URL (optional — group membership stays empty without it)."""
    load_env()
    return os.getenv("GGG_URL") or None


def ggg_token() -> str | None:
    load_env()
    return os.getenv("GGG_TOKEN") or None
