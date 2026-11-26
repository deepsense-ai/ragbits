"""Serve the trip concierge — the ``pydantic_ai`` application ``agent.py`` builds — on the web and Slack.

Everything the agent does, and every framework feature it exercises, is in ``agent.py``. This file
only adds the channels — the web channel (welcome, starter chips, themes, the built chat UI — all
served from ``GET /api/config``) and the Slack channel with its account link — and starts the
server. Serving at all switches on the zero-code features: embedded-database-backed dual history +
replay (ADR 0002), message feedback + bug reports (ADR 0016), launcher Developer sign-in, OpenTelemetry/Langfuse when
``rb2-otel`` is installed and ``OTEL_ENABLED`` is truthy (ADR 0012), reactive context-window
compaction, and client-disconnect cancellation (ADR 0013).

Run ``mise run examples:trip-concierge`` and sign in with Developer at the launcher.
"""

from __future__ import annotations

import os
from pathlib import Path

import rb2.permissions

# Runnable as a script: examples/trip_concierge/ is sys.path[0], so the sibling agent imports as-is.
from agent import app, conns
from env_flags import env_flag  # examples/_shared, on the path agent.py set
from rb2.config import configured
from rb2.connections import connections
from rb2.slack import declare_connection as declare_slack_link
from rb2.slack import slack
from rb2.web import WebChannel

# Serve the built chat UI same-origin with the API: one host means the OAuth2 session cookie set
# by the sign-in callback is first-party for every fetch — no cross-origin cookie caveats.
#
# The checkout's own build when there is one; otherwise the dist the launcher or the agent image hands
# down as `RAGBITS_FRONTEND_DIST` — read here, because the web channel reads nothing from the
# environment itself (ADR 0168). `set_frontend` is an assertion about where the UI is, so a wrong
# path is a hard boot error by design. With neither, `None` is headless — the API still serves,
# there is simply no page at `/`.
CHAT_DIST = Path(__file__).resolve().parents[2] / "channels" / "web" / "apps" / "chat" / "dist"
app.add_channel(
    WebChannel()
    .set_welcome(
        title="Where to?",
        message=(
            "Name a trip and three researchers fan out on flights, stays, and things to do — then we "
            "refine it together. Attach notes, export the itinerary, connect your calendar."
        ),
    )
    .set_conversation_starters(
        [
            "Plan 10 days in Japan in October for two, mid-range budget",
            "Long weekend in Lisbon — where should we stay and what's unmissable?",
            "I have $1500 and a week off in March. Surprise me.",
        ]
    )
    .set_themes(["deepsense", "deepsense-dark", "default"], default="deepsense")
    .set_frontend(CHAT_DIST if (CHAT_DIST / "index.html").is_file() else os.environ.get("RAGBITS_FRONTEND_DIST"))
)

# The Slack channel (docs/how-to/channels/answer_in_slack.md): a DM to the bot, or an @mention, is a
# turn of the concierge, and each Slack thread is one conversation — the same one the web UI lists.
# With no credentials it waits for its Slack app: the console's Channels → Slack page generates the
# app's manifest (ADR 0182). A partial set of the three is refused at boot, naming what is missing.
# The role a Slack channel starts with when an operator enables it (ADR 0197): this project's own
# vocabulary, offered in the console's role list and mapped to no scope at all — an enabled channel
# reaches nothing gated until an operator maps scopes to `slack-location` (or gives the channel more).
SLACK_SERVICE_ACCOUNT_ROLE = "slack-location"


SLACK = {
    name: configured(os.environ.get(name))
    for name in ("SLACK_SIGNING_SECRET", "SLACK_BOT_TOKEN", "SLACK_TEAM_ID", "SLACK_CLIENT_ID", "SLACK_CLIENT_SECRET")
}
app.add_channel(
    slack(
        signing_secret=SLACK["SLACK_SIGNING_SECRET"],
        bot_token=SLACK["SLACK_BOT_TOKEN"],
        team_id=SLACK["SLACK_TEAM_ID"],
        app_name="Trip Concierge",
        public_url=configured(os.environ.get("SLACK_PUBLIC_URL")),
        # A tunnel in development: Slack redirects to HTTPS only, and BASE_URL is localhost.
        callback_on_public_url=bool(configured(os.environ.get("SLACK_PUBLIC_URL"))),
        # The tenant the workspace's channels are bound to once an operator enables them in the
        # console (ADR 0197); unset, the bot answers 1:1 DMs only.
        tenant=configured(os.environ.get("SLACK_TENANT")),
        service_account_role=SLACK_SERVICE_ACCOUNT_ROLE,
        # Opt-in: a channel the bot is mentioned in becomes a location with `slack-location` alone on its
        # first mention (ADR 0207). Needs SLACK_TENANT; off unless SLACK_AUTO_ENABLE_CHANNELS is
        # exactly true/1/yes/on.
        auto_enable_channels=env_flag("SLACK_AUTO_ENABLE_CHANNELS"),
        # Opt-in: a channel's asker may take a question to their own DM, run as them, and share an
        # exact text of the answer back (ADR 0214). Off unless SLACK_PRIVATE_FOLLOW_UPS is true/1/yes/on.
        private_follow_ups=env_flag("SLACK_PRIVATE_FOLLOW_UPS"),
    )
)
if SLACK["SLACK_SIGNING_SECRET"] or SLACK["SLACK_BOT_TOKEN"] or SLACK["SLACK_TEAM_ID"]:
    # The account link — the "Slack" entry in the connections panel — tells the channel whom a
    # message is from and gives the concierge read-only `slack__*` tools as that person (ADR 0175,
    # ADR 0177). Restricted: one grant of `connections:slack` in the console decides who may link,
    # be answered and be read as (ADR 0143).
    slack_conns = conns if conns is not None else connections()
    if conns is None:
        app.configure([slack_conns])
    declare_slack_link(
        slack_conns, client_id=SLACK["SLACK_CLIENT_ID"] or "", client_secret=SLACK["SLACK_CLIENT_SECRET"] or ""
    )
    app.configure(
        [rb2.permissions.permissions(scopes=[*slack_conns.scopes()], role_names=[SLACK_SERVICE_ACCOUNT_ROLE])]
    )


if __name__ == "__main__":
    app.run()
