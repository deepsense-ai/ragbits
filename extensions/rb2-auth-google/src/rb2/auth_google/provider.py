"""Google as an OAuth2/OIDC issuer: its endpoints, its claims and its tenant rule.

Constants rather than discovery, because Google's are known — asking an operator to copy them out of
someone's documentation is asking them to get one wrong (ADR 0050's argument).
"""

from typing import Any

from rb2.auth import OAuth2Provider, User, claim_is_true, isolated_tenant
from rb2.auth.credentials import normalize_email


def derive_tenant_key(user: User) -> str:
    """Google's rule: the Workspace hosted domain (shared by every member of that org) when present
    *and* verified, else the user's own id — so a personal account is a tenant of one by
    construction, and an unverified address is never a basis for a shared tenant (ADR 0045, 0051).
    """
    hd = user.metadata.get("hd")
    if hd and claim_is_true(user.metadata.get("verified_email")):
        return str(hd)
    return isolated_tenant(user)


def google_id_token_factory(claims: dict[str, Any]) -> User:
    """A user from Google's *verified* ID-token claims (ADR 0072).

    The spellings are the OIDC ones — ``sub``, ``email_verified`` — not the ones the userinfo
    endpoint answered with, because that endpoint is not read. ``hd`` is Google's Workspace-domain
    claim, and :func:`derive_tenant_key` turns it into a tenant *shared* by everyone who carries it.
    """
    subject = claims.get("sub")
    email = claims.get("email")
    if not subject:
        raise ValueError(f"the Google id token is missing the required claim 'sub': {sorted(claims)}")
    if not email:
        raise ValueError(f"the Google id token is missing the required claim 'email' for subject {subject}")
    # The account is the address, not ``google_<sub>`` (retired record 0069; current contract: ADR 0237): one
    # person is one row whichever provider they arrive through. The opaque id rides along as ``subject``.
    return User(
        user_id=normalize_email(str(email)),
        subject=str(subject),
        username=str(email).split("@")[0],
        email=str(email),
        full_name=str(claims["name"]) if claims.get("name") else None,
        groups=[],
        metadata={
            "provider": "google",
            "picture": claims.get("picture"),
            # Normalized here rather than stored raw: everything downstream treats this key as a
            # boolean, and a string sneaking through is the coercion bug `claim_is_true` records.
            "verified_email": claim_is_true(claims.get("email_verified")),
            "hd": claims.get("hd"),
        },
    )


GoogleOAuth2Provider = OAuth2Provider(
    name="google",
    display_name="Google",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    # Both issuer spellings, because Google genuinely mints both and a single-string rule would
    # refuse real tokens at random.
    issuers=("https://accounts.google.com", "accounts.google.com"),
    jwks_url="https://www.googleapis.com/oauth2/v3/certs",
    scopes=["openid", "email", "profile"],
    user_factory=google_id_token_factory,
    # ``access_type=online`` is Google's own spelling for "no refresh token, this is a login".
    authorize_params={"prompt": "select_account", "access_type": "online"},
    # Google accepts either method; the body form is what this package has always sent it.
    token_auth="body",
    tenant_from=derive_tenant_key,
)
