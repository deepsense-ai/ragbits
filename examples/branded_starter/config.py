"""Acme Helpdesk's app config: every value this project reads, in one class, each with its default.

The scaffold's config.py with Acme's values: its welcome copy and starters. Nothing else changed.

The defaults live here, in code, not in .env. A field reads the environment only when it names a
variable with `rb2.Env(...)`: that is how one deployment overrides a value, and the only way a
secret gets in. A field marked `rb2.Editable()` can also be changed from the console's App config
page while the project runs; the console's value wins until someone resets it there.

Values are grouped: `config.limits.turns_per_hour` reads the Limits group's field, and the console
lists each group under its own heading. A group is a `rb2.ConfigGroup` class, declared before
`Config` and added to it as an annotated field with no default.

Read a value where you need it (`config.house_style`) and a console edit reaches the next request.
A value handed to something built once at boot (the web channel's welcome copy, an extension's
factory in extensions/) keeps the one it was given until a restart, so those fields are not
editable. Every value is validated against its annotation: a bad default fails on import, a bad
environment value when the server starts, and a bad console value is refused by the console.
"""

from __future__ import annotations

from typing import Annotated

import rb2
from dotenv import load_dotenv
from pydantic import Field

load_dotenv()  # this project's .env, on a bare `uv run server.py` too (the launcher hands it down itself)


class Welcome(rb2.ConfigGroup):
    """The landing page: what a visitor sees before the first message. Read at boot by the web channel."""

    title: str = "How can we help?"
    """The title above the first message."""

    message: str = "Ask about your Acme account, orders or products."
    """The text under the title."""

    conversation_starters: list[str] = [
        "How do I reset my password?",
        "Where is my order?",
        "What does the Pro plan include?",
    ]
    """The clickable prompt chips under the message."""


class Limits(rb2.ConfigGroup):
    """How much one user may do. Each field is bound to the RAGBITS_* variable ragbits reads for it."""

    turns_per_hour: Annotated[int, Field(ge=0), rb2.Env("RAGBITS_TURNS_PER_HOUR"), rb2.Editable()] = 120
    """Chat turns one user may start per hour; 0 lifts the cap. Each turn is a model call you pay for."""

    share_actions_per_hour: Annotated[int, Field(ge=0), rb2.Env("RAGBITS_SHARE_ACTIONS_PER_HOUR"), rb2.Editable()] = (
        60
    )
    """Invites and share links one user may make per hour; 0 lifts the cap."""

    share_lookups_per_hour: Annotated[int, Field(ge=0), rb2.Env("RAGBITS_SHARE_LOOKUPS_PER_HOUR"), rb2.Editable()] = (
        600
    )
    """Shared links one user may open per hour; 0 lifts the cap."""

    pending_share_ttl_days: Annotated[int, Field(ge=1), rb2.Env("RAGBITS_PENDING_SHARE_TTL_DAYS")] = 30
    """Days a share addressed to someone without an account waits for them to sign in."""


class Server(rb2.ConfigGroup):
    """How the server runs. The launcher hands some of these down; the rest are ragbits's own settings."""

    frontend_dist: Annotated[str | None, rb2.Env("RAGBITS_FRONTEND_DIST")] = None
    """The built chat UI. The launcher hands it down; unset, the server runs headless."""

    max_request_bytes: Annotated[int, Field(ge=1), rb2.Env("RAGBITS_MAX_REQUEST_BYTES")] = 40 * 1024 * 1024
    """The largest chat request the server reads, attachments included."""

    sse_heartbeat_s: Annotated[float, Field(ge=0), rb2.Env("RAGBITS_SSE_HEARTBEAT_S")] = 5.0
    """Seconds of stream silence before a keep-alive, so a proxy does not close a slow answer; 0 is off."""


class Secrets(rb2.ConfigGroup):
    """Set in .env or the deployment's environment, never in code. The SDKs read these variables
    themselves; declaring them here lets the console show whether each is set, and never what it is."""

    openai_api_key: Annotated[str | None, rb2.Env("OPENAI_API_KEY"), rb2.Secret()] = None
    """The OpenAI API key."""

    anthropic_api_key: Annotated[str | None, rb2.Env("ANTHROPIC_API_KEY"), rb2.Secret()] = None
    """The Anthropic API key."""


class Config(rb2.AppConfig):
    model: Annotated[str, rb2.Env("PYDANTIC_AI_MODEL")] = "openai:gpt-4o-mini"
    """The model Pydantic AI runs on.

    Read at boot: change it here, or set PYDANTIC_AI_MODEL, and restart.
    """

    house_style: Annotated[str, rb2.Editable()] = ""
    """Added to the agent's instructions: tone, language, what to avoid.

    Read on every turn: a console edit reaches the next answer.
    """

    welcome: Welcome
    limits: Limits
    server: Server
    secrets: Secrets


config = Config()
