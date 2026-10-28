"""What the Slack channel is configured with — passed in by the main file, never read from the
environment (ADR 0168, ADR 0175).

Two things are configured, by two calls. The **channel** — signing secret, bot token, workspace —
is what receives and answers messages: :func:`rb2.slack.slack` takes them and builds
:class:`SlackSettings`. The **account link** — the OAuth client Slack issued for its OpenID sign-in —
is what lets a signed-in person prove which Slack user they are: ``declare_connection`` takes it
(``account_link.py``). A main file that keeps its secrets in the environment reads them there and
passes them on; the library reads none of them.

Every URL a Slack app has to be told comes from ``BASE_URL``: the launcher exports it with the
agent's own path (``https://ragbits.example.com/travel/``, ``contract/agent-image/v1.md``), and an
agent must derive every callback from it and nothing else — never from a forwarded-prefix header.
``BASE_URL`` is the server's public origin, not a channel setting (ADR 0168), so it stays read here.
"""

from __future__ import annotations

from dataclasses import dataclass, field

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
    required_scope: str | None = field(default=None, compare=False)
    #: Whether files a person attaches are read into the turn — not configured here either: it is
    #: the application's upload policy (``RagbitsApp.set_uploads``), read when the app is built.
    uploads: bool = field(default=False, compare=False)
    #: What every Slack call takes its token from — ``bot_token``, as a provider.
    tokens: TokenProvider = field(init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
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
        object.__setattr__(self, "tokens", as_provider(self.bot_token))


def _present(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def project_url() -> str:
    """Where a person signs in to this project — what the bot tells someone it does not know."""
    return base_url().rstrip("/") + "/"


def connections_callback_url() -> str:
    """The redirect URI the Slack app must allow: the connections extension's shared callback."""
    return base_url().rstrip("/") + "/api/connections/callback"
