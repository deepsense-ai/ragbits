"""The Slack channel on the console's Channels page (ADR 0182): a channel added before its Slack app
exists serves nothing and shows the manifest to create the app from; a configured one shows its
credentials as set, never their values, and the manifest carries the account link's user scopes."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from rb2.connections import connections
from rb2.serve.app import build_fastapi_app
from rb2.slack import (
    DEFAULT_USER_SCOPES,
    LINK_USER_SCOPES,
    Listener,
    RotatingBotToken,
    declare_connection,
    slack,
)

CHANNELS = "/api/console/channels"
BASE = "https://ragbits.example.com/travel"


class FakeSlackClient:
    async def bot_user_id(self) -> str:
        return "UBOT"


@pytest.fixture(autouse=True)
def public_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASE_URL", BASE)
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")


def described(client: TestClient, launcher) -> dict:
    listed = client.get(CHANNELS, headers=launcher.headers("channels-read")).json()["channels"]
    (entry,) = [channel for channel in listed if channel["id"] == "slack"]
    return entry


def serve(db_conn, **extensions) -> TestClient:
    return TestClient(build_fastapi_app(adapters={}, db=db_conn, extensions=extensions))


def manifest_of(entry: dict) -> dict:
    (file,) = entry["files"]
    return json.loads(file["content"])


def test_a_channel_added_before_its_slack_app_serves_nothing_and_shows_the_manifest(db_conn, launcher) -> None:
    with serve(db_conn, slack=slack(app_name="Travel")) as client:
        entry = described(client, launcher)
        assert client.post("/slack/events", content=b"{}").status_code == 404
    assert entry["parts"] == ["routes"]

    facts = {fact["label"]: fact["value"] for fact in entry["facts"]}
    assert facts["Signing secret"] is None and facts["Bot token"] is None and facts["Workspace"] is None
    assert any("No Slack app is configured" in problem for problem in entry["problems"])
    manifest = manifest_of(entry)
    assert manifest["display_information"]["name"] == "Travel"
    assert manifest["settings"]["event_subscriptions"]["request_url"] == f"{BASE}/slack/events"
    assert manifest["oauth_config"]["redirect_urls"] == [f"{BASE}/api/connections/callback"]
    assert manifest["settings"]["token_rotation_enabled"] is False


def test_a_configured_channel_shows_its_credentials_as_set_and_the_link_in_the_manifest(db_conn, launcher) -> None:
    conns = connections()
    declare_connection(conns, client_id="client-id", client_secret="client-secret")
    channel = slack(
        signing_secret="sig-value", bot_token="xoxb-value", team_id="T1", client_factory=lambda _: FakeSlackClient()
    )
    with serve(db_conn, connections=conns, slack=channel) as client:
        entry = described(client, launcher)

    assert "sig-value" not in json.dumps(entry) and "xoxb-value" not in json.dumps(entry)
    facts = {fact["label"]: fact for fact in entry["facts"]}
    assert facts["Bot token"]["value"] == "set" and facts["Bot token"]["secret"]
    assert facts["Workspace"]["value"] == "T1"
    manifest = manifest_of(entry)
    assert manifest["oauth_config"]["redirect_urls"] == [f"{BASE}/api/connections/callback"]
    assert manifest["oauth_config"]["scopes"]["user"] == list(dict.fromkeys([*LINK_USER_SCOPES, *DEFAULT_USER_SCOPES]))
    assert {endpoint["url"] for endpoint in entry["endpoints"]} == {
        f"{BASE}/slack/events",
        f"{BASE}/slack/interactions",
        f"{BASE}/api/connections/callback",
    }
    assert manifest["settings"]["interactivity"]["request_url"] == f"{BASE}/slack/interactions"
    assert manifest["settings"]["token_rotation_enabled"] is False


def test_a_channel_with_a_rotating_bot_token_generates_an_app_with_rotation_on(db_conn, launcher) -> None:
    tokens = RotatingBotToken(client_id="client-id", client_secret="client-secret", refresh_token="xoxe-1")
    channel = slack(
        signing_secret="sig-value", bot_token=tokens, team_id="T1", client_factory=lambda _: FakeSlackClient()
    )
    with serve(db_conn, slack=channel) as client:
        entry = described(client, launcher)

    assert {fact["label"]: fact for fact in entry["facts"]}["Bot token"]["value"] == "set"
    assert manifest_of(entry)["settings"]["token_rotation_enabled"] is True


def test_the_create_app_link_carries_the_manifest(db_conn, launcher) -> None:
    with serve(db_conn, slack=slack()) as client:
        entry = described(client, launcher)
    create = next(link for link in entry["links"] if "new_app=1" in link["url"])
    (passed,) = parse_qs(urlparse(create["url"]).query)["manifest_json"]
    assert json.loads(passed) == manifest_of(entry)


@pytest.mark.parametrize("given", [{"signing_secret": "s"}, {"bot_token": "xoxb", "team_id": "T1"}])
def test_some_credentials_but_not_all_are_refused(given: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="the Slack channel needs"):
        slack(**given)


class Reactions(Listener):
    bot_events = ("reaction_added", "message.channels")
    bot_scopes = ("reactions:read",)


def test_a_listeners_events_and_scopes_are_asked_for_in_the_manifest(db_conn, launcher) -> None:
    channel = slack(
        signing_secret="sig-value",
        bot_token="xoxb-value",
        team_id="T1",
        listeners=[Reactions()],
        client_factory=lambda _: FakeSlackClient(),
    )
    with serve(db_conn, slack=channel) as client:
        manifest = manifest_of(described(client, launcher))

    events = manifest["settings"]["event_subscriptions"]["bot_events"]
    assert "reaction_added" in events and events.count("message.channels") == 1
    assert "reactions:read" in manifest["oauth_config"]["scopes"]["bot"]


class AppRotatedToken:
    rotates = True

    async def token(self) -> str:
        return "xoxb-rotated"


def test_any_provider_that_rotates_keeps_rotation_on_in_the_manifest(db_conn, launcher) -> None:
    channel = slack(
        signing_secret="sig-value",
        bot_token=AppRotatedToken(),
        team_id="T1",
        client_factory=lambda _: FakeSlackClient(),
    )
    with serve(db_conn, slack=channel) as client:
        assert manifest_of(described(client, launcher))["settings"]["token_rotation_enabled"] is True


@pytest.mark.parametrize("configured", [False, True])
def test_a_tunnel_changes_slack_urls_without_changing_local_sign_in(db_conn, launcher, monkeypatch, configured):
    from rb2.config import base_url, base_url_is_local

    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    tunnel = "https://slack.example.com/dev"
    conns = connections()
    declare_connection(conns, client_id="client", client_secret="secret")
    credentials = {"signing_secret": "sig", "bot_token": "xoxb", "team_id": "T1"} if configured else {}
    channel = slack(
        public_url=tunnel + "/",
        callback_on_public_url=True,
        tenant="test-tenant",
        client_factory=lambda _: FakeSlackClient(),
        **credentials,
    )
    with serve(db_conn, connections=conns, slack=channel) as client:
        entry = described(client, launcher)
    manifest = manifest_of(entry)
    assert manifest["settings"]["event_subscriptions"]["request_url"] == tunnel + "/slack/events"
    assert manifest["settings"]["interactivity"]["request_url"] == tunnel + "/slack/interactions"
    assert manifest["oauth_config"]["redirect_urls"] == [tunnel + "/api/connections/callback"]
    assert {endpoint["url"] for endpoint in entry["endpoints"]} == {
        tunnel + "/slack/events",
        tunnel + "/slack/interactions",
        tunnel + "/api/connections/callback",
    }
    assert not any("HTTPS" in problem for problem in entry["problems"])
    if configured:
        assert entry["problems"] == []
    assert base_url() == "http://localhost:8000"
    assert base_url_is_local()


def test_a_public_webhook_route_leaves_the_account_link_callback_on_base_url(db_conn, launcher, monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://hostapp.intra.example")
    public = "https://slack-hooks.example.com"
    conns = connections()
    declare_connection(conns, client_id="client", client_secret="secret")
    channel = slack(public_url=public, tenant="test-tenant", client_factory=lambda _: FakeSlackClient())
    with serve(db_conn, connections=conns, slack=channel) as client:
        entry = described(client, launcher)
    manifest = manifest_of(entry)
    assert manifest["settings"]["event_subscriptions"]["request_url"] == public + "/slack/events"
    assert manifest["oauth_config"]["redirect_urls"] == ["https://hostapp.intra.example/api/connections/callback"]
    assert not any("HTTPS" in problem for problem in entry["problems"])


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://tunnel.example",
        "/relative",
        "https://user:pass@host",
        "https://host?x=1",
        "https://host#x",
        " https://host",
        "https://host:bad",
    ],
)
def test_an_invalid_slack_public_url_is_refused_even_before_credentials(url):
    with pytest.raises(ValueError):
        slack(public_url=url)
