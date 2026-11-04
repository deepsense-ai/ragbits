"""[ADR 0228] What the channel says follows the asker's language, from the application's catalog."""

import contextvars
import re

import pytest
from rb2.slack import STOP_NOT_YOURS, SlackChannel
from rb2.slack.i18n import (
    CURRENT_LANGUAGE,
    in_language,
    language_of_block,
    messages,
    tr,
    use_language_of,
)
from rb2.slack.interactions import delete_control
from rb2.slack.private import AUTO_STARTED, CONNECT_FIRST, OFFER_PROMPT, offer_prompt

#: A made-up language, so no real one is built into the library or its tests.
LANG = "xx"


def _catalog(*texts: str) -> dict[str, dict[str, str]]:
    return {LANG: {text: f"[{text}]" for text in texts}}


def _speaking(channel: SlackChannel, language: str, run):
    def inside():
        channel._speak()
        CURRENT_LANGUAGE.set(language)
        return run()

    return contextvars.copy_context().run(inside)


def test_the_applications_catalog_is_said_in_its_language_and_english_otherwise():
    key = "Delete answer"
    channel = SlackChannel(None, translations=_catalog(key))
    assert _speaking(channel, LANG, lambda: tr(key)) == f"[{key}]"
    assert _speaking(channel, LANG, lambda: tr("No translation for this yet")) == "No translation for this yet"
    assert _speaking(channel, "en", lambda: tr(key)) == key


def test_the_application_is_named_where_the_text_says_app():
    channel = SlackChannel(None, app_name="Acme Assistant")
    assert (
        _speaking(channel, "en", lambda: tr("Sign in to {app}, then {step}."))
        == "Sign in to Acme Assistant, then {step}."
    )


@pytest.mark.parametrize(("told", "spoken"), [("xx", "xx"), ("en", "en"), ("", "en")])
def test_the_channel_speaks_the_language_the_applications_detector_tells(told, spoken):
    channel = SlackChannel(None, language_of=lambda text: told)
    assert _speaking(channel, "en", lambda: use_language_of("what do you know")) == spoken


def test_without_a_detector_the_channel_speaks_english():
    assert _speaking(SlackChannel(None), "en", lambda: use_language_of("cokolwiek")) == "en"


def test_every_text_the_channel_says_is_listed_for_an_applications_catalog():
    listed = messages()
    assert {OFFER_PROMPT, AUTO_STARTED, CONNECT_FIRST, STOP_NOT_YOURS, "Delete answer"} <= listed
    assert all(isinstance(text, str) and text for text in listed)


def test_a_control_remembers_the_language_it_was_offered_in():
    token = CURRENT_LANGUAGE.set(LANG)
    try:
        (actions,) = in_language(delete_control("value"))
    finally:
        CURRENT_LANGUAGE.reset(token)
    assert language_of_block(actions["block_id"]) == LANG
    assert language_of_block("some-other-block") is None


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def respond(
        self, response_url, *, text, replace_original=True, delete_original=False, thread_ts=None, blocks=None
    ):
        self.calls.append({"text": text, "replace": replace_original, "thread_ts": thread_ts})


@pytest.mark.parametrize(
    ("container", "thread_ts"), [({"channel_id": "C1", "thread_ts": "1.0"}, "1.0"), ({"channel_id": "C1"}, None)]
)
async def test_an_answer_to_a_click_names_its_thread(container, thread_ts):
    from rb2.slack.interactions import CURRENT_CLICK, Click, respond

    slack = _Recorder()
    token = CURRENT_CLICK.set(Click.of({"container": container, "user": {"id": "U1"}}))
    try:
        await respond(slack, "https://hooks.slack.com/actions/x", "Done.")
    finally:
        CURRENT_CLICK.reset(token)
    assert slack.calls == [{"text": "Done.", "replace": True, "thread_ts": thread_ts}]


@pytest.mark.parametrize("template", [None, AUTO_STARTED, CONNECT_FIRST])
def test_the_offer_is_worded_in_the_language_of_the_turn_it_is_made_in(template):
    channel = SlackChannel(None, translations=_catalog(template or OFFER_PROMPT))
    words = _speaking(channel, LANG, lambda: offer_prompt(["Need."], template=tr(template) if template else None))
    assert words.startswith("[") and "Need." in words


def test_the_channels_wording_names_the_application_never_the_library():
    assert not [text for text in messages() if re.search(r"\bragbits\b", text, re.IGNORECASE)]
