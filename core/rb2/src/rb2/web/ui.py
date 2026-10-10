"""The web channel's UI payload: what the host app renders around the conversation (ADR 0160).

Served under ``/api/config["ui"]`` by :class:`rb2.web.WebChannel`. Kept free of FastAPI and of
``rb2.serve`` so the application object can name it without importing the HTTP layer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def display_name(registered: str | None) -> str | None:
    """A registered name as a header should read it: ``trip-concierge`` → ``Trip concierge project``.

    Applied only to the name an agent is *published under*, never to a title an app set for itself:
    a deployment that named itself has already decided how it wants to be read, and appending to
    that would be second-guessing it.

    Note for the vocabulary (``launcher/CONTEXT.md``): the glossary's word for a registered
    deployment is **agent**, and lists "project" under its _Avoid_ line. The header says "project"
    at the maintainer's request — user-facing copy, deliberately chosen — and this is the one place
    to change it if the glossary should win.
    """
    if not registered:
        return None
    words = registered.replace("_", " ").replace("-", " ").strip()
    if not words:
        return None
    return f"{words[0].upper()}{words[1:]} project"


@dataclass
class UIConfig:
    """What the host app renders around the conversation — served as ``/api/config.ui``.

    ``conversation_starters`` left empty means the frontend keeps its own defaults (the demo
    scenario chips); ``themes`` is the switcher's cycle order and ``default_theme`` what a fresh
    browser starts on.

    The shipped set leads with ``ragbits`` (the product look) and its dark half, then keeps
    ``default`` — the protocol-console theme — as the third stop in the cycle. A name here is
    only a promise that the frontend bundle carries a matching stylesheet; the server never
    validates it beyond ``default_theme`` being one of ``themes``.

    Uploads are not here: whether the application takes attachments, and under which caps, is the
    application's (``RagbitsApp.set_uploads``, ADR 0102) — the request gate judges every channel's
    turns against it. The web channel publishes it beside this payload.
    """

    #: What the chat header calls this deployment. Left unset, the frontend shows the name the
    #: launcher publishes the agent under (``rb2.config.served_as``) — the project's own name,
    #: which is what a reader needs when one origin serves five of them. Set it to override that
    #: with a display name of the app's choosing.
    title: str | None = None
    welcome_title: str | None = None
    welcome_message: str | None = None
    conversation_starters: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=lambda: ["deepsense", "deepsense-dark", "deepsense-system", "default"])
    default_theme: str = "deepsense"
    # Where the deployment's admin console lives (ADR 0142). ``None`` publishes nothing and the
    # widget offers no console link. Never read from the environment (ADR 0160): the launcher hands
    # a supervised project its console's URL as ``RAGBITS_CONSOLE_URL`` and the main file passes it.
    console_url: str | None = None

    def to_payload(self) -> dict[str, Any]:
        from rb2.config import served_as

        payload: dict[str, Any] = {
            # Resolved here rather than at construction: the launcher sets `BASE_URL` in the
            # environment the app is *served* in, which an app built at import time cannot read.
            "title": self.title or display_name(served_as()),
            "welcome": {"title": self.welcome_title, "message": self.welcome_message},
            "conversation_starters": list(self.conversation_starters),
            "themes": {"available": list(self.themes), "default": self.default_theme},
        }
        if self.console_url:
            payload["console_url"] = self.console_url
        return payload


__all__ = ["UIConfig", "display_name"]
