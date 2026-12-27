"""Keep what people write from the people who run the server.

Three layers. The first is on as soon as this file is here:

1. The console serves no conversation content, whatever role an operator has.
2. serve(app) encrypts every value in the database with CHATS_KEY.
3. serve(app) also masks personal data in a turn before it is stored.

For 2 and 3, call serve(app) in place of app.run() at the end of server.py.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from config import config
from cryptography.fernet import Fernet, InvalidToken
from rb2.db import Database, values

DATABASE = Path(".ragbits/private.redb")  # a new file: a database with plain values cannot be opened
PREFIX = b"private-chats-v1\x00"

# What is masked. Regular expressions find data with a fixed shape. They do not find names or addresses.
PATTERNS = {
    "email": re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),
    "iban": re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,3})?\b"),
    "card": re.compile(r"\b\d{4}([ -]?)\d{4}\1\d{4}\1\d{4}\b"),
    "phone": re.compile(r"\+\d{1,3}(?:[ -]?\d{2,4}){3,4}\b"),
}


def setup(app: Any) -> None:
    app.withhold_conversations()  # in code on purpose: no setting and no role can turn it off


def mask(text: str) -> str:
    for kind, pattern in PATTERNS.items():
        text = pattern.sub(f"[{kind}]", text)
    return text


class MaskPersonalData:
    """What a turn becomes before it is stored. An error here stores nothing, never the plain text."""

    extension_state_keys = ()

    async def prepare(self, record: Any) -> Any:
        events: list[dict[str, Any]] = []
        for event in record.events:
            last = events[-1] if events else {}
            # Text arrives in pieces, and an address may be split between two. Join them first.
            if (
                event.get("type") in ("TEXT_MESSAGE_CONTENT", "TOOL_CALL_ARGS")
                and last.get("type") == event["type"]
                and last.get("messageId") == event.get("messageId")
                and last.get("toolCallId") == event.get("toolCallId")
            ):
                last["delta"] += event["delta"]
            else:
                events.append(dict(event))
        record.events = [_mask_all(event) for event in events]
        record.title = mask(record.title) if record.title else record.title
        record.user_text = mask(record.user_text) if record.user_text else record.user_text
        return record


def _mask_all(value: Any) -> Any:
    """Mask every text in an event, and leave the ids that tie events together."""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, list):
        return [_mask_all(item) for item in value]
    if isinstance(value, dict):
        return {key: item if key == "id" or key.endswith("Id") else _mask_all(item) for key, item in value.items()}
    return value


class EncryptedValues:
    """Encrypts each stored value together with its place, so that no value can be moved to another row."""

    def __init__(self, key: str) -> None:
        self._fernet = Fernet(key)

    def encode(self, table: str, key: bytes, value: bytes) -> bytes:
        return PREFIX + self._fernet.encrypt(values.dumps({"table": table, "key": key, "value": value}))

    def decode(self, table: str, key: bytes, value: bytes) -> bytes:
        try:
            if not value.startswith(PREFIX):
                raise InvalidToken
            stored = values.loads(self._fernet.decrypt(value[len(PREFIX) :]))
        except InvalidToken:
            raise ValueError("this database was not written with this CHATS_KEY") from None
        if stored["table"] != table or stored["key"] != key:
            raise ValueError("a stored value was moved")
        return stored["value"]


def build(app: Any) -> Any:
    """The server with both layers. It refuses to start without a key: it never falls back to plain text."""
    if not config.secrets.chats_key:
        raise SystemExit("CHATS_KEY is not set. Set it, or go back to app.run() in server.py.")
    codec = EncryptedValues(config.secrets.chats_key)

    def open_database() -> Database:
        DATABASE.parent.mkdir(parents=True, exist_ok=True)
        return Database.open(DATABASE, codec=codec)

    return app.fastapi(db_factory=open_database, persistence_policy=MaskPersonalData())


def serve(app: Any) -> None:
    """app.run(), with the encrypted database and the masking."""
    import uvicorn
    from rb2.core.config import serve_bind_kwargs, serve_shutdown_kwargs

    uvicorn.run(build(app), **serve_bind_kwargs(), **serve_shutdown_kwargs())
