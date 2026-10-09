"""What one OAuth2/OIDC issuer is, as far as this package is concerned.

A provider holds the endpoints, the shape of the claims its ID token carries, and the three
things issuers genuinely disagree about: how the token endpoint wants the client authenticated,
what tenant its users belong to, and where a session is ended upstream. Each of those was Google's
answer written into shared code until a second issuer arrived; each is now the provider's, so a
third is a value rather than a branch (ADR 0051).
"""

import inspect
from collections.abc import Awaitable, Callable
from typing import Any, Generic, Literal, TypeVar
from urllib.parse import urlencode

from .credentials import normalize_email
from .types import TUser, User

#: The user type a swapped-in factory produces (:meth:`OAuth2Provider.with_user_factory`): typed by
#: the factory handed over, not by the provider it was copied from.
_U = TypeVar("_U", bound=User)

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


class OAuth2Provider(Generic[TUser]):
    """One issuer, typed by the user model its ``user_factory`` produces.

    ``TUser`` is :class:`~rb2.auth.types.User` for the shipped constants and the app's own subclass
    once :meth:`with_user_factory` (or ``OAuth2SignInProvider(..., user_factory=...)``) hands it a
    factory that returns one. Everything the issuer owns stays the same either way.
    """

    def __init__(
        self,
        *,
        name: str,
        display_name: str,
        authorize_url: str,
        token_url: str,
        scopes: list[str],
        user_factory: Callable[[dict[str, Any]], TUser | Awaitable[TUser]],
        issuers: tuple[str, ...],
        jwks_url: str,
        authorize_params: dict[str, str] | None = None,
        token_auth: TokenAuth = "basic",
        tenant_from: Callable[[User], str] = isolated_tenant,
        end_session_url: str | None = None,
        end_session_return_param: SignOutReturnParam = "post_logout_redirect_uri",
    ) -> None:
        # Refused here, at construction, rather than at the first sign-in: a provider that names no
        # issuer or no key set is one no ID token could ever be verified against (ADR 0072), and
        # that is a misconfiguration to fail the boot on, not a user's sign-in an hour later.
        if not issuers or not all(issuers):
            raise ValueError(f"provider {name!r} names no issuer, so no ID token from it could be verified")
        if not jwks_url:
            raise ValueError(f"provider {name!r} names no key set (jwks_url), so no ID token from it could be verified")
        self._name = name
        self._display_name = display_name
        self._authorize_url = authorize_url
        self._token_url = token_url
        self._issuers = issuers
        self._jwks_url = jwks_url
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
    def issuers(self) -> tuple[str, ...]:
        """Every spelling of its own name this issuer's ID tokens may carry, compared exactly.

        Plural because Google mints two — ``https://accounts.google.com`` and the bare host — and a
        single-string rule would refuse real tokens depending on which one arrived.
        """
        return self._issuers

    @property
    def jwks_url(self) -> str:
        """Where this issuer publishes the keys its ID tokens are signed with (ADR 0072)."""
        return self._jwks_url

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

    def create_user_from_data(self, user_data: dict[str, Any]) -> TUser | Awaitable[TUser]:
        """The user this issuer's verified claims describe, as the factory builds it.

        A factory may be a coroutine function: an application that asks a directory who this
        person is before it says what they are here awaits that answer. The caller awaits the
        result when it is awaitable (:func:`resolve_user`).
        """
        return self._user_factory(user_data)

    def with_user_factory(self, user_factory: Callable[[dict[str, Any]], _U | Awaitable[_U]]) -> "OAuth2Provider[_U]":
        """This issuer, producing the user model ``user_factory`` returns.

        A copy, never a mutation: the shipped constants (``GoogleOAuth2Provider``) are shared by every
        app in the process, and an app's user model is that app's business alone. The issuer facts
        (endpoints, keys, token auth, tenant rule, sign-out) are the issuer's and are carried over
        unchanged (ADR 0051); only who turns claims into a user changes.
        """
        return OAuth2Provider(
            name=self._name,
            display_name=self._display_name,
            authorize_url=self._authorize_url,
            token_url=self._token_url,
            scopes=list(self._scopes),
            user_factory=user_factory,
            issuers=self._issuers,
            jwks_url=self._jwks_url,
            authorize_params=dict(self._authorize_params),
            token_auth=self._token_auth,
            tenant_from=self._tenant_from,
            end_session_url=self._end_session_url,
            end_session_return_param=self._end_session_return_param,
        )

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
        return end_session_redirect(
            self._end_session_url,
            client_id=client_id,
            return_param=self._end_session_return_param,
            return_to=return_to,
        )


async def resolve_user(built: TUser | Awaitable[TUser]) -> TUser:
    """What a factory built, awaited when the factory was a coroutine function."""
    if inspect.isawaitable(built):
        return await built
    return built


def end_session_redirect(
    end_session_url: str, *, client_id: str, return_param: SignOutReturnParam, return_to: str
) -> str:
    """The URL a browser is sent to so the *issuer* ends its session too.

    A function rather than only a method so the one caller that has a sign-out URL but no
    discovered endpoints yet — an issuer that is down at logout time, with ``OIDC_SIGN_OUT_URL``
    set — can build the same URL without constructing a provider out of placeholders.
    """
    return f"{end_session_url}?{urlencode({'client_id': client_id, return_param: return_to})}"


def _google_id_token_factory(claims: dict[str, Any]) -> User:
    """A user from Google's *verified* ID-token claims (ADR 0072).

    The spellings are the OIDC ones, not the ones ``oauth2/v2/userinfo`` answered with — ``sub`` not
    ``id``, ``email_verified`` not ``verified_email`` — because that endpoint is no longer read.
    There is deliberately only one factory for this provider: two, one per source, is exactly how a
    claim spelling drifts and how a check ends up guarding the path nobody takes.

    ``hd`` matters more here than the rename suggests. It is Google's Workspace-domain claim, and
    :func:`derive_tenant_key` turns it into a tenant *shared* by everyone who carries it — the outer
    isolation boundary for every conversation and memory row (ADR 0045). Until this change it was
    read off an unsigned REST body; it is now a claim Google signed.
    """
    subject = claims.get("sub")
    email = claims.get("email")
    if not subject:
        raise ValueError(f"the Google id token is missing the required claim 'sub': {sorted(claims)}")
    if not email:
        raise ValueError(f"the Google id token is missing the required claim 'email' for subject {subject}")
    # The account is the address, not ``google_<sub>`` (ADR 0069): one person is one row whichever
    # provider they arrive through. The opaque id rides along as ``subject``, which is what
    # ``auth/identities`` keys on and what survives the person changing their display address at
    # the issuer.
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
            # Carried under the name the rest of this package reads, and normalized here rather than
            # stored raw: everything downstream treats this key as a boolean, and a string sneaking
            # through is the coercion bug `claim_is_true` records.
            "verified_email": claim_is_true(claims.get("email_verified")),
            "hd": claims.get("hd"),
        },
    )


GoogleOAuth2Provider = OAuth2Provider(
    name="google",
    display_name="Google",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    # Constants for the same reason the three endpoints above are constants — Google's are known,
    # and asking an operator to copy them out of someone's documentation is asking them to get one
    # wrong (ADR 0050's argument, applied to two more URLs). Both issuer spellings, because Google
    # genuinely mints both and a single-string rule would refuse real tokens at random.
    issuers=("https://accounts.google.com", "accounts.google.com"),
    jwks_url="https://www.googleapis.com/oauth2/v3/certs",
    scopes=["openid", "email", "profile"],
    user_factory=_google_id_token_factory,
    # ``access_type=online`` is Google's own spelling for "no refresh token, this is a login" —
    # kept here, with the provider it belongs to, rather than in the shared URL builder.
    authorize_params={"prompt": "select_account", "access_type": "online"},
    # Google accepts either method; the body form is what this package has always sent it, and
    # changing a working flow is not this decision's business.
    token_auth="body",
    tenant_from=derive_tenant_key,
)
