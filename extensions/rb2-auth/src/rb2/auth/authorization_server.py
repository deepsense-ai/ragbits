"""The project as an OAuth 2.1 authorization server, for clients a person connects to it (ADR 0267).

An MCP client — Claude, an IDE, an agent framework — finds a channel's endpoint, is told by its
protected-resource metadata that *this server* issues its tokens, registers itself, and sends the person
here to consent. Everything a person proves is still proved by the launcher's sign-in (ADR 0195): this
module never asks for a password and never sees an IdP. It turns *the person signed in here, and said
yes to this client for this resource* into a token, and recognises that token when it comes back.

Served only when the application asks for it (``auth(authorization_server=True)``):

    GET  /.well-known/oauth-authorization-server   RFC 8414 metadata
    POST /oauth/register                           RFC 7591 dynamic registration — public clients only
    GET  /oauth/authorize                          the consent page (or the sign-in links before it)
    POST /oauth/authorize                          the person's decision
    POST /oauth/token                              authorization_code (PKCE S256) and refresh_token
    POST /oauth/revoke                             RFC 7009

The rules that carry the weight:

- **PKCE S256 is required and nothing else is offered.** Every client is public; a registration asking
  for a secret is registered without one (RFC 7591 lets the server decide).
- **Every token names one resource** (RFC 8707) on this server's own origin, and
  :class:`OAuthAccessTokenProvider` accepts it only under that resource's path. A token an MCP client
  holds opens that channel and nothing else of the project — not ``/api/conversations``, not ``/agui``.
- **The person is decided on every request.** A token resolves to the account's current record through
  the same :func:`~rb2.auth.identity._project_access` every credential ends in: an operator who
  disables someone stops their tokens on the next request.
- **A refresh token is single-use.** It rotates on every exchange, and one presented a second time
  revokes every token of the consent it descends from — the stolen-token case RFC 9700 describes.
- **Consent is asked every time.** Nothing is remembered between authorizations, so no client can come
  back for a person silently.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import re
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlencode, urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from rb2.ext import Principal
from rb2.ext.config import base_url
from rb2.ext.http import FixedWindowLimit, database, get_principal
from rb2.ext.identity import PERSON, Absent, IdentityOutcome, Rejected

from . import bearers
from .service_account_keys import bearer_of
from .session_store import SERVICE_ACCOUNT_KIND, AuthSessionStore, account_kind
from .tables import AUTH, OAUTH_CLIENTS, OAUTH_CODES, OAUTH_REQUESTS, OAUTH_TOKENS, USERS, now_utc

if TYPE_CHECKING:
    from rb2.db import ReadView, WriteView

logger = logging.getLogger(__name__)

METADATA_PATH = "/.well-known/oauth-authorization-server"
AUTHORIZE_PATH = "/oauth/authorize"
TOKEN_PATH = "/oauth/token"
REGISTER_PATH = "/oauth/register"
REVOKE_PATH = "/oauth/revoke"

ACCESS_TOKEN_TTL = timedelta(hours=1)
REFRESH_TOKEN_TTL = timedelta(days=30)
CODE_TTL = timedelta(minutes=1)
REQUEST_TTL = timedelta(minutes=10)

#: Registration is open by design (the MCP authorization profile relies on it) and grants nothing, so
#: its caps only bound what a stranger can make the server store.
MAX_CLIENTS = 10_000
MAX_REDIRECT_URIS = 10
MAX_URI = 2000
MAX_NAME = 120
MAX_BODY = 16 * 1024
_REGISTRATIONS = FixedWindowLimit(limit=300)
_TOKEN_CALLS = FixedWindowLimit(limit=3000)

#: Schemes a registered redirect may never use: each would run or read something in the browser.
_FORBIDDEN_SCHEMES = frozenset({"javascript", "data", "file", "vbscript", "blob", "about", "ftp", "ws", "wss"})
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*$")
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
_VERIFIER = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_CHALLENGE = re.compile(r"^[A-Za-z0-9\-_]{43}$")

_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    # No `form-action`: Chromium applies it to the redirect after a submit, and the redirect is the
    # client's own URI, which may be a custom scheme.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
}
_JSON_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def issuer() -> str:
    return base_url().rstrip("/")


def metadata() -> dict[str, Any]:
    root = issuer()
    return {
        "issuer": root,
        "authorization_endpoint": f"{root}{AUTHORIZE_PATH}",
        "token_endpoint": f"{root}{TOKEN_PATH}",
        "registration_endpoint": f"{root}{REGISTER_PATH}",
        "revocation_endpoint": f"{root}{REVOKE_PATH}",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "authorization_response_iss_parameter_supported": True,
    }


# --- registration ----------------------------------------------------------------------------------


def redirect_uri_problem(uri: object) -> str | None:
    """Why ``uri`` cannot be a registered redirect, or ``None``: an ``https`` URI, an ``http`` one on the
    loopback interface (RFC 8252 §7.3), or an app's private-use scheme (§7.1) — never a fragment."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_URI:
        return "a redirect URI is a string of at most 2000 characters"
    parsed = urlparse(uri)
    scheme = parsed.scheme.lower()
    if not _SCHEME.match(scheme) or parsed.fragment:
        return f"{uri!r} is not an absolute URI without a fragment"
    if scheme == "https":
        return None if parsed.netloc else f"{uri!r} names no host"
    if scheme == "http":
        return None if (parsed.hostname or "") in _LOOPBACK else f"{uri!r}: plain http only on the loopback interface"
    if scheme in _FORBIDDEN_SCHEMES:
        return f"{uri!r} uses a scheme a redirect may not use"
    return None


def _register_in(txn: WriteView, client: dict[str, Any]) -> str | None:
    if sum(1 for _ in txn.prefix(OAUTH_CLIENTS)) >= MAX_CLIENTS:
        return None
    client_id = bearers.new_id() + bearers.new_id()
    txn.put(OAUTH_CLIENTS, (client_id,), client)
    return client_id


async def register(request: Request) -> JSONResponse:
    retry_after = _REGISTRATIONS.check(_caller(request))
    if retry_after:
        raise HTTPException(status_code=429, detail="Too many registrations", headers={"Retry-After": str(retry_after)})
    body = await _bounded_json(request)
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECT_URIS:
        return _register_error("redirect_uris is a list of one to ten URIs", "invalid_redirect_uri")
    for uri in uris:
        problem = redirect_uri_problem(uri)
        if problem is not None:
            return _register_error(problem, "invalid_redirect_uri")
    grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
    if not isinstance(grant_types, list) or not set(grant_types) <= {"authorization_code", "refresh_token"}:
        return _register_error("only authorization_code and refresh_token are offered", "invalid_client_metadata")
    response_types = body.get("response_types") or ["code"]
    if response_types != ["code"]:
        return _register_error("only the code response type is offered", "invalid_client_metadata")
    name = body.get("client_name")
    name = name.strip()[:MAX_NAME] if isinstance(name, str) and name.strip() else None
    client_uri = body.get("client_uri")
    client_uri = client_uri if isinstance(client_uri, str) and client_uri.startswith("https://") else None
    now = now_utc()
    client = {
        "client_name": name,
        "client_uri": client_uri[:MAX_URI] if client_uri else None,
        "redirect_uris": list(uris),
        "grant_types": list(grant_types),
        "created_at": now,
    }
    client_id = await database(request).awrite(lambda txn: _register_in(txn, client), AUTH.module_id)
    if client_id is None:
        logger.warning("OAuth client registration refused: %d clients are registered", MAX_CLIENTS)
        return _register_error("this server takes no more clients", "invalid_client_metadata")
    logger.info("OAuth client %s registered (%s)", client_id, name or "unnamed")
    return JSONResponse(
        {
            "client_id": client_id,
            "client_id_issued_at": int(now.timestamp()),
            "client_name": name,
            "redirect_uris": list(uris),
            "grant_types": list(grant_types),
            "response_types": ["code"],
            # Public, whatever was asked: a secret a native app keeps is a secret every copy of it holds.
            "token_endpoint_auth_method": "none",
        },
        status_code=201,
        headers=_JSON_HEADERS,
    )


def _register_error(description: str, code: str) -> JSONResponse:
    return JSONResponse({"error": code, "error_description": description}, status_code=400, headers=_JSON_HEADERS)


# --- the authorization request ---------------------------------------------------------------------


class _Refusal(Exception):
    """An authorization request that cannot go back to its client: shown to the person instead."""


def _client_in(view: ReadView, client_id: str) -> dict[str, Any] | None:
    return view.get(OAUTH_CLIENTS, (client_id,)) if client_id else None


def _new_request(query: dict[str, str], client: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """The request row a valid query makes, or the OAuth error code that goes back to the client."""
    if query.get("response_type") != "code":
        return None, "unsupported_response_type"
    challenge = query.get("code_challenge", "")
    if query.get("code_challenge_method") != "S256" or not _CHALLENGE.match(challenge):
        return None, "invalid_request"
    resource = bearers.canonical_resource(query.get("resource", ""))
    if resource is None:
        # The MCP authorization profile requires the resource; a token without one would open the
        # whole project, which nothing here issues.
        return None, "invalid_target"
    return {
        "client_id": query["client_id"],
        "client_name": client.get("client_name"),
        "redirect_uri": query["redirect_uri"],
        "code_challenge": challenge,
        "state": query.get("state"),
        "scope": query.get("scope"),
        "resource": resource,
        "expires_at": now_utc() + REQUEST_TTL,
        "user_id": None,
    }, None


async def authorize_page(request: Request) -> Response:
    db = database(request)
    request_id = request.query_params.get("request")
    if request_id:
        # Back from sign-in: the request was validated and stored before the person left.
        row = await db.aread(lambda view: view.get(OAUTH_REQUESTS, (request_id,)))
        if row is None or row["expires_at"] <= now_utc():
            return _page(
                "This sign-in request has expired", "<p>Start again from the application you were connecting.</p>", 400
            )
    else:
        query = {key: value for key, value in request.query_params.items()}
        client = await db.aread(lambda view: _client_in(view, query.get("client_id", "")))
        if client is None:
            return _page("Unknown application", "<p>The application that sent you here is not registered.</p>", 400)
        if query.get("redirect_uri") not in client.get("redirect_uris", []):
            # Never redirect to a URI the client did not register: that is how a code is stolen.
            return _page(
                "Unknown return address", "<p>The application asked to return somewhere it did not register.</p>", 400
            )
        row, error = _new_request(query, client)
        if row is None:
            return _back_to_client(query["redirect_uri"], query.get("state"), error=error)
        request_id = bearers.new_id() + bearers.new_id()
        stored = row
        await db.awrite(lambda txn: txn.put(OAUTH_REQUESTS, (request_id,), stored), AUTH.module_id)
    person = await _signed_in(request)
    if isinstance(person, Rejected):
        return _page("You cannot connect this application", f"<p>{html.escape(person.detail)}</p>", person.status_code)
    if person is None:
        return _sign_in_page(request, request_id)

    def bind(txn: WriteView) -> dict[str, Any] | None:
        current = txn.get(OAUTH_REQUESTS, (request_id,))
        if current is None or (current.get("user_id") not in (None, person.user_id)):
            return None
        current["user_id"] = person.user_id
        txn.put(OAUTH_REQUESTS, (request_id,), current)
        return current

    bound = await db.awrite(bind, AUTH.module_id)
    if bound is None:
        return _page(
            "This sign-in request is not yours", "<p>Start again from the application you were connecting.</p>", 403
        )
    return _consent_page(request_id, bound, person)


async def authorize_decision(request: Request) -> Response:
    if not _same_origin(request):
        return _page("Refused", "<p>That decision did not come from this page.</p>", 403)
    form = await _bounded_form(request)
    request_id = form.get("request", "")
    person = await _signed_in(request)
    if not isinstance(person, Principal):
        return _page("You are not signed in", "<p>Start again from the application you were connecting.</p>", 401)
    db = database(request)

    def take(txn: WriteView) -> dict[str, Any] | None:
        row = txn.get(OAUTH_REQUESTS, (request_id,)) if request_id else None
        if row is None or row.get("user_id") != person.user_id:
            return None
        txn.delete(OAUTH_REQUESTS, (request_id,))
        return row

    row = await db.awrite(take, AUTH.module_id)
    if row is None or row["expires_at"] <= now_utc():
        return _page(
            "This sign-in request has expired", "<p>Start again from the application you were connecting.</p>", 400
        )
    if form.get("decision") != "allow":
        logger.info("OAuth consent for client %s declined by %s", row["client_id"], person.user_id)
        return _back_to_client(row["redirect_uri"], row.get("state"), error="access_denied")
    code_id, code, digest = bearers.mint(bearers.CODE_PREFIX)
    await db.awrite(
        lambda txn: txn.put(
            OAUTH_CODES,
            (code_id,),
            {
                "digest": digest,
                "client_id": row["client_id"],
                "redirect_uri": row["redirect_uri"],
                "code_challenge": row["code_challenge"],
                "resource": row["resource"],
                "scope": row.get("scope"),
                "user_id": person.user_id,
                "tenant_key": person.tenant_key,
                "expires_at": now_utc() + CODE_TTL,
            },
        ),
        AUTH.module_id,
    )
    logger.info("OAuth consent for client %s given by %s for %s", row["client_id"], person.user_id, row["resource"])
    return _back_to_client(row["redirect_uri"], row.get("state"), code=code)


async def _signed_in(request: Request) -> Principal | Rejected | None:
    """The person this browser is signed in as, ``None`` when nobody, or the refusal of a disabled one.
    Only a person consents: a service account has nothing to sign in with."""
    try:
        principal = await get_principal(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return None
        return Rejected(str(exc.detail), status_code=exc.status_code)
    if principal.kind != PERSON:
        return Rejected("Only a person can connect an application.", status_code=403)
    # In the launcher's no-hook mode the verified browser assertion is the account
    # authority; no local sign-in has written USERS. Record that same account before
    # issuing a grant, so code exchange, refresh and bearer reads can enforce revocation.
    if request.headers.get("x-ragbits-user-token") and principal.application_session_id is None:
        from .session_store import IdentityLinkRefused
        from .state import auth_state

        state = auth_state(request)
        if state is not None and not state.requires_hook:
            try:
                await AuthSessionStore(database(request)).record_launcher_person(
                    user_id=principal.user_id,
                    tenant_key=principal.tenant_key,
                    email=principal.email,
                    email_verified=principal.email_verified,
                )
            except IdentityLinkRefused as exc:
                return Rejected(str(exc), status_code=403)
    return principal


def _back_to_client(redirect_uri: str, state: str | None, **params: str | None) -> RedirectResponse:
    query = {key: value for key, value in params.items() if value is not None}
    if state is not None:
        query["state"] = state
    query["iss"] = issuer()
    separator = "&" if urlparse(redirect_uri).query else "?"
    return RedirectResponse(f"{redirect_uri}{separator}{urlencode(query)}", status_code=303, headers=_PAGE_HEADERS)


# --- the token endpoint ----------------------------------------------------------------------------


def _token_error(code: str, description: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": code, "error_description": description}, status_code=status_code, headers=_JSON_HEADERS
    )


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not _VERIFIER.match(verifier):
        return False
    computed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(computed, challenge)


def _issue_in(
    txn: WriteView, *, user_id: str, tenant_key: str, client_id: str, resource: str, scope: str | None, grant_id: str
) -> dict[str, Any]:
    now = now_utc()
    common = {
        "user_id": user_id,
        "tenant_key": tenant_key,
        "client_id": client_id,
        "resource": resource,
        "scope": scope,
        "grant_id": grant_id,
        "created_at": now,
    }
    access_id, access, access_digest = bearers.mint(bearers.ACCESS_TOKEN_PREFIX)
    refresh_id, refresh, refresh_digest = bearers.mint(bearers.REFRESH_TOKEN_PREFIX)
    txn.put(
        OAUTH_TOKENS,
        (access_id,),
        {**common, "kind": "access", "digest": access_digest, "expires_at": now + ACCESS_TOKEN_TTL},
    )
    txn.put(
        OAUTH_TOKENS,
        (refresh_id,),
        {**common, "kind": "refresh", "digest": refresh_digest, "expires_at": now + REFRESH_TOKEN_TTL},
    )
    issued: dict[str, Any] = {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": int(ACCESS_TOKEN_TTL.total_seconds()),
        "refresh_token": refresh,
    }
    if scope:
        issued["scope"] = scope
    return issued


def _admitted_in(view: ReadView, user_id: str) -> bool:
    """Whether the account a grant names is still a live person here — checked before issuing, beside
    the check every request makes when the token comes back."""
    row = view.get(USERS, (user_id,))
    return (
        row is not None
        and not row.get("pending")
        and not row.get("disabled")
        and account_kind(row) != SERVICE_ACCOUNT_KIND
    )


def _revoke_grant_in(txn: WriteView, grant_id: str) -> int:
    doomed = [key for key, row in txn.prefix(OAUTH_TOKENS) if row.get("grant_id") == grant_id]
    return sum(txn.delete(OAUTH_TOKENS, key) for key in doomed)


def _exchange_code_in(txn: WriteView, form: dict[str, str]) -> dict[str, Any] | tuple[str, str]:
    parsed = bearers.parse(form.get("code", ""), bearers.CODE_PREFIX)
    row = txn.get(OAUTH_CODES, (parsed[0],)) if parsed else None
    if parsed is None or row is None or not bearers.matches(parsed[1], row.get("digest")):
        return "invalid_grant", "the code is not valid"
    txn.delete(OAUTH_CODES, (parsed[0],))  # spent whatever follows
    if row["expires_at"] <= now_utc():
        return "invalid_grant", "the code has expired"
    if form.get("client_id") != row["client_id"] or form.get("redirect_uri") != row["redirect_uri"]:
        return "invalid_grant", "the code was issued to another client or return address"
    if not _pkce_ok(form.get("code_verifier", ""), row["code_challenge"]):
        return "invalid_grant", "the code verifier does not match"
    asked = form.get("resource")
    if asked and bearers.canonical_resource(asked) != row["resource"]:
        return "invalid_target", "the code was issued for another resource"
    if not _admitted_in(txn, row["user_id"]):
        return "invalid_grant", "the account is not admitted"
    return _issue_in(
        txn,
        user_id=row["user_id"],
        tenant_key=row["tenant_key"],
        client_id=row["client_id"],
        resource=row["resource"],
        scope=row.get("scope"),
        grant_id=bearers.new_id(),
    )


def _refresh_in(txn: WriteView, form: dict[str, str]) -> dict[str, Any] | tuple[str, str]:
    parsed = bearers.parse(form.get("refresh_token", ""), bearers.REFRESH_TOKEN_PREFIX)
    row = txn.get(OAUTH_TOKENS, (parsed[0],)) if parsed else None
    if (
        parsed is None
        or row is None
        or row.get("kind") != "refresh"
        or not bearers.matches(parsed[1], row.get("digest"))
    ):
        return "invalid_grant", "the refresh token is not valid"
    if row.get("used"):
        # Presented twice: one of the two holders is not the client. Every token of the grant goes.
        revoked = _revoke_grant_in(txn, row["grant_id"])
        logger.warning("OAuth refresh token reused for grant %s; revoked %d tokens", row["grant_id"], revoked)
        return "invalid_grant", "the refresh token was already used"
    if row["expires_at"] <= now_utc():
        return "invalid_grant", "the refresh token has expired"
    if form.get("client_id") != row["client_id"]:
        return "invalid_grant", "the refresh token was issued to another client"
    asked = form.get("resource")
    if asked and bearers.canonical_resource(asked) != row["resource"]:
        return "invalid_target", "the refresh token was issued for another resource"
    if not _admitted_in(txn, row["user_id"]):
        return "invalid_grant", "the account is not admitted"
    row["used"] = True
    txn.put(OAUTH_TOKENS, (parsed[0],), row)
    return _issue_in(
        txn,
        user_id=row["user_id"],
        tenant_key=row["tenant_key"],
        client_id=row["client_id"],
        resource=row["resource"],
        scope=row.get("scope"),
        grant_id=row["grant_id"],
    )


async def token(request: Request) -> JSONResponse:
    retry_after = _TOKEN_CALLS.check(_caller(request))
    if retry_after:
        return _token_error("slow_down", "too many token requests", 429)
    form = await _bounded_form(request)
    grant_type = form.get("grant_type")
    if grant_type == "authorization_code":
        body = _exchange_code_in
    elif grant_type == "refresh_token":
        body = _refresh_in
    else:
        return _token_error("unsupported_grant_type", "authorization_code or refresh_token")
    if form.get("client_secret"):
        return _token_error("invalid_client", "clients here are public and hold no secret", 401)
    db = database(request)
    client = await db.aread(lambda view: _client_in(view, form.get("client_id", "")))
    if client is None:
        return _token_error("invalid_client", "unknown client", 401)
    outcome = await db.awrite(lambda txn: body(txn, form), AUTH.module_id)
    if isinstance(outcome, tuple):
        return _token_error(*outcome)
    return JSONResponse(outcome, headers=_JSON_HEADERS)


async def revoke(request: Request) -> Response:
    form = await _bounded_form(request)
    presented = form.get("token", "")

    def drop(txn: WriteView) -> None:
        for prefix in (bearers.ACCESS_TOKEN_PREFIX, bearers.REFRESH_TOKEN_PREFIX):
            parsed = bearers.parse(presented, prefix)
            row = txn.get(OAUTH_TOKENS, (parsed[0],)) if parsed else None
            if parsed and row is not None and bearers.matches(parsed[1], row.get("digest")):
                if row.get("kind") == "refresh":
                    _revoke_grant_in(txn, row["grant_id"])
                else:
                    txn.delete(OAUTH_TOKENS, (parsed[0],))

    await database(request).awrite(drop, AUTH.module_id)
    # RFC 7009: an unknown token answers the same, so the endpoint tells nobody which tokens exist.
    return Response(status_code=200, headers=_JSON_HEADERS)


# --- recognising a token ---------------------------------------------------------------------------


class OAuthAccessTokenProvider:
    """``Authorization: Bearer ragbits_at_…`` — an access token this server issued (ADR 0267).

    Answers only for its own prefix. A token of this kind that is unknown, expired, revoked, presented
    outside the resource it was issued for, or naming an account that is no longer a person is
    :class:`Rejected`; one that checks out resolves the person by the project's current record of them.
    """

    async def resolve(self, request: Request) -> IdentityOutcome:
        bearer = bearer_of(request)
        if bearer is None or not bearer.startswith(bearers.ACCESS_TOKEN_PREFIX):
            return Absent()
        parsed = bearers.parse(bearer, bearers.ACCESS_TOKEN_PREFIX)
        if parsed is None:
            return Rejected("Invalid access token")
        token_id, secret = parsed
        db = database(request)

        def read(view: ReadView) -> tuple[dict[str, Any], dict[str, Any] | None, bool] | None:
            row = view.get(OAUTH_TOKENS, (token_id,))
            if row is None:
                return None
            account = view.get(USERS, (row.get("user_id"),))
            email = account.get("email") if account else None
            verified = AuthSessionStore._address_verified_in(view, email) if email else False
            return row, account, verified

        found = await db.aread(read)
        if found is None:
            return Rejected("Invalid access token")
        row, account, verified = found
        if row.get("kind") != "access" or not bearers.matches(secret, row.get("digest")):
            return Rejected("Invalid access token")
        if row["expires_at"] <= now_utc():
            return Rejected("The access token has expired")
        if not bearers.under_resource(request.url.path, str(row.get("resource") or "")):
            return Rejected("This token is not for this endpoint", status_code=403)
        if account is None or account.get("pending") or account_kind(account) == SERVICE_ACCOUNT_KIND:
            return Rejected("Invalid access token")
        from .identity import _with_project_access

        return await _with_project_access(
            request,
            Principal(
                user_id=str(row["user_id"]),
                tenant_key=str(account.get("tenant_key") or row["user_id"]),
                email=account.get("email"),
                email_verified=verified,
                groups=[],
            ),
        )


# --- pages -----------------------------------------------------------------------------------------

_STYLE = """
:root { --ink: #1a1a1a; --body: #444; --muted: #707070; --ground: #f7f7f7; --card: #fff;
  --line: #e6e6e6; --accent: #1b54ff; --accent-hover: #003781;
  --sans: Outfit, "Segoe UI", system-ui, -apple-system, sans-serif;
  --mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace; }
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 16px;
  font: 15px/1.5 var(--sans); background: var(--ground); color: var(--ink); }
main { width: 100%; max-width: 420px; background: var(--card); border: 1px solid var(--line);
  border-radius: 12px; box-shadow: 0 4px 16px rgba(26, 26, 26, .08); padding: 32px;
  display: grid; gap: 20px; }
main > * { margin: 0; }
.brand { display: flex; align-items: center; gap: 10px; font-size: 12px; font-weight: 600;
  letter-spacing: .08em; text-transform: uppercase; color: var(--accent); }
.mark { display: grid; place-items: center; width: 44px; height: 44px; border-radius: 12px;
  background: var(--ink); color: #fff; font-weight: 600; flex: none; }
.brand .mark { width: 33px; height: 35px; border-radius: 8px; }
.mark svg { width: 21px; height: 27px; }
.brand .mark svg { width: 21px; height: 27px; }
.mark.project { background: var(--accent); }
.pair { display: flex; align-items: center; gap: 12px; color: #aaa; }
h1 { font-size: 25px; font-weight: 600; letter-spacing: -.02em; line-height: 1.2; }
.lead { display: grid; gap: 8px; }
p { margin: 0; color: var(--body); font-weight: 300; }
.lead p { font-size: 15px; }
p b { color: var(--ink); font-weight: 600; }
.note { font-size: 13px; }
dl { margin: 0; display: grid; grid-template-columns: 96px minmax(0, 1fr); gap: 10px 12px;
  font-size: 13px; padding: 14px 16px; background: var(--ground); border-radius: 8px; }
dt { color: var(--muted); } dd { margin: 0; overflow-wrap: anywhere; }
dd.code { font: 12px/1.6 var(--mono); }
.actions { display: flex; gap: 10px; flex-wrap: wrap; }
button, a.button { flex: 1; min-width: 120px; height: 44px; display: inline-flex; align-items: center;
  justify-content: center; padding: 0 20px; border-radius: 999px; border: 1px solid var(--ink);
  background: var(--card); color: var(--ink); font: 600 15px var(--sans); cursor: pointer;
  text-decoration: none; }
button:hover, a.button:hover { background: var(--ground); }
button.primary, a.button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
button.primary:hover, a.button.primary:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
:is(button, a):focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
"""

# The pixel rabbit ragbits desktop shows in the corner, as inline markup: the page's CSP admits no images.
_RABBIT = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 14 18' shape-rendering='crispEdges' aria-hidden='true'>"
    "<path fill='#17171e' d='"
    "M3 0h2v1h-2zM9 0h2v1h-2zM2 1h1v1h-1zM5 1h1v1h-1zM8 1h1v1h-1zM11 1h1v1h-1zM2 2h1v1h-1zM5 2h"
    "1v1h-1zM8 2h1v1h-1zM11 2h1v1h-1zM2 3h1v1h-1zM5 3h1v1h-1zM8 3h1v1h-1zM11 3h1v1h-1zM2 4h1v1h"
    "-1zM5 4h1v1h-1zM8 4h1v1h-1zM11 4h1v1h-1zM2 5h1v1h-1zM5 5h1v1h-1zM8 5h1v1h-1zM11 5h1v1h-1zM"
    "3 6h1v1h-1zM6 6h2v1h-2zM10 6h1v1h-1zM2 7h1v1h-1zM11 7h1v1h-1zM1 8h1v1h-1zM12 8h1v1h-1zM1 9"
    "h1v1h-1zM4 9h1v1h-1zM9 9h1v1h-1zM12 9h1v1h-1zM1 10h1v1h-1zM12 10h1v1h-1zM2 11h1v1h-1zM11 1"
    "1h1v1h-1zM2 12h1v1h-1zM11 12h1v1h-1zM1 13h1v1h-1zM12 13h1v1h-1zM0 14h1v1h-1zM13 14h1v1h-1z"
    "M0 15h1v1h-1zM13 15h1v1h-1zM1 16h1v1h-1zM3 16h2v1h-2zM10 16h2v1h-2zM13 16h1v1h-1zM2 17h2v1"
    "h-2zM5 17h5v1h-5zM11 17h2v1h-2z"
    "'/>"
    "<path fill='#f7f4ff' d='"
    "M3 1h1v1h-1zM9 1h1v1h-1zM3 2h1v1h-1zM9 2h1v1h-1zM3 3h1v1h-1zM9 3h1v1h-1zM3 4h1v1h-1zM9 4h1"
    "v1h-1zM3 5h2v1h-2zM9 5h2v1h-2zM4 6h2v1h-2zM8 6h2v1h-2zM3 7h8v1h-8zM2 8h10v1h-10zM2 9h2v1h-"
    "2zM5 9h4v1h-4zM10 9h2v1h-2zM2 10h4v1h-4zM8 10h4v1h-4zM3 11h8v1h-8zM3 12h8v1h-8zM2 13h10v1h"
    "-10zM1 14h2v1h-2zM4 14h6v1h-6zM11 14h2v1h-2zM1 15h12v1h-12zM2 16h1v1h-1zM5 16h5v1h-5zM12 1"
    "6h1v1h-1z"
    "'/>"
    "<path fill='#1b54ff' d='"
    "M4 1h1v1h-1zM10 1h1v1h-1zM4 2h1v1h-1zM10 2h1v1h-1zM4 3h1v1h-1zM10 3h1v1h-1zM4 4h1v1h-1zM10"
    " 4h1v1h-1zM6 10h2v1h-2z"
    "'/>"
    "<path fill='#ddd5f8' d='"
    "M3 14h1v1h-1zM10 14h1v1h-1z"
    "'/>"
    "</svg>"
)
_BRAND = f"<div class='brand'><span class='mark'>{_RABBIT}</span>Ragbits</div>"


def _page(title: str, body: str, status_code: int = 200, *, heading: bool = True, brand: bool = True) -> HTMLResponse:
    top = (_BRAND if brand else "") + (f"<h1>{html.escape(title)}</h1>" if heading else "")
    document = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body><main>{top}{body}</main></body></html>"
    )
    return HTMLResponse(document, status_code=status_code, headers=_PAGE_HEADERS)


def _consent_page(request_id: str, row: dict[str, Any], person: Principal) -> HTMLResponse:
    name = row.get("client_name") or "An application"
    client = html.escape(name)
    returns_to = urlparse(row["redirect_uri"])
    destination = returns_to.netloc or f"{returns_to.scheme}:"
    who = html.escape(person.email or person.user_id)
    # ragbits desktop's own mark is its pixel rabbit; any other application shows its initial.
    initial = html.escape((name.strip()[:1] or "?").upper())
    app_mark = _RABBIT if name == "ragbits desktop" else initial
    title = f"Connect {row.get('client_name') or 'an application'}"
    body = (
        f"<div class='pair'><span class='mark'>{app_mark}</span>"
        "<svg width='18' height='18' viewBox='0 0 256 256' aria-hidden='true'><path fill='none' stroke='currentColor'"
        " stroke-width='12' stroke-linecap='round' stroke-linejoin='round' d='M176 144l32 32-32 32M48 176h160M80 112"
        " 48 80l32-32M208 80H48'/></svg><span class='mark project'>R</span></div>"
        f"<div class='lead'><h1>{html.escape(title)}</h1>"
        f"<p><b>{client}</b> wants to act as you on this project, with everything you can reach here.</p></div>"
        "<dl>"
        f"<dt>Signed in as</dt><dd>{who}</dd>"
        f"<dt>Endpoint</dt><dd class='code'>{html.escape(row['resource'])}</dd>"
        f"<dt>Returns to</dt><dd class='code'>{html.escape(destination)}</dd>"
        "</dl>"
        "<p class='note'>Only allow applications you trust. You can sign out of them by revoking their access"
        " with an operator.</p>"
        f"<form method='post' action='{AUTHORIZE_PATH}'>"
        f"<input type='hidden' name='request' value='{html.escape(request_id)}'>"
        "<div class='actions'>"
        "<button type='submit' name='decision' value='deny'>Deny</button>"
        "<button type='submit' name='decision' value='allow' class='primary'>Allow</button>"
        "</div></form>"
    )
    response = _page(title, body, heading=False, brand=False)
    # no-referrer can serialize a form POST's Origin as "null", which our CSRF check
    # correctly rejects. Keep the origin for this same-origin form without sending
    # the consent URL to the client's cross-origin callback.
    response.headers["Referrer-Policy"] = "same-origin"
    return response


def _sign_in_page(request: Request, request_id: str) -> HTMLResponse:
    """Links to the launcher's sign-in, each returning here (ADR 0195: sign-in is the launcher's)."""
    back = f"{AUTHORIZE_PATH}?request={quote(request_id)}"
    description = getattr(request.app.state, "authentication", None) or {}
    links = []
    for provider in description.get("providers", ()):
        name = str(provider.get("name") or "")
        label = html.escape(str(provider.get("display_name") or name))
        if provider.get("kind") == "credentials":
            # The launcher's password form returns to a relative path from its own sign-in page.
            href = f"/admin/?{urlencode({'return_to': back})}"
        else:
            href = f"/api/auth/login/{quote(name, safe='')}?{urlencode({'application': 'true', 'return_to': back})}"
        links.append(f"<a class='button' href='{html.escape(href)}'>Continue with {label}</a>")
    if not links:
        links.append(f"<a class='button primary' href='{html.escape(back)}'>I have signed in — continue</a>")
    body = (
        "<p class='note'>Sign in to this project first; you will come back here to decide whether to connect"
        " the application.</p>"
        f"<div class='actions'>{''.join(links)}</div>"
    )
    return _page("Sign in to continue", body)


# --- plumbing --------------------------------------------------------------------------------------


def _caller(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _same_origin(request: Request) -> bool:
    """A decision posted from another site is refused: the browser names the page's origin, and it must
    be this server's. A client that sends no ``Origin`` (an old browser) is let through on the request
    id alone, which only the signed-in person's page holds."""
    origin = request.headers.get("origin")
    if origin is None or origin == "null":
        return origin is None
    own = urlparse(base_url())
    return origin.rstrip("/").lower() == f"{own.scheme}://{own.netloc}".lower()


async def _bounded_body(request: Request) -> bytes:
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Request body too large")
    return body


async def _bounded_form(request: Request) -> dict[str, str]:
    body = await _bounded_body(request)
    parsed = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items() if values}


async def _bounded_json(request: Request) -> dict[str, Any]:
    body = await _bounded_body(request)
    try:
        parsed = json.loads(body or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="Body is not JSON") from None
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="Body is not a JSON object")
    return parsed


def authorization_server_router() -> APIRouter:
    router = APIRouter(tags=["auth"])
    router.add_api_route(METADATA_PATH, lambda: JSONResponse(metadata()), methods=["GET"], include_in_schema=False)
    router.add_api_route(REGISTER_PATH, register, methods=["POST"], include_in_schema=False)
    router.add_api_route(AUTHORIZE_PATH, authorize_page, methods=["GET"], include_in_schema=False)
    router.add_api_route(AUTHORIZE_PATH, authorize_decision, methods=["POST"], include_in_schema=False)
    router.add_api_route(TOKEN_PATH, token, methods=["POST"], include_in_schema=False)
    router.add_api_route(REVOKE_PATH, revoke, methods=["POST"], include_in_schema=False)
    return router
