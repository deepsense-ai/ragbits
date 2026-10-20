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
    bot_token: str
    team_id: str
    agent: str | None = None
    required_scope: str | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        missing = [name for name in ("signing_secret", "bot_token", "team_id") if not _present(getattr(self, name))]
        if missing:
            raise ValueError(
                "the Slack channel needs " + ", ".join(missing) + " — pass them to rb2.slack.slack(...); "
                "a main file that keeps them in the environment reads them there"
            )
        if self.agent is not None and not _present(self.agent):
            raise ValueError("agent= must name a registered agent, or be None for the server's default")


def _present(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def project_url() -> str:
    """Where a person signs in to this project — what the bot tells someone it does not know."""
    return base_url().rstrip("/") + "/"


def connections_callback_url() -> str:
    """The redirect URI the Slack app must allow: the connections extension's shared callback."""
    return base_url().rstrip("/") + "/api/connections/callback"
