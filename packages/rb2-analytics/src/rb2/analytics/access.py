"""Launcher-only access gate for cross-tenant project analytics."""

from __future__ import annotations

import ipaddress
import os

from fastapi import HTTPException, Request

LAUNCHER_ENV = "RAGBITS_LAUNCHER"
UDS_ENV = "AGUI_UDS"
_FALSEY = frozenset({"", "0", "false", "no", "off"})


def _env_set(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() not in _FALSEY


def launcher_supervised() -> bool:
    return _env_set(LAUNCHER_ENV)


def _loopback(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_loopback


def require_local_operator(request: Request) -> None:
    if not launcher_supervised():
        raise HTTPException(status_code=403, detail="analytics are served only by a launcher-supervised project")
    client = request.client
    local = _loopback(client.host) if client is not None else _env_set(UDS_ENV)
    if not local:
        raise HTTPException(status_code=403, detail="analytics are served over loopback only")
