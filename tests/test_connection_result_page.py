"""The app-owned connection result page (ADR 0224): with ``connections(result_page=...)`` the OAuth
callback keeps its outcome under a one-time id and sends the popup to the app's page, which reads
the outcome once. Without it, the callback renders its own page exactly as before."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.auth import extension as auth_extension
from rb2.connections import GOOGLE, ConnectionGrantStore, OAuth2Resolver, connections
from rb2.connections.router import UNVERIFIED_RESULT
from rb2.connections.store import POPUP_RESULTS
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

_SECRET = "test-result-page-secret"
_SCOPE = "https://www.googleapis.com/auth/calendar.events"
_RESULT_PAGE = "/connections/result"
_BASE_URL = "http://localhost:8100"
#: Shaped like a state this server mints, but never minted.
_UNKNOWN_STATE = "never-minted-state-0123456789abcdef"


def _app(db_conn, result_page: str | None):
    ext = connections(result_page=result_page)
    ext.add(
        "google-calendar",
        display_name="Google Calendar",
        resolver=OAuth2Resolver(provider=GOOGLE, scopes=[_SCOPE]),
        credential_only=True,
    )
    return build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={"auth": auth_extension(), "web": WebChannel().extension(), "connections": ext},
    )


@pytest.fixture(autouse=True)
def launcher_identity(application_launcher):
    return application_launcher


@pytest.fixture
def env(monkeypatch, tenant):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _SECRET)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", _BASE_URL)
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)


@pytest.fixture
def client(env, db_conn):
    with TestClient(_app(db_conn, _RESULT_PAGE), follow_redirects=False) as client:
        yield client


@pytest.fixture
def user() -> str:
    return f"google_conn_{uuid.uuid4().hex[:8]}"


def _result_id(response: httpx.Response) -> str:
    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == f"{_BASE_URL}{_RESULT_PAGE}"
    query = parse_qs(location.query)
    assert set(query) == {"result"}
    return query["result"][0]


def _authorize(client: TestClient, user: str) -> str:
    response = client.get(
        "/api/connections/google-calendar/authorize",
        params={"return_to": "http://localhost:5173/"},
        headers=signed_user_headers(user, user),
    )
    return response.json()["state"]


def _declined(client: TestClient, user: str) -> httpx.Response:
    state = _authorize(client, user)
    return client.get(f"/api/connections/callback?error=access_denied&state={state}")


def _popup_result_count(db_conn) -> int:
    with db_conn.read() as view:
        return len(view.prefix(POPUP_RESULTS))


def test_a_declined_callback_redirects_to_the_result_page_without_the_reason_in_the_url(client, user):
    response = _declined(client, user)

    result_id = _result_id(response)
    assert "declined" not in response.headers["location"]
    result = client.get(f"/api/connections/results/{result_id}").json()
    assert result["ok"] is False
    assert result["reason"]


@pytest.mark.parametrize("state", [_UNKNOWN_STATE, "short", "not a token at all, far too odd"])
def test_an_unverified_callback_writes_nothing_and_reads_as_an_expired_link(client, db_conn, state):
    before = _popup_result_count(db_conn)

    response = client.get("/api/connections/callback", params={"code": "x", "state": state})

    assert _result_id(response) == UNVERIFIED_RESULT
    assert (response.headers["cache-control"], response.headers["referrer-policy"]) == ("no-store", "no-referrer")
    assert _popup_result_count(db_conn) == before
    result = client.get(f"/api/connections/results/{UNVERIFIED_RESULT}")
    assert result.json()["ok"] is False
    assert "expired or was already used" in result.json()["reason"]
    assert result.headers["cache-control"] == "no-store"


def test_a_successful_callback_reports_the_connection_and_the_opener_origin(client, user):
    with respx.mock(assert_all_called=False) as provider:
        provider.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(
                200,
                json={"access_token": "a", "refresh_token": "r", "expires_in": 3600, "scope": _SCOPE},
            )
        )
        state = _authorize(client, user)
        response = client.get(f"/api/connections/callback?code=fake&state={state}")

    result = client.get(f"/api/connections/results/{_result_id(response)}").json()
    assert result == {
        "ok": True,
        "connection_id": "google-calendar",
        "reason": None,
        "origin": "http://localhost:5173",
        "return_to": "http://localhost:5173/",
    }


def test_a_result_reads_the_same_until_it_expires_and_is_never_cached(client, user):
    result_id = _result_id(_declined(client, user))

    first = client.get(f"/api/connections/results/{result_id}")
    second = client.get(f"/api/connections/results/{result_id}")

    assert first.json() == second.json()
    assert first.headers["cache-control"] == "no-store"


def test_a_callback_on_another_origin_still_lands_on_the_apps_origin(client):
    response = client.get(f"https://slack.example/api/connections/callback?code=x&state={_UNKNOWN_STATE}")

    assert response.headers["location"].startswith(f"{_BASE_URL}{_RESULT_PAGE}?result=")


def test_a_result_that_cannot_be_kept_falls_back_to_the_plain_page(client, user, monkeypatch):
    async def fail(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(ConnectionGrantStore, "save_popup_result", fail)

    response = _declined(client, user)

    assert response.status_code == 200
    assert "window.close()" not in response.text


def test_the_sweep_removes_expired_results(client, db_conn, user):
    result_id = _result_id(_declined(client, user))
    with db_conn.write_sync() as txn:
        row = txn.get(POPUP_RESULTS, (result_id,))
        row["expires_at"] = datetime.now(timezone.utc) - timedelta(minutes=1)
        txn.put(POPUP_RESULTS, (result_id,), row)

    asyncio.run(ConnectionGrantStore(db_conn).cleanup_expired())

    with db_conn.read() as view:
        assert view.get(POPUP_RESULTS, (result_id,)) is None


def test_an_expired_result_is_not_returned(client, db_conn, user):
    result_id = _result_id(_declined(client, user))
    with db_conn.write_sync() as txn:
        row = txn.get(POPUP_RESULTS, (result_id,))
        row["expires_at"] = datetime.now(timezone.utc) - timedelta(minutes=1)
        txn.put(POPUP_RESULTS, (result_id,), row)

    assert client.get(f"/api/connections/results/{result_id}").status_code == 404


@pytest.mark.parametrize("result_page", [_RESULT_PAGE, None])
def test_the_connecting_page_is_the_apps_when_it_has_one(env, db_conn, result_page):
    with TestClient(_app(db_conn, result_page), follow_redirects=False) as client:
        response = client.get("/api/connections/connecting")

    if result_page:
        assert response.status_code == 303
        assert response.headers["location"] == f"{_BASE_URL}{_RESULT_PAGE}?state=connecting"
    else:
        assert response.status_code == 200
        assert "Connecting" in response.text


def test_without_a_result_page_the_callback_renders_its_own_page(env, db_conn):
    with TestClient(_app(db_conn, None), follow_redirects=False) as client:
        response = client.get(f"/api/connections/callback?code=x&state={_UNKNOWN_STATE}")

    assert response.status_code == 200
    assert "expired or was already used" in response.text


@pytest.mark.parametrize(
    "result_page",
    ["https://elsewhere.example/result", "//elsewhere.example/result", "result", "/a?b=c", "/a?", "/a#", "/a\\b"],
)
def test_a_result_page_must_be_a_plain_path_on_this_server(result_page):
    with pytest.raises(ValueError):
        connections(result_page=result_page)


def test_the_plain_page_sends_a_same_tab_consent_back_where_it_started(env, db_conn, user):
    with TestClient(_app(db_conn, None), follow_redirects=False) as client:
        with respx.mock(assert_all_called=False) as provider:
            provider.post("https://oauth2.googleapis.com/token").mock(
                return_value=httpx.Response(
                    200, json={"access_token": "a", "refresh_token": "r", "expires_in": 3600, "scope": _SCOPE}
                )
            )
            ok = client.get(f"/api/connections/callback?code=fake&state={_authorize(client, user)}")
        declined = client.get(f"/api/connections/callback?error=access_denied&state={_authorize(client, user)}")

    assert 'location.replace("http://localhost:5173/")' in ok.text
    assert "href='http://localhost:5173/'" in declined.text
    assert "location.replace" not in declined.text
