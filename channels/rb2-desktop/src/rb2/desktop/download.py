"""The app download (ADR 0275): the desktop app's binary for one platform, zipped with a
``ragbits-desktop.toml`` that names this server.

The deployment says where each platform's binary is — ``desktop(downloads={"linux": ...})``, a path
on the server or an ``http(s)`` URL such as a release asset — and ``GET /api/desktop/download/<platform>``
answers the zip. The app reads ``ragbits-desktop.toml`` beside itself until its own ``config.toml``
exists, so the first start opens the setup screen on this server: the person signs in and picks a
hotkey, and nothing else needs typing. The zip carries no credential — only what
``/api/desktop/config`` already says, and this server's address.

Each platform's zip is built once per process (a URL is fetched once) and kept in a temporary
directory; a deployment that changes a binary restarts.
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import tarfile
import tempfile
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import DesktopChannel

#: The platforms a download is offered for, and the binary's name inside the zip.
PLATFORMS: dict[str, str] = {
    "linux": "ragbits-desktop",
    "macos": "ragbits-desktop",
    "windows": "ragbits-desktop.exe",
}

#: What the app looks for beside its binary (`DOWNLOAD_FILE` in the app's `config.rs`).
DOWNLOAD_FILE = "ragbits-desktop.toml"

_FOLDER = "ragbits-desktop"


def check_downloads(downloads: Mapping[str, str | os.PathLike[str]] | None) -> dict[str, str]:
    """``downloads`` as the channel keeps it — platform to URL or absolute path — or ``ValueError``.

    A path is checked here so a missing binary fails at boot, not on the first person's click."""
    checked: dict[str, str] = {}
    for platform, source in (downloads or {}).items():
        if platform not in PLATFORMS:
            raise ValueError(f"downloads: {platform!r} is not a platform ({', '.join(PLATFORMS)})")
        text = os.fspath(source).strip()
        if text.startswith(("https://", "http://")):
            checked[platform] = text
            continue
        path = Path(text).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"downloads[{platform!r}]: {path} is not a file")
        checked[platform] = str(path)
    return checked


def settings_toml(channel: DesktopChannel, server: str, *, header: list[str]) -> str:
    """The app's settings pointing at ``server`` — the console's starter ``config.toml`` and the
    download's ``ragbits-desktop.toml`` are this, under different headers. Never a credential."""
    return "\n".join(
        [
            *header,
            f'server = "{server}"',
            "# Leave empty and sign in from the app's setup screen (ragbits-desktop --setup); or paste",
            "# an embed token or service account key the deployment's identity seam recognises.",
            'token = ""',
            f'hotkey = "{channel.hotkey}"',
            '# symbol_image = "/path/to/logo.png"   # the symbol shown where there is no pet',
            "voice = true",
            f"speak_replies = {'true' if channel.speak_replies else 'false'}",
            "",
        ]
    )


def _readme(channel: DesktopChannel, platform: str, server: str) -> str:
    start = {
        "linux": (
            "  sh install.sh\n\nThen open Ragbits Desktop from your applications menu. Voice needs ALSA (libasound2)."
        ),
        "macos": (
            "  sh install.sh\n\nThen open ~/Applications/Ragbits Desktop.app. "
            "Unsigned builds may require right-click > Open."
        ),
        "windows": (
            "  Right-click install.ps1 and choose Run with PowerShell.\n\n"
            "Then open Ragbits Desktop from the Start menu."
        ),
    }[platform]
    return (
        f"{channel.title} on your desktop\n\n"
        f"This is the ragbits desktop app, set up for {server}. Start it:\n\n{start}\n\n"
        "The first start opens the setup screen on that server: sign in, press the hotkey you want\n"
        f"(suggested: {channel.hotkey}) and choose Save and start. Your pet then stays in the corner;\n"
        "hold the hotkey to talk, tap it to type.\n\n"
        f"Keep {DOWNLOAD_FILE} beside the app until you have saved the setup screen once.\n"
    )


class Downloads:
    """Builds and keeps each platform's zip."""

    def __init__(self, channel: DesktopChannel) -> None:
        self._channel = channel
        self._dir: Path | None = None
        self._built: dict[tuple[str, str], Path] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _workdir(self) -> Path:
        if self._dir is None:
            self._dir = Path(tempfile.mkdtemp(prefix="ragbits-desktop-"))
        return self._dir

    async def zip_for(self, platform: str, server: str) -> Path:
        """The zip for ``platform`` naming ``server``; ``KeyError`` where none is offered."""
        source = self._channel.downloads[platform]
        lock = self._locks.setdefault(platform, asyncio.Lock())
        async with lock:
            built = self._built.get((platform, server))
            if built is not None and built.exists():
                return built
            remote = source.startswith(("https://", "http://"))
            binary = await self._fetch(platform, source) if remote else Path(source)
            target = self._workdir() / f"{platform}-{len(self._built)}.zip"
            await asyncio.to_thread(self._write, target, platform, binary, server)
            self._built[(platform, server)] = target
            return target

    async def installer_for(self, platform: str, server: str) -> Path:
        """A self-extracting Linux installer; other platforms keep the portable ZIP bundle."""
        if platform != "linux" or platform not in self._channel.downloads:
            raise KeyError(platform)
        bundle = await self.zip_for(platform, server)
        target = bundle.with_suffix(".run")
        async with self._locks[platform]:
            if not target.exists():
                await asyncio.to_thread(self._write_installer, target, bundle)
        return target

    @staticmethod
    def _write_installer(target: Path, bundle: Path) -> None:
        script = b"""#!/bin/sh
set -eu
work_dir=$(mktemp -d "${TMPDIR:-/tmp}/ragbits-install.XXXXXXXX")
trap 'rm -rf "$work_dir"' EXIT HUP INT TERM
payload_line=$(awk '/^__RAGBITS_PAYLOAD__$/ { print NR + 1; exit }' "$0")
tail -n +"$payload_line" "$0" | tar -xz -C "$work_dir"
sh "$work_dir/ragbits-desktop/install.sh"
exit 0
__RAGBITS_PAYLOAD__
"""
        partial = target.with_suffix(".part")
        with partial.open("wb") as output:
            output.write(script)
            with tarfile.open(fileobj=output, mode="w:gz") as payload, zipfile.ZipFile(bundle) as source:
                for member in source.infolist():
                    content = source.read(member)
                    info = tarfile.TarInfo(member.filename)
                    info.size = len(content)
                    info.mode = 0o755 if member.filename.endswith(("/ragbits-desktop", "/install.sh")) else 0o644
                    payload.addfile(info, io.BytesIO(content))
        partial.chmod(0o755)
        partial.replace(target)

    async def _fetch(self, platform: str, url: str) -> Path:
        import httpx

        target = self._workdir() / f"{platform}.bin"
        if target.exists():
            return target
        partial = target.with_suffix(".part")
        async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, read=300.0)) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                with partial.open("wb") as out:
                    async for chunk in response.aiter_bytes():
                        out.write(chunk)
        partial.replace(target)
        return target

    def _write(self, target: Path, platform: str, binary: Path, server: str) -> None:
        channel = self._channel
        settings = settings_toml(
            channel,
            server,
            header=[
                f"# The desktop app's first settings, from {server}.",
                "# The app reads this until the setup screen saves config.toml in its config directory.",
            ],
        )
        partial = target.with_suffix(".part")
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            info = zipfile.ZipInfo(f"{_FOLDER}/{PLATFORMS[platform]}")
            info.create_system = 3  # unix, so the mode below survives unzipping
            info.external_attr = 0o100755 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            with binary.open("rb") as src, archive.open(info, "w") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)
            archive.writestr(f"{_FOLDER}/{DOWNLOAD_FILE}", settings)
            archive.writestr(f"{_FOLDER}/README.txt", _readme(channel, platform, server))
            installer = "install.ps1" if platform == "windows" else "install.sh"
            script = Path(__file__).parent / "installers" / installer
            info = zipfile.ZipInfo(f"{_FOLDER}/{installer}")
            info.create_system = 3
            info.external_attr = 0o100755 << 16
            archive.writestr(info, script.read_bytes())
        partial.replace(target)


__all__ = ["DOWNLOAD_FILE", "PLATFORMS", "Downloads", "check_downloads", "settings_toml"]
