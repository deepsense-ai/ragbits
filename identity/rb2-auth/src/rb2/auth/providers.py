from collections.abc import Callable
from typing import Any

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
    ) -> None:
        self._name = name
        self._display_name = display_name
        self._authorize_url = authorize_url
        self._token_url = token_url
        self._user_info_url = user_info_url
        self._scopes = scopes
        self._user_factory = user_factory
        self._authorize_params = dict(DEFAULT_AUTHORIZE_PARAMS if authorize_params is None else authorize_params)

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

    def create_user_from_data(self, user_data: dict[str, Any]) -> User:
        return self._user_factory(user_data)


def _google_user_factory(user_data: dict[str, Any]) -> User:
    user_id = user_data.get("id")
    email = user_data.get("email")
    if not user_id:
        raise ValueError(f"Google userinfo missing required field 'id': {list(user_data.keys())}")
    if not email:
        raise ValueError(f"Google userinfo missing required field 'email' for user {user_id}")
    return User(
        user_id=f"google_{user_id}",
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
)
