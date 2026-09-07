"""What one OAuth2/OIDC issuer is, as far as this package is concerned.

A provider holds the three endpoints, the shape of the userinfo it answers with, and the three
things issuers genuinely disagree about: how the token endpoint wants the client authenticated,
what tenant its users belong to, and where a session is ended upstream. Each of those was Google's
answer written into shared code until a second issuer arrived; each is now the provider's, so a
third is a value rather than a branch (ADR 0051).
"""

from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import urlencode

from .credentials import normalize_email
from .types import User

#: The only values that count as an issuer asserting "yes". Anything else — including the strings
#: ``"false"``, ``"0"`` and ``"no"`` — is a no.
_TRUE_CLAIMS = frozenset({"true", "1"})


def claim_is_true(value: object) -> bool:
    """Whether an issuer's boolean-ish claim actually asserts truth.

    ``bool()`` is the wrong tool and the reason this exists: every non-empty string is truthy in
    Python, so ``bool("false")`` is ``True``. An issuer that spells ``email_verified`` as the JSON
    *string* ``"false"`` — some do, and a SAML-to-OIDC bridge is the usual culprit — would then have
    its unverified users adopt pre-created grants (ADR 0048), which is the one thing that check
    exists to prevent.

    Deliberately an allowlist, not a denylist: a value nobody anticipated reads as *unverified*.
    The cost of a false negative is a grant that stays claimable; the cost of a false positive is
    someone else's roles.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):  # 1/0 from an issuer that sends numbers
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_CLAIMS
    return False


#: What every OAuth2 authorization request here asks for beyond the required parameters. ``prompt``
#: is standard (OIDC Core §3.1.2.1); anything vendor-specific belongs in a provider's own
#: ``authorize_params`` rather than in the shared URL builder, where an issuer that does not know
#: the parameter is entitled to reject the request.
DEFAULT_AUTHORIZE_PARAMS: dict[str, str] = {"prompt": "select_account"}

#: How the token endpoint wants this client authenticated. ``basic`` is HTTP Basic with the client
#: id and secret as the userinfo pair (``client_secret_basic``); ``body`` puts them in the form
#: (``client_secret_post``). OAuth 2.0 §2.3.1 makes Basic the method a server MUST support and the
#: body form the one it MAY, and OIDC Discovery §3 makes Basic the meaning of an issuer that says
#: nothing. Issuers differ in what they actually accept, and a wrong guess fails the exchange with
#: an ``invalid_client`` no caller can act on — so it is read from the issuer's own metadata rather
#: than assumed (ADR 0051).
TokenAuth = Literal["basic", "body"]

#: What an upstream sign-out endpoint calls the URL to come back to. ``post_logout_redirect_uri`` is
#: the one OpenID Connect RP-Initiated Logout 1.0 §2 defines, and the default; ``logout_uri`` is the
#: older spelling AWS Cognito also accepts. An endpoint that took one will ignore or reject the
#: other, so it is named per provider rather than guessed.
SignOutReturnParam = Literal["post_logout_redirect_uri", "logout_uri"]


def isolated_tenant(user: User) -> str:
    """The safe default: this user shares a tenant with nobody. For a provider with no trustworthy
    signal for a wider boundary."""
    return user.user_id


def derive_tenant_key(user: User) -> str:
    """Google's rule: the Workspace hosted domain (shared by every member of that org) when present
    *and* verified, else the user's own id — so a personal account is a tenant of one by
    construction, and an unverified address is never a basis for a shared tenant.

    Lives here rather than in :mod:`rb2.auth.backends` because it is one provider's answer, not
    the backend's — see :meth:`OAuth2Provider.tenant_key_for` (ADR 0045, extended by ADR 0051).
    """
    hd = user.metadata.get("hd")
    if hd and claim_is_true(user.metadata.get("verified_email")):
        return str(hd)
    return isolated_tenant(user)


class OAuth2Provider:
    def __init__(
        self,
        *,
        name: str,
        display_name: str,
        authorize_url: str,
        token_url: str,
        user_info_url: str,
        scopes: list[str],
        user_factory: Callable[[dict[str, Any]], User],
        authorize_params: dict[str, str] | None = None,
        token_auth: TokenAuth = "basic",
        tenant_from: Callable[[User], str] = isolated_tenant,
        end_session_url: str | None = None,
        end_session_return_param: SignOutReturnParam = "post_logout_redirect_uri",
    ) -> None:
        self._name = name
        self._display_name = display_name
        self._authorize_url = authorize_url
        self._token_url = token_url
        self._user_info_url = user_info_url
        self._scopes = scopes
        self._user_factory = user_factory
        self._authorize_params = dict(DEFAULT_AUTHORIZE_PARAMS if authorize_params is None else authorize_params)
        self._token_auth: TokenAuth = token_auth
        self._tenant_from = tenant_from
        self._end_session_url = end_session_url
        self._end_session_return_param: SignOutReturnParam = end_session_return_param

    @property
    def name(self) -> str:
        return self._name

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def authorize_url(self) -> str:
        return self._authorize_url

    @property
    def token_url(self) -> str:
        return self._token_url

    @property
    def user_info_url(self) -> str:
        return self._user_info_url

    @property
    def authorize_params(self) -> dict[str, str]:
        """Extra query parameters for the authorization request, copied so a caller cannot mutate
        the provider's own. Never carries ``client_id``/``redirect_uri``/``response_type``/
        ``scope``/``state``: those are the request itself, and a provider that could override them
        could quietly redirect a sign-in somewhere else."""
        return dict(self._authorize_params)

    @property
    def scope(self) -> str:
        return " ".join(self._scopes)

    @property
    def token_auth(self) -> TokenAuth:
        """How this issuer's token endpoint wants the client authenticated — see :data:`TokenAuth`."""
        return self._token_auth

    def create_user_from_data(self, user_data: dict[str, Any]) -> User:
        return self._user_factory(user_data)

    def tenant_key_for(self, user: User) -> str:
        """The tenant this user belongs to, decided once at sign-in and never re-derived (ADR 0045).

        The rule is the provider's because the claim under it is: ``hd`` is Google's and means
        nothing anywhere else, so an issuer without it needs a different answer rather than Google's
        answer returning its fallback for every one of its users.
        """
        return self._tenant_from(user)

    def sign_out_url(self, *, client_id: str, return_to: str) -> str | None:
        """Where the browser must go to end the session *at the issuer*, or ``None`` when this
        provider keeps none of its own.

        Deleting the local session row is not a sign-out for an issuer that holds a cookie: the next
        sign-in is answered from it with no prompt and the user is back where they were, which reads
        as a button that does nothing. Both spellings of the return parameter also require
        ``return_to`` to be registered at the issuer, so a URL this builds is only as good as what
        the operator registered there.
        """
        if not self._end_session_url:
            return None
        params = {"client_id": client_id, self._end_session_return_param: return_to}
        return f"{self._end_session_url}?{urlencode(params)}"


def _google_user_factory(user_data: dict[str, Any]) -> User:
    user_id = user_data.get("id")
    email = user_data.get("email")
    if not user_id:
        raise ValueError(f"Google userinfo missing required field 'id': {list(user_data.keys())}")
    if not email:
        raise ValueError(f"Google userinfo missing required field 'email' for user {user_id}")
    # The account is the address, not ``google_<sub>`` (ADR 0069): one person is one row whichever
    # provider they arrive through. The opaque id rides along as ``subject``, which is what
    # ``auth/identities`` keys on and what survives the person changing their display address at
    # the issuer.
    return User(
        user_id=normalize_email(str(email)),
        subject=str(user_id),
        username=str(email).split("@")[0],
        email=str(email),
        full_name=str(user_data["name"]) if user_data.get("name") else None,
        groups=[],
        metadata={
            "provider": "google",
            "picture": user_data.get("picture"),
            # Normalized here rather than stored raw: everything downstream reads this key as a
            # boolean, and a string sneaking through is the coercion bug `claim_is_true` records.
            "verified_email": claim_is_true(user_data.get("verified_email")),
            "hd": user_data.get("hd"),
        },
    )


GoogleOAuth2Provider = OAuth2Provider(
    name="google",
    display_name="Google",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    user_info_url="https://www.googleapis.com/oauth2/v2/userinfo",
    scopes=["openid", "email", "profile"],
    user_factory=_google_user_factory,
    # ``access_type=online`` is Google's own spelling for "no refresh token, this is a login" —
    # kept here, with the provider it belongs to, rather than in the shared URL builder.
    authorize_params={"prompt": "select_account", "access_type": "online"},
    # Google accepts either method; the body form is what this package has always sent it, and
    # changing a working flow is not this decision's business.
    token_auth="body",
    tenant_from=derive_tenant_key,
)
