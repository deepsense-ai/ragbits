"""The desktop channel (ADR 0263): a project's agent one hotkey away on a person's desktop.

The channel has two halves. The **desktop app** (``channels/rb2-desktop/app``, Rust) runs on the
person's machine: it starts hidden, registers a global hotkey and, on it, shows the **pad** — the
desktop figure and a card — in the bottom-right corner of the screen: held, the hotkey records and
sends what was said where the server offers voice; tapped, it opens the box to type into. A reply the
card cannot show opens the app's sidebar on the web channel's ``/conversation/<id>`` (ADR 0273). The
app's first start is its setup screen, which signs the person in through the project's OAuth
authorization server where it serves one. The figure is the person's **pet** where the ``pets``
extension is installed and they have not hidden it — the pet they chose, read from ``/api/pets`` —
and otherwise a **symbol**: the project's logo, or a plain badge. This
package is the **server half**: what the app talks to.

- ``GET /api/desktop/config`` — what the app boots on: the title, the suggested hotkey, whether
  ``pets`` is on, and ``voice`` as the ``voice`` extension announces it (``{"enabled": false}`` when
  it is not configured). The app's own settings win over the suggestions; the capabilities are the
  server's.
- ``POST /api/desktop/agui`` — the AG-UI run endpoint, as ``POST /agui`` serves it, except that the
  turn is stamped ``desktop``, so a channel handler can serve it (ADR 0171) and analytics can count it.
- ``GET /api/desktop/download/<platform>`` — the app for ``linux``, ``macos`` or ``windows``, zipped
  with settings that name this server (ADR 0275), where the deployment says where that binary is
  (``downloads``). The platforms offered are public in ``/api/config``'s ``features["desktop"]``, so
  the web channel's chat links to the download and the console's Channels page lists it.

The channel vouches for nobody: the app presents whatever credential the deployment's identity seam
recognises (``Authorization: Bearer <token>``), and both routes resolve the caller through it.
Speech never passes through here — the app transcribes a recording at ``/api/voice/transcriptions``
and sends the text as a message, then speaks the reply through ``/api/voice/speech``. The channel
reads both capabilities off the feature config and imports neither extension.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from rb2.ext import Extension, Server
from rb2.ext.channel import (
    AgentRuntime,
    Channel,
    ChannelDescription,
    ChannelEndpoint,
    ChannelFact,
    ChannelFile,
    ChannelLink,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

EXTENSION_ID = "desktop"

DEFAULT_HOTKEY = "Ctrl+Shift+Space"

_PLATFORM_NAMES = {"linux": "Linux", "macos": "macOS", "windows": "Windows"}

_MODIFIERS = {"ctrl", "control", "shift", "alt", "option", "super", "cmd", "command", "meta"}
_KEY = re.compile(r"^(?:[a-z0-9]|f(?:[1-9]|1[0-9]|2[0-4])|space|enter|escape|tab|backquote|slash|period|comma)$")


def validate_hotkey(hotkey: str) -> str:
    """``hotkey`` as the app parses it — modifiers then one key, joined by ``+`` — or ``ValueError``.

    Checked here so a typo in the main file fails at boot rather than on every person's desktop."""
    parts = [part.strip() for part in hotkey.split("+")]
    if len(parts) < 2 or any(not part for part in parts):
        raise ValueError(f"hotkey {hotkey!r} must be modifiers and one key joined by '+', e.g. {DEFAULT_HOTKEY!r}")
    *modifiers, key = parts
    unknown = [m for m in modifiers if m.lower() not in _MODIFIERS]
    if unknown:
        raise ValueError(f"hotkey {hotkey!r}: {unknown} are not modifiers ({sorted(_MODIFIERS)})")
    if not _KEY.match(key.lower()):
        raise ValueError(f"hotkey {hotkey!r}: {key!r} is not a key the desktop app can bind")
    return "+".join(parts)


@dataclass
class DesktopChannel:
    """The desktop channel's configuration and its parts."""

    title: str = "Assistant"
    hotkey: str = DEFAULT_HOTKEY
    #: The agent the app's turns ask for; ``None`` for the server's default.
    agent: str | None = None
    #: Whether the app should read replies aloud by default, where the server can speak.
    speak_replies: bool = True
    #: Where each platform's app binary is — ``linux``, ``macos``, ``windows`` to a path on this
    #: server or an ``http(s)`` URL (ADR 0275). A platform left out is not offered for download.
    downloads: Mapping[str, str | os.PathLike[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        from .download import check_downloads

        self.hotkey = validate_hotkey(self.hotkey)
        if not self.title.strip():
            raise ValueError("title must not be empty")
        self.downloads = check_downloads(self.downloads)

    def extension(self) -> Extension:
        return Extension(
            EXTENSION_ID,
            channel=Channel(mount=self.mount, describe=self.describe),
            server=Server(config=self.feature_config),
        )

    def feature_config(self) -> dict[str, Any]:
        """``features["desktop"]`` in ``/api/config``: the platforms with a download — public, as the
        download itself is."""
        from .download import PLATFORMS

        return {
            "downloads": [platform for platform in PLATFORMS if platform in self.downloads],
            "installers": ["linux"] if "linux" in self.downloads else [],
        }

    def mount(self, runtime: AgentRuntime, app: FastAPI) -> None:
        from .routes import build_router

        app.include_router(build_router(self, runtime))

    async def boot_config(self, runtime: AgentRuntime) -> dict[str, Any]:
        """What ``GET /api/desktop/config`` answers — public facts, never a credential."""
        features = await runtime.current_feature_config()
        voice = features.get("voice") or {"enabled": False}
        # Installed and not switched off: a feature flag that is off announces {"enabled": false}.
        pets = features.get("pets")
        pets_on = isinstance(pets, dict) and pets.get("enabled", True) is not False
        return {
            "channel": EXTENSION_ID,
            "title": self.title,
            "hotkey": self.hotkey,
            "pets": pets_on,
            "agent": self.agent,
            "speak_replies": self.speak_replies,
            "voice": voice,
        }

    async def describe(self, runtime: AgentRuntime) -> ChannelDescription:
        """The channel on the console's Channels page (ADR 0181): the suggestions it hands the app,
        whether voice is on, the URLs the app calls, and a starter ``config.toml`` for it."""
        from rb2.ext.config import base_url

        from .download import settings_toml

        config = await self.boot_config(runtime)
        voice = config["voice"]
        root = base_url().rstrip("/")
        problems: list[str] = []
        if not voice.get("enabled"):
            problems.append(
                "Voice is off: install rb2-voice and a provider "
                "(rb2-voice-mistral, rb2-voice-elevenlabs) "
                "and configure it — the pet then takes spoken messages."
            )
        starter = settings_toml(
            self,
            root,
            header=[
                "# The desktop app's settings — save as config.toml in its config directory",
                "# (Linux ~/.config/ragbits-desktop,",
                "#  macOS ~/Library/Application Support/ai.ragbits.ragbits-desktop,",
                "#  Windows %APPDATA%\\ragbits\\ragbits-desktop\\config).",
            ],
        )
        offered = self.feature_config()["downloads"]
        return ChannelDescription(
            title="Desktop",
            summary="A hotkey on the person's desktop calls up their pet (or a symbol) in the screen's corner: "
            "held, it takes a spoken message; tapped, a typed one. Rich replies open a sidebar.",
            facts=(
                ChannelFact("Title", self.title),
                ChannelFact("Suggested hotkey", self.hotkey, help="The app's own config.toml wins."),
                ChannelFact(
                    "Figure",
                    "the person's pet" if config["pets"] else "a symbol",
                    help="The pet comes from the pets extension; without it the app shows a symbol.",
                ),
                ChannelFact("Agent", self.agent or "the server's default"),
                ChannelFact(
                    "App downloads",
                    ", ".join(_PLATFORM_NAMES[p] for p in offered) or "none",
                    help="Zipped with settings that name this server; the chat links to the reader's own. "
                    "Set desktop(downloads={...}) to offer one.",
                ),
                ChannelFact("Transcribes speech", "yes" if voice.get("transcribe") else "no"),
                ChannelFact("Speaks replies", "yes" if voice.get("speak") else "no"),
            ),
            endpoints=(
                ChannelEndpoint("App configuration", f"{root}/api/desktop/config"),
                ChannelEndpoint("Turns", f"{root}/api/desktop/agui"),
            ),
            links=tuple(
                ChannelLink(
                    f"Download for {_PLATFORM_NAMES[platform]}",
                    f"{root}/api/desktop/{'install' if platform == 'linux' else 'download'}/{platform}",
                    help="The desktop app with settings that name this server: start it and sign in.",
                )
                for platform in offered
            ),
            files=(
                ChannelFile(
                    "Desktop app settings",
                    "config.toml",
                    starter,
                    media_type="application/toml",
                    help="A starting config.toml for the desktop app, pointing at this server.",
                ),
            ),
            problems=tuple(problems),
        )


def desktop(
    *,
    title: str = "Assistant",
    hotkey: str = DEFAULT_HOTKEY,
    agent: str | None = None,
    speak_replies: bool = True,
    downloads: Mapping[str, str | os.PathLike[str]] | None = None,
) -> Extension:
    """The desktop channel, for ``app.add_channel(desktop(...))``. Every argument but ``downloads`` is
    a suggestion the app boots on; ``hotkey`` is modifiers and a key joined by ``+``. ``downloads``
    maps ``linux`` / ``macos`` / ``windows`` to that platform's app binary — a path or an ``http(s)``
    URL — and offers each one zipped with settings that name this server (ADR 0275)."""
    return DesktopChannel(
        title=title, hotkey=hotkey, agent=agent, speak_replies=speak_replies, downloads=downloads or {}
    ).extension()


__all__ = ["DEFAULT_HOTKEY", "EXTENSION_ID", "DesktopChannel", "desktop", "validate_hotkey"]
