"""The travel examples' sign-in providers — every way into the app, stated as a list.

Shared verbatim by ``pydantic_travel``, ``openai_travel`` and ``claude_travel``, the way the
connected tool classes beside this file are. Adding a provider is a line here and nothing else:
each of the three servers calls :func:`sign_in_providers` and passes the result to
``app.configure([auth(...)])``.

Sharing it is not only about repetition. Every ``redirect_uri`` below is built from ``BASE_URL``,
and each one has to be registered at its issuer *character for character* — so three copies of this
list would be three chances for the examples to drift into three different callback URLs, of which
at most one is registered. One list means one set of URLs to register per origin.

Deleting a provider here removes that way in from the routes, from ``/api/auth/providers``, from the
sign-in screen and from the console's create-user form at once, because all four read this one
registry ([ADR 0049](../../docs/adr/0049-sign-in-providers-are-a-registry-and-identities-are-provider-scoped.md)).

The alternative is to pass nothing (``app.configure([auth()])``) and let the environment decide
(each installed issuer's variables — ``GOOGLE_CLIENT_ID``, ``SLACK_CLIENT_ID``, ``GITHUB_CLIENT_ID`` —
then ``OIDC_ISSUER`` / ``LOCAL_PASSWORD_AUTH``); the two are mutually exclusive,
because which one wins would otherwise be guesswork.

This module imports no agent SDK — like its siblings here, it is framework-only, so all three
examples can use it whichever SDK they serve.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

import rb2
from rb2.auth import (
    AuthConfig,
    OAuth2SignInProvider,
    OidcSignInProvider,
    PasswordSignInProvider,
    SignInProvider,
    oidc_provider_from_env,
)
from rb2.auth.config import oidc_clock_skew_s, oidc_jwks_min_refetch_s
from rb2.auth_google import GoogleOAuth2Provider, ggg_token, ggg_url, google_groups
from rb2.connections.config import google_client_id, google_client_secret

#: The stand-in company IdP: ``examples/_shared/dev_oidc_issuer.py``, started by ``mise run dev``.
#: Not configurable beyond its port — it is this repo's test fixture, and a login that needs no cloud
#: account is the point of it. ``DEV_OIDC_PORT`` is the port ``mise run dev`` found free for it. A
#: *real* issuer goes in the OIDC_* slot below, beside it rather than instead of it, so both can be
#: exercised in one run.
CORP_ISSUER = f"http://localhost:{os.environ.get('DEV_OIDC_PORT') or 9000}"


def sign_in_providers(roles: Sequence[str]) -> list[SignInProvider]:
    """The providers this deployment offers, in the order the sign-in screen renders them.

    ``roles`` is the project's role vocabulary — every name an administrator may assign in the
    console's access panel. Passed in rather than read from the environment here, because half of it
    comes from the connections catalog (ADR 0074) and a vocabulary assembled in two places is a role
    that exists in one of them.

    ``BASE_URL`` is read on every call, not captured at import: the launcher sets it to the URL it
    publishes this agent at, and a callback URL that disagrees with the browser's address is the
    whole of ``redirect_uri_mismatch``.
    """
    base = rb2.config.base_url().rstrip("/")
    providers: list[SignInProvider] = []

    # 1. Google. Skipped rather than half-configured when there is no client: a button that leads
    #    to an error page is worse than no button.
    if google_client_id() and google_client_secret():
        groups_url = ggg_url()
        providers.append(
            OAuth2SignInProvider(
                AuthConfig(
                    provider=GoogleOAuth2Provider,
                    client_id=google_client_id(),
                    client_secret=google_client_secret(),
                    redirect_uri=f"{base}/api/auth/callback/google",
                    groups_for=google_groups(groups_url, ggg_token()) if groups_url else None,
                    roles=tuple(roles),
                )
            )
        )

    # 2. Company SSO — the dev issuer, so there is always one OIDC login to drive with no account
    #    anywhere. Endpoints come from its discovery document like any other (ADR 0050).
    providers.append(
        OidcSignInProvider(
            name="corp",
            display_name="Company SSO",
            issuer=CORP_ISSUER,
            client_id="demo-client",
            client_secret="demo-secret",
            redirect_uri=f"{base}/api/auth/callback/corp",
            # The two knobs worth turning while poking at the dev issuer: a restart there is a key
            # rotation, and the refetch floor decides how soon the new key is picked up (ADR 0059).
            clock_skew_s=oidc_clock_skew_s(),
            jwks_min_refetch_s=oidc_jwks_min_refetch_s(),
        )
    )

    # 3. A real OpenID Connect issuer — an AWS Cognito user pool, an Okta org, a Keycloak realm.
    #    Skipped rather than half-configured, for the reason Google is. Everything that differs
    #    between issuers is discovered or configured, not coded: the endpoints, whether the token
    #    endpoint wants HTTP Basic, and where to end the session upstream (ADR 0050, ADR 0051).
    #
    #    `OIDC_NAME` is the `{provider}` segment of the route and the redirect_uri, so it must match
    #    the callback URL registered at the issuer — with OIDC_NAME=cognito that is
    #    `{BASE_URL}/api/auth/callback/cognito`.
    #    Built by the same factory the package uses when an app states no providers, so the examples
    #    cannot drift from it — the four ID-token settings (`OIDC_AUDIENCE`, `OIDC_CLOCK_SKEW_S`,
    #    `OIDC_JWKS_TTL_S`, `OIDC_JWKS_MIN_REFETCH_S`, ADR 0059) are read there too.
    if (real_issuer := oidc_provider_from_env()) is not None:
        providers.append(real_issuer)

    # 4. Local username/password, for whoever the IdPs do not cover. Accounts are provisioned from
    #    the console — never self-registration (ADR 0047).
    providers.append(PasswordSignInProvider())

    return providers
