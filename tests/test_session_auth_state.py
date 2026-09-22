"""Compatibility sign-in can store OAuth state outside browser sessions."""

from dataclasses import dataclass
from unittest.mock import AsyncMock, Mock

from ragbits.chat.auth.backends import OAuth2AuthenticationBackend
from ragbits.chat.auth.base import AuthenticationResponse
from ragbits.chat.auth.types import User
from rb2.adapters.ragbits.auth import SessionAuth


@dataclass
class Authorization:
    destination: str


class States:
    def __init__(self):
        self.values = {}

    async def issue_oauth_state(self, provider, state, destination):
        self.values[(provider, state)] = Authorization(destination)

    async def consume_oauth_state(self, provider, state):
        return self.values.pop((provider, state), None)


async def test_explicit_state_store_is_independent_and_consumes_before_exchange():
    states = States()
    backend = Mock(spec=OAuth2AuthenticationBackend)
    backend.provider = Mock()
    backend.provider.name = "google"
    backend.session_store = object()  # No OAuth state methods on the browser store.
    backend.session_expiry_hours = 24
    backend.generate_authorize_url.return_value = ("https://issuer.example/authorize", "issued-state")
    backend.pending_states = {}
    backend.exchange_code_for_token = AsyncMock(return_value="access-canary")
    backend.authenticate_with_oauth2 = AsyncMock(
        return_value=AuthenticationResponse(
            success=True, user=User(user_id="existing-account", username="alice"), session_id="session-canary"
        )
    )
    auth = SessionAuth(
        backend,
        identity=Mock(),
        frontend_url="https://app.example",
        secure_cookie=True,
        oauth_states=states,
    )
    await auth.authorize("google", return_to="/conversation/existing")
    assert await states.consume_oauth_state("other-provider", "issued-state") is None
    first = await auth.callback("google", code="code", state="issued-state")
    second = await auth.callback("google", code="code", state="issued-state")
    assert first.headers["location"] == "https://app.example/conversation/existing"
    assert "session-canary" in first.headers["set-cookie"]
    assert second.headers["location"].endswith("error=invalid_state")
    backend.exchange_code_for_token.assert_awaited_once()
