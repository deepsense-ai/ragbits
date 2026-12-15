"""Web surfaces can be compiled into the chat or loaded from installed wheels."""

from __future__ import annotations

import hashlib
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


@dataclass(frozen=True)
class RuntimeModule:
    """A snapshot of the two public assets. Never resolve a request path on disk."""

    digest: str
    script: bytes
    css: bytes


def runtime_modules(extensions: Mapping[str, Extension]) -> dict[str, RuntimeModule]:
    modules = {}
    for name, surface in web_surfaces(extensions).items():
        root = surface.ui_dir / "dist" / "runtime"
        manifest = root / "manifest.json"
        if not manifest.is_file():
            continue
        try:
            if json.loads(manifest.read_text()) != {"apiVersion": 1}:
                raise ValueError("unsupported plugin API (expected version 1)")
            script = (root / "index.js").read_bytes()
            if not script:
                raise ValueError("empty entry module")
            style = root / "style.css"
            css = style.read_bytes() if style.is_file() else b""
        except (OSError, ValueError) as exc:
            raise ValueError(f"Invalid runtime UI for {name} in {root}: {exc}") from exc
        digest = hashlib.sha256(hashlib.sha256(script).digest() + css).hexdigest()
        modules[name] = RuntimeModule(digest, script, css)
    return modules


def verify_ui_manifest(frontend_dir: Path, extensions: Mapping[str, Extension]) -> None:
    """Legacy hosts require static plugins. A v1 host can also use wheel assets."""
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
        manifest = json.loads(manifest_path.read_text())
        bundled = set(manifest["plugins"])
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"unreadable UI manifest {manifest_path}: {exc}") from exc
    if manifest.get("runtimeApi") == 1:
        bundled.update(runtime_modules(extensions))
    missing = [ext_id for ext_id in wanted if ext_id not in bundled]
    if missing:
        raise ValueError(
            f"frontend dist {frontend_dir} does not bundle the UI of enabled extension(s) "
            f"{missing} (it has: {sorted(bundled)}). Rebuild it with `ragbits-ui build`, or "
            "disable the extension(s) for this deployment."
        )


__all__ = ["UI_MANIFEST_NAME", "WEB_CHANNEL_ID", "WebSurface", "verify_ui_manifest", "web_plugin_ids", "web_surfaces"]
