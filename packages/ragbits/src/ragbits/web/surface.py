"""The web channel's surface type — what an extension contributes to the chat SPA (@nb/adr/0041).

A channel owns the type of the value an extension puts under its key in ``Extension.surfaces``;
for the web channel that is :class:`WebSurface`: the **source** of a frontend plugin, shipped
inside the Python distribution and compiled into the host app at deploy time (``ragbits-ui build``,
@nb/adr/0024). Nothing crosses the wire at runtime: at boot the built dist's manifest is checked
against the resolved extensions (:func:`verify_ui_manifest`), and ``/api/config``'s
``ui.plugins`` is derived from the extensions that declare a web surface — never hand-authored.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from rb2.core.extension import Extension, surface_extension_ids

logger = logging.getLogger("serve")

#: The web channel's extension id — the key an extension's web surface lives under.
WEB_CHANNEL_ID = "web"

#: Manifest a ``ragbits-ui build`` bakes into the frontend dist: which extension UIs it compiled in.
UI_MANIFEST_NAME = "ragbits-ui.json"


@dataclass(frozen=True)
class WebSurface:
    """A frontend plugin for the chat SPA: ``ui_dir`` is a small npm package inside the Python
    package whose entry default-exports a ``ChatPlugin`` named after the extension's id."""

    ui_dir: Path


def web_surfaces(extensions: Mapping[str, Extension]) -> dict[str, WebSurface]:
    """``{extension id: WebSurface}`` for every extension that declares one, in id order.

    The seam types ``surfaces`` as ``dict[str, Any]`` (core cannot know a channel's type), so a
    wrong value under ``"web"`` is caught here, at boot, naming the extension."""
    surfaces: dict[str, WebSurface] = {}
    for ext_id in surface_extension_ids(extensions, WEB_CHANNEL_ID):
        surface = extensions[ext_id].surfaces[WEB_CHANNEL_ID]
        if not isinstance(surface, WebSurface):
            raise TypeError(
                f"extension {ext_id!r} declares surfaces[{WEB_CHANNEL_ID!r}] as "
                f"{type(surface).__name__}; the web channel's surface is rb2.web.surface.WebSurface"
            )
        surfaces[ext_id] = surface
    return surfaces


def web_plugin_ids(extensions: Mapping[str, Extension]) -> list[str]:
    """The ids of extensions that ship a web surface — what ``/api/config`` serves as ``ui.plugins``."""
    return list(web_surfaces(extensions))


def verify_ui_manifest(frontend_dir: Path, extensions: Mapping[str, Extension]) -> None:
    """Check the built frontend against the resolved extensions, at the one moment the mismatch
    is actionable: boot.

    ``ragbits-ui build`` bakes :data:`UI_MANIFEST_NAME` into the dist naming every extension UI it
    compiled in. An enabled extension that ships UI the dist has never heard of would silently
    render nothing (the old free-name wire's failure mode, demoted to a browser console line) —
    so a manifest that is missing one is a boot error naming the fix. A dist with *extra* UIs is
    fine: the server simply doesn't enable them (``ui.plugins`` is derived from the resolved set).
    A dist with no manifest predates ``ragbits-ui build``; warn rather than brick it."""
    wanted = web_plugin_ids(extensions)
    manifest_path = frontend_dir / UI_MANIFEST_NAME
    if not manifest_path.is_file():
        if wanted:
            logger.warning(
                "frontend dist %s has no %s — cannot verify it bundles the UI of: %s. "
                "Rebuild it with `ragbits-ui build`.",
                frontend_dir,
                UI_MANIFEST_NAME,
                ", ".join(wanted),
            )
        return
    try:
        bundled = set(json.loads(manifest_path.read_text())["plugins"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"unreadable UI manifest {manifest_path}: {exc}") from exc
    missing = [ext_id for ext_id in wanted if ext_id not in bundled]
    if missing:
        raise ValueError(
            f"frontend dist {frontend_dir} does not bundle the UI of enabled extension(s) "
            f"{missing} (it has: {sorted(bundled)}). Rebuild it with `ragbits-ui build`, or "
            "disable the extension(s) for this deployment."
        )


__all__ = ["UI_MANIFEST_NAME", "WEB_CHANNEL_ID", "WebSurface", "verify_ui_manifest", "web_plugin_ids", "web_surfaces"]
