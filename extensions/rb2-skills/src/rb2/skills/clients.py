"""Other places a skill can be used, as the app declares them for the skill page's "Try it out".

Ragbits names no client: an app lists its own (a chat app's settings page, a coding agent's install
command) through :class:`SkillsUi`'s ``clients``. Each row is a label, a line of text and one
action, sent in the public feature config, so every value is a string.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlparse

#: What a row offers: open a page, copy a command, download the skill as a zip, or nothing yet.
ClientAction = Literal["link", "command", "export", "soon"]
CLIENT_ACTIONS: tuple[ClientAction, ...] = ("link", "command", "export", "soon")

#: Which skills a row is shown on: the company's (core and marketplace), shipped, or the caller's own.
ClientNamespace = Literal["company", "shipped", "personal"]
CLIENT_NAMESPACES: tuple[ClientNamespace, ...] = ("company", "shipped", "personal")


@dataclass(frozen=True)
class SkillClient:
    """One row of "Try it out" for another client, such as::

        SkillClient("Claude Code", "Install it as a plugin.", action="command",
                    command="/plugin install {name}@{marketplace}",
                    marketplaces={"core": "acme-core", "contrib": "acme-skills"},
                    namespaces=("company",))

    ``command`` is a template: ``{name}`` is the skill's name, ``{tier}`` its tier (``core`` or
    ``contrib`` for a company skill, else its namespace) and ``{marketplace}`` the entry of
    ``marketplaces`` for that tier. A template that uses ``{marketplace}`` shows no row for a tier
    without an entry.
    """

    label: str
    text: str = ""
    action: ClientAction = "soon"
    #: The page ``link`` opens: http or https only.
    url: str | None = None
    command: str | None = None
    marketplaces: Mapping[str, str] = field(default_factory=dict)
    namespaces: tuple[ClientNamespace, ...] = CLIENT_NAMESPACES

    def __post_init__(self) -> None:
        for name in ("label", "text"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"SkillClient.{name} must be a string")
        if not self.label.strip():
            raise ValueError("SkillClient.label must not be empty")
        if self.action not in CLIENT_ACTIONS:
            raise ValueError(f"SkillClient.action must be one of {', '.join(CLIENT_ACTIONS)}; got {self.action!r}")
        if self.action == "link" and not (
            isinstance(self.url, str) and urlparse(self.url).scheme in ("http", "https") and urlparse(self.url).netloc
        ):
            raise ValueError(f"SkillClient {self.label!r}: a link needs an http(s) url")
        if self.action == "command" and not (isinstance(self.command, str) and self.command.strip()):
            raise ValueError(f"SkillClient {self.label!r}: a command row needs a command")
        if not isinstance(self.marketplaces, Mapping) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in self.marketplaces.items()
        ):
            raise TypeError("SkillClient.marketplaces must map strings to strings")
        if not isinstance(self.namespaces, tuple) or not set(self.namespaces) <= set(CLIENT_NAMESPACES):
            raise ValueError(f"SkillClient.namespaces must be a tuple of {', '.join(CLIENT_NAMESPACES)}")

    def as_config(self) -> dict:
        config: dict = {
            "label": self.label,
            "text": self.text,
            "action": self.action,
            "namespaces": list(self.namespaces),
        }
        if self.action == "link":
            config["url"] = self.url
        if self.action == "command":
            config["command"] = self.command
            config["marketplaces"] = dict(self.marketplaces)
        return config


__all__ = ["CLIENT_ACTIONS", "CLIENT_NAMESPACES", "ClientAction", "ClientNamespace", "SkillClient"]
