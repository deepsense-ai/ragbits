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

import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from rb2.ext.config import base_url

from .chunks import TASK_DISPLAY_MODES, TaskDisplayMode
from .tokens import TokenProvider, as_provider

#: Slack takes at most 12,000 characters of Markdown in one streamed chunk or ``markdown`` block.
MAX_LONG_ANSWER_CHARS = 12_000
MIN_LONG_ANSWER_CHARS = 1_000
DEFAULT_LONG_ANSWER_CHARS = MAX_LONG_ANSWER_CHARS


#: A service account's name: short, and what an operator would type.
SERVICE_ACCOUNT_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class NewLocation:
    """What a ``default_service_account`` factory knows about the location it chooses for. ``channel_type``
    is Slack's (``channel``, ``group``, ``mpim``) and ``name`` its name, when known."""

    team_id: str
    channel_id: str
    channel_type: str | None = None
    name: str | None = None


DefaultServiceAccount = str | Callable[[NewLocation], str | Awaitable[str]]


#: The default cap on a Slack webhook's body (:attr:`SlackSettings.max_body_bytes`).
DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024
#: The default cap on the channel's work running at once (:attr:`SlackSettings.max_concurrent_work`).
DEFAULT_MAX_CONCURRENT_WORK = 64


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
    the boot is the location to say so.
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
    #: The largest request body the webhooks read before checking Slack's signature. Slack's own
    #: payloads are kilobytes (a modal or a message with 50 blocks stays well under 1 MiB); the cap
    #: keeps an unsigned caller from making the server buffer the application-wide request limit.
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    #: How much of the channel's work — turns, clicks, listeners — runs at once; more waits its turn.
    #: Every webhook is acknowledged at once and its work runs after, so this is what keeps a burst
    #: of signed requests from starting unbounded work together.
    max_concurrent_work: int = DEFAULT_MAX_CONCURRENT_WORK
    #: The one tenant this workspace's shared locations are bound to (ADR 0197) — the organisation the
    #: workspace *is*, in the tenant vocabulary the project's sign-in uses (a Workspace domain, an
    #: OIDC issuer's membership). Every service account of the workspace's locations lives in it; none
    #: gets a tenant of its own. ``None`` keeps the channel to 1:1 DMs: no location can be enabled.
    tenant: str | None = None
    #: The project role a newly created service account starts with (ADR 0220) — a name from this
    #: project's own role vocabulary, mapped to scopes by the project like anyone's, never a builtin
    #: with privileges of its own. ``None`` starts it with no role; an administrator assigns one.
    service_account_role: str | None = None
    #: The service account a location is assigned to when nobody names one (ADR 0220): an operator
    #: enabling it without a choice, and every location the automatic policy creates. A name, or a
    #: factory answering one for each :class:`NewLocation`, sync or async. Locations on one account
    #: share its memory, conversations and connections, so a factory answering per channel keeps them
    #: apart.
    default_service_account: DefaultServiceAccount = "slack"
    #: Whether the first message addressed to the bot in a public or private channel that is no location
    #: yet creates it, with ``service_account_role`` alone, and is answered as it (ADR 0207). Off by default;
    #: needs ``tenant`` and ``service_account_role``. Never a group DM, never a location that already has a row
    #: (enabled, disabled or removed), and switching it off changes no location it made.
    auto_enable_channels: bool = False
    #: The same for a group DM the bot was added to: its first message addressed to the bot creates it as
    #: a location on ``default_service_account``. Off by default, and independent of ``auto_enable_channels``.
    auto_enable_group_dms: bool = False
    #: Whether a location's answer that needed the asker's own access offers them *Allow with review* —
    #: the question run as them, its answer shown to them alone in the thread to share or keep (ADR 0214,
    #: ADR 0227). Off by default.
    private_follow_ups: bool = False
    #: How a reply shows the agent's steps (``chat.startStream``): ``timeline``, a card per step between
    #: the text (Slack's default), or ``plan``, every step in one plan block above the answer.
    task_display_mode: TaskDisplayMode = "timeline"
    required_scope: str | None = field(default=None, compare=False)
    #: Whether files a person attaches are read into the turn — not configured here either: it is
    #: the application's upload policy (``RagbitsApp.set_uploads``), read when the app is built.
    uploads: bool = field(default=False, compare=False)
    #: What every Slack call takes its token from — ``bot_token``, as a provider.
    tokens: TokenProvider = field(init=False, compare=False, repr=False)
    #: Optional public route to this server's Slack webhooks (ADR 0206).
    public_url: str | None = None
    #: Whether the account-link callback is on ``public_url`` too. Off by default: the callback is a
    #: browser redirect, so it stays on ``BASE_URL`` and nothing but the two webhooks need be public.
    #: On for a tunnel in development, where ``BASE_URL`` is plain HTTP and Slack redirects to HTTPS only.
    callback_on_public_url: bool = False

    def callback_url(self) -> str:
        """The account-link callback Slack's consent screen returns the browser to."""
        return connections_callback_url(self.public_url if self.callback_on_public_url else None)

    @property
    def creates_locations(self) -> bool:
        """Whether a first message may create its location (ADR 0207) — in a channel, a group DM, or both."""
        return self.auto_enable_channels or self.auto_enable_group_dms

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
        if self.max_body_bytes < 1:
            raise ValueError("max_body_bytes must be a positive number of bytes")
        if self.max_concurrent_work < 1:
            raise ValueError("max_concurrent_work must be at least 1")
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
        if not callable(self.default_service_account) and not SERVICE_ACCOUNT_NAME.fullmatch(
            str(self.default_service_account)
        ):
            raise ValueError(f"default_service_account= is not a service account name: {SERVICE_ACCOUNT_NAME.pattern}")
        for name in ("tenant", "service_account_role"):
            value = getattr(self, name)
            if value is not None and (not _present(value) or value != value.strip()):
                raise ValueError(f"{name}= must be a non-blank name without surrounding spaces, or None")
        if self.task_display_mode not in TASK_DISPLAY_MODES:
            raise ValueError(f"task_display_mode= must be one of {TASK_DISPLAY_MODES}")
        if not isinstance(self.private_follow_ups, bool):
            raise ValueError("private_follow_ups= must be True or False")
        for name in ("auto_enable_channels", "auto_enable_group_dms"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name}= must be True or False")
            if getattr(self, name) and (self.tenant is None or self.service_account_role is None):
                raise ValueError(
                    f"{name}=True needs tenant= (the organisation a new location belongs to) and "
                    "service_account_role= (the one role its service account starts with) — pass both to slack(...)"
                )
        object.__setattr__(self, "tokens", as_provider(self.bot_token))


def _present(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def project_url() -> str:
    """Where a person signs in to this project — what the bot tells someone it does not know."""
    return base_url().rstrip("/") + "/"


#: The query that opens the web app's connections panel on arrival.
CONNECTIONS_QUERY = "?open=connections"


def connect_url() -> str:
    """The project's web app with its connections panel open — where a person connects Slack."""
    return project_url() + CONNECTIONS_QUERY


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


async def default_service_account_for(settings: SlackSettings, location: NewLocation) -> str:
    """The account a location goes to when nobody names one. ``ValueError`` when a factory answers
    something that is not a service account name; a caller refuses the location then, and whatever the
    factory itself raises, so a misbehaving factory enables nothing."""
    chosen = settings.default_service_account
    if callable(chosen):
        answered = chosen(location)
        chosen = await answered if inspect.isawaitable(answered) else answered
    if not isinstance(chosen, str) or not SERVICE_ACCOUNT_NAME.fullmatch(chosen):
        raise ValueError(f"default_service_account answered {chosen!r}, which is not a service account name")
    return chosen
