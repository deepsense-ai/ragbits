"""Slack's Web API as the connection's side of this package speaks it: one form POST per method.

The account link (``account_link.py``) and the agent's Slack tools (``user_tools.py``) both talk to
``https://slack.com/api/<method>`` with a *user* token — or none, for ``oauth.v2.access`` — and both
need the same three answers from a call: the payload, Slack's own error code when ``ok`` is false,
and the rate-limit wait when Slack answers 429. That is all this is; the bot side keeps its own
``slack_sdk`` client (``client.py``), which is a different token and a different job.

httpx rather than ``slack_sdk`` here because the connections extension's resolvers already speak
httpx and every test of this path mocks Slack at that layer (``respx``). A token is only ever put in
the ``Authorization`` header and never into a message, a log line or an exception.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger("serve")

SLACK_API_URL = "https://slack.com/api"


class SlackCallError(Exception):
    """A Slack Web API call that did not succeed: Slack's ``error`` code (``missing_scope``,
    ``not_in_channel``, ``ratelimited``, ``invalid_refresh_token`` …), or ``http_<status>`` /
    ``network`` when no Slack answer came back. ``needed`` is the scope a ``missing_scope`` names;
    ``retry_after`` the seconds a ``ratelimited`` asks for. Carries no token and no request body."""

    def __init__(self, method: str, code: str, *, needed: str | None = None, retry_after: float | None = None) -> None:
        super().__init__(f"Slack {method} failed: {code}")
        self.method = method
        self.code = code
        self.needed = needed
        self.retry_after = retry_after


class SlackWebApi:
    """Calls Slack's Web API as one token (``None`` for the OAuth exchange, which authenticates with
    the client instead). ``http`` is a seam for a test that wants its own client; by default every
    call opens and closes its own, so an instance holds nothing that needs closing."""

    def __init__(self, token: str | None = None, *, http: httpx.AsyncClient | None = None, timeout_s: float = 10.0):
        self._token = token
        self._http = http
        self._timeout_s = timeout_s

    async def call(self, method: str, **params: Any) -> dict[str, Any]:
        """``POST https://slack.com/api/<method>`` with ``params`` as a form; Slack's payload when
        ``ok`` is true, :class:`SlackCallError` otherwise. ``None`` parameters are left out."""
        data = {key: _form_value(value) for key, value in params.items() if value is not None}
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        try:
            response = await self._post(f"{SLACK_API_URL}/{method}", data=data, headers=headers)
        except httpx.HTTPError as exc:
            # The exception's own text can carry the URL; only its type is worth keeping.
            logger.warning("Slack %s: no answer (%s)", method, type(exc).__name__)
            raise SlackCallError(method, "network") from None
        if response.status_code == 429:  # noqa: PLR2004
            raise SlackCallError(method, "ratelimited", retry_after=_retry_after(response))
        if response.status_code != 200:  # noqa: PLR2004
            raise SlackCallError(method, f"http_{response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise SlackCallError(method, "invalid_response") from None
        if not isinstance(payload, dict):
            raise SlackCallError(method, "invalid_response")
        if not payload.get("ok"):
            code = str(payload.get("error") or "unknown_error")
            raise SlackCallError(method, code, needed=payload.get("needed"), retry_after=_retry_after(response))
        return payload

    async def download(self, url: str, *, max_bytes: int) -> bytes | None:
        """A file's bytes from a ``url_private`` link, as this token; ``None`` when Slack answers
        with anything but the file (an HTML sign-in page is what a token without ``files:read``
        gets) or it is larger than ``max_bytes``."""
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        client = self._http or httpx.AsyncClient(timeout=self._timeout_s, follow_redirects=True)
        try:
            response = await client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Slack file download: no answer (%s)", type(exc).__name__)
            return None
        finally:
            if client is not self._http:
                await client.aclose()
        if response.status_code != 200 or response.headers.get("content-type", "").startswith("text/html"):  # noqa: PLR2004
            return None
        return response.content if len(response.content) <= max_bytes else None

    async def _post(self, url: str, *, data: dict[str, str], headers: dict[str, str]) -> httpx.Response:
        if self._http is not None:
            return await self._http.post(url, data=data, headers=headers)
        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            return await client.post(url, data=data, headers=headers)


def _form_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after", "")
    try:
        return float(raw) if raw else None
    except ValueError:
        return None
