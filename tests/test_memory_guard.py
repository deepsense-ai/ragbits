from __future__ import annotations

import pytest
from rb2.memory import WithheldReason
from rb2.memory.guard import CREDENTIAL_WORD_PATTERN, withheld

CREDENTIALS = [
    ("aws-access-key-id", "Keys for the sandbox: AKIAIOSFODNN7EXAMPLE"),
    ("github-token", "My token is ghp_" + "aB3" * 12),
    ("slack-token", "Bot token xoxb-1234567890-abcdefghij"),
    ("stripe-key", "Use sk_live_4eC39HqLyjWDarjtT1zdp7dc for billing"),
    ("anthropic-key", "My key is sk-ant-api03-abcdefghijklmnop1234"),
    ("openai-key", "OpenAI key sk-proj-abcdefghijklmnopqrstuvwx"),
    ("google-api-key", "Maps key AIza" + "B" * 35),
    ("jwt", "Session eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.c2lnbmF0dXJl"),
    ("dsn-password", "The database is postgres://app:hunter22@db.internal/prod"),
    ("http-authorization", "Send Authorization: Bearer abcdefgh12345678"),
    ("credential-assignment", "my password: hunter2222"),
    (
        "private-key",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKj34GkxFhD90vcNLYLInFEX6Ppy1tPf9Cnzj4p4WGeKLs1Pt8Qu\n"
        "-----END RSA PRIVATE KEY-----",
    ),
]

NAMING_A_CREDENTIAL = [
    "my password is hunter2",
    "My PIN is 1234",
    "The wifi password for the office is Sunset2024",
    "Remember the passcode 4471 for the side door",
    "The pin code for the printer is 0000",
    "Our API key lives in the team vault",
    "My bank credentials are in the top drawer",
    "Uses 1Password as their password manager",
    "Their team rotates API keys every 90 days",
    "Asks for a password reset link when locked out",
]

KEPT = [
    "Prefers tables over prose",
    "Prefers concise answers",
    "Works on token_count reporting",
    "Mieszka w Krakowie i pracuje zdalnie w piątki",
    "Keeps [brackets] around draft names",
    "I pin important threads in Slack",
    "Plays the piano on Sundays",
    "Uses keyboard shortcuts over menus",
    "Gives the keynote at every quarterly review",
]


@pytest.mark.parametrize(("pattern", "content"), CREDENTIALS)
def test_a_credential_is_withheld_and_named_by_its_pattern(pattern, content):
    found = withheld(content)

    assert found is not None
    assert found.reason is WithheldReason.CREDENTIAL
    assert found.patterns == (pattern,)


@pytest.mark.parametrize("content", NAMING_A_CREDENTIAL)
def test_a_text_that_names_a_password_pin_or_key_is_withheld_whatever_its_wording(content):
    found = withheld(content)

    assert found is not None
    assert found.reason is WithheldReason.CREDENTIAL
    assert found.patterns == (CREDENTIAL_WORD_PATTERN,)


@pytest.mark.parametrize("content", KEPT)
def test_ordinary_text_is_kept(content):
    assert withheld(content) is None


@pytest.mark.parametrize("content", ["", "   ", "\n\t"])
def test_blank_text_is_withheld(content):
    found = withheld(content)

    assert found is not None and found.reason is WithheldReason.BLANK


def test_a_placeholder_ragbits_left_is_withheld():
    found = withheld("The user's favorite client is [redacted:credential-assignment]")

    assert found is not None and found.reason is WithheldReason.PLACEHOLDER
