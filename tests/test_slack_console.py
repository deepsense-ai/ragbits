"""The Slack channel on the console's Channels page (ADR 0182): a channel added before its Slack app
exists serves nothing and shows the manifest to create the app from; a configured one shows its
credentials as set, never their values, and the manifest carries the account link's user scopes."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from rb2.serve.app import build_fastapi_app
from rb2.connections import connections
from rb2.slack import DEFAULT_USER_SCOPES, LINK_USER_SCOPES, declare_connection, slack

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
        f"{BASE}/api/connections/callback",
    }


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
