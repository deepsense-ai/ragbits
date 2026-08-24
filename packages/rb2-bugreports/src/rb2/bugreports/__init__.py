"""User-filed bug reports for the ragbits serving layer — a serve extension.

A complaint the user deliberately filed. Low volume, append-only, carries a triage lifecycle, and
may exist with no conversation at all ("the widget never loads") — a deliberately different record
from a message rating (see ``rb2-feedback``).

Everything a client sends crosses a trust boundary here, so this module owns the whole boundary:

- ``extra="forbid"`` on the request body — a client cannot smuggle a ``tenant_id``/``user_id``
  past the endpoint (identity comes from the ``Principal``, never the payload).
- ``Diagnostics`` is an ALLOWLIST (``extra="ignore"``): unknown client keys are dropped rather
  than persisted, every field is length-capped, and ``url`` is stripped to scheme+host+path —
  query strings routinely carry session tokens, and a bug report is read by a human later.
- ``kind`` is a ``Literal`` here rather than a storage-level constraint, so widening the set
  stays a code change.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Literal, get_args
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from rb2.core.extension import Extension
from rb2.history.config import load_env
from rb2.web.surface import WebSurface

from .store import EXTENSION_ID, SCHEMA, BugReportStore, BugReportThrottled, erase_conversation

logger = logging.getLogger(__name__)

#: A header report is one of two kinds: a bug, or a feature idea. Content complaints about a
#: specific reply belong on the message thumbs-down, not here. Widen the set here, not in storage.
BugKind = Literal["bug", "feedback"]

DESCRIPTION_MAX_CHARS = 10_000
_ID_MAX_CHARS = 200

#: Bug reports are append-only and user-triggered, so an authenticated client can spam the table.
#: The guard is a count over the last hour (database-backed, so it survives restarts — a bare
#: in-memory counter would not) rather than a rate-limiter dependency this project does not have.
DEFAULT_BUG_REPORTS_PER_HOUR = 20


def bug_reports_per_hour() -> int:
    """How many reports one user may file per hour before the endpoint 429s (0 disables the guard)."""
    load_env()
    raw = os.getenv("RAGBITS_BUG_REPORTS_PER_HOUR")
    if raw is None:
        return DEFAULT_BUG_REPORTS_PER_HOUR
    try:
        return max(0, int(raw))
    except ValueError:
        # Loud fallback: an operator setting e.g. "off" to disable the guard would otherwise get
        # the default limit silently and find out from users hitting 429s. (0 disables it.)
        logger.warning(
            "ignoring malformed RAGBITS_BUG_REPORTS_PER_HOUR=%r; using the default %d",
            raw,
            DEFAULT_BUG_REPORTS_PER_HOUR,
        )
        return DEFAULT_BUG_REPORTS_PER_HOUR


class Diagnostics(BaseModel):
    """Client context that makes a report actionable. Allowlist: unknown keys are dropped."""

    model_config = ConfigDict(extra="ignore")

    run_id: str | None = Field(default=None, max_length=_ID_MAX_CHARS)
    user_agent: str | None = Field(default=None, max_length=500)
    url: str | None = Field(default=None, max_length=2_000)
    viewport: str | None = Field(default=None, max_length=50)

    @field_validator("url")
    @classmethod
    def _strip_url_secrets(cls, value: str | None) -> str | None:
        """Keep scheme+host+path; drop query, fragment, and any ``user:password@`` userinfo (all
        three carry credentials, and a bug report is read by a human later)."""
        if not value:
            return None
        parts = urlsplit(value)
        host = parts.netloc.rpartition("@")[-1]
        return urlunsplit((parts.scheme, host, parts.path, "", "")) or None


class BugReportRequest(BaseModel):
    """A bug or feature idea the user filed from the header. ``conversation_id`` is optional: the
    app itself might be what's broken, with no conversation in play. ``kind`` forks bug vs.
    feedback."""

    model_config = ConfigDict(extra="forbid")

    kind: BugKind = "bug"
    description: str = Field(min_length=1, max_length=DESCRIPTION_MAX_CHARS)
    conversation_id: str | None = Field(default=None, max_length=_ID_MAX_CHARS)
    include_conversation: bool = False
    diagnostics: Diagnostics | None = None

    @field_validator("description")
    @classmethod
    def _require_real_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("description must not be blank")
        return stripped

    @model_validator(mode="after")
    def _no_conversation_no_consent(self) -> BugReportRequest:
        """Without a conversation there is nothing to share. Silently coercing (rather than
        422-ing) keeps a stale checkbox in the modal from failing an otherwise good report — the
        field is meaningless here, not contradictory."""
        if self.conversation_id is None:
            return self.model_copy(update={"include_conversation": False})
        return self


def _config() -> dict:
    return {"enabled": True, "kinds": list(get_args(BugKind))}


def extension() -> Extension:
    from .router import router

    return Extension(
        id=EXTENSION_ID,
        schema=SCHEMA,
        on_erase=erase_conversation,
        routers=[router],
        surfaces={"web": WebSurface(ui_dir=Path(__file__).parent / "ui")},
        config=_config,
    )


__all__ = [
    "BugKind",
    "BugReportRequest",
    "BugReportStore",
    "BugReportThrottled",
    "Diagnostics",
    "bug_reports_per_hour",
    "extension",
]
