"""Extension console route gates over the launcher's signed, project-filtered grants."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, HTTPException

from rb2.core.principal import Principal
from rb2.serve.identity import get_principal


def require_console_permission(permission: str) -> Callable:
    """Refuse a console action unless the authenticated principal holds its permission."""

    async def check(principal: Principal = Depends(get_principal)) -> Principal:
        if not principal.has_console_permission(permission):
            raise HTTPException(status_code=403, detail=f"Missing console permission: {permission}")
        return principal

    return check
