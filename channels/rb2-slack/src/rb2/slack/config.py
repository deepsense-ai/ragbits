"""What the Slack channel is configured with — passed in by the main file, never read from the
environment (ADR 0168, ADR 0175).

Two things are configured, by two calls. The **channel** — signing secret, bot token, workspace —
is what receives and answers messages: :func:`rb2.slack.slack` takes them and builds
:class:`SlackSettings`. The **account link** — the OAuth client Slack issued for its OpenID sign-in —
is what lets a signed-in person prove which Slack user they are: ``declare_connection`` takes it
(``account_link.py``). A main file that keeps its secrets in the environment reads them there and
passes them on; the library reads none of them.

Slack delivery URLs default to ``BASE_URL``. An explicit ``public_url`` may name a tunnel for
webhooks and the account-link callback while browser sign-in stays local (ADR 0206). Neither
address comes from request headers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from rb2.config import base_url

from .tokens import TokenProvider, as_provider

#: Slack takes at most 12,000 characters of Markdown in one streamed chunk or ``markdown`` block.
MAX_LONG_ANSWER_CHARS = 12_000
MIN_LONG_ANSWER_CHARS = 1_000
DEFAULT_LONG_ANSWER_CHARS = MAX_LONG_ANSWER_CHARS


@dataclass(frozen=True)
class SlackSettings:
    """The channel's configuration: what verifies an inbound request, what answers it, and which
    single workspace is trusted. ``agent`` names the registered agent a Slack conversation is pinned
    to (``forwardedProps.agent``); ``None`` takes the server's default.

    ``required_scope`` is not configured here: it is the account link's connection scope
    (``connections:slack`` when the link is declared ``restricted``, ADR 0143), which the channel
    reads off the connection catalog when it mounts, so the gate in front of linking and the gate in
    front of every message are one administrator decision.

    Every configured value is required and refused at construction when empty — a webhook that can
    verify a signature and then fail to answer (or the reverse) is a half-finished deployment, and
    the boot is the place to say so.
    """

    signing_secret: str
    #: A ``xoxb-…`` string, or a :class:`~rb2.slack.tokens.TokenProvider` asked on every call —
    #: :class:`~rb2.slack.tokens.RotatingBotToken` for an app with token rotation (ADR 0178).
    bot_token: str | TokenProvider
    team_id: str
    agent: str | None = None
    #: Over this many characters an answer is posted as a lead plus the whole as a ``.md`` file in
    #: the thread (ADR 0178). At most 12,000 — what one streamed or ``markdown`` block carries.
    long_answer_chars: int = DEFAULT_LONG_ANSWER_CHARS
    #: Whether an answer in a shared channel is followed by a delete button, for the asker only.
    offer_delete: bool = True
    #: How long a button that stands for state (Confirm / Cancel, Remember / No thanks) stays valid.
    pending_ttl_s: float = 900.0
    #: The one tenant this workspace's shared places are bound to (ADR 0197) — the organisation the
    #: workspace *is*, in the tenant vocabulary the project's sign-in uses (a Workspace domain, an
    #: OIDC issuer's membership). Every enabled channel or group DM gets its own account in it; none
    #: gets a tenant of its own. ``None`` keeps the channel to 1:1 DMs: no place can be enabled.
    tenant: str | None = None
    #: The project role a newly enabled place starts with (ADR 0197) — a name from this project's
    #: own role vocabulary, mapped to scopes by the project like anyone's, never a builtin with
    #: privileges of its own. ``None`` starts a place with no role; an administrator assigns one.
    place_role: str | None = None
    #: Whether the first message addressed to the bot in a public or private channel that is no place
    #: yet creates it, with ``place_role`` alone, and is answered as it (ADR 0207). Off by default;
    #: needs ``tenant`` and ``place_role``. Never a group DM, never a place that already has a row
    #: (enabled, disabled or removed), and switching it off changes no place it made.
    auto_enable_channels: bool = False
    #: Whether a place's answer offers its asker *Ask privately, as you* — the question taken to their
    #: own DM, run as them, with an exact text they may share back (ADR 0214). Off by default.
    private_follow_ups: bool = False
    required_scope: str | None = field(default=None, compare=False)
    #: Whether files a person attaches are read into the turn — not configured here either: it is
    #: the application's upload policy (``RagbitsApp.set_uploads``), read when the app is built.
    uploads: bool = field(default=False, compare=False)
    #: What every Slack call takes its token from — ``bot_token``, as a provider.
    tokens: TokenProvider = field(init=False, compare=False, repr=False)
    #: Optional public route to this server's Slack webhooks and connection callback.
    public_url: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "public_url", validate_public_url(self.public_url))
        missing = [
            name
            for name in ("signing_secret", "bot_token", "team_id")
            if not (
                _present(getattr(self, name)) or (name == "bot_token" and isinstance(self.bot_token, TokenProvider))
            )
        ]
        if missing:
            raise ValueError(
                "the Slack channel needs " + ", ".join(missing) + " — pass them to rb2.slack.slack(...); "
                "a main file that keeps them in the environment reads them there"
            )
        if self.agent is not None and not _present(self.agent):
            raise ValueError("agent= must name a registered agent, or be None for the server's default")
        if (
            not isinstance(self.long_answer_chars, int)
            or isinstance(self.long_answer_chars, bool)
            or not MIN_LONG_ANSWER_CHARS <= self.long_answer_chars <= MAX_LONG_ANSWER_CHARS
        ):
            raise ValueError(
                f"long_answer_chars must be an integer from {MIN_LONG_ANSWER_CHARS} to {MAX_LONG_ANSWER_CHARS}, "
                f"got {self.long_answer_chars!r}"
            )
        if not isinstance(self.pending_ttl_s, (int, float)) or self.pending_ttl_s < 0:
            raise ValueError(f"pending_ttl_s must be a non-negative number of seconds, got {self.pending_ttl_s!r}")
        for name in ("tenant", "place_role"):
            value = getattr(self, name)
            if value is not None and (not _present(value) or value != value.strip()):
                raise ValueError(f"{name}= must be a non-blank name without surrounding spaces, or None")
        if not isinstance(self.private_follow_ups, bool):
            raise ValueError("private_follow_ups= must be True or False")
        if not isinstance(self.auto_enable_channels, bool):
            raise ValueError("auto_enable_channels= must be True or False")
        if self.auto_enable_channels and (self.tenant is None or self.place_role is None):
            raise ValueError(
                "auto_enable_channels=True needs tenant= (the organisation a new place belongs to) and "
                "place_role= (the one role it starts with) — pass both to slack(...)"
            )
        object.__setattr__(self, "tokens", as_provider(self.bot_token))


def _present(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def project_url() -> str:
    """Where a person signs in to this project — what the bot tells someone it does not know."""
    return base_url().rstrip("/") + "/"


def validate_public_url(value: str | None) -> str | None:
    """An explicitly supplied Slack URL must be an absolute HTTPS base, optionally with a path."""
    if value is None:
        return None
    parsed = urlsplit(value)
    if (
        value != value.strip()
        or any(char.isspace() for char in value)
        or "\\" in value
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or "?" in value
        or "#" in value
    ):
        raise ValueError("public_url must be an absolute HTTPS URL without credentials, query or fragment")
    # Accessing port also rejects malformed ports instead of advertising an unusable URL.
    _ = parsed.port
    return value.rstrip("/")


def connections_callback_url(public_url: str | None = None) -> str:
    """The redirect URI the Slack app must allow: the connections extension's shared callback."""
    return (public_url or base_url()).rstrip("/") + "/api/connections/callback"
