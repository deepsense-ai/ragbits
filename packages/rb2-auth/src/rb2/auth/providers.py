from collections.abc import Callable
from typing import Any

from .types import User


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
    ) -> None:
        self._name = name
        self._display_name = display_name
        self._authorize_url = authorize_url
        self._token_url = token_url
        self._user_info_url = user_info_url
        self._scopes = scopes
        self._user_factory = user_factory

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
            "verified_email": user_data.get("verified_email"),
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
)
