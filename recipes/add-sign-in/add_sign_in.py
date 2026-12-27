"""Accounts for the people who chat. The launcher signs them in; this decides who runs the console."""

from __future__ import annotations

from typing import Any

from config import config
from rb2.auth import auth


def console_role(user: Any) -> str | None:
    """Asked at sign-in until the account has a role. None leaves the person without console access."""
    admins = {address.strip().lower() for address in (config.console_admins or "").split(",")} - {""}
    return "admin" if (user.email or "").lower() in admins else None


def setup(app: Any) -> None:
    app.configure([auth(console_role=console_role)])
