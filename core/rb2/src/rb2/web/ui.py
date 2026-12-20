"""The web channel's UI payload: what the host app renders around the conversation.

Served under ``/api/config["ui"]`` by :class:`rb2.web.WebChannel`. Kept free of FastAPI and of
``rb2.serve`` so the application object can name it without importing the HTTP layer.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

#: The switcher's cycle when an application names none, and the theme a fresh browser starts on.
_DEFAULT_THEMES = ("deepsense", "deepsense-dark", "deepsense-system", "default")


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


# --- validation: one set of rules for the constructor, the channel's setters and serialization ----


def _optional_text(value: object, parameter: str) -> str | None:
    """A title or welcome line: a string, or ``None`` for the frontend's own."""
    if value is not None and not isinstance(value, str):
        raise TypeError(f"{parameter} must be a string or None")
    return value


def _logo_url(value: object, parameter: str = "logo_url") -> str | None:
    """A mark's URL, or ``None`` for no mark. An empty one would draw a broken image."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{parameter} must be a string or None")
    if not value.strip():
        raise ValueError(f"{parameter}: a logo URL must not be empty — pass None to show no logo")
    return value


def _ui_strings(values: object, parameter: str) -> list[str]:
    """Copy and check every entry, so nothing is changed until all of them pass.

    A bare string is refused: it is a sequence too, and would publish one entry per character.
    """
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise TypeError(f"{parameter} must be a sequence of strings")
    result = list(values)
    for index, value in enumerate(result):
        if not isinstance(value, str):
            raise TypeError(f"{parameter}[{index}] must be a string")
        if not value.strip():
            raise ValueError(f"{parameter}[{index}] must be nonempty")
    return result


def _theme_cycle(
    themes: object, default: object, *, parameter: str = "themes", default_parameter: str = "default_theme"
) -> tuple[list[str], str]:
    """The switcher's cycle and the theme a fresh browser starts on. ``default`` ``None`` is the
    first name; any other must be a name in the cycle."""
    names = _ui_strings(themes, parameter)
    if not names:
        raise ValueError(f"{parameter}: at least one theme is required")
    if default is None:
        return names, names[0]
    if not isinstance(default, str):
        raise TypeError(f"{default_parameter} must be a string or None")
    if default not in names:
        raise ValueError(f"{default_parameter}: default theme {default!r} is not in {names!r}")
    return names, default


@dataclass
class UIConfig:
    """What the host app renders around the conversation — served as ``/api/config.ui``.

    ``conversation_starters`` left empty means the frontend keeps its own defaults (the demo
    scenario chips); ``themes`` is the switcher's cycle order and ``default_theme`` what a fresh
    browser starts on.

    The shipped set leads with ``ragbits`` (the product look) and its dark half, then keeps
    ``default`` — the protocol-console theme — as the third stop in the cycle. A name here is
    only a promise that the frontend bundle carries a matching stylesheet; the server never
    validates it beyond ``default_theme`` being one of ``themes``. ``default_theme`` left ``None``
    is the first of ``themes``, as in ``WebChannel.set_themes``.

    The constructor checks what :class:`~rb2.web.WebChannel`'s setters check and copies the lists
    it is given: a starter or theme list must be a sequence of nonempty strings (a bare string is
    refused rather than split into characters), ``themes`` must name at least one theme, and an
    empty ``logo_url`` is refused. :meth:`to_payload` checks again, so a field assigned after
    construction fails at serialization instead of publishing a malformed payload.

    Uploads are not here: whether the application takes attachments, and under which caps, is the
    application's (``RagbitsApp.set_uploads``) — the request gate judges every channel's
    turns against it. The web channel publishes it beside this payload.
    """

    #: What the chat header calls this deployment. Left unset, the frontend shows the name the
    #: launcher publishes the agent under (``rb2.config.served_as``) — the project's own name,
    #: which is what a reader needs when one origin serves five of them. Set it to override that
    #: with a display name of the app's choosing.
    title: str | None = None
    #: The product mark the host app shows beside the title — any URL an ``<img>`` can load. A
    #: relative one is resolved against the agent's own root (where ``/api/config`` is served), so
    #: ``"brand/logo.svg"`` names a file the application serves itself (``app.mount_static``) and
    #: works behind the launcher's ``/{agent}/`` prefix and in an embedded widget alike. ``None``
    #: shows no mark.
    logo_url: str | None = None
    welcome_title: str | None = None
    welcome_message: str | None = None
    conversation_starters: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=lambda: list(_DEFAULT_THEMES))
    default_theme: str | None = None

    def __post_init__(self) -> None:
        checked = self._checked()
        self.title = checked["title"]
        self.logo_url = checked["logo_url"]
        self.welcome_title = checked["welcome"]["title"]
        self.welcome_message = checked["welcome"]["message"]
        self.conversation_starters = checked["conversation_starters"]
        self.themes = checked["themes"]["available"]
        self.default_theme = checked["themes"]["default"]

    def _checked(self) -> dict[str, Any]:
        """Every field checked and copied, in the payload's shape (``title`` as set, not derived)."""
        title = _optional_text(self.title, "title")
        logo = _logo_url(self.logo_url)
        welcome_title = _optional_text(self.welcome_title, "welcome_title")
        welcome_message = _optional_text(self.welcome_message, "welcome_message")
        starters = _ui_strings(self.conversation_starters, "conversation_starters")
        themes, default = _theme_cycle(self.themes, self.default_theme)
        return {
            "title": title,
            "logo_url": logo,
            "welcome": {"title": welcome_title, "message": welcome_message},
            "conversation_starters": starters,
            "themes": {"available": themes, "default": default},
        }

    def to_payload(self) -> dict[str, Any]:
        from rb2.config import served_as

        payload = self._checked()
        # Resolved here rather than at construction: the launcher sets `BASE_URL` in the
        # environment the app is *served* in, which an app built at import time cannot read.
        payload["title"] = payload["title"] or display_name(served_as())
        return payload


__all__ = ["UIConfig", "display_name"]
